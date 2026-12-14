"""
Ops Brain - remote docker hosts (second Dockhand + container health over SSH).

The ollama box (10.1.10.30) runs its own Docker with its own Dockhand
(`/appdata/dockhand`, :3000) — stacks the dockerVM collector cannot see. This
module pulls ONE read-only snapshot of that box per collector cycle over the
existing `ollama` SSH alias (passwordless sudo, key-based, the same path
federation/ollama_node.py uses for nvidia-smi) and reduces it to the two blocks
the dashboard renders beside the local cards:

    collector.json["remote_hosts"]["ollama"] =
        {"enabled": true, "up": true, "label": "Ollama",
         "docker":   {... same shape as the local docker section ...},
         "dockhand": {... same shape as the local dockhand doc ...}}

Everything stays READ-ONLY on the far side: `docker ps/stats/inspect`, the six
SELECTs in DOCKHAND_SQL against Dockhand's SQLite (mode=ro), and a tarball of
the compose trees that is unpacked under `state/remote-<key>/rootfs` so the
dockhand ingest can parse the remote desired state with the SAME code path it
uses locally (normalize → merge → classify → correlate → dashboard). The mirror
is not the source of truth; it is replaced from the box on every cycle.

Failure policy: the remote is never allowed to break the local cycle. An
unreachable host, a failed section or a missing DB becomes
`{"up": false, "err": ...}` in the block — the card says so — and the local
collector keeps going.
"""
import base64
import io
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from common import Cfg, REPO, get_logger  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from dockhand_ingest import (  # noqa: E402
    DOCKHAND_REQUIRED_TABLES,
    DOCKHAND_SQL,
    assemble_dockhand_state,
    ingest_dockhand,
)

log = get_logger("remote_hosts")

DEFAULT_SSH_TIMEOUT_S = 60
DEFAULT_EVENT_LIMIT = 400
DEFAULT_REMOTE_ROOT = "/appdata"
DEFAULT_STACKS_DIR = "A--docker_stacks"
DEFAULT_EXTRA_COMPOSE = ["dockhand/compose.yml"]
DEFAULT_NETDATA_URL = "http://127.0.0.1:19999"
DEFAULT_DOZZLE_URL = "http://127.0.0.1:8082"
ALARM_KEEP = {"CRITICAL", "WARNING", "ERROR"}
REMOTE_HTTP_TIMEOUT_S = 5

INSPECT_FMT = ("{{.Name}}|{{.Id}}|{{.State.ExitCode}}|{{.State.OOMKilled}}|"
               "{{.State.FinishedAt}}|{{.State.StartedAt}}|{{.RestartCount}}|"
               "{{.HostConfig.RestartPolicy.Name}}")


# --------------------------------------------------------------------------- remote script

