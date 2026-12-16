# Ops Brain

A unified **collector → reasoner → action** pipeline for a homelab. It consolidates
metrics, logs, container state, GPU state, VM state, and storage (TrueNAS) on each node,
asks a local LLM (Qwen3) for a structured decision, and executes **safe, whitelisted**
remediation — all gated by dry-run by default. It also reasons about **multiple nodes as
a unified cluster** (federation) and streams everything to a real-time dashboard.

- **Poll:** Netdata, Dozzle, Dockpeek (Docker socket), `nvidia-smi`, `df`/`top`/`journalctl`,
  TrueNAS SCALE REST API, **Dockhand** (desired-state registry → drift vs actual), the
  Hatchdoor **vault-drift** report (notify-only), and the **UniFi gateway** (official
  Network Integration API, read-only GETs with an API key: WAN interfaces, adopted devices
  with state/uptime/per-device client counts, and connected-client counts). Other docker hosts are read too over SSH
  (`sources.remote_hosts`): on ONE SSH call per cycle the ollama box's Docker, its own Dockhand
  registry, its **Netdata** alarms and its **Dozzle** liveness (both loopback-only on that host)
  are fetched into `collector.remote_hosts`. The Docker and Dockhand halves feed the
  **Dockhand (Ollama)** / **Container Health (Ollama)** panels; the whole block feeds the daily
  report's *Remote hosts* section, the reasoner digest, actions warnings/notifications and the
  federation node block
- **Reason:** a local **thinking** model via Ollama (`http://localhost:11434/api/generate`)
  for node decisions; deterministic math for cluster reasoning. Which model is used, and
  whether `think` is sent, is decided per model from Ollama's `/api/tags` + `/api/show`
- **Act:** Docker restart / prune, systemctl restart, GPU kill, webhook notifications
  (dry-run by default; whitelist + restart-cap gated)
- **Protect:** **manual-stop protection** (a container you stopped stays stopped — hard
  invariant that overrides all remediation)
- **Federate:** reason about many nodes as one cluster (stability score, node ranking,
  cross-node anomaly/drift correlation)
- **Report:** daily ops digest at `23:55`
- **Watch:** the live panel grid over WebSocket (`:9120`), wrapped in a tabbed shell (`:9130`) whose
  **Home** tab is that grid and whose other tabs — **dockerVM**, **Mac Studio**, **Ollama**,
  **UniFi** — drill into each machine feeding the cluster and the gateway on the LAN

<img width="2752" height="1536" alt="image" src="https://github.com/user-attachments/assets/cb66a2de-b5ae-4df6-bd89-6d0e3d18dc48" />


## Layout

```
/appdata/OpsBrain/
  collector/          polls & merges all sources -> logs/collector.json (incl. truenas, dockhand, vault_drift, gpu_reconcile, manual_stops, unifi)
  unifi_ingest.py     UniFi Network Integration API client (shared by the collector and the hermes_dash UniFi tab)
  reasoner/           LLM prompt template + Ollama wrapper -> logs/reasoner_result.json
  hermes_actions/     remediation module + deterministic RULES -> logs/actions_result.json
  federation/         multi-node cluster collector + reasoner -> logs/cluster_{snapshot,reasoner_result}.json
  scheduler/          cron-like controller loop + daily report generator
  common/             Cfg (config), ManualStops registry, JSON/log helpers
  config/             ops_brain.yaml (all settings/thresholds)
  logs/               runtime JSON + opsbrain.log + notifications.jsonl
  reports/            daily markdown reports
  ui/                 real-time panel grid (FastAPI + WebSocket, :9120)
  hermes_dash/        tabbed shell (FastAPI, loopback :9130): the grid as Home + one tab per machine + the UniFi gateway tab
  deploy/             systemd units + installer
  tests/              pytest suite (516 tests)
  docs/               per-feature implementation guides
  media/              fork-owned README screenshots (re-shot when the UI changes)
  Dockerfile, docker-compose.yml, README.md, IMPLEMENTATION.md, CHANGELOG.md, .gitignore
```

## Dashboards: a tabbed shell over the live panel grid

