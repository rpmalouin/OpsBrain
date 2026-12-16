# Changelog

All notable changes to **Ops Brain** are documented here. Follows [Keep a
Changelog](https://keepachangelog.com/en/1.1.0/) and **SemVer**. Version numbers map to
git tags (`v0.1.0` … `v0.5.0`); the current release is **v0.5.0** (federation-layer
milestone).

## [Unreleased]

### Added
- **UniFi gateway on the tabbed shell and in the daily report (2026-12-16).** New **UniFi** tab on
  the 9130 / `hermesjobs.home` page (sixth tab after Ollama) reading the UniFi Network Integration
  API (`/proxy/network/integration/v1`, `X-API-KEY`) from the UCG Fiber at 10.1.10.1: gateway
  name/model, WAN interfaces, adopted devices (state, model, clients, firmware, uptime) and
  connected client **counts** (wired/wireless/guest — no hostnames or addresses), plus anomalies
  (devices not ONLINE, WAN DOWN). One shared client, `unifi_ingest.py` at the repo root, feeds both
  the tab (`hermes_dash/collector.py::collect_unifi`, cached 45 s, fetched only while its tab is
  open, carried into the static snapshot) and the pipeline (`collector/collector.py` →
  `collector.json["unifi"]`), and `scheduler/report.py::unifi_section` renders a `## UniFi network`
  section in the daily report. Read-only, no model in the loop, no reasoner digest change.
  `sources.unifi.enabled` is **true** on dockerVM (key saved at `/etc/opsbrain/unifi.key` on
  2026-12-16) and the tab's switch is the same key file: without it the collector emits
  `{"enabled": false}`, the report section is omitted and the tab says "not configured" (no gateway
  call is made). Measured shapes on the UCG Fiber (Network 11.1.61): devices carry no `type` (role
  is `features[0]`, e.g. `accessPoint` / `switching`), uptime comes from
  `devices/<id>/statistics/latest` (`uptimeSec`), per-device client counts from
  `clients[].uplinkDeviceId`, and `/wans` returns only `id` + `name` — no status, so WAN up/down is
  `None` rather than 0 and the tab prints the names with a "no status" note. TLS verification is
  off for the gateway IP only (self-signed `CN=unifi.local`). A full read costs ~0.3-0.4 s
  (8 keyed calls + 7 status calls) and is cached 45 s on the tab. +24 tests (516 total).
- **Remote-host data reaches every report (2026-12-14).** The ollama box's Netdata (`127.0.0.1:19999`)
  and Dozzle (`127.0.0.1:8082`) — both loopback-only there — are fetched on the same SSH call that
  already reads its Docker and Dockhand (`sources.remote_hosts.ollama.netdata` / `.dozzle`) and
  reduced to the local `netdata` / `dozzle` block shapes (`build_netdata_block`,
  `build_dozzle_block`; a 401 from Dozzle's own login is UP with `auth: true`, same rule as the
  local probe). Reporting now carries the remote host everywhere: the **daily report** gains a
  `## Remote hosts` section with Ollama's container table (state, CPU, RAM, restarts), Dockhand
  drift detail, Netdata alarms and Dozzle state; the **reasoner digest** adds `remote_hosts`
  (docker / dockhand / netdata / dozzle) with a prompt rule that remote hosts are informational
  and a `filter_llm_notices` class that drops a `docker_restart` naming a remote-only container;
  **deterministic rules** emit remote Netdata-alarm, dozzle-down, restart-loop and unreachable
  warnings (never a remediation rule); `remote_host_actions` dispatches host-prefixed
  `notify_dockhand_drift` events ("Ollama: Dockhand drift (1): …") and `actions_result` carries a
  `remote_hosts` block; the **federation ollama node** merges containers / Netdata alarms / Dozzle
  from `remote_hosts` (`ollama_node.merge_remote`). +19 tests (492 total).
- **Per-host Dockhand and Container Health cards, starting with the ollama box (2026-12-14).**
  The main grid now shows **Dockhand (DockerVM)** beside **Dockhand (Ollama)**, and the last two
  panels are **Container Health (DockerVM)** and **Container Health (Ollama)**.
  `collector/remote_hosts.py` reads each enabled `sources.remote_hosts.<key>` host in ONE SSH
  call per cycle (the same `ollama` alias the federation node uses): `docker ps/stats/inspect`,
  the six Dockhand `DOCKHAND_SQL` SELECTs against that box's SQLite (`mode=ro`) — one shared
  definition with the local reader — and a tar of its compose trees, unpacked to
  `state/remote-<key>/appdata` so `ingest_dockhand()` (extracted from `collect_dockhand`) runs
  the same normalize → merge → classify → correlate → dashboard pipeline per host. Remote
  absolute compose paths are remapped onto the mirror after the `/app/data/stacks/` mapping, so
  the remote desired state is never read from this host's own `/appdata`. Failure is contained:
  an unreachable box or a failed section becomes `{"up": false, "err": ...}` in the block and
  its cards say so; the local cycle is unaffected. `app.js` takes the host title as an argument
  on both renderers, and only the DockerVM container card owns the group buttons and the manual
  stop strip. Display only: the reasoner digest, actions and Telegram relay still read the
  dockerVM's `dockhand` only. +10 tests (`tests/test_remote_hosts.py`), 463 → 473 passing.
- **A second, loopback-only page for the Hermes cron fleet (`hermes_dash/`, port 9130).** Three
  tabs: the existing dashboard as Home (same-origin `/fleet` proxy since 2026-11-25, see *Changed*),
  `dockerVM — Hermes` and `Mac Studio — Hermes`.
  No model in the loop — `collector.py` reads `cron/jobs.json`, `cron/executions.db` (`executions`
  ring + `cron_incidents`, opened `mode=ro`), `cron/output/<job>/*.md`, the log tails and the
  gateway/ticker heartbeats, and the page refetches every 30 s only while visible, replacing a
  card in place only when its content hash changes (scroll, search text and an open job drill-down
  survive a refresh). Safety is enforced in `server.py`, not just documented: 127.0.0.1 only, GET
  only (405 otherwise), any foreign `Host` → 421, and `/api/file` serves only real paths inside
  `cron/output`, `logs`, `state` (`.log`) or `reports` — `.env`, `config.yaml`, `auth.json`,
  `state.db`, `jobs.json` and any `*.json`/`*.db` are refused with a reason (logs are served as
  their last 300 kB, since they pass 1 MB in a day). The static fallback is a **systemd timer**
  (30 min, never a Hermes cron job — a per-minute job would crowd the history this page shows)
  writing `state/hermes-snapshots/latest.html` with data, CSS, JS and the newest output/log text
  inlined, plus a rollup of executions into `state/hermes_runs.jsonl` because `executions` is a
  1000-row ring (~1 day). **Published the same way OpsBrain is:** CaddyUI row 70
  `hermesjobs.home` → `127.0.0.1:9130`, `internal_tls=1`, `basic_auth admin` (the row cloned
  wholesale from `opsbrain.home`, so the same credential arrives populated), Caddyfile block
  appended in place with that block's `basic_auth` line copied verbatim, homepage tile *Hermes
  jobs*. The process still binds loopback and accepts only its own names in `Host` (a foreign
  `Host` is 421), so the door is the only way in. The Mac tab is aggregate only until the Mac
  ships schema 3 (`hermes_cron.{jobs[],runs[],incidents[],outputs[],logs[]}` — asked for in
  `task_request` `20261125T141718Z-c02ab9c4`); the consumer half already passes those rows
  through (capped) and renders a jobs/runs/incidents/outputs card set plus a job drill-down
  with the output text in the same overlay, tested against that shape. That shipped the same
  afternoon (receipt `20261125T142241Z-8154cbc2`, document 15,086 → 155,037 B, 29 jobs / 200
  runs / 87 outputs / 58 logs) and the tab went per-job with no change here; OpsBrain's
  federation digest deliberately keeps carrying only the normalised verdicts and incidents
  (155,668 B in → 185 B out). +34 tests
  (`tests/test_hermes_dash.py`), 398 → 432 passing. Operator view: `hermes_dash/README.md`.
- **A fourth tab for the ollama box (10.1.10.30).** `collect_ollamabox` reads the model API
  (`/api/{version,tags,ps,show}`) and one SSH command over the `ollama` alias for the two 5070
  Ti cards (`nvidia-smi` VRAM/util/temp/power plus compute apps attributed by uuid), the unit
  state, uptime, cores, RAM and the journal tail. Tiles: service, loaded models and their VRAM,
  GPU pool and utilisation, keep-alive countdown, host load, log errors. Cards: loaded now
  (context, capabilities, unload countdown), GPUs, models on disk, host, service log, sources
  and latency. Three rules carried in the code: **a 200 with an empty body is an error** (that
  box wedged that way before), the tab is **fetched only while it is the viewed tab** and cached
  45 s because every collect is an SSH round trip, and the journal panel drops this page's own
  poll lines (counted, never silently) and collapses repeats. An unreachable API or SSH reports
  `unreachable` / `api-only` with the error text instead of an empty green card.
  +6 tests, 435 → 441 passing.
- **The dashboard renders every GPU card, and tracks each one's trend.** `ui/static/app.js` read
  `gpu.gpus[0]` in four places, so with two cards the panel showed card 0 only — a second-GPU flag
  (`vram_overload:gpu1`) had no numbers behind it, and System Overview collapsed both cards into one
  "GPU util". The GPU Drift panel now renders a block per card (index + name, VRAM, power, temp, that
  card's `per_gpu` baseline, its stuck-PID/cycle count), System Overview lists util per card
  (`G0 0.0% · G1 0.0%`), and the timeline draws a VRAM trend per card. `ui/server.py` keeps
  per-index rings (`_hist["gpu_cards"]`, published as `history.gpu_cards` / `history_cards`) while
  card 0's values stay under the original keys, and a card that disappears drops its ring. +2 tests.
- **Every GPU is evaluated, not just index 0.** `evaluate_gpu_drift` now loops over the gpu list
  (`_evaluate_one_gpu` holds the unchanged rules) and keys its state by `str(gpu["index"])`, so a
  second card can no longer sit at 100 %, over `vram_max_percent` or wedged with no flag, no event
  and nothing in the UI. `logs/gpu_baseline.json` gains `baseline["per_gpu"]["<index>"]` with each
  card's own `last_vram/last_pid/last_power/last_temp/cycles_with_same_pid`, while the **top-level
  `last_*` keys stay the GPU-0 baseline in the old shape** — the reasoner digest, `actions.py`, the
  federation `drift_events` count and `ui/server.py` read those and are not re-purposed. A
  pre-migration flat baseline is read as GPU 0's entry, so the first run upgrades in place.
  Only the primary card keeps the bare flag names; any other card emits `<flag>:gpu<index>`
  (`vram_overload:gpu1`), visible in the collector JSON / UI / events but deliberately not matched
  by the rules that act on the primary card. Compute apps are attributed by `gpu_uuid`
  (`--query-compute-apps=...,gpu_uuid`) so a busy process on card 1 cannot become card 0's
  `last_pid` and fire `stuck_process` on the wrong GPU; a row with no uuid is treated as belonging
  to every card, which keeps the single-GPU fixtures valid. +6 tests (`TestGpuDriftMultiGpu`).
- **The Mac Studio node is sourced from its own producer file, and renders macmon in it.** `macstudio`
  is now a **`kind: snapshot`** node: no endpoint, nothing polled, and its 15-minute producer snapshot
  *is* the node — `federation/local_snapshot.py` merges it with `primary=True`, deciding `online` and
  supplying the panel's fields. The new `soc` block carries one verbatim `macmon` sample (Ron's fork
  `rpmalouin/macmon`; the Homebrew package is upstream's older CLI), and the node derives CPU/GPU/ANE
  watts, temperatures, fans, per-tier CPU ratios and **two** memory figures from it — `ram_usage`
  (Activity Monitor's "Memory Used", which reads 87-92 % on a healthy model-holding Mac and is therefore
  never thresholded) and `ram_available` (the pressure figure, judged at macmon's own lines: below 10 %
  warn, below 5 % heavy). New derived state checks: **memory pressure**, a **fan at 0 rpm**, and a mount
  mounted **read-only**. `soc.available` / `soc.error` keep a failed sample visible, and 0 W is never
  written in place of one (macOS 27 can stop updating the CPU/ANE IOReport counters). Cross-node
  correlation reads the new `raw.collector.snapshot.alert_keys` tokens, so a snapshot-sourced node can
  still be correlated. Measured live 2026-10-12: 2/2 nodes online, `macstudio` online with its
  producer's own anomalies, cluster stability 94.0, and **no** `cluster_health_warning`.
- **Two-tier staleness for a snapshot-sourced node.** `stale` (> `snapshot_max_age_s`, 45 min = three
  missed ticks) is **one anomaly with the node still ONLINE** — a reboot or an SMB remount is a
  transient and the file's last facts are not re-judged — while the new `dead` tier
  (> `snapshot_dead_after_s`, 2 h) reads **OFFLINE** with one anomaly. One threshold made a missed tick
  and a stopped producer look alike: a standing red every 2 h is what got the `truenas` node disabled,
  and a single infinite threshold would let a dead producer go unnoticed for a week.
- **Every watched volume is listed in Node Comparison** (worst first), not just the worst one by name,
  and the host line renders `RAM x%` beside the pressure figure `avail y%`.
- **Below-floor reasoner capture — a `confidence: 0.0` cycle is now readable after the fact.**
  The raw model text was only ever kept by the manual `--raw` flag (the scheduler never passes it),
  so a decision that landed under `actions.qwen_confidence_floor` — which suppresses the LLM half
  of that cycle — left `confidence: 0.0` and nothing else. `reasoner.capture_low_confidence()` now
  appends one record per below-floor cycle to `logs/reasoner_low_conf.jsonl` (`ts`, `snapshot`,
  `model`, `thinking`, `confidence`, `floor`, `eval_count`, warning/action counts, `summary`,
  `raw_chars`, and the `raw` text capped at 4000 chars) and logs
  `confidence X < floor Y — raw model text kept in logs/reasoner_low_conf.jsonl`. The parse-failure
  path is captured too (it also lands at 0.0), which is what separates "the model said nothing
  useful" from "we could not read its output". Diagnostic only — it changes no decision and notifies
  nobody. Measured 2026-10-10: the answer is sporadically degenerate (0.00 with an "all healthy, no
  findings" summary on a digest that yields 0.85/0.75/0.80 across three fresh runs on the same
  input; 7.2 % of 6,243 logged cycles sit below the floor, 1-5/day since the hourly retune).

### Changed
- **The reasoner's primary backend is vLLM; ollama is the fallback.** vLLM took the ollama box's
  two 5070 Ti cards on 2026-12-05, so `qwen3.5:27b` started running on CPU there (`ollama ps` ->
  `size_vram: 0.0`) and a cycle went from ~15 s to 240-296 s. `ollama.backend: vllm` now calls
  `ollama.vllm.url` (`/v1/chat/completions`, served id `qwen3.5-27b`, bearer key from
  `ollama.vllm.api_key_file` — outside the repo, because this repo is published) and
  `reasoner._from_chat()` maps the OpenAI reply back onto the `/api/generate` shape, so parse,
  sanitize and the low-confidence record are untouched. `enable_thinking: false` is sent per
  request as `chat_template_kwargs` as well as being the server default, and a reply carrying
  `reasoning_content` with empty content raises instead of parsing nothing. `call_model()`
  tries the configured order (`ollama.fallback_on_error`): a backend with no usable model gives
  rc=3, all backends failing after resolving one gives rc=4. Measured on the live reasoner:
  8,573-char prompt -> 311 completion tokens in ~5 s, valid JSON, confidence 0.92.
- **Both surfaces are sepia, not navy — dark ink on warm paper, and the status ramp is inverted.**
  Ron cannot read the slate/navy ramp (`#0f172a` page, `#1e293b` panels, pale-slate text), so
  `ui/templates/dashboard.html` (and the style block `ui_refinements.js` injects) plus
  `hermes_dash/static/app.css` now paint paper `#f4ecd8`, panels `#fbf6e9`, insets `#efe5cd` and rules
  `#d8c9a8` under ink `#2f2a22`, with ok/warn/crit **dark-on-light** (`#175a2b` / `#7d5104` /
  `#a12d20`, info `#2f5d5a`) so they keep their meaning. Measured on the live pages, not by eye: a DOM
  sweep of every rendered text node across all 12 dashboard panels, the four Hermes-cron tabs and the
  `/fleet` Home tab now reports **zero** pairs under 4.5:1 — the case that had to be fixed was white on
  the green `LIVE` chip (and `#1f6b34` on the beige chip is 4.43, hence `#175a2b`). The renderers keep
  emitting their Tailwind colour names; the template remaps the slate/red/green/amber/yellow utilities
  actually used (`!important`, because the Play CDN injects its sheet after the template's), and the
  JS hexes that no class can reach — sparkline strokes, drift dots, impact gradients — moved to the
  same values. **A new card painting itself in a Tailwind colour absent from that remap renders in the
  old blue ramp**, so extend the remap rather than renaming the JS. Assets and the Jinja template reload
  per request and `snapshot.py` inlines `app.css`, so no unit was restarted; suite 446.
- **The cron dashboard's Home tab embeds OpsBrain on its own origin — one login instead of two.**
  The tab was an iframe of `https://opsbrain.home`, a second origin, so the browser asked for the
  same front-door credential a second time inside the page. `hermes_dash/server.py` now serves that
  dashboard itself under **`/fleet/`**: `GET` only, `127.0.0.1:9120` upstream, the upstream status
  passed through unchanged (a 500 stays a 500, an unreachable upstream is a 502 naming the address),
  root-absolute `"/static` and `"/api` references re-pointed in text responses while JSON passes
  byte-identical, and **`/stream`** relayed byte-for-byte — the upstream page renders only on a
  websocket message, so without the relay the tab would sit permanently blank. The `Host` gate and
  the GET-only rule apply to the proxy exactly as to everything else. The proxy lives in this server
  and not at the door on purpose: CaddyUI owns srv0 and rebuilds the Caddyfile from rows that carry a
  host and a port only, so a hand-added `handle_path /fleet/*` would be erased on its next start.
  `opsbrain.home`, its CaddyUI row and the `ui/` app are untouched, and the page there renders
  unchanged. Five new tests (the rewrite, script+api passthrough, 502 with a reason, the
  host/method gates, `/stream` without an upgrade); suite 446.

### Removed
- **The whole Netdata path for the Mac Studio — retired, not repurposed, because it was measured to
  contribute nothing.** Netdata on the Mac was reporting false information and was removed there on
  2026-10-12; replaying its captured alarm fixture through the shipped filter kept **zero** alarms (its
  only CRITICAL was `disk_space_usage` on a transient installer DMG already on the skip-list, the rest
  UNINITIALIZED rate alarms or CLEAR), and no Mac Netdata alarm name had ever reached
  `logs/notifications.jsonl`. Deleted: `federation/netdata_node.py`, its tests and its Netdata fixtures,
  the node's `collector_endpoint` / `timeout_s` / `volumes` list, `alarm_keep`, `alarm_skip_names` and
  the 21-path `alarm_skip_mounts`. This also retires the pinned DHCP address
  (`http://10.1.10.34:19999`) — a moved lease, a changed bind or a stopped agent used to read as an
  offline node and raise a **standing critical `cluster_health_warning` on every federation cycle**,
  which is the state the cluster had been sitting in. The Mac's IP is now irrelevant to OpsBrain.
- **`netdata` left the snapshot contract**: the producer's `netdata` key and its
  `{"name": "netdata", "port": 19999}` `services[]` entry are replaced by `soc` (schema 2), so a key
  named `netdata` can never hold macmon data.

### Fixed
- **The daily report had no way back to the dashboard.** `/report` is opened from the Daily Report
  Preview card, and inside the Hermes jobs Home iframe (proxied at `/fleet/report`) it replaced the
  dashboard with raw plain-text markdown and no control to clear it. `/report` is now a sepia HTML
  page (markdown in a `<pre>`) with a **red X pinned top-left** plus Escape, its href relative (`./`)
  so it resolves to `/` directly and to `/fleet/` through the proxy; and clicking the Hermes jobs
  **Home** tab now reloads the embedded iframe to `/fleet/` so the same report clears there too.
- **A healthy auth-gated Dozzle read as "service down" every cycle.** Since 2026-12-13 Dozzle runs
  its own login (`DOZZLE_AUTH_PROVIDER=simple`, `users.yml`), so every `/api/*` route answers 401:
  `collect_dozzle` saw `HTTP 401` on `/api/version` (after `/api/config` 404s) and returned
  `up: false`, which the reasoner turned into a Dozzle-down warning and notify. A 401/403 is an
  answer from the HTTP server, so the probe now reports `up: true, auth: true` (with a note) for
  those codes; connection errors and 5xx still mean down.
- **An incident that outlives its job is a record, not an alarm — and no longer a dead link.** Hermes
  resolves a cron incident in the RUN path (`close_incidents_for_recovered_job`), and
  `cron.jobs.remove_job()` clears the output folder and the notepad but never the `cron_incidents`
  row, so deleting a job that had an open failure leaves a `detected` incident nobody can ever
  close. The dockerVM tab put that row in **Needs attention** as `Open incident: abe53228a4a5
  (delivery) — job no longer exists in jobs.json`, linking to `#dockervm/job/abe53228a4a5`, and the
  drill-down answered *"No job … in the current data. It may have been deleted since this
  snapshot."* Measured case: a 2026-09-12 `cron delivery-lane self-test` (intentional exit 7), job
  deleted, output folder gone, incident still `detected` 90 days later. Now: the attention list
  skips orphans (they can only link to a page that cannot exist), the **Open incidents** tile counts
  incidents on live jobs and NAMES the rest (`0 · 1 orphaned record · job deleted`), and the
  Incidents cards on both hosts render an orphan as a plain row tagged `job deleted` — no
  `data-goto` — while the detail page says the job was deleted and names the one action that
  settles the row (`hermes cron incidents ack <id>`). Still no restart: `app.js` is a static file;
  suite 461.
- **The Mac's `alerts[]` entries are strings, and the Hermes-cron page read them as dicts.**
  `hermes_dash/collector.py:collect_macstudio` ran `a.get("severity")` over every entry, which
  raised `AttributeError: 'str' object has no attribute 'get'` as soon as the producer reported a
  verdict (`"cron: parity-drift last_status=error streak=3"`). That killed `/api/state?host=macstudio`
  (the browser showed "LIVE SERVER UNREACHABLE") and made `hermes-dash-snapshot.service` fail every
  30 minutes, so the static fallback was frozen. `_normalise_alerts()` now yields one shape for
  both: dicts pass through untouched, strings become `{severity, name, message}` with severity
  inferred from the text, and every entry stays counted.
- **The permanent `smbios_memory_confirmed_loss` CRITICAL was a wrong baseline, not firmware — fixed
  at the source, and its skip entry removed.** `sources.netdata.alarms_skip` had carried the alarm as
  "a known-benign permanent CRITICAL from the GMKtec firmware". It was not benign: netdata's private
  baseline `/appdata/netdata/lib/smbios-memory.json` had been accepted 2026-09-21T08:02Z while this
  host was still the Proxmox VM — ONE device, `DIMM 0`, 103079215104 B (96 GiB), manufacturer `QEMU` —
  so after the 2026-11-14 bare-metal cutover every read listed that slot as missing (deficit 96 GiB),
  and the collector persists a confirmed loss across restarts, which made the CRITICAL permanent by
  construction rather than by damage. Re-baselined 2026-11-26 (stop netdata, move the state file aside,
  start it): the baseline is now the real GMKtec pair (2 x 32 GiB DDR5 SODIMM, banks P0 CHANNEL A/B) and
  the alarm reads CLEAR with present=0 / missing=0 / deficit=0, so it measures real loss again. The list
  is therefore empty and `collector/collector.py` says why — a wrong baseline is fixed at the source;
  the skip list is only for alarms that are correct AND permanent, and re-adding this name would hide a
  genuinely dead DIMM from the reasoner.
- **`docker_prune` can no longer be triggered by model prose.** The verb ignores its `target` and
  runs `docker system prune -af` on the whole host — every stopped container, every unused image,
  the build cache — and its only guards were the manual-stop gate and `actions.allow_prune`. The
  first cycle after the confidence floor stopped suppressing the LLM half (2026-10-27 13:55), the
  reasoner read *"Dockhand orphan: clamav not in any stack"*, proposed `docker_prune` target
  `clamav` at confidence 0.95, and the host pruned for real: 3 dangling images + 32 build-cache
  objects, 2.426 GB reclaimed, no tagged image and no stopped container lost that time. The
  deterministic disk-threshold rule now tags its prune with `evidence: disk_threshold`, `main()`
  passes `prune_corroborated=` to the `Engine`, and a prune without that evidence is blocked with
  `blocked_no_prune_evidence` — the same shape as the `gpu_kill` evidence gate. `allow_prune` is
  also set to `false` as a standing brake; lifting either one is a deliberate act. +4 tests.
- **GPU-drift alerts no longer fire on the reasoner's own invented flags.** `gpu_drift_actions`
  unions the LLM's `gpu_drift` list with the collector's deterministic `drift_flags`, and only
  `stuck_process` was gated on the detector — so the four notify-only flags (`vram_drift`,
  `power_drift`, `temp_drift`, `vram_overload`) reached both `notify(..., "gpu_drift")` and
  `record_gpu_event` verbatim, and `gpu_drift` is a CRITICAL category for the Telegram consumer.
  The 7B re-derived flags from the digest's numbers using thresholds it invented (*"8.93 W, which
  exceeds the idle max of 8.5 W"* against a configured 40 W; *"842 MB, which is 5.15 % higher than
  the baseline of 800 MB"* against a 250 MB creep rule), and flagged an idle second card at 4 MB.
  Measured over 196 events / 249 flag occurrences: `vram_overload` 60/60 unjustifiable on their own
  recorded numbers, `power_drift` 33/48, `temp_drift` 13/14; **31 of the 41 Telegram alerts in the
  preceding three weeks were the model's claim alone**. `gpu_flags_corroborated()` now drops an
  uncorroborated flag (log only, no notify, no event) — the same rule `stuck_process` has used
  since the 2026-10-14 incident. The confidence floor never covered this path: it gates
  `qwen["actions"]`, not its flags. +3 tests.
- **A single instantaneous CPU sample was reported as a fault.** `stats.cpu_percent` is one
  `docker stats` reading per cycle, with no duration attached, and Qwen turned a 634.28 % sample of
  the ollama container — a 20–45 s inference burst driven by Hindsight's memory extraction — into
  "consuming excessive CPU resources ... may require optimization or scaling". The deterministic
  sustained-CPU rule (`cpu_restart_threshold_percent` held for `cpu_restart_minutes`; 2 consecutive
  hourly samples as configured) is the only thing that can support that claim, so it now tags its own
  action `evidence: "sustained_cpu"` and `actions.filter_llm_notices()` drops a Qwen `notify` that
  names a container plus a CPU token plus a fault token unless that container carries the tag in the
  same cycle (logged, no notification). Unrelated notices, and every other verb, pass through
  untouched. The reasoner prompt states the rule as well; the code gate is the backstop. Replayed on
  the live 13:22 cycle inputs: the notice is dropped, the ticker keeps only the legitimate entries.
- **A resident model server was hunted as a "stuck" GPU process, and the alert announced a kill that
  never happened.** `docling-serve` loads its layout/table models on `cuda:0` at boot and then sits at
  0 % util holding ~1.2 GB; the collector's `cycles_with_same_pid` therefore climbed to 62 while the
  deterministic `stuck_process` rule (same pid **and** util > `util_threshold`) correctly stayed silent.
  The reasoner's LLM half read the counter alone, emitted `gpu_drift: ["stuck_process"]` plus a
  `gpu_kill: 699476` action off it, and `gpu_drift_actions` unioned that flag in — dispatching a kill that
  `allow_gpu_kill: false` blocked, while the notification said *"GPU stuck_process: killed pid 699476"*.
  Three fixes: `stuck_process` now requires the collector's own flag (`stuck_process_corroborated`) before
  it can notify or kill — an LLM-only verdict is dropped silently, as an ollama-owned one already was;
  `Engine.dispatch` blocks `gpu_kill` outright when that evidence is absent (covering Qwen's own action
  list, a second dispatch path); and the notification reports the engine's actual state (`killed pid X`
  only for an executed kill, otherwise `kill pid X NOT applied (gpu kill disabled)`). Measured on the live
  daemon: the flagged PID was a healthy docling-serve that converted three real documents during the
  investigation (25 670 / 54 305 / 3 573 markdown chars, GPU util peaking at 65 %, VRAM 1208 → 1996 MiB)
  and had not restarted since it started (RestartCount 0).
- **Permanent GPU residents are configurable, not a hardcoded ollama name-match.**
  `gpu_drift.resident_containers` (default `[docling-serve]`) lists containers whose GPU process is a
  model server: the collector resolves each container's `State.Pid` and refuses to track it toward
  `stuck_process`, and `_killable_stuck_pid` refuses to target it. A name marker cannot work here —
  nvidia-smi reports docling-serve's compute app as `/opt/app-root/bin/python3` — so the exclusion matches
  the container's own PID, which *is* the compute-app PID.
- **Cross-node correlation was dead code.** `federation_reasoner.detect_cross_correlations()` reads
  `node["raw"]["collector"]["netdata"]["alarms_active"]` / `["gpu"]["drift_flags"]`, but
  `federation_collector._collect_node()` never put a `raw` key in the node block — so
  `anomaly_correlations` / `drift_correlations` could never fire, for any node, in any cluster
  size. The collector now attaches `raw`; a regression test collects two nodes and asserts the
  shared alarm name and drift flag are correlated.
- **Cluster Overview could only ever read red.** `federation.nodes` pointed `dockervm` at
  `http://dockervm:8099/api/status` — and `:8099` on this host is *caddy-editor* (401/404), not
  an OpsBrain — while `truenas` pointed at a box with nothing listening. Both nodes were
  therefore permanently offline, so the panel showed "0/2 online, stability 0" and the pipeline
  raised a critical `cluster_health_warning` + `escalate_cluster` every federation cycle. The
  `dockervm` node now polls this host's own dashboard (`http://127.0.0.1:9120/api/status`, the
  route that actually serves the `/api/status` envelope) and the unservable `truenas` node is
  commented out in the config. Verified live: 1/1 online, stability 98/100, no recommendations.
- **Notification ticker: unreadable and duplicated entries.** `Engine.dispatch` used the
  *target* as the notification text, and callers passed the event COUNT there — so the ticker
  showed bare values ("3", "1", "sonarr", "stale") and, because the callers also called
  `notify()` themselves after dispatching, every event was written twice (a bare number plus the
  real sentence). dispatch now notifies with the **reason** (the ticker entry's text), each
  caller notifies once, and the reasons are self-contained sentences (e.g. "Dockhand restart
  storm sonarr: 4 in 30m"). The generic `notify` verb no longer stores the caller's explanation
  as the CATEGORY.
- **Every notification rendered as the same yellow "warn" chip.** `ui/server.py`
  `_read_notifications_tail` only treated `gpu_drift`/restart categories as critical and mapped
  everything else to warning, so a blocked manual stop, a GPU driver mismatch or a cluster node
  down was indistinguishable from a vault note. Categories now map to critical / warning / info.
- **The notification ticker was not live — it replayed history on every dashboard restart.**
  `ui/server.py::_read_notifications_tail` ignored its own `max_lines` cap and read the WHOLE
  `logs/notifications.jsonl` on the first call after a UI start (34,262 records on 2026-10-10);
  the 100-entry ring kept only the last of them, so every `opsbrain-ui` restart pushed the last
  100 historical records — including the bare-name junk written before the ticker-text fix
  ("cluster", "radarr") — into the "Live notifications" panel as if they had just happened, while
  re-reading all 34k lines on every cycle and stamping each entry with the dashboard's read time
  instead of the event's own. The ring is now a **byte offset seeded at EOF**: the panel shows
  only what happens while the dashboard runs, a partial trailing record waits for the next read,
  a truncated/rotated file re-seeds, and each entry keeps the record's own `ts`. The dashboard's
  own condition detector (`_check_notifications`) emitted the severity `"crit"`, which the
  frontend does not recognise — so a 0.20-confidence cycle (the signal that the reasoning half is
  degraded) rendered as the calmest "info" chip, and a restart loop as info too; those now use
  `critical`/`warning`/`info`, and `ui/static/app.js::notifLevel` normalizes `crit*`/`warn*` so an
  older payload cannot reintroduce it. The header chip counts what is wrong (`⚠ N critical`, else
  `N warn`) instead of printing the raw backlog length (`⚠ 50`), each row shows the event time,
  and browser alerts no longer die silently: `ws.onmessage` diffed by array length, so once the
  100-entry ring saturated the 50-entry payload never grew again and no desktop alert fired for
  the rest of the session.
- **A "live" notification could be an hour late.** `refresh_snapshot` only read
  `notifications.jsonl` when `collector.json` had changed, but the pipeline writes notifications
  AFTER the collector (actions are the last stage of a cycle) and that file is not watched — so
  each event waited for the next cycle's collector write to be shown. The ring is now read on
  every refresh and a new alert is itself a reason to push to clients; verified live: a forced
  cycle's notifications rendered within ~4 s.
- **The test suite wrote into the live logs.** `logs/opsbrain.log` and
  `logs/notifications.jsonl` are append-only pipeline output, but four suites reached
  `notify()`/the shared reasoner logger without redirecting them, so a pytest run left lines at
  an off-cycle minute that read as real cycle output. All four now patch the ticker/state files
  AND the logger; the suite leaves the live log byte-identical (verified: 0-line delta).

### Added
- **Node snapshot files — the Mac's Phase 2 producer is consumed (`snapshot_file`).** A node entry may
  carry `snapshot_file` / `snapshot_max_age_s` / `snapshot_tm_stale_hours` / `snapshot_gateway_stale_s`,
  pointing at a JSON file the node itself writes into this host's `logs/` (OpsBrain is the consumer
  only, the vault-drift rule). The Mac's 15-minute cron supplies what no poll can reach — Time
  Machine's last successful backup, per-mount health, Hermes cron health, the gateway heartbeat, the
  local model router and the loopback-only services (Portal 8087, Hindsight 9177/19177, llama.cpp
  18434) — and `federation/local_snapshot.py` merges it into the same node block. The producer's own
  `alert_count` (its curated judgments, never re-derived) plus the collector's `derived_alerts` — an
  unmounted share, a missing/stale gateway heartbeat, an old Time Machine backup — count as anomalies;
  a **stale** document (default **45 min, three missed ticks**, the producer's contract) counts ONCE
  and its old facts are not re-judged; a **missing** one is not a fault but is stated as
  `snapshot.state: missing`; an unreadable one keeps its error. **Capacity is never judged** — a volume
  at 82 % is surfaced, never alerted. Host facts merge with the live poll's values winning. Verified
  live: `macstudio` reports `anomalies: 1` from its own
  `cron: hermes-patch-watchdog … streak=533` alert, `snapshot.state: ok`, `age_s` under 15 minutes, and
  the dashboard row renders the snapshot's state, age, Time Machine age, gateway age, mount count and
  its first finding.
- **Cluster recommendations name the nodes behind them.** A ticker entry that read
  "1 total anomaly(ies) across cluster" was unactionable; with per-node sources it now reads
  "1 total anomaly(ies) across cluster: macstudio" (same for GPU drift events).
- **`raw` in a node block is compact** (alarm names + GPU drift flags only). It exists for cross-node
  correlation, and attaching the whole collector document there had grown `cluster_snapshot.json` from
  ~0.5 KB to ~255 KB per cycle for no extra signal (now ~5 KB).
- **Netdata-sourced cluster nodes (`kind: netdata`) — the Mac Studio joins the cluster.**
  `federation.nodes[]` entries now select their source with `kind` (`opsbrain`, the default, or
  `netdata`). A `netdata` node is reduced from a host's own Netdata HTTP API by the new
  `federation/netdata_node.py` (`/api/v1/info`, `/api/v1/alarms?all`, per-volume
  `/api/v1/data?chart=disk_space.<mount>`, `system.ram`, `system.uptime`) into the same node block
  an OpsBrain node produces — so a machine that runs Netdata but not Ops Brain (the Mac Studio,
  `macstudio`, `type: macos`, `http://10.1.10.34:19999`) contributes host facts, watched-volume
  usage and its own active alarms to the cluster, with **nothing installed on it and nothing
  written to it**. It is deliberately filtered: only CRITICAL/WARNING/ERROR alarms count, minus a
  configured `alarm_skip_names`/`alarm_skip_mounts` list — without it the Mac's single CRITICAL
  (`disk_space_usage` on a transient **mounted installer DMG**) would be a permanent cluster
  anomaly and a `notify_cluster` every federation cycle. `volumes:` is likewise explicit: the host
  exposes 3288 charts, mostly Time Machine snapshot mounts. Two measurement traps are handled in
  the adapter: `disk_space.*` dimensions are **GiB, not percent**, and macOS RAM "used" is
  `active + wired + compressor` (the naive `total - free` reads ~98 % on a healthy box).
  `collect_cluster` also honours a node-level `timeout_s`. Verified live: 2/2 nodes online,
  `macstudio` stability 100/100, `anomalies: 0`, `disk_used_percent` 82.3 (Data2).
  The Mac's own answer to the wiring questionnaire (2026-10-10) widened the skip-list to the mounts
  that must never become this node's anomaly: **SMB volumes belonging to another machine**
  (`/Volumes/appdata` and `/Volumes/hermes` are dockerVM shares, `/Volumes/media` is TrueNAS), plus
  personal archives and macOS system views — a remote box's fullness is not this host's fault. It also
  confirmed the standing CRITICAL is **stale** (the DMG was not mounted when checked, but Netdata keeps
  serving the chart) and that `.34` is a 24 h DHCP lease, so durability depends on a router
  reservation. A test loads the shipped config and asserts the whole exclusion list, while proving a
  watched volume (`/Volumes/Data2`) still raises.
- **GPU driver-reconcile ingest (`gpu_reconcile`, notify-only).** The host's new
  `/etc/apt/apt.conf.d/99-nvidia-module-reconcile` hook (`DPkg::Post-Invoke` →
  `/usr/local/sbin/nvidia-module-reconcile`) compares the LOADED nvidia module with the one on
  disk after every apt operation and reloads it on a mismatch — the failure that silently blinds
  every host-side GPU read (`Failed to initialize NVML: Driver/library version mismatch`). With a
  GPU container running it cannot reload (rmmod fails under a live `llama-server`), so it logs the
  mismatch plus the remedy and defers instead.
  `collector/gpu_reconcile_ingest.py` now ingests that log AND compares the live module versions,
  merged into `collector.json` as `gpu_reconcile`: `state` (`ok`/`mismatch`/`deferred`/`failed`)
  comes from the live verdict, the log supplies the holders and the exact remedy, and a deferral
  the hook later reloaded past stops reading as an open item. `attention: actionable` drives
  `actions.gpu_reconcile_actions()` → `notify_gpu_reconcile` (once per UTC day, never a
  remediation verb), a red strip in the dashboard's GPU Drift panel, the `gpu_reconcile` reasoner
  digest block, `actions_result.json.gpu_reconcile` and `/api/gpu → reconcile`.
  Config: `sources.gpu_reconcile.{log_path,module_version_file,ko_root,max_age_s}`.
  +27 tests.
- **Per-model `think` gate + strict model selection.** `think` is now decided per model
  instead of globally: `reasoner.fetch_capabilities()` reads `/api/show` and
  `decide_think()` sends `think` only for models that declare the `thinking` capability
  (unknown capability keeps the old behaviour and a `400 ... does not support thinking` is
  retried once without it). `format:json` is still never sent. Model choice is limited to
  `ollama.model` → `fallback_model` → `alt_models` (`:latest` normalized) — the old
  "any qwen" fallback is gone, and if none of the named models is installed the stage
  exits **rc=3** and logs what *is* installed instead of reasoning with a model nobody
  chose. `logs/reasoner_result.json` now records `thinking` alongside `model`.
  +18 tests.
- **GPU visibility (`gpu.available` / `gpu.error`).** `collect_gpu` records why the GPU is
  unreadable (e.g. `Failed to initialize NVML: Driver/library version mismatch`) instead of
  writing an empty list that reads like an all-clear, `actions.gpu_unavailable_notice()`
  notifies once per UTC day when a GPU the baseline knows about has vanished,
  `actions_result.json` carries `gpu: {available, error}`, and the dashboard exposes both
  via `/api/gpu`. +7 tests.
- **Stale-decision guard.** `actions.reasoner_decision_state()` compares the decision's
  collector snapshot with the current one: on a mismatch the LLM half of the cycle is
  suppressed (deterministic rules still run), the reason is logged, recorded as
  `reasoner: {fresh, reason}`, and notified at most once per UTC day. +5 tests.
- **Resilient model-output parsing.** `reasoner.extract_json()` now recovers the decision
  object from fenced, prose-wrapped, or repeated model output (balanced-brace candidates,
  preferring the latest that carries a decision key) — deepseek-r1 needed this as a
  fallback model. +5 tests.
- `tests/test_reasoner_models.py` (23) and `tests/test_gpu_visibility.py` (7) — see
  docs/tests.md. Suite is now **200 tests**.

### Fixed
- **Restart-policy drift invented from an unresolved compose template.** `_service_doc`
  interpolated `${VAR}` for `image` but handed `restart` through raw, so a service whose
  compose says `restart: ${RESTART}` reached `classify_drift` as the literal `${RESTART}`;
  the actual side then *inferred* a policy from container state (anything `restarting` read
  as `always`), so a flapping container emitted `restart policy ${RESTART} vs always` every
  cycle beside its genuine state drift (immich, 2026-10-08 — hourly for 5 h during a real
  restart storm). Three changes: `_service_doc` resolves `restart`, `ports`, `volumes` and
  `networks` through `_resolve_compose_env` exactly like `image`; `classify_drift` makes
  **no** policy claim while the expected value still contains `${` (an unresolvable template
  is not a policy); and the collector now carries each container's real
  `HostConfig.RestartPolicy.Name` (`collector._inspect_state` → `restart_policy`), which
  `_actual_restart_policy` prefers over its evidence-based fallback. Verified against the
  live Dockhand DB: 53 stacks / 69 services parse with zero unresolved templates, and
  immich-server's expected policy reads `unless-stopped` rather than `${RESTART}`. +12 tests.
- **Image drift on locally-built services, reported forever.** A compose service with
  `build:` produces its image on this host, so its tag moves on every rebuild; once the
  previous image loses its tag `docker ps` reports the bare image ID for the running
  container, which a tag-shaped expectation can never equal — `hermes-portal` was flagged on
  every hourly cycle (and by Qwen as "image drift requiring verification") for a container
  that was simply one build behind its own tag. `merge_with_docker_actual` now skips the
  image comparison for `build:` services (`sources.dockhand.image_drift_skip_local_builds`,
  default `true`). The raw compare is still recorded (`image_mismatch_raw`,
  `image_drift_skipped`) and the skipped pairs are published as
  `classify.image_local_skipped_items`, which feeds no flag, no `drift_count`, no dashboard
  `image_mismatch` and no notification; registry images are compared exactly as before.
  +5 tests.
- **Hourly reasoner timeout from an over-large context window.** `ollama.options.num_ctx` was
  65536, which does not fit this 16 GB card: ollama silently capped the window at 40960, spilled
  ~8% of the layers to CPU and dropped throughput 74 → 4 tok/s, so the call blew past
  `ollama.timeout` (120 s) and the stage exited **rc=4** — for ~2 days, with actions replayed
  against the 2026-09-14 decision and only `reasoner: {fresh: false}` marking it. Config is now
  **32768** (11 GB, `100% GPU`; the digest is ~2.5k tokens, so ~13x headroom). The ollama
  container also gained `OLLAMA_FLASH_ATTENTION=1` + `OLLAMA_KV_CACHE_TYPE=q8_0`, which removes
  the spill entirely — note these buy throughput, not window: the 40960 cap is unchanged. The
  sizing rule, the measurement ladder and the diagnosis (`docker exec ollama ollama ps`) are in
  docs/reasoning-llm.md.
- **Reasoner silently dead after an Ollama model swap.** Removing the configured primary
  model made the old resolver substitute an unrelated non-thinking 7B, which Ollama
  answered with `HTTP 400 "does not support thinking"`; the scheduler treats a failed
  reasoner stage as non-fatal, so actions kept replaying the *previous*
  `reasoner_result.json` for hours (stale LLM warnings/actions re-notified every cycle).
  Fixed by the per-model `think` gate, strict model selection, and the stale-decision
  guard above.
- **Dashboard crash-loop on an unreadable GPU.** `ui/server.py` indexed
  `collector.gpu.gpus[0]` while building history; with `gpus: []` (host `nvidia-smi`
  failing) `_update_history` raised `IndexError`, application startup failed, and
  `opsbrain-ui` restart-looped 65+ times — the dashboard was dark exactly when the GPU
  was broken. History now tolerates an empty list and `lifespan()` starts degraded
  (logging `initial snapshot failed`) rather than not at all. +3 tests.
- **Dockhand desired-state drift ingestion.** New `collector/dockhand_ingest.py` reads
  Dockhand's local SQLite registry (read-only; the HTTP API is session-gated) as a
  **desired-state** source, merges it against actual Docker state, and classifies drift
  across `state` / `health` / `replica` / `image` / `volume` / `network` / `dependency` /
  `policy` (+ derived `compose`). It also **correlates** Dockhand's archived
  `container_events` into **restart storms** and **health flaps** (signals the 2-min
  collector can't see itself). Feeds the reasoner digest, a notify-only
  `notify_dockhand_drift` action verb (never auto-restarts — keeps Manual-Stop Protection
  intact), and a new **Dockhand** dashboard panel. `sources.dockhand` config section.
  +26 tests (132 total): 20 in `tests/test_dockhand_ingest.py`, 6 across
  `tests/test_opsbrain.py`.
- `docs/dockhand.md` — feature guide.

### Fixed
- **Dozzle/Dockpeek false "not running" alerts.** Both containers were running but the
  collector probed the wrong hosts: `dozzle.base_url` pointed at host 8080 (actually
  **open-webui**, manually stopped -> connection refused) and `dockpeek.base_url` at 8081
  (actually **dozzle** -> HTTP 404), because the stack publishes dozzle on **8081** and
  dockpeek on **8001**. Config updated to the real ports. Probe routes also fixed for
  version drift: dozzle v10 removed `/api/config` (fallback to `/api/version`, which
  answers `<pre>v10.7.4</pre>`), and dockpeek is a Flask app with **no docker-API proxy**
  — its liveness route is `/health` (container data lives at `/data` behind the login
  wall). Qwen went from "Dozzle and Dockpeek services are not running" (conf 0.9x) every
  cycle to "System is healthy" (conf 1.00). +5 tests (106 total).
- **Ollama llama-server no longer flagged as a stuck GPU process.** The GPU-drift
  detector treated any long-lived GPU PID as `stuck_process`, but ollama's
  `llama-server` is a *permanent* resident (the local inference backend this pipeline
  calls every cycle) — same PID forever, so it fired `stuck_process` every few minutes
  (40+ notifications/day, 30 of 47 drift events in 24h, dead PIDs accumulating in
  `gpu_stuck_pids` state). The collector now tracks only the first **non-ollama**
  compute PID (`last_pid` becomes `"0"` when only ollama holds the GPU), and
  `gpu_drift_actions` defensively drops/suppresses the flag (no notify, no drift event,
  no state accumulation) if a stale collector still surfaces it. A genuine stuck job
  sitting next to ollama is still tracked and killed as before. +3 tests (101 total).

### Changed
- **The prompt forbids `docker_prune` outright, and a duplicate orphan notice is filtered.**
  With the prune gate in place the model still proposed the prune every cycle (blocked, so one line
  of noise an hour); told to stop, it restated the orphan as a `notify` instead (2 of 3 probe runs).
  `reasoner/prompt.txt` now states PRUNING IS NEVER YOUR CALL — disk pressure belongs to the
  deterministic disk rule, and an orphan is already reported by the dockhand rule, so the model says
  nothing about either. `filter_llm_notices` gained the second of its claim classes: a model `notify`
  naming a container in `dockhand.dashboard.orphaned_containers` while carrying an orphan claim
  (`orphan` / `unused` / `not in any stack` / `missing container` / `no longer`) is dropped before
  dispatch. Naming an orphan for a different reason — a restart loop — still passes. Measured after
  both: 0 of 3 probe runs propose a prune, and the live clamav notice is dropped. +8 tests (355),
  four of them a `TestPromptContract` guard so a prompt rewrite cannot silently drop these rules.
- **`gpu_drift.power_idle_max_watts` 40 → 60 W.** Measured: this card idles at ~9 W empty but draws
  40-44 W whenever a model sits loaded and the sample catches it idle (43.68 W at 0 % util), so the
  40 W rule alerted on normal residency; real load is 200-276 W, far above 60.
- **`actions.allow_prune: false`** as a standing brake until the prune evidence gate has run in
  production for a while. `docker system prune -af` is fleet-wide, and the disk threshold (85 %;
  this host sits at 25 %) is the only thing that should ever reach it.
- **The prompt defines `confidence` instead of showing it.** `reasoner/prompt.txt` carried the
  output template with a literal `"confidence": 0.0` and no definition of the field, so the 7B
  copied the literal into every decision: from the `qwen2.5-7b-128k` swap onward every cycle sat
  below the 0.6 floor (1-3/day before it, then 24/24) and the LLM half was inert while
  `reasoner.fresh` still read true. The template now shows an example value plus one sentence
  defining the field as the model's own certainty (0.0-1.0, "a healthy system with no findings is
  HIGH confidence"). The GPU section was rewritten the same way: the state's `drift_flags` IS the
  verdict and `gpu_drift` must be a copy of it — the rules are described so a warning cannot
  contradict a flag, and the model is told not to compute drift itself. The stale "You are Qwen
  3:14B" self-identity is gone (that tag is not installed here). Measured after the change on live
  data: confidence 0.95, `gpu_drift` exactly the detector's list.
- **A drift notification now carries its measurement.** `GPU drift flag: vram_drift` said nothing
  actionable; it now reads `GPU drift flag: vram_drift (vram 9517 MB (was 842, +8675))`, via a new
  `gpu.baseline_prev` block in the collector (the `gpu.baseline` block is already advanced to the
  current cycle, so the "was" figure had nowhere else to come from). The Telegram consumer cools a
  bare drift flag down from 6 h to once per flag per day.
- **`ollama.options.num_ctx` 32768 → 131072.** The old cap existed because the single 16 GB card
  could not hold model + KV past 40960; the host now has two cards (27.1 GiB pool) and the 7B at
  131072 measures 8.8 GB / `100% GPU` / 153 tok/s. The reason to pin it is consistency: every other
  consumer (paperless-ngx, hindsight, paperless-gpt, open-webui) calls at 131072, and with
  `OLLAMA_NUM_PARALLEL=1` a mismatched window makes the runner unload and reload for this hourly
  call and again for the next consumer. The digest is ~2.5k tokens, so this is pure headroom.
- **TrueNAS source moved off the deprecated REST API onto JSON-RPC 2.0 over WebSocket**
  (`wss://<host>/api/current`, `auth.login_ex PASSWORD_PLAIN`, one session per cycle for
  `pool.query` / `system.info` / `alert.list` / `disk.query`). TrueNAS 25.10 deprecates
  `/api/v2.0` (removal 26.04) and counts **every** Basic-auth REST request against its
  `RESTAPIUsage` alert, which had been raising "deprecated REST API was used to
  authenticate 860 times in the last 24 hours" from this host for the hourly poll. Same
  payload shapes, so the mapping code and the TrueNAS panel are unchanged. `transport:
  jsonrpc` is the default; `transport: rest` survives only as an opt-in for hosts without
  `websockets` (now in `requirements.txt`). Verified live: a full collection opens exactly
  one TCP connection to `:443` and **zero** to `:80`. +2 tests (332 total).
- **Scheduler cadence 120s → 3600s (1 h)** — homelab retune (2026-09-04) to free
  ollama/GPU for interactive chat (Open WebUI shares the same daemon). Rescaled with
  it: `cpu_restart_minutes: 5 → 120` (a lone hourly sample = 3600s would otherwise
  trip the 300s restart threshold instantly), `gpu_drift.stuck_pid_cycles: 5 → 2`,
  `sources.journalctl_since: "2 min ago" → "60 min ago"` (must span the inter-cycle
  gap). Federation cadence unchanged in cycles → now 2 h.
- **Daily report trigger is now cadence-independent.** `should_report()` no longer
  exact-matches the `%H:%M` report minute (which an hourly phase would never hit);
  a report for date D is due from D's `report.time` until the same time on D+1, so
  the first cycle at/after 23:55 fires it (post-midnight straddle included). The
  scheduler passes `--date <day>` explicitly and skips firing when the day's report
  file already exists (restart-safe). +8 tests (`tests/test_scheduler_cadence.py`).

## v0.5.0 — 2026-08-27

### Added
- **Federation Layer (multi-node)** — reason about many nodes as a unified cluster.
  - `federation/federation_collector.py` polls each node's collector endpoint → `logs/cluster_snapshot.json`.
  - `federation/federation_reasoner.py` computes cluster stability score (0–100), node
    ranking, and cross-node anomaly/drift correlations → `logs/cluster_reasoner_result.json`.
  - New action verbs `notify_cluster` / `escalate_cluster` / `cluster_health_warning`
    (**notify-only** — never cross-node remediation).
  - Dashboard **Cluster Overview** + **Node Comparison** panels; daily report **Cluster Summary** section.
  - Scheduler runs federation every `poll_interval_cycles` (default 2 cycles = 4 min).
  - 10 new federation tests. Full suite: **98 tests**.
- **TrueNAS SCALE panel** — collector polls `/pool`, `/system/info`, `/alert/list`,
  `/disk` (basic auth from `~/.smbcred`, degrades gracefully); dashboard **TrueNAS** panel.

### Fixed
- **Manual Stop Protection (HARD INVARIANT)** — "Manually stopped containers must stay
  stopped." Transition-based detection in the collector (prev-running → exited with a
  manual exit signature), registry keyed by container ID (never auto-forgets), hard gate
  checked first in the action dispatcher (overrides allow-list/caps/LLM), and a block on
  `docker prune` of protected containers. Dashboard "MANUALLY STOPPED" tag + panel;
  report section.
- **Manual stop classification** — uses exit-code/OOM signature (0/143/137-without-OOM)
  rather than the too-narrow `restart_count == 0` rule. Configurable via
  `manual_stop_sigkill_protect`.
- All-offline cluster no longer scores a misleading "healthy" value — scores 0.
- Online node with null confidence now gets full stability credit (was 0).

## v0.4.0 — 2026-08-27

### Added
- Dashboard refinements: **confidence recovery** pulse + tag, **GPU drift decay** curve,
  **container restart impact** bars (9 tests).
- `ui/static/ui_refinements.js` (Flash-generated) for the new panels.
- Persisted group-filter config; event-driven `opsbrain-ui` systemd unit (`Requires`, `After`).

### Changed
- Confidence recovery / drift decay / restart impact recompute on any watched-file change,
  not just collector updates.

## v0.3.0 — 2026-08-27

### Added
- **Real-time dashboard** (`ui/`, FastAPI + WebSocket, `:9120`) + `opsbrain-ui` systemd
  service — 5 live panels, event-driven (inotify) push with a 30s fallback.
- **GPU drift detection** end-to-end (collector baseline + power/flags, reasoner
  `gpu_drift` schema, actions gpu kill/notify with an **ollama-restart hard-block**,
  report GPU section, tests).
- Pro-review GPU fixes: baseline-validated kill PID, GPU identity re-baseline, util<thr
  boundary, daily `stuck_pids`, unhealthy precedence (+3 tests).
- Daily report **GPU drift** section (24h events, peaks, stuck pids, remediations).
- Documented the Caddy reverse proxy for the dashboard (`opsbrain.home`) + the bind-mount
  inode reload gotcha.

## v0.2.0 — 2026-08-27

### Added
- 36 unit tests for decision-critical logic; fixed a `sanitize` null-confidence crash.
- `allow_restart_containers` whitelist (19 containers), case-insensitive gate.
- `MEMORY.md` (operational memory, Qwen3/Ollama quirk).

## v0.1.0 — 2026-08-27

### Added
- **Core pipeline:** `collector` (Netdata, Dozzle, Dockpeek/Docker-socket, `nvidia-smi`,
  `df`/`top`/`journalctl`), `reasoner` (Qwen3 14B via local Ollama),
  `hermes_actions` (remediation engine w/ safety gates: dry-run default, allow-lists,
  restart cap), `scheduler` (2-min loop + 23:55 daily report).
- `config/ops_brain.yaml`, `common/` helpers, Dockerfile / docker-compose, deploy/systemd,
  README.