def remote_script(db_path, stacks_dir=DEFAULT_STACKS_DIR,
                  extra_compose=None, event_limit=DEFAULT_EVENT_LIMIT,
                  netdata=None, dozzle=None):
    """The python3 program that runs ON the remote host and prints one JSON document.

    It shells out to docker (ps / stats / inspect) and tar, opens Dockhand's SQLite
    read-only with the SAME statements the local reader uses (DOCKHAND_SQL), and asks the
    box's OWN loopback endpoints for Netdata (`/api/v1/info`, `/api/v1/alarms?all`, one CPU
    chart) and Dozzle (`/api/config`, `/api/version`) — both publish loopback-only there,
    which is why the far side has to make the HTTP call. Sections fail independently: each
    records its own `err` / `errors` entry instead of aborting.
    """
    extra_compose = list(DEFAULT_EXTRA_COMPOSE if extra_compose is None else extra_compose)
    netdata = dict(netdata or {})
    dozzle = dict(dozzle or {})
    tar_members = [stacks_dir] + extra_compose
    cfg = {
        "db_path": db_path,
        "sql": DOCKHAND_SQL,
        "required": sorted(DOCKHAND_REQUIRED_TABLES),
        "event_limit": int(event_limit),
        "inspect_fmt": INSPECT_FMT,
        "tar_members": tar_members,
        "netdata": {"enabled": bool(netdata.get("enabled", True)),
                    "base_url": str(netdata.get("base_url") or DEFAULT_NETDATA_URL)},
        "dozzle": {"enabled": bool(dozzle.get("enabled", True)),
                   "base_url": str(dozzle.get("base_url") or DEFAULT_DOZZLE_URL)},
        "http_timeout": REMOTE_HTTP_TIMEOUT_S,
    }
    return r'''
import base64, json, sqlite3, subprocess
CFG = json.loads(%(cfg)r)

def run(args, timeout=30):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except Exception as e:
        return 1, "", "%%s: %%s" %% (type(e).__name__, e)

out = {"docker": {}, "rows": None, "errors": [], "tar_gz_b64": "", "hostname": ""}
try:
    rc, so, se = run(["hostname"], timeout=5)
    out["hostname"] = (so or "").strip()
except Exception:
    pass

# --- docker container state
ps_rows = []
rc, so, se = run(["sudo", "-n", "docker", "ps", "-a", "--no-trunc", "--format", "{{json .}}"])
if rc == 0:
    for line in so.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                ps_rows.append(json.loads(line))
            except Exception:
                pass
    out["docker"]["ps"] = ps_rows
else:
    out["docker"]["err"] = (se or so).strip()[:400]

if ps_rows:
    rc, so, se = run(["sudo", "-n", "docker", "stats", "--no-stream", "--format", "{{json .}}"], timeout=45)
    stats = []
    if rc == 0:
        for line in so.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    stats.append(json.loads(line))
                except Exception:
                    pass
    out["docker"]["stats"] = stats
    ids = [r.get("ID") for r in ps_rows if r.get("ID")]
    rc, so, se = run(["sudo", "-n", "docker", "inspect"] + ids + ["--format", CFG["inspect_fmt"]])
    out["docker"]["inspect"] = [l for l in so.splitlines() if l.strip()] if rc == 0 else []
    if rc != 0:
        out["docker"]["inspect_err"] = (se or so).strip()[:400]
else:
    out["docker"]["stats"] = []
    out["docker"]["inspect"] = []

# --- Dockhand registry rows
try:
    con = sqlite3.connect("file:%%s?mode=ro" %% CFG["db_path"], uri=True)
    con.row_factory = sqlite3.Row
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing = set(CFG["required"]) - tables
    if missing:
        out["errors"].append("missing tables: " + ", ".join(sorted(missing)))
    else:
        rows = {}
        for key, sql in CFG["sql"].items():
            try:
                cur = con.execute(sql, (CFG["event_limit"],)) if key == "container_events" else con.execute(sql)
                rows[key] = [dict(r) for r in cur.fetchall()]
            except Exception as e:
                out["errors"].append("%%s: %%s" %% (key, e))
                rows[key] = []
        out["rows"] = rows
    con.close()
except Exception as e:
    out["errors"].append("sqlite: %%s: %%s" %% (type(e).__name__, e))

# --- compose trees for the desired-state mirror
try:
    p = subprocess.run(["sudo", "-n", "tar", "-C", "/appdata", "-czf", "-"] + CFG["tar_members"],
                       capture_output=True, timeout=30)
    if p.returncode == 0:
        out["tar_gz_b64"] = base64.b64encode(p.stdout).decode("ascii")
    else:
        out["errors"].append("tar: " + (p.stderr or b"").decode("utf-8", "replace").strip()[:300])
except Exception as e:
    out["errors"].append("tar: %%s: %%s" %% (type(e).__name__, e))

# --- Netdata + Dozzle on the box's OWN loopback (both publish 127.0.0.1 only there)
out["netdata"] = None
out["dozzle"] = None
try:
    import urllib.error, urllib.request

    def _fetch(url):
        try:
            with urllib.request.urlopen(url, timeout=CFG["http_timeout"]) as r:
                return {"status": getattr(r, "status", None) or r.getcode(),
                        "text": r.read(3000000).decode("utf-8", "replace")}
        except urllib.error.HTTPError as e:
            return {"status": e.code, "error": "HTTP %%s" %% e.code}
        except Exception as e:
            return {"status": None, "error": "%%s: %%s" %% (type(e).__name__, e)}

    if CFG["netdata"]["enabled"]:
        base = CFG["netdata"]["base_url"].rstrip("/")
        out["netdata"] = {
            "info": _fetch(base + "/api/v1/info"),
            "alarms": _fetch(base + "/api/v1/alarms?all"),
            "cpu": _fetch(base + "/api/v1/data?chart=system.cpu&after=-2&before=0&points=1&format=json"),
        }
    if CFG["dozzle"]["enabled"]:
        base = CFG["dozzle"]["base_url"].rstrip("/")
        out["dozzle"] = {
            "config": _fetch(base + "/api/config"),
            "version": _fetch(base + "/api/version"),
        }
except Exception as e:
    out["errors"].append("http: %%s: %%s" %% (type(e).__name__, e))

print(json.dumps(out))
''' % {"cfg": json.dumps(cfg)}


