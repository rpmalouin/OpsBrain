"""
Ops Brain - UniFi Network ingest module (shared by the collector and the 9130 tab).

Reads the UniFi gateway's official Network Integration API with an API key
(``X-API-KEY``) and reduces it to the small, canonical block OpsBrain renders and
reports. Read-only: only GET requests, nothing is ever written to the gateway.

Measured 2026-12-16 on the UCG Fiber at 10.1.10.1 (UniFi OS):
  * the Integration API base on a UniFi OS console is
    ``/proxy/network/integration/v1`` — the bare ``/integration/v1`` the vendor doc
    lists for a local controller answers the SPA's HTML (200), not JSON;
  * every endpoint under the base returns 401 JSON without a key;
  * ``/api/system`` answers 200 without a key (name + hardware shortname only) and is
    used here as a label for the gateway, never as a health source;
  * the console's TLS certificate is self-signed (CN=unifi.local), so verification is
    off by default for the LAN address and configurable.

Design rules carried over from the sibling ingest modules:
  * pure mappers (data in, data out) so they are unit-testable with recorded payloads;
  * ``collect_unifi(cfg)`` never raises — an unreachable gateway, a missing key, a 401
    or a timeout each produce ``{"enabled": true, "up": false, "err": ...}``;
  * the API key is read at call time and never appears in the returned block, an error
    string or a log line.
"""
from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_BASE = "https://10.1.10.1"
API_PREFIX = "/proxy/network/integration/v1"
SYSTEM_PATH = "/api/system"
DEFAULT_KEY_FILE = "/etc/opsbrain/unifi.key"
DEFAULT_TIMEOUT = 5.0
PAGE_LIMIT = 200
STATS_MAX_DEVICES = 40


class UnifiError(Exception):
    """A failed gateway call. The message never carries the API key."""


def _cfg_get(cfg, dotted, default=None):
    """Read a dotted config key from either the Cfg class (Cfg.get) or a plain dict."""
    if cfg is None:
        return default
    getter = getattr(cfg, "get", None)
    if getter is not None and not isinstance(cfg, dict):
        try:
            return getter(dotted, default)
        except TypeError:
            return default
    node = cfg if isinstance(cfg, dict) else {}
    for key in dotted.split("."):
        if not isinstance(node, dict) or key not in node:
            return default
        node = node[key]
    return node


# --------------------------------------------------------------------------- transport


def read_api_key(path):
    """Return the trimmed key from ``path`` or raise UnifiError naming only the path."""
    try:
        text = Path(path).expanduser().read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise UnifiError(f"api key file missing: {path}") from None
    except OSError as exc:
        raise UnifiError(f"api key file unreadable: {path} ({exc.strerror or exc})") from None
    if not text:
        raise UnifiError(f"api key file is empty: {path}")
    return text.splitlines()[0].strip()


def _ssl_context(verify):
    if verify:
        return ssl.create_default_context()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def http_json(url, api_key, timeout=DEFAULT_TIMEOUT, verify=False):
    """GET ``url`` and parse JSON. Raises UnifiError on any failure."""
    headers = {"Accept": "application/json"}
    if api_key:
        headers["X-API-KEY"] = api_key
    req = urllib.request.Request(url, headers=headers, method="GET")
    ctx = _ssl_context(verify) if url.startswith("https://") else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            body = resp.read()
    except urllib.error.HTTPError as exc:
        # status only: a response body could echo request detail, and the caller only
        # needs to tell auth (401/403) from transport (5xx)
        raise UnifiError(f"HTTP {exc.code}") from None
    except Exception as exc:  # noqa: BLE001 - socket/SSL/timeout all read the same way
        raise UnifiError(f"{type(exc).__name__}: {exc}") from None
    if not body or not body.strip():
        raise UnifiError("empty response body")
    try:
        return json.loads(body)
    except Exception as exc:  # noqa: BLE001
        raise UnifiError(f"response is not JSON: {exc}") from None


# --------------------------------------------------------------------------- mappers


def _data_list(payload):
    if isinstance(payload, dict):
        rows = payload.get("data")
        if isinstance(rows, list):
            return rows
    if isinstance(payload, list):
        return payload
    return []


def _first(payload, *keys):
    for key in keys:
        if payload.get(key) is not None:
            return payload.get(key)
    return None


def _first_int(payload, *keys):
    for key in keys:
        value = payload.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            return int(value)
    return None


def pick_site(payload, wanted=None):
    """Choose the site row: by name when configured, else the first one."""
    rows = [r for r in _data_list(payload) if isinstance(r, dict)]
    if wanted:
        for row in rows:
            if str(row.get("name", "")).lower() == str(wanted).lower():
                return row
    return rows[0] if rows else {}


def map_gateway(system_payload):
    """Gateway label from the unauthenticated /api/system fact endpoint."""
    if not isinstance(system_payload, dict):
        return {"name": None, "model": None, "state": None}
    hw = system_payload.get("hardware")
    model = hw.get("shortname") if isinstance(hw, dict) else None
    return {
        "name": system_payload.get("name") or None,
        "model": model or None,
        "state": system_payload.get("deviceState") or None,
    }


