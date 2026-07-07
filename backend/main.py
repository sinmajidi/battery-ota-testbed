"""
Backend service.

Subscribes to every topic this system uses on the MQTT broker (see ALL_TOPICS below)
and keeps exactly two things in memory:
  1. the current state of charge + connection status of the 20 batteries,
     plus the current OTA pipeline status
  2. a rolling log of every raw message seen on any of those topics, for the
     "EMQX messages" viewer page

It pushes updates to connected browsers over two WebSockets (state, raw MQTT log),
and exposes a small REST API to read state, trigger an OTA deploy, disconnect /
reconnect an individual battery, and list the Docker images the OTA agent has built.
"""
import asyncio
import json
import logging
import os
import time
from collections import deque

import docker
import httpx
import paho.mqtt.client as mqtt
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

logging.basicConfig(level=logging.INFO, format="%(asctime)s [backend] %(message)s")
log = logging.getLogger("backend")

MQTT_HOST = os.getenv("MQTT_HOST", "emqx")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))

BATTERY_SIM_HOST = os.getenv("BATTERY_SIM_HOST", "battery-sim")
BATTERY_SIM_CONTROL_PORT = int(os.getenv("BATTERY_SIM_CONTROL_PORT", "5021"))

NUM_BATTERIES = 20
MQTT_LOG_MAX = 300
EDGE_IMAGE_PREFIX = "batops-edge"

# Maps a short, safe key (used in the URL) to the real container name, so the
# frontend can never ask the Docker API for an arbitrary container by name.
LOGGABLE_CONTAINERS = {
    "edge": "batops-edge",
    "edge-candidate": "batops-edge-candidate",
    "emqx": "batops-emqx",
    "battery-sim": "batops-battery-sim",
    "ota-agent": "batops-ota-agent",
}

TOPIC_TELEMETRY = "battery/telemetry"
TOPIC_HEARTBEAT_PRIMARY = "edge/heartbeat"
TOPIC_HEARTBEAT_CANDIDATE = "edge/ota/candidate/heartbeat"
TOPIC_OTA_STATUS = "edge/ota/status"
TOPIC_OTA_COMMAND = "edge/ota/command"

# Every topic this system ever publishes on. We subscribe to each of these
# individually rather than the "#" wildcard: EMQX's default built-in ACL has a
# rule that specifically denies subscribing to the literal topic "#" (while
# still allowing normal, specific-topic subscriptions like these). Since this
# is a closed system with a fixed, known set of topics, subscribing to all of
# them individually gives the "EMQX Messages" page the exact same coverage -
# every message ever published on this broker - without tripping that rule.
ALL_TOPICS = [
    TOPIC_TELEMETRY,
    TOPIC_HEARTBEAT_PRIMARY,
    TOPIC_HEARTBEAT_CANDIDATE,
    TOPIC_OTA_STATUS,
    TOPIC_OTA_COMMAND,
]

app = FastAPI(title="Battery Monitor")

state = {
    "batteries": [0.0] * NUM_BATTERIES,
    "connected": [True] * NUM_BATTERIES,
    "last_update": None,
    "edge_version": None,
    "mqtt_connected": False,
    "primary_online": False,
    "candidate_online": False,
    "ota": {"stage": "idle", "detail": "No deployment in progress", "ts": time.time()},
}

mqtt_log: deque = deque(maxlen=MQTT_LOG_MAX)

_state_clients: set[WebSocket] = set()
_mqtt_log_clients: set[WebSocket] = set()
_loop: asyncio.AbstractEventLoop | None = None