**`opsbrain-ui` — the panel grid** (`http://<host>:9120/`, FastAPI + WebSocket). It streams
`collector`, `reasoner`, `actions`, `gpu_baseline`, `manual_stops`, and the federation
`cluster_snapshot`/`cluster_reasoner` logs over WebSockets and refreshes every 2 seconds.
Panels: **System Overview, Cluster Overview, Node Comparison, TrueNAS, Dockhand (DockerVM),
Dockhand (Ollama), Container Health (DockerVM), Container Health (Ollama), GPU Drift (with a
driver-reconcile strip), OpsBrain Decisions, Manual Stop Protection, Daily Report Preview**,
plus confidence-recovery / GPU-drift-decay / restart-impact refinements. Each enabled
`sources.remote_hosts` entry adds its own Dockhand and Container Health card beside the local
pair; the remote host's containers and Dockhand registry are read read-only over SSH and the
same drift pipeline is run against its mirrored compose trees. The **Node Comparison** table shows each node's host facts, the
macmon SoC row (CPU/GPU temperatures, power, per-tier CPU load, fans), **every** watched
volume with its percentage, and the freshness of the producer snapshot the node is sourced
from. **GPU Drift shows one block per card** — index, name, VRAM, power, temperature, that
card's own baseline and stuck-PID counter — and the timeline draws a VRAM trend for each.
`/api/gpu` also reports `available` + `error`, so a GPU the host can no longer read is
visible instead of a silent all-clear. See `ui/README.md`.

**`hermes_dash` — the tabbed shell** (`http://127.0.0.1:9130/`). One page, five tabs: **Home**
is that same panel grid, then **dockerVM**, **Mac Studio** and **Ollama** — one tab per
machine feeding the cluster, each drilling into *that node's* scheduler: jobs with their
failure/overdue state, open incidents, the next runs, run history, report links, per-job
output and a log tail — and **UniFi**, the LAN gateway read-only through its official
Network Integration API: gateway model and state, WAN interfaces, adopted devices with
state, firmware, uptime and per-device client counts, connected-client counts
(wired / wireless / guest — counts only, no hostnames or addresses) and anomalies (devices
not online). The UniFi tab is gated by the API key file (same path both sides,
`/etc/opsbrain/unifi.key`; `HERMES_DASH_UNIFI_KEY_FILE` overrides it on the shell; no key
means no gateway call and a "not configured" card), it is
fetched only while its tab is open and cached 45 s, and it costs no model tokens. It is the
drill-down; the grid stays the summary.

- **Home is the grid on the shell's own origin**, proxied under `/fleet/`: root-absolute
  paths re-pointed, JSON passed through byte-identical, the websocket relayed at `/stream`
  (the page renders only on a stream message). An iframe to the grid's own URL is a second
  origin, and the browser answers that by asking for the same credential a second time.
- **Loopback only, GET only, no model in the loop.** It renders job names, last errors and
  job-output text, so it gets no front-door route: `127.0.0.1` only, any foreign `Host` is
  refused with 421, and file reads are confined to the Hermes output/log/report roots. A
  systemd timer writes a static fallback snapshot (and extends run history) every 30
  minutes, so the page still says something with the server down.
- **A refresh never moves the page under you:** it refetches every 30 s only while the tab
  is visible, and replaces a card in place only when its content hash changed, so scroll
  position, search text, the selected tab and an open drill-down all survive.

<img width="2020" alt="The tabbed shell with five tabs — Home active, then dockerVM, Mac Studio, Ollama and UniFi — showing the OpsBrain panel grid underneath: System Overview at 30% of 914G with 39/39 containers, Cluster Overview 97/100 with 3/3 nodes online, Node Comparison with dockerVM, the Mac Studio's macmon row, its volumes and snapshot freshness, and the ollama box, then Dockhand (DockerVM) at 0 drift and Dockhand (Ollama) at 0 drift with a quiet event archive, Manual Stop Protection, Confidence Trend at 0.95 and Confidence Recovery, Drift Decay Curve, Restart Impact, Daily Report Preview, OpsBrain Decisions live at 0.99 confidence with two remote-host warnings, and the two Container Health tables (DockerVM and Ollama) below the fold" src="media/tabs.png" />