# --------------------------------------------------------------------------- local helpers

def _dget(cfg, dotted, default=None):
    """Read a dotted key off the Cfg class, or off a plain dict (tests pass dicts)."""
    if cfg is None:
        return default
    if isinstance(cfg, dict):
        node = cfg
        for key in dotted.split("."):
            if not isinstance(node, dict) or key not in node:
                return default
            node = node[key]
        return node
    return cfg.get(dotted, default)


def fetch_payload(ssh_host, script, timeout=DEFAULT_SSH_TIMEOUT_S):
    """Pipe `script` to `sudo -n python3 -` on ssh_host; parse its single JSON line.

    Returns (payload, err). Any transport error, non-zero rc or unparseable output yields
    (None, "<reason>") — never raises.
    """
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", ssh_host,
           "sudo -n python3 -"]
    try:
        proc = subprocess.run(cmd, input=script, capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"ssh {ssh_host} timed out after {timeout}s"
    except Exception as e:  # noqa: BLE001
        return None, f"ssh {ssh_host} failed: {type(e).__name__}: {e}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = detail[-1] if detail else f"rc={proc.returncode}"
        return None, f"ssh {ssh_host} rc={proc.returncode}: {msg[:200]}"
    raw = (proc.stdout or "").strip()
    if not raw:
        return None, f"ssh {ssh_host} returned no output"
    line = raw.splitlines()[-1]
    try:
        return json.loads(line), None
    except Exception as e:  # noqa: BLE001
        return None, f"remote payload unparseable: {e}"


def _parse_inspect_lines(lines):
    """docker inspect --format INSPECT_FMT lines -> {name: fields}."""
    out = {}
    for line in lines or []:
        parts = str(line).split("|")
        while len(parts) < 8:
            parts.append("")
        name = parts[0].lstrip("/")
        if not name:
            continue
        try:
            restart_count = int(parts[6] or 0)
        except ValueError:
            restart_count = 0
        try:
            exit_code = int(parts[2]) if parts[2] not in ("", "None") else None
        except ValueError:
            exit_code = None
        out[name] = {
            "name": name,
            "id": parts[1],
            "exit_code": exit_code,
            "oom_killed": str(parts[3]).strip().lower() == "true",
            "finished_at": parts[4] or None,
            "started_at": parts[5] or None,
            "restart_count": restart_count,
            "restart_policy": parts[7].strip() or None,
        }
    return out


def build_docker_doc(ps_rows, stats_rows, inspect_lines):
    """Reduce the three docker payloads into the local docker-section shape. Pure."""
    inspect = _parse_inspect_lines(inspect_lines)
    stats_map = {}
    for j in stats_rows or []:
        if not isinstance(j, dict):
            continue
        name = str(j.get("Name") or "").lstrip("/")
        if not name:
            continue
        stats_map[name] = {
            "cpu_percent": j.get("CPUPerc"),
            "mem_percent": j.get("MemPerc"),
            "mem_usage": j.get("MemUsage"),
            "net_io": j.get("NetIO"),
            "pids": j.get("PIDs"),
        }
    containers = []
    for j in ps_rows or []:
        if not isinstance(j, dict):
            continue
        name = str(j.get("Names") or "").lstrip("/")
        inst = inspect.get(name, {})
        state = j.get("State")
        containers.append({
            "id": inst.get("id") or j.get("ID"),
            "name": name,
            "image": j.get("Image"),
            "state": state,
            "status": j.get("Status"),
            "restarting": state == "restarting",
            "labels": j.get("Labels", ""),
            "exit_code": inst.get("exit_code"),
            "oom_killed": inst.get("oom_killed", False),
            "finished_at": inst.get("finished_at"),
            "started_at": inst.get("started_at"),
            "restart_policy": inst.get("restart_policy"),
            "stats": stats_map.get(name, {}),
            "restart_count": inst.get("restart_count", 0),
            # the remote host has no entry in THIS host's manual-stop registry
            "manual_stop_protected": False,
        })
    return {
        "containers_count": len(containers),
        "running": sum(1 for c in containers if c["state"] == "running"),
        "restarting": [c["name"] for c in containers if c["restarting"]],
        "unhealthy": [c["name"] for c in containers
                      if c["state"] == "running" and "unhealthy" in (c["status"] or "").lower()],
        "containers": containers,
        "manual_stops": [],
        "manual_stop_protected_count": 0,
    }


def extract_mirror(tar_gz_bytes, mirror_root):
    """Replace <mirror_root>/appdata with the remote tarball's contents. Returns that path."""
    root = Path(mirror_root)
    appdata = root / "appdata"
    if appdata.exists():
        import shutil
        shutil.rmtree(appdata)
    appdata.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(tar_gz_bytes), mode="r:gz") as tf:
        try:
            tf.extractall(appdata, filter="data")
        except TypeError:  # python without extraction filters
            tf.extractall(appdata)
    try:
        root.chmod(0o700)
    except Exception:
        pass
    return appdata