async def _broadcast_state():
    dead = []
    payload = json.dumps({"type": "state", "data": state})
    for ws in _state_clients:
        try:
            await ws.send_text(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        _state_clients.discard(ws)


async def _broadcast_mqtt_entry(entry: dict):
    dead = []
    payload = json.dumps({"type": "message", "data": entry})
    for ws in _mqtt_log_clients:
        try:
            await ws.send_text(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        _mqtt_log_clients.discard(ws)


def _schedule(coro_factory):
    if _loop:
        asyncio.run_coroutine_threadsafe(coro_factory(), _loop)


def on_connect(client, userdata, flags, rc):
    state["mqtt_connected"] = rc == 0
    log.info("MQTT connected: %s", rc == 0)
    for topic in ALL_TOPICS:
        client.subscribe(topic, qos=2)
    _schedule(_broadcast_state)


def on_disconnect(client, userdata, rc):
    state["mqtt_connected"] = False
    state["primary_online"] = False
    _schedule(_broadcast_state)


def on_message(client, userdata, msg):
    raw = msg.payload.decode(errors="replace")

    entry = {"topic": msg.topic, "payload": raw, "ts": time.time()}
    mqtt_log.append(entry)
    _schedule(lambda: _broadcast_mqtt_entry(entry))

    try:
        data = json.loads(raw)
    except Exception:
        return

    now = time.time()

    if msg.topic == TOPIC_TELEMETRY:
        # Only ever store the 20 SOC values + their connection flags.
        batteries = data.get("batteries")
        connected = data.get("connected")
        if isinstance(batteries, list) and len(batteries) == NUM_BATTERIES:
            state["batteries"] = batteries
            if isinstance(connected, list) and len(connected) == NUM_BATTERIES:
                state["connected"] = connected
            state["last_update"] = now
            state["edge_version"] = data.get("version")
            state["primary_online"] = True

    elif msg.topic == TOPIC_HEARTBEAT_PRIMARY:
        state["primary_online"] = True
        state["edge_version"] = data.get("version", state["edge_version"])

    elif msg.topic == TOPIC_HEARTBEAT_CANDIDATE:
        state["candidate_online"] = True

    elif msg.topic == TOPIC_OTA_STATUS:
        state["ota"] = {
            "stage": data.get("stage", "unknown"),
            "detail": data.get("detail", ""),
            "ts": data.get("ts", now),
            "version": data.get("version"),
        }
        if data.get("stage") in ("received", "building", "starting_candidate"):
            state["candidate_online"] = False
        if data.get("stage") in ("success", "rollback", "error"):
            state["candidate_online"] = False

    _schedule(_broadcast_state)


mqtt_client = mqtt.Client(client_id="backend")
mqtt_client.on_connect = on_connect
mqtt_client.on_disconnect = on_disconnect
mqtt_client.on_message = on_message


@app.on_event("startup")
async def startup():
    global _loop
    _loop = asyncio.get_event_loop()

    def _connect_with_retry():
        while True:
            try:
                mqtt_client.connect(MQTT_HOST, MQTT_PORT, keepalive=15)
                mqtt_client.loop_start()
                return
            except Exception as e:
                log.warning("MQTT connect failed (%s), retrying in 3s...", e)
                time.sleep(3)

    await _loop.run_in_executor(None, _connect_with_retry)


@app.get("/api/state")
async def get_state():
    return state


@app.post("/api/ota/deploy")
async def deploy(payload: dict | None = None):
    payload = payload or {}
    version = payload.get("version") or time.strftime("%Y.%m.%d-%H%M")
    simulate_bug = bool(payload.get("simulate_bug", False))
    mqtt_client.publish(
        TOPIC_OTA_COMMAND,
        json.dumps({"version": version, "simulate_bug": simulate_bug}),
        qos=2,
    )
    return {"ok": True, "version": version, "simulate_bug": simulate_bug}


@app.post("/api/battery/{battery_id}/disconnect")
async def disconnect_battery(battery_id: int):
    return await _set_battery_connection(battery_id, "disconnect")


@app.post("/api/battery/{battery_id}/connect")
async def connect_battery(battery_id: int):
    return await _set_battery_connection(battery_id, "connect")


async def _set_battery_connection(battery_id: int, action: str):
    if not (1 <= battery_id <= NUM_BATTERIES):
        return JSONResponse(status_code=400, content={"ok": False, "error": "battery id out of range"})
    url = f"http://{BATTERY_SIM_HOST}:{BATTERY_SIM_CONTROL_PORT}/battery/{battery_id}/{action}"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(url)
            resp.raise_for_status()
            return resp.json()
    except Exception as e:
        log.warning("Failed to %s battery %d: %s", action, battery_id, e)
        return JSONResponse(status_code=502, content={"ok": False, "error": str(e)})


@app.get("/api/mqtt/messages")
async def get_mqtt_messages():
    return {"messages": list(mqtt_log)}


@app.get("/api/logs/{key}")
async def get_logs(key: str, tail: int = 200):
    container_name = LOGGABLE_CONTAINERS.get(key)
    if not container_name:
        return JSONResponse(status_code=404, content={"ok": False, "error": "unknown container key"})
    try:
        client = docker.from_env()
        container = client.containers.get(container_name)
        raw = container.logs(tail=tail, timestamps=True)
        return {
            "ok": True,
            "container": container_name,
            "status": container.status,
            "logs": raw.decode(errors="replace"),
        }
    except docker.errors.NotFound:
        return JSONResponse(
            status_code=200,
            content={"ok": False, "container": container_name, "status": "not_found",
                      "error": "Container is not running right now."},
        )
    except Exception as e:
        log.warning("Failed to read logs for %s: %s", container_name, e)
        return JSONResponse(status_code=502, content={"ok": False, "error": str(e)})


@app.get("/api/images")
async def get_images():
    """List Docker images built by the OTA agent from the edge/ source tree."""
    try:
        client = docker.from_env()
        images = client.images.list()
    except Exception as e:
        log.warning("Docker image listing failed: %s", e)
        return JSONResponse(status_code=502, content={"ok": False, "error": str(e)})

    results = []
    for img in images:
        tags = [t for t in (img.tags or []) if t.startswith(EDGE_IMAGE_PREFIX)]
        if not tags:
            continue
        results.append({
            "id": img.short_id,
            "tags": tags,
            "created": img.attrs.get("Created"),
            "size_mb": round(img.attrs.get("Size", 0) / (1024 * 1024), 1),
        })
    results.sort(key=lambda r: r["created"] or "", reverse=True)
    return {"images": results}


@app.websocket("/ws")
async def ws_state(websocket: WebSocket):
    await websocket.accept()
    _state_clients.add(websocket)
    try:
        await websocket.send_text(json.dumps({"type": "state", "data": state}))
        while True:
            await websocket.receive_text()  # we don't expect input, just keep alive
    except WebSocketDisconnect:
        pass
    finally:
        _state_clients.discard(websocket)


@app.websocket("/ws/mqtt")
async def ws_mqtt(websocket: WebSocket):
    await websocket.accept()
    _mqtt_log_clients.add(websocket)
    try:
        await websocket.send_text(json.dumps({"type": "backlog", "data": list(mqtt_log)}))
        while True:
            await websocket.receive_text()  # keep alive, no input expected
    except WebSocketDisconnect:
        pass
    finally:
        _mqtt_log_clients.discard(websocket)


app.mount("/", StaticFiles(directory="static", html=True), name="static")
