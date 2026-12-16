"""
Ops Brain - collector.

Polls Netdata, Dozzle, Dockpeek(Docker socket), nvidia-smi, and VM/OS state,
merges everything into a single unified JSON document and writes it to
<repo>/logs/collector.json.

Usage:
    python3 collector/collector.py [--config <path>] [--out <path>] [--loop]
"""
import argparse
import json
import re
import shlex
import subprocess
import time
import urllib.error
import urllib.request

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from common import Cfg, REPO, get_logger, now_iso  # noqa: E402
from common import read_json, write_json  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "common"))
from manual_stops import ManualStops, classify_manual_stop, _norm_name  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "collector"))
from dockhand_ingest import collect_dockhand  # noqa: E402
from remote_hosts import collect_remote_hosts  # noqa: E402
from vault_drift_ingest import collect_vault_drift  # noqa: E402
from gpu_reconcile_ingest import collect_gpu_reconcile  # noqa: E402
from unifi_ingest import collect_unifi  # noqa: E402  (repo root, shared with hermes_dash)

log = get_logger("collector")


def run(cmd, timeout=30, max_bytes=200000):
    """Run a shell command list, return dict {ok, rc, out, err}."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return {"ok": p.returncode == 0, "rc": p.returncode,
                "out": p.stdout[:max_bytes], "err": p.stderr[:max_bytes]}
    except Exception as e:
        return {"ok": False, "rc": -1, "out": "", "err": str(e)}


def http_get(url, timeout=10, max_bytes=200000):
    import urllib.request
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "opsbrain/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(max_bytes + 1)
            body = data[:max_bytes]
            if isinstance(body, bytes):
                try:
                    return {"ok": True, "json": json.loads(body.decode("utf-8"))}
                except Exception:
                    return {"ok": True, "text": body.decode("utf-8", "replace")}
            return {"ok": False, "err": "no data"}
    except urllib.error.HTTPError as e:
        return {"ok": False, "err": f"HTTP {e.code}", "code": e.code}
    except Exception as e:
        return {"ok": False, "err": str(e)}


def _truenas_creds(cfg):
    """Read username/password from the configured creds file (username= / password= lines)."""
    raw = cfg.get("sources.truenas.creds_file", "~/.smbcred")
    path = Path(raw).expanduser()
    user = passwd = ""
    try:
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip() == "username":
                user = v.strip()
            elif k.strip() == "password":
                passwd = v.strip()
    except Exception:
        pass
    return user, passwd


def truenas_get(url, user, passwd, timeout: float = 8, max_bytes=2_000_000):
    """Authed GET to the TrueNAS REST API. Returns {ok, json} on success."""
    import base64
    import urllib.request
    try:
        token = base64.b64encode(f"{user}:{passwd}".encode()).decode()
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": "opsbrain/1.0",
                     "Authorization": f"Basic {token}"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(max_bytes + 1)[:max_bytes]
            try:
                return {"ok": True, "json": json.loads(body.decode("utf-8"))}
            except Exception:
                return {"ok": True, "json": None}
    except urllib.error.HTTPError as e:
        return {"ok": False, "err": f"HTTP {e.code}", "code": e.code}
    except Exception as e:
        return {"ok": False, "err": str(e)}


def truenas_rpc_calls(ws_url, user, passwd, methods, timeout: float = 8):
    """Run JSON-RPC 2.0 calls over ONE WebSocket connection to TrueNAS.

    This is the supported API (wss://<host>/api/current). The REST API
    (/api/v2.0) is deprecated in 25.10 and removed in 26.04, and every REST
    request with Basic auth increments TrueNAS's RESTAPIUsage alert - one
    hourly poll used to cost 4 of those per cycle.

    Returns {method: {"ok": True, "json": <result>} | {"ok": False, "err": ...}}.
    Degrades to ok:False per method; never raises.
    """
    try:
        import asyncio
        import ssl

        import websockets
    except Exception as e:  # pragma: no cover - dependency missing
        return {m: {"ok": False, "err": f"websockets unavailable: {e}"} for m in methods}

    async def run():
        ctx = ssl.create_default_context()
        ctx.check_hostname = False          # TrueNAS uses a self-signed cert
        ctx.verify_mode = ssl.CERT_NONE
        out = {}
        async with websockets.connect(ws_url, ssl=ctx, open_timeout=timeout,
                                      close_timeout=5, max_size=8 * 1024 * 1024) as ws:
            rid = 0

            async def call(method, params):
                nonlocal rid
                rid += 1
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid,
                                          "method": method, "params": params}))
                while True:  # skip event notifications that carry no id match
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
                    if msg.get("id") != rid:
                        continue
                    if "error" in msg:
                        return {"ok": False, "err": str(msg["error"].get("message"))[:200]}
                    return {"ok": True, "json": msg.get("result")}

            auth = await call("auth.login_ex", [{"mechanism": "PASSWORD_PLAIN",
                                                 "username": user, "password": passwd}])
            if not (auth.get("ok") and (auth.get("json") or {}).get("response_type") == "SUCCESS"):
                why = auth.get("err") or (auth.get("json") or {}).get("response_type") or "auth failed"
                return {m: {"ok": False, "err": f"auth: {why}"} for m in methods}
            for m in methods:
                out[m] = await call(m, [])
            return out

    try:
        return asyncio.run(run())
    except Exception as e:
        return {m: {"ok": False, "err": str(e)[:200]} for m in methods}


def collect_truenas(cfg):
    """Collect TrueNAS SCALE status: pools, system info, active alerts, disk summary.
    Degrades gracefully (returns up:false) if the array is unreachable or auth fails.

    Transport: `sources.truenas.transport` — "jsonrpc" (default, wss://.../api/current)
    or "rest" (legacy /api/v2.0, deprecated by TrueNAS, removed in 26.04).
    """
    t = cfg.get("sources.truenas", {})
    if not t.get("enabled", True):
        return {"enabled": False}
    base = str(t.get("base_url", "http://truenas/api/v2.0")).rstrip("/")
    timeout = float(t.get("timeout_s", 8))
    user, passwd = _truenas_creds(cfg)
    out = {"enabled": True, "up": False, "hostname": "truenas"}

    transport = str(t.get("transport", "jsonrpc")).lower()
    if transport == "rest":
        pool = truenas_get(f"{base}/pool", user, passwd, timeout)
        sysi = truenas_get(f"{base}/system/info", user, passwd, timeout)
        alerts = truenas_get(f"{base}/alert/list", user, passwd, timeout)
        disks = truenas_get(f"{base}/disk", user, passwd, timeout)
    else:
        ws_url = str(t.get("ws_url", "wss://truenas/api/current"))
        rpc = truenas_rpc_calls(ws_url, user, passwd,
                                ["pool.query", "system.info", "alert.list", "disk.query"],
                                timeout)
        pool = rpc["pool.query"]
        sysi = rpc["system.info"]
        alerts = rpc["alert.list"]
        disks = rpc["disk.query"]
        if not pool.get("ok"):
            log.warning("truenas jsonrpc %s: %s", ws_url, pool.get("err"))

    # pools
    pools = []
    if pool.get("ok") and isinstance(pool.get("json"), list):
        for p in pool["json"]:
            if isinstance(p, dict):
                pools.append({
                    "name": p.get("name"),
                    "status": p.get("status"),
                    "healthy": p.get("healthy"),
                    "size": p.get("size"),
                    "allocated": p.get("allocated"),
                    "free": p.get("free"),
                    "topology": (p.get("topology") or {}).get("data"),
                })
    out["pools"] = pools
    out["pool_count"] = len(pools)
    out["pools_healthy"] = sum(1 for p in pools if p.get("healthy"))
    out["up"] = bool(pools)  # pool data -> array reachable & authed

    # system info
    if sysi.get("ok") and isinstance(sysi.get("json"), dict):
        s = sysi["json"]
        out["version"] = s.get("version")
        out["model"] = s.get("model")
        out["cores"] = s.get("cores")
        out["physical_cores"] = s.get("physical_cores")
        out["physmem"] = s.get("physmem")
        out["uptime_seconds"] = s.get("uptime_seconds")
        out["hostname"] = s.get("hostname", out.get("hostname"))

    # active alerts
    act = []
    if alerts.get("ok") and isinstance(alerts.get("json"), list):
        for a in alerts["json"]:
            if isinstance(a, dict) and not a.get("dismissed"):
                act.append({"level": a.get("level"), "klass": a.get("klass"),
                            "formatted": (a.get("formatted") or "")[:160]})
    out["alerts_active"] = act[:30]
    out["alerts_count"] = len(act)

    # disk summary (count + first few for visibility)
    if disks.get("ok") and isinstance(disks.get("json"), list):
        ds = disks["json"]
        out["disk_count"] = len(ds)
    return out


def collect_netdata(cfg):
    if not Cfg.get("sources.netdata.enabled", True):
        return {"enabled": False}
    base = Cfg.get("sources.netdata.base_url", "http://localhost:19999")
    out = {"enabled": True, "hostname": "docker", "alarms": [], "api": {}, "up": False}
    info = http_get(f"{base}/api/v1/info")
    if info.get("ok"):
        out["api"] = {"version": info["json"].get("version"), "hosts": info["json"].get("hosts-available")}
        out["up"] = True
    alarms = http_get(f"{base}/api/v1/alarms?all", max_bytes=3_000_000)
    active = []
    _keep = {"CRITICAL", "WARNING", "ERROR"}
    # 2026-11-22: named alarms that are known-benign on THIS host can be skipped by config
    # (`sources.netdata.alarms_skip`). Nothing is silenced inside netdata itself — the alarm
    # stays visible there — this only keeps it out of the digest the reasoner reads, so it
    # cannot page every cycle. Reserved for alarms that are CORRECT but permanent on this host;
    # a wrong baseline is fixed at the source instead. The list's only ever member,
    # smbios_memory_confirmed_loss, was a stale QEMU-era baseline left over from the
    # 2026-11-14 host migration and was re-baselined on 2026-11-26, so the list is empty.
    skip = {str(n) for n in (Cfg.get("sources.netdata.alarms_skip", []) or [])}
    skipped = []
    if alarms.get("ok") and isinstance(alarms.get("json", {}).get("alarms"), dict):
        al = alarms["json"]["alarms"]
        for a in al.values():
            status = a.get("status")
            if status in _keep:
                if str(a.get("name")) in skip:
                    skipped.append(str(a.get("name")))
                    continue
                active.append({
                    "name": a.get("name"), "status": status, "class": a.get("class"),
                    "component": a.get("component"), "value": a.get("value"),
                    "units": a.get("units"), "info": a.get("info", "")[:120]})
    if skipped:
        out["alarms_skipped"] = sorted(set(skipped))
    out["alarms_active"] = active[:60]     # cap for model context
    out["alarms_count"] = len(active)
    # light host overview
    chart = http_get(f"{base}/api/v1/data?chart=system.cpu&after=-2&before=0&points=1&format=json")
    if chart.get("ok") and isinstance(chart["json"].get("data"), list) and chart["json"]["data"]:
        vals = chart["json"]["data"][0]
        cols = chart["json"].get("labels", [])
        if vals and len(vals) == len(cols):
            out["system_cpu_user"] = vals[cols.index("user")] if "user" in cols else None
    return out


def collect_dozzle(cfg):
    base = Cfg.get("sources.dozzle.base_url", "http://localhost:8080")
    # Dozzle v10 removed /api/config; /api/version is the stable liveness probe.
    r = http_get(f"{base}/api/config")
    if r.get("ok"):
        return {"enabled": True, "up": True,
                "image": r["json"].get("name"), "version": r["json"].get("version"),
                "auth": r["json"].get("features", {}).get("auth")}
    r2 = http_get(f"{base}/api/version")
    if r2.get("ok"):
        # v10 answers with "<pre>v10.7.4</pre>" — extract the bare version.
        m = re.search(r"[vV]?([0-9][0-9.]*)", str(r2.get("text") or ""))
        return {"enabled": True, "up": True, "image": "dozzle",
                "version": m.group(1) if m else None, "auth": False}
    if r2.get("code") in (401, 403):
        # 2026-12-13: dozzle's own login (DOZZLE_AUTH_PROVIDER=simple) gates every /api/*
        # route, so /api/version answers 401 on a healthy instance. A 401 IS an answer from
        # the HTTP server — treating it as down paged every cycle against a live Dozzle.
        return {"enabled": True, "up": True, "image": "dozzle",
                "version": None, "auth": True, "note": "auth-gated (HTTP 401 on /api/version)"}
    err = r2.get("err") or r.get("err")
    return {"enabled": True, "up": False, "err": err}


def collect_dockpeek(cfg):
    # 2026-11-22: honour the source switch. Every other source returns {"enabled": False} when
    # disabled; this one ignored it and kept reporting `up: false`, so the reasoner read the
    # retired dockpeek as a DOWN SERVICE every cycle ("dockpeek service is enabled but API and
    # container are not running") instead of as a source we turned off.
    if not Cfg.get("sources.dockpeek.enabled", True):
        return {"enabled": False}
    base = Cfg.get("sources.dockpeek.base_url", "http://localhost:8001")
    # Dockpeek is a Flask app — /health is the unauthenticated liveness route;
    # container data lives at /data behind the login wall. There is NO
    # docker-API proxy (the old /api/v1/containers probe always 404'd).
    r = http_get(f"{base}/health")
    try:
        vitals = run(["docker", "inspect", "dockpeek", "--format", "{{.State.Running}}"], timeout=8)
        running = vitals.get("out", "").strip() == "true"
    except Exception:
        running = None
    return {"enabled": True, "up": r.get("ok", False), "api_http_ok": r.get("ok", False),
            "containers_seen": None, "err": r.get("err"), "container_running": running}


def collect_docker_socket(cfg):
    """Primary container-state source via the docker CLI (same data as dockpeek UI)."""
    ps = run(["docker", "ps", "-a", "--no-trunc",
              "--format", "{{json .}}"])
    containers = []
    if ps["ok"]:
        for line in ps["out"].splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                j = json.loads(line)
                name = j.get("Names", "").lstrip("/")
                inst = _inspect_state(name)
                containers.append({
                    "id": inst.get("id"),
                    "name": name,
                    "image": j.get("Image"),
                    "state": j.get("State"),
                    "status": j.get("Status"),
                    "restarting": (j.get("State") == "restarting"),
                    "labels": j.get("Labels", ""),
                    "exit_code": inst.get("exit_code"),
                    "oom_killed": inst.get("oom_killed"),
                    "finished_at": inst.get("finished_at"),
                    "started_at": inst.get("started_at"),
                    "restart_policy": inst.get("restart_policy"),
                })
            except Exception:
                continue
    # live stats (CPU / MEM)
    stats = run(["docker", "stats", "--no-stream", "--format",
                 "{{json .}}"], timeout=30)
    stats_map = {}
    if stats.get("ok"):
        for line in stats["out"].splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                j = json.loads(line)
                stats_map[j.get("Name", "").lstrip("/")] = {
                    "cpu_percent": j.get("CPUPerc"),
                    "mem_percent": j.get("MemPerc"),
                    "mem_usage": j.get("MemUsage"),
                    "net_io": j.get("NetIO"),
                    "pids": j.get("PIDs"),
                }
            except Exception:
                continue
    for c in containers:
        c["stats"] = stats_map.get(c["name"], {})
        c["restart_count"] = _restart_count(c["name"])

    # ---- Manual Stop Protection: detect newly stopped containers ----
    manual_stops_meta = update_manual_stops(containers, cfg)
    doc = {
        "containers_count": len(containers),
        "running": sum(1 for c in containers if c["state"] == "running"),
        "restarting": [c["name"] for c in containers if c["restarting"]],
        "unhealthy": [c["name"] for c in containers
                      if c["state"] == "running" and "unhealthy" in (c["status"] or "").lower()],
        "containers": containers,
        "manual_stops": manual_stops_meta.get("names", []),
        "manual_stop_protected_count": manual_stops_meta.get("count", 0),
    }
    # mark each container's protected flag (for the dashboard)
    protected = set(manual_stops_meta.get("names", []))
    for c in containers:
        c["manual_stop_protected"] = c["name"].lower() in protected
    doc["containers"] = containers
    return doc


def _inspect_state(name):
    """Get a container's exit fingerprint via docker inspect.
    Returns {id, exit_code, oom_killed, finished_at, started_at, restart_count,
    restart_policy}."""
    fmt = ("{{.Id}}|{{.State.ExitCode}}|{{.State.OOMKilled}}|{{.State.FinishedAt}}"
           "|{{.State.StartedAt}}|{{.RestartCount}}|{{.HostConfig.RestartPolicy.Name}}")
    try:
        r = subprocess.run(["docker", "inspect", name, "--format", fmt],
                           capture_output=True, text=True, timeout=6)
        parts = r.stdout.strip().split("|")
        while len(parts) < 7:
            parts.append("")
        return {
            "id": parts[0],
            "exit_code": _to_int(parts[1]),
            "oom_killed": str(parts[2]).strip().lower() == "true",
            "finished_at": parts[3],
            "started_at": parts[4],
            "restart_count": _to_int(parts[5]),
            # Real HostConfig policy ("unless-stopped", "always", "on-failure:N",
            # or "" when the container has none). Carried so the Dockhand ingest
            # compares a real policy instead of inferring one from state.
            "restart_policy": parts[6].strip(),
        }
    except Exception:
        return {"id": "", "exit_code": None, "oom_killed": False,
                "finished_at": None, "started_at": None, "restart_count": 0,
                "restart_policy": None}


def _restart_count(name):
    try:
        r = subprocess.run(["docker", "inspect", name, "--format", "{{.RestartCount}}"],
                           capture_output=True, text=True, timeout=5)
        return int(r.stdout.strip() or 0)
    except Exception:
        return 0


def _manual_stops_path():
    if Cfg.get("paths.manual_stops"):
        return Cfg.resolve("paths.manual_stops")
    return REPO / "logs" / "manual_stops.json"


def _prev_running_path():
    if Cfg.get("paths.prev_running"):
        return Cfg.resolve("paths.prev_running")
    return REPO / "logs" / "prev_running.json"


def update_manual_stops(containers, cfg):
    """Detect newly-manually-stopped containers and persist manual_stops.json.

    Transition-based detection: a container that WAS running last cycle and is now
    stopped (exited) with a clean/manual exit signature qualifies as a manual stop.
    First run (no prev_running) seeds and classifies nothing to avoid false protects.

    Returns {names: [..], count: N} for embedding in collector.json.
    """
    if not Cfg.get("manual_stop_protection.track_manual_stops", True):
        return {"names": [], "count": 0}

    reg = ManualStops(_manual_stops_path())
    if not _manual_stops_path().exists():
        reg.save()  # create an empty registry file so consumers can rely on it
    prev_path = _prev_running_path()
    prev_running = read_json(prev_path, {}) or {}
    prev_ids = set(prev_running.get("ids", []))
    prev_names = {str(n).lower() for n in prev_running.get("names", [])}

    now_run_ids = set()
    now_run_names = set()
    for c in containers:
        cid = (c.get("id") or "").strip()
        name = (c.get("name") or "").strip()
        is_running = (c.get("state") == "running")
        if cid and is_running:
            now_run_ids.add(cid)
        if name and is_running:
            now_run_names.add(name.lower())

    sigkill_protect = bool(Cfg.get("actions.manual_stop_sigkill_protect", True))

    newly_stopped = []
    if prev_ids or prev_names:
        # containers that were running before and are not running now
        for c in containers:
            cid = (c.get("id") or "").strip()
            name = (c.get("name") or "").strip()
            if c.get("state") == "exited":
                was_running = (cid and cid in prev_ids) or (name and name.lower() in prev_names)
                if was_running:
                    newly_stopped.append(c)

    detected_at = now_iso()
    for c in newly_stopped:
        cid = (c.get("id") or "").strip()
        name = (c.get("name") or "").strip()
        manual = classify_manual_stop(c.get("exit_code"), c.get("oom_killed"),
                                      sigkill_protect)
        if manual and cid:
            reg.add(cid, name, c.get("exit_code"), c.get("oom_killed"),
                    c.get("finished_at"), detected_at)
        elif manual and name:
            reg.add(name, name, c.get("exit_code"), c.get("oom_killed"),
                    c.get("finished_at"), detected_at)

    # User re-arm: a protected container now RUNNING again clears protection.
    # A container is "re-run" if its ID is currently running, OR its recorded name
    # is currently running under a (possibly new) ID. Still-stopped/absent persist.
    for cid, rec in list(reg.stops().items()):
        name_key = _norm_name(rec.get("name", ""))
        running_now = (cid in now_run_ids) or (name_key and name_key in now_run_names)
        if running_now:
            reg.rearm(cid, rec.get("name", ""))

    # persist prev_running (RUNNING ids + lowercased names) for the next cycle
    write_json(prev_path, {"ids": sorted(now_run_ids), "names": sorted(now_run_names)})

    names = reg.protected_names()
    return {"names": names, "count": len(names)}


def collect_gpu(cfg):
    """Query nvidia-smi (now incl. power draw), track a persistent baseline, and
    compute deterministic GPU-drift flags against that baseline."""
    # 2026-11-22: honour the source switch the way every other source does. This host has no NVIDIA
    # device at all, so the dashboard drew a GPU card full of dashes ("VRAM — / —", "Power — W") on
    # every load — furniture, not information. `enabled` lets the UI drop the card entirely. When the
    # source IS enabled and the driver breaks, the panel still renders and shows `error`, because that
    # is a real alert (gpu_unavailable is critical) and hiding it would be the opposite mistake.
    # Config nesting: `gpu_drift:` is a TOP-LEVEL block in ops_brain.yaml (thresholds + the switch), and
    # `cfg` here is the Cfg CLASS on the production path (main() calls collect_all(Cfg)) but a plain dict
    # in the tests — so read dotted-first, then as a dict. A sources.gpu_drift lookup read True on this
    # host and the card survived the first attempt at this fix.
    def _flag(obj, dotted):
        try:
            v = obj.get(dotted, None)          # Cfg class: dotted lookup
        except (AttributeError, TypeError):
            v = None
        if v is None and isinstance(obj, dict):
            node = obj
            for key in dotted.split("."):
                node = node.get(key) if isinstance(node, dict) else None
            v = node
        return v

    gd_enabled = _flag(cfg, "gpu_drift.enabled")
    if gd_enabled is None:
        gd_enabled = _flag(cfg, "sources.gpu_drift.enabled")
    if gd_enabled is False:
        return {"enabled": False, "gpus": [], "compute_processes": [], "drift_flags": [],
                "resident_pids": [], "available": False,
                "error": "GPU monitoring disabled (gpu_drift.enabled: false)"}
    gp = run(["nvidia-smi", "--query-gpu=memory.used,memory.total,utilization.gpu,temperature.gpu,power.draw,name,uuid",
              "--format=csv,noheader,nounits"])
    gpus = []
    if gp.get("ok"):
        for idx, line in enumerate(gp["out"].strip().splitlines()):
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 6:
                gpus.append({"index": idx, "name": parts[5],
                             "uuid": parts[6] if len(parts) >= 7 else "",
                             "mem_used_mb": _to_int(parts[0]),
                             "mem_total_mb": _to_int(parts[1]),
                             "util_gpu_percent": _to_float(parts[2]),
                             "temp_c": _to_int(parts[3]),
                             "power_w": _to_float(parts[4])})
    # An empty gpu list is a REAL state, not an impossible one: a host driver/NVML
    # version mismatch (userspace upgraded without reloading the kernel module) makes
    # nvidia-smi fail, and every GPU check then silently reads zeros. Record why, so
    # the UI and actions can say "GPU invisible" instead of reporting a quiet all-clear.
    gpu_error = None
    if not gpus:
        gpu_error = ((gp.get("err") or gp.get("out") or "").strip()[:300]
                     or "nvidia-smi reported no GPUs")
    procs = run(["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory,gpu_uuid",
                 "--format=csv,noheader,nounits"])
    processes = []
    if procs.get("ok"):
        for line in procs["out"].strip().splitlines():
            p = [x.strip() for x in line.split(",")]
            if len(p) >= 3:
                processes.append({"pid": p[0], "name": p[1], "mem_mb": p[2],
                                  "gpu_uuid": p[3] if len(p) >= 4 else ""})

    # 1) load existing baseline
    baseline_path = _gpu_baseline_path()
    b = read_json(baseline_path, {}) or {}

    # 2) compare current stats to baseline and compute drift flags. Configured
    # permanent GPU residents (model servers) are excluded from stuck tracking.
    resident_pids = resident_container_pids(cfg)
    flags, baseline = evaluate_gpu_drift(gpus, processes, b, cfg, resident_pids)

    # 3) persist updated baseline
    write_json(baseline_path, baseline)

    return {"enabled": True, "gpus": gpus, "compute_processes": processes,
            "baseline": baseline, "baseline_prev": b, "drift_flags": flags,
            "resident_pids": sorted(resident_pids),
            "available": bool(gpus), "error": gpu_error}


GPU_BASELINE = REPO / "logs" / "gpu_baseline.json"


def _gpu_baseline_path():
    return Cfg.resolve("paths.gpu_baseline") if Cfg.get("paths.gpu_baseline") else GPU_BASELINE


def _to_int(v):
    try:
        return int(round(float(str(v).strip())))
    except Exception:
        return 0


def _to_float(v):
    try:
        return float(str(v).strip())
    except Exception:
        return 0.0


def _reset_baseline(prev):
    """Return a fresh baseline when GPU identity changed or none existed."""
    return {"last_vram": 0, "last_pid": "0", "last_power": 0, "last_temp": 0,
            "cycles_with_same_pid": 0, "gpu_name": (prev or {}).get("gpu_name"),
            "total_vram": (prev or {}).get("total_vram")}


OLLAMA_MARKERS = ("ollama", "llama-server", "llama_server")


def _is_ollama_process(procs, pid):
    """True if `pid` (from nvidia-smi compute-apps) belongs to ollama's runner.

    Mirrors hermes_actions.OLLAMA_MARKERS: the local inference backend is a
    PERMANENT GPU resident (this pipeline calls it every cycle), so it is never
    a stuck-process candidate."""
    try:
        pid = str(pid)
    except Exception:
        return False
    for p in procs or []:
        if str(p.get("pid", "")) == pid:
            name = str(p.get("name", "")).lower()
            return any(m in name for m in OLLAMA_MARKERS)
    return False


def resident_container_pids(cfg):
    """Host PIDs of the container GPU residents listed in
    `gpu_drift.resident_containers` (model servers whose GPU process is expected
    to persist forever and to sit at 0% util between jobs).

    A NAME-MARKER exclusion is not usable for these: nvidia-smi reports the
    compute app as whatever binary holds the CUDA context, so docling-serve shows
    up as `/opt/app-root/bin/python3` with no identifying string. The container's
    own PID (State.Pid, i.e. its PID 1) IS the compute-app pid, so the match is
    exact. Returns a set of strings; empty when the key is unset/absent."""
    names = Cfg.get("gpu_drift.resident_containers", None)
    if not names:
        return set()
    try:
        r = subprocess.run(["docker", "inspect", "--format", "{{.Name}}|{{.State.Pid}}"]
                           + [str(n) for n in names],
                           capture_output=True, text=True, timeout=10)
    except Exception:
        return set()
    pids = set()
    for line in (r.stdout or "").strip().splitlines():
        parts = [x.strip() for x in line.split("|")]
        if len(parts) == 2 and parts[1].isdigit() and int(parts[1]) > 0:
            pids.add(parts[1])
    return pids


def evaluate_gpu_drift(gpus, processes, prev_baseline, cfg, resident_pids=None):
    """Deterministic GPU-drift evaluation across EVERY GPU. Pure function (testable).

    Returns (flags:list[str], new_baseline:dict).

    Per-GPU state lives under ``baseline["per_gpu"]["<index>"]`` (same inner shape as the
    flat keys), so the second card has its own tracked VRAM/pid/power/temp instead of
    being invisible. The TOP-LEVEL keys remain the baseline of GPU 0 in exactly the old
    shape, so every existing consumer (reasoner prompt, actions, federation count, UI)
    reads what it always read.

    Flag wording is chosen so nothing changes behaviour silently: GPU 0's flags stay bare
    (``vram_drift`` and friends, as before). Any other GPU's flags carry a ``:gpu<N>``
    suffix (``vram_overload:gpu1``) — visible in the collector JSON and the UI, but
    deliberately NOT matched by the rules that act on the primary card, so an action has
    to opt in before it acts on a second-GPU signal.

    ``resident_pids`` is the set of PIDs (strings) belonging to configured permanent GPU
    residents — model servers such as docling-serve — which are never stuck candidates.
    """
    resident_pids = {str(p) for p in (resident_pids or ())}
    dr = Cfg.get("gpu_drift", {}) if cfg is None else (cfg.get("gpu_drift", {}) or {})

    if not gpus:
        return [], _reset_baseline(prev_baseline)

    per_gpu_prev = prev_baseline.get("per_gpu") if isinstance(prev_baseline, dict) else None
    per_gpu_out = {}
    flags = []
    primary = None
    for i, g in enumerate(gpus):
        key = str(g.get("index", i))
        prev = {}
        if isinstance(per_gpu_prev, dict) and isinstance(per_gpu_prev.get(key), dict):
            prev = per_gpu_prev[key]           # migrated / already multi-GPU baseline
        elif i == 0:
            prev = prev_baseline or {}         # pre-migration flat baseline = GPU 0
        # Attribute compute apps to the card that actually holds them. A process row with
        # no gpu_uuid (older nvidia-smi, or a caller that built rows by hand) is treated as
        # belonging to every card, which is the old behaviour.
        g_procs = [p for p in (processes or [])
                   if not p.get("gpu_uuid") or p.get("gpu_uuid") == g.get("uuid")]
        gflags, inner = _evaluate_one_gpu(g, g_procs, prev, dr, resident_pids)
        if i == 0:
            primary = inner
            flags.extend(gflags)
        else:
            flags.extend("%s:gpu%s" % (f, key) for f in gflags)
        per_gpu_out[key] = inner

    new = dict(primary if primary is not None else _reset_baseline(prev_baseline))
    new["per_gpu"] = per_gpu_out
    return flags, new


def _evaluate_one_gpu(g, processes, prev_baseline, dr, resident_pids):
    """Drift rules for a single GPU. Contract and thresholds are unchanged from the
    single-GPU era; only the caller (evaluate_gpu_drift) is new."""
    vram_creep = int(dr.get("vram_creep_mb", 250))
    vram_max_pct = float(dr.get("vram_max_percent", 90))
    stuck_cycles = int(dr.get("stuck_pid_cycles", 5))
    util_thr = float(dr.get("util_threshold", 10))
    power_idle = float(dr.get("power_idle_max_watts", 40))
    temp_idle = float(dr.get("temp_idle_max_c", 55))

    vram = g.get("mem_used_mb", 0)
    total = g.get("mem_total_mb", 1) or 1
    util = g.get("util_gpu_percent", 0)
    temp = g.get("temp_c", 0)
    power = g.get("power_w", 0)

    # Tracked pid: the first NON-ollama, non-resident compute process. Ollama's
    # llama-server and any `gpu_drift.resident_containers` member (e.g.
    # docling-serve) are PERMANENT GPU residents — by design the same pid persists
    # forever and sits at 0% util between jobs, so they must never be counted as a
    # stuck process. "0" when only residents hold the GPU.
    pid = "0"
    for p in processes or []:
        if _is_ollama_process(processes, p.get("pid")):
            continue
        if str(p.get("pid") or "") in resident_pids:
            continue
        pid = str(p.get("pid") or "0")
        break
    # Reset baseline when GPU identity changed (name or total VRAM) — avoids a
    # spurious vram_drift after a driver/GPU swap.
    identity_change = (
        prev_baseline.get("gpu_name") not in (None, "") and prev_baseline.get("gpu_name") != g.get("name")
    ) or ("total_vram" in prev_baseline and prev_baseline.get("total_vram") != total)
    base = _reset_baseline(prev_baseline) if (identity_change or not prev_baseline) else prev_baseline
    new = dict(base)
    new["gpu_name"] = g.get("name")
    new["total_vram"] = total

    # cycles_with_same_pid bookkeeping
    if base.get("last_pid") == pid and pid != "0":
        new["cycles_with_same_pid"] = int(base.get("cycles_with_same_pid", 0)) + 1
    else:
        new["cycles_with_same_pid"] = 1 if pid != "0" else 0

    flags = []
    vram_pct = 100.0 * vram / total if total else 0.0

    # VRAM drift
    if base.get("last_vram") and vram - int(base["last_vram"]) > vram_creep:
        flags.append("vram_drift")
    # VRAM overload
    if vram_pct > vram_max_pct:
        flags.append("vram_overload")
    # Stuck process: same PID persisted + util above threshold
    if new["cycles_with_same_pid"] >= stuck_cycles and util > util_thr:
        flags.append("stuck_process")
    # Power drift: high draw while strictly "idle" util (< threshold)
    if power > power_idle and util < util_thr:
        flags.append("power_drift")
    # Temp drift: high temp while strictly "idle" util (< threshold)
    if temp > temp_idle and util < util_thr:
        flags.append("temp_drift")

    # persist current as new baseline
    new["last_vram"] = vram
    new["last_pid"] = pid
    new["last_power"] = power
    new["last_temp"] = temp

    return flags, new


def collect_vm(cfg):
    uptime = run(["uptime"])
    df = run(["df", "-h", "/"])
    dfmap = {}
    disk_pct = None
    if df.get("ok"):
        lines = df["out"].strip().splitlines()
        if len(lines) >= 2:
            cols = lines[0].split()
            vals = lines[1].split()
            for c, v in zip(cols, vals):
                dfmap[c] = v
            if "Use%" in dfmap:
                disk_pct = dfmap["Use%"].rstrip("%")
    top = run(["top", "-b", "-n", "1", "-o", "%MEM"], timeout=25)
    top_slices = [l for l in top.get("out", "").splitlines() if l.strip()][6:11]
    journal = run(["journalctl", "--since", Cfg.get("sources.journalctl_since", "2 min ago"),
                   "--no-pager", "-p", "err"], timeout=20)
    jlines = [l for l in journal.get("out", "").splitlines() if l.strip()]
    mem = run(["free", "-h"])
    mem_line = mem.get("out", "").replace("\n", "; ")[:400]
    load = {}
    if uptime.get("ok") and "load average:" in uptime["out"]:
        load["load"] = uptime["out"].split("load average:")[1].strip()
    return {
        "uptime_load": load,
        "disk_root": dfmap,
        "disk_used_percent": disk_pct,
        "top_by_mem_top5": top_slices,
        "memory": mem_line,
        "syslog_last2min_error_lines": jlines[:50],
        "syslog_error_count_2min": len(jlines),
    }


def collect_all(cfg):
    doc = {"timestamp": now_iso(), "collector_version": "1.0", "host": Cfg.get("hostname", "dockerVM")}
    # The dashboard used to hardcode 120 s for "Next cycle" and read "0s" for 58 minutes of every hour
    # on an hourly scheduler. The cadence belongs to the pipeline, so the pipeline states it, and the UI
    # reads it from the data it already receives (no dashboard restart needed to correct the clock).
    try:
        doc["collector_interval_seconds"] = int(str(Cfg.get("interval_seconds", 0) or 0))
    except Exception:  # noqa: BLE001
        doc["collector_interval_seconds"] = 0
    doc["netdata"] = collect_netdata(cfg)
    doc["dozzle"] = collect_dozzle(cfg)
    doc["dockpeek"] = collect_dockpeek(cfg)
    doc["docker"] = collect_docker_socket(cfg)
    doc["gpu"] = collect_gpu(cfg)
    doc["vm"] = collect_vm(cfg)
    doc["truenas"] = collect_truenas(cfg)
    # 2026-11-22: hand the CURRENT cycle's docker section in — the ingest used to merge
    # against the previous collector.json, which reads every stack as "missing container"
    # on a fresh start.
    doc["dockhand"] = collect_dockhand(cfg, doc.get("docker"))
    # Other docker hosts (the ollama box has its own Docker + Dockhand). Collected AFTER the
    # local sections so a slow or dead remote cannot delay them, and never raises: an
    # unreachable host is a block that says so.
    doc["remote_hosts"] = collect_remote_hosts(cfg)
    # UniFi gateway (official Integration API, API key). OFF unless sources.unifi.enabled;
    # collected last so an unreachable gateway cannot delay any local section.
    doc["unifi"] = collect_unifi(cfg)
    doc["vault_drift"] = collect_vault_drift(cfg)
    doc["gpu_reconcile"] = collect_gpu_reconcile(cfg)
    doc["sources_healthy"] = sum(1 for k in ("netdata", "dozzle", "dockpeek", "docker", "gpu", "vm", "truenas")
                                 if doc.get(k, {}).get("up") or k in ("docker", "gpu", "vm"))
    return doc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--loop", action="store_true", help="run continuously every interval")
    args = ap.parse_args()
    Cfg.load(args.config)
    interval = Cfg.get("interval_seconds", 120)
    outpath = Path(args.out) if args.out else Cfg.resolve("paths.collector_json")
    while True:
        doc = collect_all(Cfg)
        write_json(outpath, doc)
        log.info("collector wrote %s  (%s containers, %s alarms)"
                 % (outpath, doc["docker"]["containers_count"], doc["netdata"].get("alarms_count", 0)))
        if not args.loop:
            break
        time.sleep(interval)


if __name__ == "__main__":
    main()