def rewrite_remote_paths(docked, mirror_root, remote_root="/appdata"):
    """Point absolute remote stack_sources paths at the local mirror.

    assemble_dockhand_state already mapped the container-side `/app/data/stacks/` prefix onto the
    mirror's stacks dir. What is left are paths Dockhand recorded with the remote host's OWN
    absolute prefix (`/appdata/dockhand/compose.yml`, `/appdata/A--docker_stacks/...`) — read
    literally on THIS host they would parse the LOCAL stacks, i.e. another box's desired state.
    Rewrite them to `<mirror_root>/<remote path>` — the mirror is rooted like the remote box's
    filesystem (`<mirror_root>/appdata/...`) — so the ingest reads the remote compose files.
    """
    mirror_s = str(Path(mirror_root)).rstrip("/")
    for s in (docked or {}).get("stack_sources") or []:
        for key in ("compose_path", "env_path"):
            p = s.get(key)
            if not p or not isinstance(p, str):
                continue
            if p.startswith(mirror_s + "/"):
                continue  # already mirrored (the /app/data/stacks/ prefix was mapped in assemble)
            if p.startswith(remote_root.rstrip("/") + "/"):
                s[key] = mirror_s + p
    return docked


def build_netdata_block(raw, skip=None, enabled=True):
    """Reduce the remote Netdata payload to the collector's netdata block shape. Pure.

    Mirrors collect_netdata(): `up` is decided by /api/v1/info answering 200, active alarms are
    the CRITICAL/WARNING/ERROR ones (minus `alarms_skip`, config-applied HERE on the reading host),
    and one CPU chart contributes `system_cpu_user`.
    """
    if not enabled:
        return {"enabled": False}
    raw = raw or {}
    out = {"enabled": True, "hostname": None, "alarms": [], "api": {}, "up": False}
    info = raw.get("info") or {}
    if info.get("status") == 200:
        try:
            j = json.loads(info.get("text") or "{}")
        except Exception:
            j = {}
        out["api"] = {"version": j.get("version"), "hosts": j.get("hosts-available")}
        out["hostname"] = j.get("hostname")
        out["up"] = True
    else:
        out["err"] = info.get("error") or f"HTTP {info.get('status')}"
    skip_set = {str(n) for n in (skip or [])}
    active, skipped = [], []
    alarms = raw.get("alarms") or {}
    if alarms.get("status") == 200:
        try:
            aj = json.loads(alarms.get("text") or "{}")
        except Exception:
            aj = {}
        if not out["hostname"]:
            out["hostname"] = aj.get("hostname")
        al = aj.get("alarms")
        if isinstance(al, dict):
            for a in al.values():
                status = a.get("status")
                if status not in ALARM_KEEP:
                    continue
                name = str(a.get("name"))
                if name in skip_set:
                    skipped.append(name)
                    continue
                active.append({
                    "name": a.get("name"), "status": status, "class": a.get("class"),
                    "component": a.get("component"), "value": a.get("value"),
                    "units": a.get("units"), "info": (a.get("info") or "")[:120]})
    elif alarms.get("error"):
        out["alarms_error"] = alarms.get("error")
    if skipped:
        out["alarms_skipped"] = sorted(set(skipped))
    out["alarms_active"] = active[:60]
    out["alarms_count"] = len(active)
    cpu = raw.get("cpu") or {}
    if cpu.get("status") == 200:
        try:
            cj = json.loads(cpu.get("text") or "{}")
            vals = (cj.get("data") or [[]])[0]
            cols = cj.get("labels") or []
            if vals and len(vals) == len(cols) and "user" in cols:
                out["system_cpu_user"] = vals[cols.index("user")]
        except Exception:
            pass
    return out