The UniFi tab, shown here with demo data (the live tab reports the real gateway's devices):

<img width="2020" alt="The UniFi tab: at-a-glance tiles for the gateway (ONLINE, UCG Fiber · DemoGateway), devices (4 of 5 online), WAN interfaces (2, the API reports no status), connected clients (53: 9 wired, 42 wireless, 2 guest) and 1 anomaly; then the WAN table naming Internet 1 and Internet 2, the Adopted devices table listing DemoGateway, AP Office, AP Loft and Switch Rack as ONLINE and AP Garage as OFFLINE with per-device clients, firmware and uptime, the Connected clients counts card, the Anomalies card naming the offline AP, and What this reads plus Not connected cards" src="media/unifi.png" />

The Home tab's source — the grid on its own, full length:

<img width="2020" alt="The OpsBrain dashboard in its sepia palette: System Overview at 30% of 914G with 39/39 containers, Cluster Overview at 97/100 with 3/3 nodes online, no anomalies and average confidence 0.92, Node Comparison listing dockerVM, the Mac Studio's macmon row and the ollama box, then Dockhand (DockerVM) at 0 drift and Dockhand (Ollama) at 1 drift (one stack drifting: strata), Manual Stop Protection, Confidence Trend and Confidence Recovery, Drift Decay Curve with its status legend, Restart Impact, the Daily Report Preview, OpsBrain Decisions, and the last two panels as the per-host Container Health tables — DockerVM's 39 containers with group filters and the manual stop strip, and the ollama box's 18 containers" src="media/dashboard.png" />

## Quick start (recommended: on a Linux VM with Docker + NVIDIA GPU)

Requires: Python 3.10+, `PyYAML`, the `docker` CLI, a readable `nvidia-smi`, and Ollama
with the reasoning model present (`ollama pull org/qwen2.5-1m:7b`, then create the 128k tag —
`ollama create qwen2.5-7b-128k -f /appdata/ollama/qwen2.5-7b-128k.Modelfile`). On the homelab VM
that tag already exists and `ollama.model` points at it; a host that serves a different tag only
needs `config/ops_brain.yaml` changed — no other consumer-facing switch exists.

```bash
git clone <repo> /appdata/OpsBrain && cd /appdata/OpsBrain
python3 -m venv .venv && . .venv/bin/activate
pip install pyyaml fastapi uvicorn websockets jinja2   # pyyaml required; dashboard deps for ui

# one-shot test of the whole pipeline (SAFE: dry-run by default)
python3 scheduler/scheduler.py --once

# install as a persistent systemd service (collect->reason->act every hour)
sudo ./deploy/install.sh   # installs opsbrain.service; opsbrain-ui.service also available

# optional: the tabbed shell (grid as Home + one tab per machine, 127.0.0.1:9130)
sudo ./hermes_dash/deploy/install.sh   # its own units + the 30-minute snapshot timer

# optional: the UniFi gateway source (read-only Integration API, API key in a 0600 file)
# sources.unifi: {enabled: true, base_url: https://<gateway>, api_key_file: /etc/opsbrain/unifi.key}
```

**See `IMPLEMENTATION.md` for the entry-point index and `docs/` for full per-feature
guides** (deployment, configuration, reasoning-LLM, remediation, dashboard, manual-stop
protection, TrueNAS, federation, security, tests, troubleshooting). Release history in
`CHANGELOG.md`.

## How one cycle works

1. **collector/collector.py** — polls Netdata (`:19999`), Docker (`/var/run/docker.sock`),
   Dozzle (`:8081`), Dockpeek (`:8001` probe), `nvidia-smi`, host commands
   (`df -h`, `top`, `journalctl --since "60 min ago"`), TrueNAS SCALE (`/pool`,
   `/system/info`, `/alert/list`, `/disk`), **Dockhand** (SQLite desired-state →
   drift vs actual) and the **Hatchdoor vault-drift report**. Other docker hosts
   (`sources.remote_hosts`, the ollama box) are read read-only over the `ollama` SSH alias:
   `docker ps/stats/inspect`, that box's Dockhand SQLite, a tar of its compose trees mirrored
   under `state/remote-<key>/`, and its loopback Netdata + Dozzle endpoints → `remote_hosts`
   in the same doc. The **UniFi gateway** is read through its official Network Integration API
   (`X-API-KEY`, `/proxy/network/integration/v1`): sites, WAN interfaces, adopted devices, one
   `statistics/latest` call per device for uptime, connected-client counts → `unifi` in the same
   doc (disabled unless `sources.unifi.enabled`). Also runs manual-stop transition detection. Merges into one JSON doc →
   `logs/collector.json`.
2. **reasoner/reasoner.py** — renders `reasoner/prompt.txt` with a *compact risk digest*
   of the collector output, picks the first installed model from
   `ollama.model` → `fallback_model` → `alt_models`, sends `think` only if that model
   declares the `thinking` capability, asks for a structured JSON decision
   `{warnings, actions[{type,target,reason}], summary, confidence}`, normalizes it, and
   injects the manual-stop list (HARD RULE: never propose restarts for them) →
   `logs/reasoner_result.json` (records `model`, `thinking`, and the snapshot it reasoned
   over).
3. **hermes_actions/actions.py** — rejects a decision whose snapshot is stale, enforces the
   **action rules** plus the **manual-stop hard gate** (checked first), then executes the
   union of the model's actions + deterministic rules through SAFETY gates (dry-run,
   allow-lists, restart cap). Also dispatches **federation recommendations** (notify-only)
   and **Dockhand / remote-host Dockhand / vault-drift** notices (remote hosts are warnings and
   host-prefixed notices only — no verb acts on another machine). → `logs/actions_result.json`.