def map_device(row):
    if not isinstance(row, dict):
        return None
    # Measured 2026-12-16 on the UCG Fiber (Network 11.1.61): a device row has
    # id/macAddress/ipAddress/name/model/state/firmwareVersion/features[]/interfaces[] —
    # there is NO ``type`` field, the role is the first feature ("accessPoint", "switching").
    features = row.get("features")
    ftype = features[0] if isinstance(features, list) and features else None
    return {
        "id": row.get("id"),
        "name": row.get("name") or row.get("model") or "unnamed",
        "model": row.get("model"),
        "type": row.get("type") or ftype,
        "state": row.get("state"),
        "firmware": _first(row, "firmwareVersion", "version"),
        "uptime_s": _first_int(row, "uptime", "uptimeSeconds", "uptimeSec"),
        "clients": _first_int(row, "clientCount", "clients", "numSta"),
    }


def map_devices(payload):
    out = []
    for row in _data_list(payload):
        mapped = map_device(row)
        if mapped is not None:
            out.append(mapped)
    return out


def _client_kind(row):
    """Return "guest" / "wired" / "wireless" / None from whatever shape the API uses.

    Measured 2026-12-16: ``type`` is WIRED|WIRELESS and ``access`` is {"type": "DEFAULT"} —
    the access type is where a guest network shows up, so it is part of the blob.
    """
    if not isinstance(row, dict):
        return None
    access = row.get("access")
    access_type = access.get("type") if isinstance(access, dict) else access
    blob = " ".join(
        str(v or "")
        for v in (
            row.get("type"),
            row.get("connectionType"),
            row.get("mode"),
            row.get("media"),
            row.get("networkType"),
            access_type,
        )
    ).upper()
    if row.get("isGuest") is True or "GUEST" in blob:
        return "guest"
    if (
        row.get("is_wired") is True
        or row.get("isWired") is True
        or ("WIRE" in blob and "WIRELESS" not in blob)
    ):
        return "wired"
    if (
        row.get("isWireless") is True
        or "WIRELESS" in blob
        or "WIFI" in blob
        or "WI-FI" in blob
    ):
        return "wireless"
    return None


def client_counts_by_device(payload):
    """How many connected clients each adopted device carries (``uplinkDeviceId``).

    Measured: all 58 connected clients carried an ``uplinkDeviceId`` matching a device id.
    """
    out: dict[str, int] = {}
    for row in _data_list(payload):
        if not isinstance(row, dict):
            continue
        dev = row.get("uplinkDeviceId") or row.get("uplink_device_id")
        if isinstance(dev, str) and dev:
            out[dev] = out.get(dev, 0) + 1
    return out


def map_clients(payload):
    """Counts only — connected client names and addresses are private and stay out.

    ``total`` prefers the API's own pagination total (``totalCount``) when it states one,
    and ``listed`` says how many rows were actually counted, so a capped page is visible.
    """
    rows = _data_list(payload)
    wired = wireless = guest = 0
    for row in rows:
        kind = _client_kind(row)
        if kind == "wired":
            wired += 1
        elif kind == "wireless":
            wireless += 1
        elif kind == "guest":
            guest += 1
    stated = None
    if isinstance(payload, dict):
        for key in ("totalCount", "total"):
            if isinstance(payload.get(key), int) and not isinstance(payload.get(key), bool):
                stated = payload[key]
                break
    return {
        "total": stated if stated is not None else len(rows),
        "listed": len(rows),
        "wired": wired,
        "wireless": wireless,
        "guest": guest,
    }


def map_wans(payload):
    """WAN interfaces: name / type / status only — the WAN address is not carried."""
    out = []
    for row in _data_list(payload):
        if not isinstance(row, dict):
            continue
        status = _first(row, "status", "state")
        up = row.get("up") if isinstance(row.get("up"), bool) else None
        out.append({
            "name": _first(row, "name", "interface", "ifname"),
            "type": _first(row, "type", "accessType"),
            "status": status if status is not None else ("UP" if up else ("DOWN" if up is False else None)),
        })
    return out


def anomalies_from(devices, wan):
    """Human lines for the states worth a look; silent when everything is healthy."""
    out = []
    for dev in devices:
        state = (dev.get("state") or "").upper()
        if state and state != "ONLINE":
            out.append(f"device {dev.get('name')} is {dev.get('state')}")
    for w in wan:
        status = (w.get("status") or "").upper()
        if status in ("DOWN", "FAILED", "DISCONNECTED", "OFFLINE"):
            out.append(f"WAN {w.get('name') or '?'} is {w.get('status')}")
    return out


# --------------------------------------------------------------------------- orchestrator