def build_dozzle_block(raw, enabled=True):
    """Reduce the remote Dozzle probes to the collector's dozzle block shape. Pure.

    Same decision table as collect_dozzle(): /api/config answering means up; a v10 /api/version
    that answers means up; and since 2026-12-13 a 401/403 from Dozzle's own login is an UP
    instance (auth-gated), not a dead one.
    """
    if not enabled:
        return {"enabled": False}
    raw = raw or {}
    cfg = raw.get("config") or {}
    if cfg.get("status") == 200:
        try:
            j = json.loads(cfg.get("text") or "{}")
        except Exception:
            j = {}
        return {"enabled": True, "up": True, "image": j.get("name"),
                "version": j.get("version"),
                "auth": (j.get("features") or {}).get("auth")}
    ver = raw.get("version") or {}
    if ver.get("status") == 200:
        m = re.search(r"[vV]?([0-9][0-9.]*)", str(ver.get("text") or ""))
        return {"enabled": True, "up": True, "image": "dozzle",
                "version": m.group(1) if m else None, "auth": False}
    if ver.get("status") in (401, 403):
        return {"enabled": True, "up": True, "image": "dozzle", "version": None, "auth": True,
                "note": "auth-gated (HTTP 401 on /api/version)"}
    err = ver.get("error") or cfg.get("error")
    return {"enabled": True, "up": False, "err": err}


def build_remote_block(label, payload, mirror_root, sd, docker_doc=None, now=None,
                       netdata_cfg=None, dozzle_cfg=None):
    """Reduce one remote payload (+ the extracted mirror) into the collector's remote block. Pure
    apart from the caller-owned mirror. ``sd`` is the remote's dockhand source config."""
    netdata_cfg = netdata_cfg or {}
    dozzle_cfg = dozzle_cfg or {}
    docker = payload.get("docker") or {}
    docker_doc = docker_doc or build_docker_doc(docker.get("ps"), docker.get("stats"),
                                                docker.get("inspect"))
    block = {"enabled": True, "up": not docker.get("err"), "label": label,
             "docker": docker_doc, "dockhand": None,
             "netdata": build_netdata_block(payload.get("netdata"),
                                            skip=netdata_cfg.get("alarms_skip"),
                                            enabled=netdata_cfg.get("enabled", True)),
             "dozzle": build_dozzle_block(payload.get("dozzle"),
                                          enabled=dozzle_cfg.get("enabled", True))}
    if docker.get("err"):
        # Dockhands's desired-state merge needs the actual container list: with docker
        # unreachable every service would read "missing container" — report the transport fault
        # instead of inventing drift from it.
        block["err"] = docker["err"]
        block["docker"] = None
        block["dockhand"] = {"enabled": bool(sd.get("enabled", True)), "up": False,
                             "err": docker["err"]}
        return block

    if not sd.get("enabled", True):
        block["dockhand"] = {"enabled": False}
        return block

    rows = payload.get("rows")
    errs = list(payload.get("errors") or [])
    if rows is None:
        msg = "; ".join(e for e in errs if not e.startswith("tar:")) or "dockhand registry unavailable"
        block["dockhand"] = {"enabled": True, "up": False, "err": msg}
        return block

    compose_root = sd.get("compose_root")
    mirror_stacks = None
    if compose_root:
        # compose_root in config is the REMOTE absolute path; its mirror lives under
        # <mirror_root>/appdata/<relative>
        rel = str(compose_root).lstrip("/")
        mirror_stacks = Path(mirror_root) / rel
    docked = assemble_dockhand_state(rows, compose_root=str(mirror_stacks or mirror_root),
                                     errors=errs)
    if mirror_stacks is None:
        mirror_stacks = Path(mirror_root) / "appdata" / DEFAULT_STACKS_DIR
    remote_root = str(Path(compose_root).parent) if compose_root else "/appdata"
    rewrite_remote_paths(docked, mirror_root, remote_root=remote_root)
    effective_sd = dict(sd)
    effective_sd["compose_root"] = str(mirror_stacks)
    block["dockhand"] = ingest_dockhand(docked, docker_doc=docker_doc, sd=effective_sd,
                                        prev={}, now=now)
    return block


