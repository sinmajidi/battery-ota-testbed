"""
Battery pack simulator.

Exposes 20 batteries as Modbus TCP holding registers (register i = SOC of battery i,
in tenths of a percent, e.g. 873 = 87.3%). This stands in for the real battery pack
that is physically wired to the embedded gateway over Modbus.

Each battery can be individually "disconnected" (simulating a battery physically
unplugged from the bus / a wiring fault on that one cell) through a tiny HTTP control
API on a separate port. This is a test hook only - it is not part of the Modbus bus
itself, the same way a technician's diagnostic laptop isn't part of the production
wiring. While a battery is disconnected:
  - its register is frozen at the sentinel value DISCONNECTED_SENTINEL (0xFFFF)
  - it stops drifting
  - reconnecting resumes the drift from wherever the real value last was

The embedded gateway (edge/) is the only thing that reads the SOC registers over
Modbus, exactly like real firmware would.
"""
import json
import logging
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pymodbus.datastore import (
    ModbusSequentialDataBlock,
    ModbusSlaveContext,
    ModbusServerContext,
)
from pymodbus.server import StartTcpServer

logging.basicConfig(level=logging.INFO, format="%(asctime)s [battery-sim] %(message)s")
log = logging.getLogger(__name__)

NUM_BATTERIES = 20
UPDATE_INTERVAL_SEC = 2
MODBUS_PORT = 5020
CONTROL_HTTP_PORT = 5021

DISCONNECTED_SENTINEL = 0xFFFF  # register value published while a battery is unplugged

# Each battery drifts slowly and independently, occasionally charging/discharging.
_state = [random.uniform(30, 95) for _ in range(NUM_BATTERIES)]
_direction = [random.choice([-1, 1]) for _ in range(NUM_BATTERIES)]
_connected = [True for _ in range(NUM_BATTERIES)]
_lock = threading.Lock()


def _drift_loop(store: ModbusSlaveContext):
    while True:
        with _lock:
            values = []
            for i in range(NUM_BATTERIES):
                if not _connected[i]:
                    values.append(DISCONNECTED_SENTINEL)
                    continue
                if random.random() < 0.03:
                    _direction[i] *= -1
                _state[i] += _direction[i] * random.uniform(0.05, 0.4)
                _state[i] = max(1.0, min(100.0, _state[i]))
                values.append(int(round(_state[i] * 10)))
        store.setValues(3, 0, values)  # function code 3 = holding registers
        time.sleep(UPDATE_INTERVAL_SEC)


def _set_connected(index: int, connected: bool) -> bool:
    if not (0 <= index < NUM_BATTERIES):
        return False
    with _lock:
        _connected[index] = connected
    log.info("Battery #%d %s", index + 1, "connected" if connected else "disconnected")
    return True


class ControlHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # keep the default access log quiet, we log state changes ourselves

    def _send_json(self, code: int, payload: dict):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/status":
            with _lock:
                connected = list(_connected)
            self._send_json(200, {"connected": connected})
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        parts = self.path.strip("/").split("/")
        # expected: battery/<index 1-based>/connect|disconnect
        if len(parts) == 3 and parts[0] == "battery" and parts[2] in ("connect", "disconnect"):
            try:
                index = int(parts[1]) - 1
            except ValueError:
                self._send_json(400, {"error": "invalid battery id"})
                return
            ok = _set_connected(index, parts[2] == "connect")
            if ok:
                self._send_json(200, {"ok": True, "battery": index + 1, "connected": parts[2] == "connect"})
            else:
                self._send_json(404, {"error": "battery id out of range"})
        else:
            self._send_json(404, {"error": "not found"})


def _run_control_server():
    server = ThreadingHTTPServer(("0.0.0.0", CONTROL_HTTP_PORT), ControlHandler)
    log.info("Battery control API listening on :%d", CONTROL_HTTP_PORT)
    server.serve_forever()


def main():
    block = ModbusSequentialDataBlock(0, [500] * NUM_BATTERIES)
    slave_ctx = ModbusSlaveContext(hr=block)
    context = ModbusServerContext(slaves=slave_ctx, single=True)

    threading.Thread(target=_drift_loop, args=(slave_ctx,), daemon=True).start()
    threading.Thread(target=_run_control_server, daemon=True).start()

    log.info("Serving %d simulated batteries on Modbus TCP :%d", NUM_BATTERIES, MODBUS_PORT)
    StartTcpServer(context=context, address=("0.0.0.0", MODBUS_PORT))


if __name__ == "__main__":
    main()