def _empty_block():
    return {
        "enabled": True,
        "up": False,
        "err": None,
        "sampled_at": None,
        "site": None,
        "app_version": None,
        "gateway": {"name": None, "model": None, "state": None},
        "wan": [],
        "devices": [],
        "clients": {"total": None, "listed": 0, "wired": None, "wireless": None, "guest": None},
        "anomalies": [],
    }


def collect_unifi(cfg, http=None):
    """Build the collector's ``unifi`` block from the UniFi Integration API.

    Disabled (``{"enabled": false}``) unless ``sources.unifi.enabled`` is true — the
    default in the repo config is false, so a host without a key renders as before.
    Never raises: every failure is ``up: false`` with a short ``err``.
    """
    src = _cfg_get(cfg, "sources.unifi", {}) or {}
    if not src.get("enabled", False):
        return {"enabled": False}

    get = http or http_json
    base = str(src.get("base_url") or DEFAULT_BASE).rstrip("/")
    key_file = str(src.get("api_key_file") or DEFAULT_KEY_FILE)
    try:
        timeout = float(src.get("timeout_s", DEFAULT_TIMEOUT) or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT
    verify = bool(src.get("verify_tls", False))
    wanted_site = src.get("site") or None

    out = _empty_block()
    out["sampled_at"] = _now()

    try:
        api_key = read_api_key(key_file)
    except UnifiError as exc:
        out["err"] = str(exc)
        return out

    api = base + API_PREFIX

    def call(path):
        return get(api + path, api_key, timeout, verify)

    try:
        sites = call("/sites")
    except UnifiError as exc:
        out["err"] = f"sites: {exc}"
        return out
    site = pick_site(sites, wanted_site)
    site_id = site.get("id") or site.get("_id") or site.get("siteId")
    out["site"] = site.get("name") or wanted_site or None
    if not site_id:
        out["err"] = "sites: no site id in the response"
        return out

    # Each sub-read is independent: one failing endpoint keeps the rest and names itself.
    errors = []

    def soft(label, path):
        try:
            return call(path), None
        except UnifiError as exc:
            errors.append(f"{label}: {exc}")
            return None, str(exc)

    info, _ = soft("info", "/info")
    if isinstance(info, dict):
        out["app_version"] = info.get("applicationVersion")

    try:
        system = get(base + SYSTEM_PATH, api_key, timeout, verify)
        out["gateway"] = map_gateway(system)
    except UnifiError:
        pass  # the label endpoint is optional; the keyed API is the source of truth

    devices_payload, dev_err = soft("devices", f"/sites/{site_id}/devices?limit={PAGE_LIMIT}")
    if devices_payload is not None:
        out["devices"] = map_devices(devices_payload)

    clients_payload, _ = soft("clients", f"/sites/{site_id}/clients?limit={PAGE_LIMIT}")
    if clients_payload is not None:
        out["clients"] = map_clients(clients_payload)
        # per-device client counts: every connected client names its uplinkDeviceId
        if out["devices"]:
            per_dev = client_counts_by_device(clients_payload)
            for d in out["devices"]:
                if d.get("clients") is None:
                    d["clients"] = per_dev.get(d.get("id") or "", None)

    wans_payload, _ = soft("wans", f"/sites/{site_id}/wans")
    if wans_payload is not None:
        out["wan"] = map_wans(wans_payload)

    # Per-device uptime comes from the statistics endpoint (measured: uptimeSec, ~57 ms each).
    # One soft call per device, capped; a failed stats read leaves uptime null, not an error.
    for d in out["devices"][:STATS_MAX_DEVICES]:
        dev_id = d.get("id")
        if not dev_id or d.get("uptime_s") is not None:
            continue
        try:
            stats = call(f"/sites/{site_id}/devices/{dev_id}/statistics/latest")
        except UnifiError:
            continue
        if isinstance(stats, dict):
            up = _first_int(stats, "uptimeSec", "uptimeSeconds", "uptime")
            if up is not None:
                d["uptime_s"] = up

    # The gateway's own device row carries the nicer model ("UCG Fiber") and its real state;
    # /api/system only names it (shortname UCGF, deviceState "setup").
    gw = out["gateway"]
    if gw.get("name"):
        for d in out["devices"]:
            if (d.get("name") or "").lower() == str(gw["name"]).lower():
                gw["model"] = d.get("model") or gw.get("model")
                gw["state"] = d.get("state") or gw.get("state")
                break

    gw_state = out["gateway"].get("state")
    if isinstance(gw_state, str) and gw_state.lower() in ("offline", "unreachable"):
        out["anomalies"].append(f"gateway {out['gateway'].get('name') or ''} is {gw_state}".strip())
    out["anomalies"].extend(anomalies_from(out["devices"], out["wan"]))

    # devices is the payload the tab is about; without it the read is not "up", it is a
    # failed read that happens to have authenticated
    out["up"] = devices_payload is not None
    out["err"] = "; ".join(errors) if errors else None
    return out


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from common import Cfg  # noqa: E402

    Cfg.load(None)
    print(json.dumps(collect_unifi(Cfg), indent=2, default=str))