# --------------------------------------------------------------------------- orchestration

def collect_remote_host(key, hcfg, now=None):
    """Collect one remote host block. Never raises."""
    hcfg = hcfg or {}
    label = hcfg.get("label") or str(key).capitalize()
    if not hcfg.get("enabled", True):
        return {"enabled": False, "label": label}
    ssh_host = hcfg.get("ssh_host") or key
    sd = hcfg.get("dockhand") or {}
    nd_cfg = hcfg.get("netdata") or {}
    dz_cfg = hcfg.get("dozzle") or {}
    mirror_root = Path(hcfg.get("mirror_dir") or (REPO / "state" / f"remote-{key}"))

    script = remote_script(
        db_path=sd.get("db_path", "/appdata/dockhand/sqlite/db/dockhand.db"),
        stacks_dir=sd.get("stacks_dir", DEFAULT_STACKS_DIR),
        extra_compose=sd.get("extra_compose", DEFAULT_EXTRA_COMPOSE),
        event_limit=int(sd.get("event_limit", DEFAULT_EVENT_LIMIT)),
        netdata=nd_cfg,
        dozzle=dz_cfg,
    )
    payload, err = fetch_payload(ssh_host, script,
                                 timeout=int(hcfg.get("ssh_timeout_s", DEFAULT_SSH_TIMEOUT_S)))
    if payload is None:
        unreachable = f"unreachable: {err}"
        return {"enabled": True, "up": False, "label": label, "err": unreachable,
                "docker": None, "dockhand": {"enabled": bool(sd.get("enabled", True)),
                                             "up": False, "err": err},
                "netdata": ({"enabled": True, "up": False, "err": err, "alarms_active": [],
                             "alarms_count": 0}
                            if nd_cfg.get("enabled", True) else {"enabled": False}),
                "dozzle": ({"enabled": True, "up": False, "err": err}
                           if dz_cfg.get("enabled", True) else {"enabled": False})}
    if payload.get("tar_gz_b64") and sd.get("enabled", True):
        try:
            extract_mirror(base64.b64decode(payload["tar_gz_b64"]), mirror_root)
        except Exception as e:  # noqa: BLE001
            payload.setdefault("errors", []).append(f"mirror: {type(e).__name__}: {e}")
    return build_remote_block(label, payload, mirror_root, sd, now=now,
                              netdata_cfg=nd_cfg, dozzle_cfg=dz_cfg)


def collect_remote_hosts(cfg):
    """Collect every configured remote host -> {key: block}. Never raises."""
    hosts = _dget(cfg, "sources.remote_hosts", {}) or {}
    out = {}
    if not isinstance(hosts, dict):
        return out
    for key, hcfg in hosts.items():
        try:
            out[key] = collect_remote_host(key, hcfg or {})
            b = out[key]
            log.info("remote host %s: up=%s containers=%s dockhand_drift=%s", key, b.get("up"),
                     (b.get("docker") or {}).get("containers_count"),
                     ((b.get("dockhand") or {}).get("classify") or {}).get("drift_count"))
        except Exception as e:  # noqa: BLE001
            log.exception("remote host %s failed", key)
            out[key] = {"enabled": True, "up": False,
                        "label": (hcfg or {}).get("label") or str(key).capitalize(),
                        "err": f"{type(e).__name__}: {e}", "docker": None,
                        "dockhand": {"enabled": True, "up": False,
                                     "err": f"{type(e).__name__}: {e}"},
                        "netdata": {"enabled": True, "up": False, "alarms_active": [],
                                    "alarms_count": 0, "err": f"{type(e).__name__}: {e}"},
                        "dozzle": {"enabled": True, "up": False,
                                   "err": f"{type(e).__name__}: {e}"}}
    return out
