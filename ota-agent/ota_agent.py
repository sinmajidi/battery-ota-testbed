"""
OTA agent.

Listens on MQTT for a deploy command. When one arrives it:
  1. builds a fresh Docker image from the edge source tree
  2. starts that image as a *candidate* container, alongside the still-running
     primary container (no downtime, no risk yet)
  3. waits for the candidate to prove itself healthy over MQTT
  4. if healthy  -> stops & removes the old primary container, promotes the candidate
     if unhealthy -> stops & removes the candidate, the old primary is left untouched

This container needs the Docker socket mounted so it can manage sibling containers,
and the edge/ source tree mounted so it can build the "new firmware" image.
"""
import json
import logging
import os
import threading
import time

import docker
import paho.mqtt.client as mqtt

logging.basicConfig(level=logging.INFO, format="%(asctime)s [ota-agent] %(message)s")
log = logging.getLogger("ota-agent")

MQTT_HOST = os.getenv("MQTT_HOST", "emqx")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))

NETWORK_NAME = os.getenv("IOT_NETWORK", "batops-net")
EDGE_SOURCE_PATH = os.getenv("EDGE_SOURCE_PATH", "/edge-src")
PRIMARY_CONTAINER_NAME = os.getenv("PRIMARY_CONTAINER_NAME", "batops-edge")
CANDIDATE_CONTAINER_NAME = os.getenv("CANDIDATE_CONTAINER_NAME", "batops-edge-candidate")

# The container we build here is a *replacement* for the one docker-compose
# originally created for the "edge" service - so we tag it with the same
# Compose project/service labels Compose itself would use. Without these,
# `docker compose down` / `docker compose up` don't recognize this container
# as part of the project (it was created via the raw Docker API, not through
# Compose), leave it running as an orphan, and the next `docker compose up`
# then fails with "container name already in use".
COMPOSE_PROJECT_NAME = os.getenv("COMPOSE_PROJECT_NAME", "batops")
EDGE_SERVICE_LABELS = {
    "com.docker.compose.project": COMPOSE_PROJECT_NAME,
    "com.docker.compose.service": "edge",
}
CANDIDATE_SERVICE_LABELS = {
    "com.docker.compose.project": COMPOSE_PROJECT_NAME,
    # Not a real service in docker-compose.yml, so Compose treats a leftover
    # one as an orphan container it can clean up with --remove-orphans.
    "com.docker.compose.service": "edge-candidate",
}

TOPIC_COMMAND = "edge/ota/command"
TOPIC_STATUS = "edge/ota/status"
TOPIC_CANDIDATE_HEARTBEAT = "edge/ota/candidate/heartbeat"

HEARTBEAT_TIMEOUT_SEC = 16  # candidate publishes every ~2s; allow a few misses

docker_client = docker.from_env()
_last_candidate_heartbeat = {"ts": 0.0}
_deploy_lock = threading.Lock()


def publish_status(client: mqtt.Client, stage: str, detail: str, **extra):
    payload = {"stage": stage, "detail": detail, "ts": time.time(), **extra}
    log.info("[%s] %s", stage, detail)
    client.publish(TOPIC_STATUS, json.dumps(payload), qos=2, retain=True)


def _remove_container_if_exists(name: str):
    try:
        c = docker_client.containers.get(name)
        c.remove(force=True)
    except docker.errors.NotFound:
        pass


def run_deploy_pipeline(client: mqtt.Client, version: str, simulate_bug: bool):
    with _deploy_lock:
        try:
            publish_status(client, "received", f"Deploy requested for version {version}")

            publish_status(client, "building", "Building new edge image from source")
            image_tag = f"batops-edge:{version}-{int(time.time())}"
            docker_client.images.build(path=EDGE_SOURCE_PATH, tag=image_tag, rm=True)

            publish_status(client, "starting_candidate", "Starting candidate container for testing")
            _remove_container_if_exists(CANDIDATE_CONTAINER_NAME)
            _last_candidate_heartbeat["ts"] = 0.0
            docker_client.containers.run(
                image=image_tag,
                name=CANDIDATE_CONTAINER_NAME,
                environment={
                    "EDGE_ROLE": "candidate",
                    "EDGE_VERSION": version,
                    "SIMULATE_BUG": "true" if simulate_bug else "false",
                    "MQTT_HOST": MQTT_HOST,
                    "MQTT_PORT": str(MQTT_PORT),
                    "MODBUS_HOST": "battery-sim",
                    "MODBUS_PORT": "5020",
                    "MQTT_CLIENT_ID": "edge-candidate",
                },
                network=NETWORK_NAME,
                labels=CANDIDATE_SERVICE_LABELS,
                detach=True,
            )

            publish_status(client, "testing", "Waiting for candidate health heartbeat...")
            deadline = time.time() + HEARTBEAT_TIMEOUT_SEC
            healthy = False
            while time.time() < deadline:
                if _last_candidate_heartbeat["ts"] > deadline - HEARTBEAT_TIMEOUT_SEC:
                    healthy = True
                    break
                time.sleep(0.5)

            if healthy:
                publish_status(client, "promoting", "Candidate healthy - promoting, removing old container")
                _remove_container_if_exists(PRIMARY_CONTAINER_NAME)
                _remove_container_if_exists(CANDIDATE_CONTAINER_NAME)
                docker_client.containers.run(
                    image=image_tag,
                    name=PRIMARY_CONTAINER_NAME,
                    environment={
                        "EDGE_ROLE": "primary",
                        "EDGE_VERSION": version,
                        "SIMULATE_BUG": "false",
                        "MQTT_HOST": MQTT_HOST,
                        "MQTT_PORT": str(MQTT_PORT),
                        "MODBUS_HOST": "battery-sim",
                        "MODBUS_PORT": "5020",
                        "MQTT_CLIENT_ID": "edge-primary",
                    },
                    network=NETWORK_NAME,
                    labels=EDGE_SERVICE_LABELS,
                    detach=True,
                )
                publish_status(client, "success", f"New version {version} is live", version=version)
            else:
                publish_status(client, "rollback", "Candidate unhealthy - removed, previous version kept running")
                _remove_container_if_exists(CANDIDATE_CONTAINER_NAME)

        except Exception as e:
            publish_status(client, "error", f"OTA pipeline failed: {e}")
            _remove_container_if_exists(CANDIDATE_CONTAINER_NAME)


def on_message(client, userdata, msg):
    if msg.topic == TOPIC_CANDIDATE_HEARTBEAT:
        _last_candidate_heartbeat["ts"] = time.time()
        return
    if msg.topic == TOPIC_COMMAND:
        try:
            data = json.loads(msg.payload.decode())
        except Exception:
            data = {}
        version = data.get("version") or time.strftime("%Y.%m.%d-%H%M")
        simulate_bug = bool(data.get("simulate_bug", False))
        threading.Thread(
            target=run_deploy_pipeline, args=(client, version, simulate_bug), daemon=True
        ).start()


def main():
    client = mqtt.Client(client_id="ota-agent")
    client.on_message = on_message

    while True:
        try:
            client.connect(MQTT_HOST, MQTT_PORT, keepalive=15)
            break
        except Exception as e:
            log.warning("MQTT connect failed (%s), retrying in 3s...", e)
            time.sleep(3)

    client.subscribe(TOPIC_COMMAND, qos=2)
    client.subscribe(TOPIC_CANDIDATE_HEARTBEAT, qos=2)
    log.info("OTA agent ready, listening on %s", TOPIC_COMMAND)
    client.loop_forever()


if __name__ == "__main__":
    main()
