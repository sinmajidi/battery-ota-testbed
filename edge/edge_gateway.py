"""
Embedded gateway.

Reads the 20 battery SOC values from the battery pack over Modbus TCP and publishes
them to the MQTT broker, along with a per-battery "connected" flag. Nothing else is
sent - only the 20 charge levels and their connection state.

If a battery reports the DISCONNECTED_SENTINEL register value (the battery-sim's way
of representing a battery unplugged from the bus), the gateway marks that battery as
disconnected and keeps forwarding its last known SOC value instead of the sentinel,
exactly like a real gateway would hold the last good reading for a sensor that just
dropped off the bus.

ROLE=primary   -> publishes real telemetry (battery/telemetry) + edge/heartbeat
ROLE=candidate -> this is a container being tested during an OTA rollout. It reads the
                  same batteries (proving the new build actually works) but only announces
                  itself on edge/ota/candidate/heartbeat, so it never pollutes the live
                  dashboard until it's promoted.

EDGE_VERSION and SIMULATE_BUG are read from the environment so a "new firmware build"
can be represented simply by changing these values and rebuilding the image.
"""
import json
import logging
import os
import sys
import time

import paho.mqtt.client as mqtt
from pymodbus.client import ModbusTcpClient

logging.basicConfig(level=logging.INFO, format="%(asctime)s [edge] %(message)s")

ROLE = os.getenv("EDGE_ROLE", "primary")            # primary | candidate
VERSION = os.getenv("EDGE_VERSION", "1.0.0")
SIMULATE_BUG = os.getenv("SIMULATE_BUG", "false").lower() == "true"

MODBUS_HOST = os.getenv("MODBUS_HOST", "battery-sim")
MODBUS_PORT = int(os.getenv("MODBUS_PORT", "5020"))

MQTT_HOST = os.getenv("MQTT_HOST", "emqx")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
CLIENT_ID = os.getenv("MQTT_CLIENT_ID", f"edge-{ROLE}")

NUM_BATTERIES = 20
READ_INTERVAL_SEC = 2
DISCONNECTED_SENTINEL = 0xFFFF

TOPIC_TELEMETRY = "battery/telemetry"
TOPIC_HEARTBEAT_PRIMARY = "edge/heartbeat"
TOPIC_HEARTBEAT_CANDIDATE = "edge/ota/candidate/heartbeat"

class _RolePrefixAdapter(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        return f"[{self.extra['role']}] {msg}", kwargs


log = _RolePrefixAdapter(logging.getLogger(), {"role": ROLE})

# Last known good SOC per battery, used to keep reporting a sensible value while a
# battery is disconnected instead of forwarding the raw sentinel.
_last_known_soc = [50.0] * NUM_BATTERIES


def connect_mqtt() -> mqtt.Client:
    client = mqtt.Client(client_id=CLIENT_ID, protocol=mqtt.MQTTv311)
    while True:
        try:
            client.connect(MQTT_HOST, MQTT_PORT, keepalive=15)
            client.loop_start()
            log.info("Connected to MQTT broker %s:%s", MQTT_HOST, MQTT_PORT)
            return client
        except Exception as e:
            log.warning("MQTT connect failed (%s), retrying in 3s...", e)
            time.sleep(3)


def connect_modbus() -> ModbusTcpClient:
    client = ModbusTcpClient(MODBUS_HOST, port=MODBUS_PORT)
    while True:
        if client.connect():
            log.info("Connected to battery pack over Modbus %s:%s", MODBUS_HOST, MODBUS_PORT)
            return client
        log.warning("Modbus connect failed, retrying in 3s...")
        time.sleep(3)


def _decode_registers(raw_registers: list[int]) -> tuple[list[float], list[bool]]:
    """Turn raw Modbus register values into (soc_values, connected_flags)."""
    soc_values = []
    connected_flags = []
    for i, raw in enumerate(raw_registers):
        if raw == DISCONNECTED_SENTINEL:
            connected_flags.append(False)
            soc_values.append(round(_last_known_soc[i], 1))
        else:
            value = round(raw / 10.0, 1)
            _last_known_soc[i] = value
            connected_flags.append(True)
            soc_values.append(value)
    return soc_values, connected_flags


def main():
    if SIMULATE_BUG and ROLE == "candidate":
        # Represents a build that crashes shortly after boot - lets us demo the
        # rollback path of the OTA pipeline on purpose.
        log.error("SIMULATE_BUG is set - this build will crash to demonstrate rollback")
        time.sleep(5)
        sys.exit(1)

    mqtt_client = connect_mqtt()
    modbus_client = connect_modbus()

    while True:
        try:
            result = modbus_client.read_holding_registers(0, count=NUM_BATTERIES)
            if result.isError():
                raise RuntimeError(str(result))
            soc_values, connected_flags = _decode_registers(result.registers)
            now = time.time()

            if ROLE == "primary":
                payload = {
                    "batteries": soc_values,
                    "connected": connected_flags,
                    "ts": now,
                    "version": VERSION,
                }
                mqtt_client.publish(TOPIC_TELEMETRY, json.dumps(payload), qos=2)
                mqtt_client.publish(
                    TOPIC_HEARTBEAT_PRIMARY,
                    json.dumps({"role": "primary", "version": VERSION, "ts": now}),
                    qos=2,
                )
            else:
                mqtt_client.publish(
                    TOPIC_HEARTBEAT_CANDIDATE,
                    json.dumps({"role": "candidate", "version": VERSION, "ts": now}),
                    qos=2,
                )

            n_connected = sum(connected_flags)
            log.info(
                "Published SOC for %d batteries (%d connected, version=%s)",
                len(soc_values), n_connected, VERSION,
            )
        except Exception as e:
            log.warning("Read/publish cycle failed: %s", e)
            modbus_client.close()
            modbus_client = connect_modbus()

        time.sleep(READ_INTERVAL_SEC)


if __name__ == "__main__":
    main()