4. **federation/** (every 2 cycles) — `federation_collector.py` polls each node endpoint
   → `logs/cluster_snapshot.json`; `federation_reasoner.py` computes cluster stability,
   node ranking, and cross-node correlations → `logs/cluster_reasoner_result.json`.
   The ollama federation node also folds the collector's `remote_hosts` block for the same box
   into its node block (container counts, Netdata alarms, Dozzle, so cross-node correlation sees
   them).
5. **scheduler/scheduler.py --daemon** loops 1–4 every `interval_seconds` (3600s) and, at
   `report.time` (23:55), emits `reports/YYYY-MM-DD.md`, whose **Remote hosts** section lists the
   ollama box's containers, Dockhand drift, Netdata alarms and Dozzle state, and whose
   **UniFi network** section lists the gateway, WAN interfaces, adopted devices with client
   counts, connected-client counts and anomalies (omitted while `sources.unifi` is off).

## Action rules (config/ops_brain.yaml)

| Condition                                      | Action                       | Gate            |
|------------------------------------------------|------------------------------|-----------------|
| container CPU > 80% sustained 120 min       | `docker restart`            | cap/allow-list  |
| container memory creep > 20% over baseline    | `docker restart`            | cap/allow-list  |
| container in restart loop                   | `docker restart` + notify | cap/allow-list  |
| GPU memory > 90% with resident process       | `gpu_kill`                  | `allow_gpu_kill`|
| **GPU drift**: stuck_process + conf>0.8    | `gpu_kill` + notify         | conf>0.8 + pid + collector evidence |
| **GPU drift**: vram/power/temp/overload    | notify only                | —              |
| **GPU invisible** (nvidia-smi unusable)     | notify only (once/day)      | —              |
| disk usage > 85%                            | `docker system prune -af` + notify | `allow_prune`  |
| Netdata ACTIVE alarm                        | surfaced as warnings       | —              |
| **Dockhand drift** / storm / flap / orphan | notify only                | —              |
| **Vault drift** (orphans / broken links)   | notify only                | —              |
| LLM decision older than the collector snapshot | LLM half suppressed (log + notify) | —      |
| Qwen confidence < 0.6        | **do nothing, log only**   | —              |

**Safety first:** `actions.dry_run: true` by default. Nothing actually happens until you
set `actions.dry_run: false`. Even then, `allow_restart_containers` /
`allow_service_restart` whitelist which targets may be touched, `restart_limit_per_run`
caps destructive restarts, and the **manual-stop hard invariant** overrides everything.

## Manual Stop Protection (HARD INVARIANT)

**"Manually stopped containers must stay stopped."** OpsBrain must NEVER restart a
container you manually stopped — this overrides autonomous remediation, confidence
gating, restart caps, allow-lists, anomaly/drift remediation, daily report
recommendations, and any Qwen-generated action. It must also not destroy one via
`docker prune`.

- Detection is **transition-based** in the collector: a container that WAS running and is
  now exited with a manual exit signature (0 / 143 / 137-without-OOM) is recorded in
  `logs/manual_stops.json`, keyed by container **ID** (never auto-forgets).
- The action engine checks this gate **first** in dispatch, and blocks `docker prune` when
  any protected container is stopped.
- The dashboard shows a **"MANUALLY STOPPED"** tag and a **Manual Stop Protection** panel.
- Re-arm: starting the container again clears protection.

## Federation Layer (multi-node)

OpsBrain can reason about multiple nodes as one cluster. Each entry in `federation.nodes`
names a `kind`: `opsbrain` (default) points at a node's OpsBrain dashboard
(`http://<node>:9120/api/status`) or a raw `collector.json`, and `snapshot` points at a JSON file
the **node itself** writes into this host's `logs/` — for a machine that runs neither OpsBrain nor a
pollable agent (the Mac Studio), which joins the cluster with nothing installed on it and nothing
polled. OpsBrain is the consumer of that file, never its writer. Every 2 cycles the federation
collector merges them and the reasoner computes:

- **Cluster stability score** (0–100): `(conf*0.4 + drift*0.3 + anomalies*0.2 + restarts*0.1) * 100`
  (drift/anomalies/restarts reverse-normalized to 0..1)
- **Node ranking** by stability
- **Cross-node anomaly / drift correlations** (shared alarm tokens, shared GPU flags)
- **Recommended cluster actions** — **NOTIFY-ONLY** (notify_cluster / escalate_cluster /
  cluster_health_warning). The federation layer never performs cross-node remediation;
  per-node remediation still obeys confidence gating, manual-stop protection, and caps.

A snapshot-sourced node has **two staleness tiers** rather than one: three missed 15-minute ticks
(45 min) is one anomaly and the node stays online, and 2 h of silence is a fault and the node reads
offline. Its findings are the producer's own `alerts[]` plus the collector's derived state checks
(mount not mounted / read-only, gateway heartbeat, Time Machine age, memory pressure, a stopped fan);
capacity is surfaced, never judged.

The dashboard surfaces a **Cluster Overview** (stability, avg confidence, totals) and a
**Node Comparison** table (with host-facts, macmon, per-volume and snapshot sub-lines for nodes that
report a `host` block instead of containers); the daily report gains a **Cluster Summary** section.

Federation degrades gracefully: if a node is unreachable — or its producer file goes stale, then dead
— it is marked offline, the cluster score drops, and a health warning is emitted rather than any
automation.

## Model routing (Ollama — see docs/reasoning-llm.md)

This project relies on a local **thinking** model for node reasoning. Two rules apply, and
they are per model rather than global:

- `think` is **required** for thinking models — without it (and with `format: json`) a
  thinking model short-circuits to an empty `{}`. `format: json` is therefore never sent;
  the prompt mandates JSON and `reasoner.extract_json()` recovers the object from fenced /
  prose-wrapped / repeated output.
- `think` is **fatal** for non-thinking models — Ollama answers
  `400 "does not support thinking"`. So `reasoner.py` reads `/api/show` capabilities and
  only sends `think` for models that declare `thinking`, retrying once without it if a 400
  still comes back.

Model choice is limited to what the config names — `ollama.model`, then
`ollama.fallback_model`, then `ollama.alt_models`. There is deliberately **no wildcard
fallback**: if none of the named models is installed the reasoner stage fails loudly
(rc=3) rather than reasoning with a model nobody chose. **Cluster reasoning is
deterministic (no LLM).**

**Two backends, one prompt (since 2026-12-06).** vLLM took the ollama box's two cards on
2026-12-05, so the `qwen3.5:27b` tag ollama serves there now runs on CPU (a cycle measured
240-296 s). `ollama.backend: vllm` makes the reasoner's primary call the OpenAI-compatible
endpoint `ollama.vllm.url` (served id `ollama.vllm.model`, bearer key read from
`ollama.vllm.api_key_file` — outside the repo, because this repo is published), maps the
reply back onto the `/api/generate` shape (`response`, `eval_count`, `done_reason`), and
keeps **ollama as the fallback** when `ollama.fallback_on_error` is true. Measured: 8,573-char
prompt -> 311 completion tokens in ~5 s end to end, valid JSON, confidence 0.92. `--model` /
`OPSBRAIN_MODEL` pin an ollama tag and therefore force the ollama backend. `enable_thinking`
is sent per request as `chat_template_kwargs`, because a vLLM restarted without
`--default-chat-template-kwargs` would otherwise answer with empty content. A backend that
resolves no model gives rc=3; every backend failing after resolving one gives rc=4.

## Files you get

- `logs/collector.json`                 unified signal doc (hourly cadence; incl. `truenas`, `dockhand`, `vault_drift`, `gpu_reconcile`, `unifi`, `gpu.available/error`, `manual_stops`)
- `logs/reasoner_result.json`           decision `{warnings, actions, summary, confidence, model, thinking, timestamp}`
- `logs/actions_result.json`            executed / skipped / blocked per cycle (+ `cluster` recs, `reasoner.fresh`, `gpu.available`)
- `logs/manual_stops.json`              protected (manually stopped) container registry
- `logs/cluster_snapshot.json`          per-node cluster telemetry
- `logs/cluster_reasoner_result.json`   cluster stability / ranking / correlations / recs
- `logs/notifications.jsonl`            notification queue (webhook / local)
- `logs/action_state.json`              persisted counters (sustained CPU, baselines)
- `logs/gpu_baseline.json` `logs/gpu_drift_events.jsonl` `logs/gpu_daily_stats.json`
- `state/hermes-snapshots/`             the tabbed shell's static fallback + run-history rollup (written by a timer, never by the page)
- `reports/YYYY-MM-DD.md`               daily ops report

## Tests

`/usr/bin/python3 -m pytest` — **516 tests** across `tests/` (whitelist gate, deterministic rules,
output sanitization, GPU drift + GPU visibility + GPU driver reconcile, manual-stop invariant,
TrueNAS parse, federation math & correlations, the Mac producer's snapshot digest and cron
freshness rules, dashboard refinements, Dockhand desired-state ingest, vault-drift ingest, the
UniFi Integration API client and its tab/report sections, model
selection / `think` gate, stale-decision guard, and the tabbed shell — `Host`/method gates,
`/fleet` rewrite and passthrough, `/stream` upgrade, snapshot rollup). Run before pushing changes
to `actions.py`, `reasoner.py`, `common/`, `collector/`, `ui/`, `hermes_dash/` or `federation/`.

## Troubleshooting

- `reasoner` stage fails with `HTTP 400 ... does not support thinking` — the selected model
  is not a thinking model; check `ollama.model`/`fallback_model`/`alt_models` against
  `curl localhost:11434/api/tags` (see docs/reasoning-llm.md).
- `collector works but reasoner returns {}` — ensure you are on a thinking model and that
  `format:json` is not being reintroduced.
- Reasoner decision ignored (`reasoner.fresh: false` in `logs/actions_result.json`) — the
  stage failed and the decision on disk is for an older snapshot; the LLM half is
  suppressed on purpose until a fresh decision lands.
- `hermes_actions` skips everything → is `actions.dry_run` true? (it should be; flip it
  only after you trust the rules).
- `docker.sock` permission → run the collector/actions as `root` or in the `docker` group.
- GPU metrics empty → check whether `nvidia-smi` itself works. A host **driver/NVML version
  mismatch** (`Failed to initialize NVML`) makes every host-side GPU read fail; the
  collector then reports `gpu.available: false` + the error, and GPU drift detection is
  blind until the driver is reloaded (reboot the VM). Containers may still use the GPU
  (check `docker logs ollama` for `offloaded … layers to GPU`).
- Dashboard exits immediately / restart counter climbing → check
  `journalctl -u opsbrain-ui`; the UI must survive a missing metric (it starts degraded and
  logs `initial snapshot failed`) — a repeating `IndexError` there is a bug, not a config
  problem.
- Federation shows nodes offline → the endpoints in `federation.nodes` aren't reachable;
  each node must serve an OpsBrain `/api/status` (or raw collector.json) snapshot. Test
  locally by pointing them at a running dashboard `http://<host>:9120/api/status`.

## Maintainership

This is a **use it / you fix it** project. It is built and maintained for my own
homelab, and new functionality is added when *I* want it — not on a support
schedule. I make no promises of API stability, issue response times, or roadmap.
It is released under MIT so you are **free to use, fork, and fix it yourself**;
contributions and fixes are welcome, but don't expect me to prioritize your use
case. The docs in `IMPLEMENTATION.md` / `docs/` will get you up and running on
your own hardware.

## License

Released under the [MIT License](LICENSE). Free to use, modify, and distribute —
see `LICENSE` for the full terms.

## Containerized alternative

`docker-compose up -d` provides a metrics/logs-only build (host network reaches Ollama
& Netdata). Full GPU/remediation fidelity is only available running on the host — it
needs the Docker socket, `nvidia-smi`, `journalctl`, `systemctl` and the block (see
comments in `docker-compose.yml`).
