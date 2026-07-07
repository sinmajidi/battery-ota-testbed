# Battery Telemetry & OTA Testbed

A fully containerized virtual lab for validating two things that matter in any
IoT/telemetry deployment before they ever touch real hardware:

1. **Station-to-server connectivity** — how field devices (here, 20 simulated
   battery packs behind an embedded gateway) report their state to a central
   server through a real protocol stack, and how the system behaves when one
   station drops off the network.
2. **Over-the-air (OTA) deployment** — how a new firmware/software build is
   rolled out to a running station: built, tested side-by-side with the live
   version, then either promoted or automatically rolled back, with zero
   downtime either way.

Everything runs as a set of small, isolated Docker containers, wired together
exactly the way a real deployment would be (Modbus for the sensor bus, MQTT for
the telemetry backbone, a web dashboard for observability), so the connectivity
and OTA behaviors you validate here transfer directly to a production setup.

## Contents

- [Purpose & scope](#purpose--scope)
- [Architecture](#architecture)
- [Isolation](#isolation)
- [Running it](#running-it)
- [Using the dashboard](#using-the-dashboard)
- [Running an OTA update](#running-an-ota-update)
- [Shipping your own edge code](#shipping-your-own-edge-code)
- [Simulating a station going offline](#simulating-a-station-going-offline)
- [Operational notes](#operational-notes)
- [Stopping the project](#stopping-the-project)

## Purpose & scope

This project is a **testbed, not a product** — every component is a small,
readable stand-in for its real-world counterpart:

| Stand-in here          | Represents, in a real deployment                          |
|-------------------------|-------------------------------------------------------------|
| `battery-sim`          | A physical battery pack / sensor array on a Modbus bus      |
| `edge`                 | The embedded gateway/station installed at the site          |
| `emqx`                 | The production MQTT broker                                  |
| `backend`              | The central monitoring server and its web dashboard         |
| `ota-agent`            | The fleet-management/OTA service that ships new firmware    |

Because the wiring between these pieces uses the same protocols a real
deployment would (Modbus TCP, MQTT, Docker image builds), the two things you
can validate here — a station reporting to the server, and a safe OTA rollout
— reflect exactly how the real system will behave.

## Architecture

```
20 batteries (simulated) --Modbus TCP--> embedded gateway --MQTT--> EMQX --MQTT--> FastAPI backend --WebSocket--> web dashboard
```

| Service       | Role                                                                 |
|---------------|------------------------------------------------------------------------|
| `battery-sim` | Simulates 20 batteries as Modbus TCP holding registers — exactly what real battery hardware would expose on a Modbus bus. Also exposes a small HTTP control API (port `5021`, internal-network only) so any single battery can be disconnected/reconnected on demand for fault testing. |
| `edge`        | The embedded gateway/station. Polls the batteries over Modbus and publishes **only** the 20 charge levels plus per-battery connection status to MQTT, as JSON. |
| `emqx`        | MQTT broker — the telemetry backbone between stations and the server. |
| `backend`     | FastAPI server. Subscribes to MQTT, keeps the 20 charge values and connection flags in memory, pushes live updates to the browser over WebSocket, and separately retains a rolling log of every raw MQTT message for inspection. |
| `ota-agent`   | Has access to the Docker socket and the `edge/` source tree. On a deploy command it builds a new image, runs it as a *candidate* alongside the currently running version, health-checks it, then either promotes it or rolls it back. |

No data beyond those 20 charge values, their connection status, and the OTA
pipeline state is ever stored or displayed — the scope is intentionally kept
narrow and auditable.

## Isolation

Everything is namespaced with a `batops-` prefix — containers, network, and the
Compose project itself (`name: batops`) — so it never collides with anything
else already running on the host, including another EMQX instance.

- Network: `batops-net`
- Containers: `batops-emqx`, `batops-battery-sim`, `batops-edge`, `batops-backend`, `batops-ota-agent` (plus `batops-edge-candidate` during an OTA run)

## Running it

```bash
docker compose up --build
```

Then:
- Web dashboard: **http://localhost:8090**
- EMQX admin console: **http://localhost:18093** (default login: `admin` / `public`)

### Port mapping

The default EMQX ports (`1883`, `8083`, `8084`, `8883`, `18083`) were already in
use on the reference host, so they're remapped in `docker-compose.yml`:

| Port in container   | Port on host |
|----------------------|--------------|
| 1883 (MQTT)          | 18830        |
| 8883 (MQTT/TLS)      | 18831        |
| 8083 (MQTT/WS)       | 18832        |
| 8084 (MQTT/WSS)      | 18833        |
| 18083 (Admin console)| 18093        |

Traffic between containers (`edge` ↔ `emqx` ↔ `backend` ↔ `ota-agent`) stays on
the internal Docker network at the standard ports; the remapping only affects
access from the host machine.

## Using the dashboard

The dashboard at **http://localhost:8090** shows an animated diagram of the
full data path (batteries → Modbus → embedded gateway → EMQX → server). Every
real telemetry cycle is animated exactly as it happens on the wire:

- A small amber pulse travels from the gateway back to the batteries — the
  Modbus **read request**.
- A brighter pulse travels back — the Modbus **response** carrying the 20
  charge values.
- Only once that round trip completes does a pulse continue forward through
  EMQX to the server, reflecting that MQTT publish is one-directional
  (publish/subscribe), unlike the Modbus request/response exchange that feeds it.

Below the diagram are 20 live battery gauges, color-coded by charge level.

**Every box in the diagram is clickable** and opens live detail inline —
nothing here navigates away to a separate page:

| Click on…             | Shows…                                                                 |
|------------------------|--------------------------------------------------------------------------|
| A battery card         | Exact charge, link status, and **Disconnect** / **Reconnect** controls |
| **Modbus**             | A short explanation of the request/response exchange, plus poll settings |
| **Embedded Gateway**   | Live tailing container logs, and a **Docker Images** tab listing every image the OTA agent has built from `edge/` (tag, build time, size) |
| **EMQX**               | A live stream of every message published on the broker, across every topic |
| **FastAPI Server**     | The current data actually held in the server's memory — connection counts, MQTT status, OTA stage, and the live charge levels |
| **Candidate build**    | (visible during an OTA test) live logs of the candidate container being health-checked |

## Running an OTA update

Two buttons sit at the top of the dashboard:

- **"Deploy Edge Update"** — builds and deploys a fresh, healthy version
- **"Test Rollback (broken build)"** — deliberately deploys a broken version so you can observe the rollback path

Either one drives the same pipeline, shown live on the page and in the OTA log:

1. `received` — deploy command received
2. `building` — a new image is built from the `edge/` source (a real `docker build`)
3. `starting_candidate` — the candidate container starts alongside the current one (no downtime)
4. `testing` — waiting for a healthy heartbeat from the candidate over MQTT
5. Outcome:
   - **Success** → `promoting` then `success`: the previous container is removed, the candidate takes its place
   - **Failure** → `rollback`: the candidate is removed, the previous version is left untouched

You can also trigger it from the command line:

```bash
curl -X POST http://localhost:8090/api/ota/deploy \
  -H "Content-Type: application/json" \
  -d '{"version":"1.1.0","simulate_bug":false}'
```

## Shipping your own edge code

To deploy real changes, edit `edge/edge_gateway.py` (or any file in `edge/`) and
click **Deploy Edge Update** — `ota-agent` builds a new image directly from
that source tree; there's no need to run `docker build` yourself. Once it's
live, open the **Embedded Gateway → Docker Images** tab to confirm the new
image was built, and check its tag/timestamp.

## Simulating a station going offline

Open the dashboard, click any battery card, and select **Disconnect this
battery**. This calls the backend, which calls `battery-sim`'s control API
directly — the only service that owns that battery's simulated register.
You'll immediately see:

- the card turn grey on the dashboard
- its value freeze at the last known charge
- a `connected: false` entry for that battery on the next telemetry message,
  visible live in the EMQX message stream

Click **Reconnect this battery** to bring it back online; it resumes drifting
from wherever it was frozen. Every other battery keeps reporting normally the
entire time, demonstrating that a single-station fault doesn't affect the rest
of the fleet.

## Operational notes

- After a successful OTA, `ota-agent` replaces the `edge` container directly
  through the Docker API rather than through `docker compose`. It tags the new
  container with the same `com.docker.compose.project` / `com.docker.compose.service`
  labels Compose itself uses, so `docker compose down` and `docker compose up`
  still recognize it as part of this project rather than leaving an orphan
  behind (which previously caused a
  `container name "/batops-edge" is already in use` error on the next `up`).
- `ota-agent` holds the host's Docker socket (`/var/run/docker.sock`) so it can
  build and replace containers. This is a high level of access; in a
  production system this responsibility should sit with a dedicated OTA
  service with narrower permissions (e.g. a remote Docker API over TLS with
  restricted scopes).
- The backend also mounts the Docker socket, **read-only**, purely to list
  images and tail container logs for the dashboard's detail panels — it never
  builds or removes anything.
- The backend subscribes to each of this system's topics individually rather
  than the `#` wildcard. EMQX 5.x ships with a default ACL rule that
  specifically denies subscribing to the literal topic `#` (ordinary,
  specific-topic subscriptions are unaffected). If you add a new topic,
  remember to add it to `ALL_TOPICS` in `backend/main.py` so it also appears
  in the live EMQX message stream.
- All MQTT traffic in this system uses **QoS 2** (exactly-once delivery), both
  for publishes and subscriptions, since telemetry and OTA status messages
  should never be duplicated or silently dropped.
- The number of batteries (20), the Modbus poll interval (2s), and the OTA
  health-check timeout (16s) can all be adjusted at the top of
  `battery_sim.py`, `edge_gateway.py`, and `ota_agent.py` respectively.

## Stopping the project

```bash
docker compose down
```

This correctly stops and removes the `edge` container even if it was last
replaced by an OTA run, since it carries the project's Compose labels.

If you're upgrading from an older copy of this project (before that labeling
fix) and still hit `container name "/batops-edge" is already in use`, it's
because a leftover, unlabeled container from the older version is still
around. Clear it once with:

```bash
docker rm -f batops-edge batops-edge-candidate 2>/dev/null
docker compose up --build
```

From then on, `docker compose down` / `up` tracks it correctly on its own.
