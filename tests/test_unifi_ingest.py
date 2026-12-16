"""Tests for unifi_ingest.py — the shared UniFi Network Integration API client.

No network and no real key: the transport is injected (or pointed at a throwaway
local HTTP server), and the payloads carry the fields the UniFi Network API
reference lists for each endpoint (id, mac, model, name, state, type for devices).
"""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import unifi_ingest as U  # noqa: E402

SITE = {"id": "site-1", "name": "Default"}
SYSTEM = {"name": "DemoGateway", "hardware": {"shortname": "UCGF"}, "deviceState": "setup"}
DEVICES = {"data": [
    {"id": "d1", "mac": "aa:bb:cc:dd:ee:01", "model": "UDMA6A8", "name": "Gateway",
     "state": "ONLINE", "type": "ugw"},
    {"id": "d2", "mac": "aa:bb:cc:dd:ee:02", "model": "U7PG2", "name": "AP Office",
     "state": "OFFLINE", "type": "uap", "firmwareVersion": "6.6.65", "uptime": 12345},
]}
CLIENTS = {"totalCount": 5, "data": [
    {"id": "c1", "name": "laptop-home", "ipAddress": "10.1.10.50", "type": "WIRELESS"},
    {"id": "c2", "name": "desktop", "ipAddress": "10.1.10.51", "type": "WIRED"},
    {"id": "c3", "name": "guest-phone", "ipAddress": "10.1.10.99", "type": "GUEST"},
]}
WANS = {"data": [
    {"id": "w1", "name": "Internet 1", "type": "DHCP", "status": "UP",
     "ipAddress": "203.0.113.7"},
    {"id": "w2", "name": "Internet 2", "type": "DHCP", "status": "DOWN"},
]}
INFO = {"applicationVersion": "10.3.58"}


def write_key(path, value="SECRET-KEY-123"):
    path.write_text(value + "\n", encoding="utf-8")
    return str(path)


def fake_http(routes, calls=None):
    def http(url, api_key, timeout=5.0, verify=False):
        if calls is not None:
            calls.append((url, api_key))
        for suffix, payload in routes.items():
            if url.endswith(suffix):
                if isinstance(payload, Exception):
                    raise payload
                return payload
        raise U.UnifiError("HTTP 404")
    return http


def cfg_for(key_file, **extra):
    src = {"enabled": True, "base_url": "https://10.1.10.1", "api_key_file": key_file}
    src.update(extra)
    return {"sources": {"unifi": src}}


def test_disabled_is_quiet_for_a_dict_and_a_cfg_class():
    assert U.collect_unifi({}) == {"enabled": False}
    assert U.collect_unifi({"sources": {"unifi": {"enabled": False}}}) == {"enabled": False}

    class Cfg:
        @classmethod
        def get(cls, dotted, default=None):
            return default

    assert U.collect_unifi(Cfg) == {"enabled": False}


def test_missing_key_file_is_reported_and_nothing_is_called(tmp_path):
    calls = []
    http = fake_http({}, calls=calls)
    doc = U.collect_unifi(cfg_for(str(tmp_path / "nope.key")), http=http)
    assert doc["enabled"] is True and doc["up"] is False
    assert "api key file missing" in doc["err"]
    assert calls == []


def test_empty_key_file_is_not_a_usable_key(tmp_path):
    key = tmp_path / "unifi.key"
    key.write_text("\n", encoding="utf-8")
    doc = U.collect_unifi(cfg_for(str(key)), http=fake_http({}))
    assert doc["up"] is False and "empty" in doc["err"]


def test_full_payload_maps_to_the_canonical_block(tmp_path):
    key = write_key(tmp_path / "unifi.key")
    calls = []
    http = fake_http({
        "/v1/sites": {"data": [SITE]},
        "/v1/info": INFO,
        "/api/system": SYSTEM,
        "/devices?limit=200": DEVICES,
        "/clients?limit=200": CLIENTS,
        "/wans": WANS,
    }, calls=calls)
    doc = U.collect_unifi(cfg_for(key), http=http)

    assert doc["up"] is True and doc["err"] is None
    assert doc["site"] == "Default"
    assert doc["app_version"] == "10.3.58"
    assert doc["gateway"] == {"name": "DemoGateway", "model": "UCGF", "state": "setup"}
    assert [d["name"] for d in doc["devices"]] == ["Gateway", "AP Office"]
    assert doc["devices"][1]["firmware"] == "6.6.65"
    assert doc["devices"][1]["uptime_s"] == 12345
    assert doc["clients"] == {"total": 5, "listed": 3, "wired": 1, "wireless": 1, "guest": 1}
    assert [w["status"] for w in doc["wan"]] == ["UP", "DOWN"]
    assert "device AP Office is OFFLINE" in doc["anomalies"]
    assert "WAN Internet 2 is DOWN" in doc["anomalies"]
    # the key went in the header and nowhere else
    assert all(c[1] == "SECRET-KEY-123" for c in calls)
    assert "SECRET-KEY-123" not in json.dumps(doc)


def test_clients_are_counts_only_and_wan_address_is_not_carried(tmp_path):
    key = write_key(tmp_path / "unifi.key")
    http = fake_http({
        "/v1/sites": {"data": [SITE]},
        "/devices?limit=200": DEVICES,
        "/clients?limit=200": CLIENTS,
        "/wans": WANS,
    })
    doc = U.collect_unifi(cfg_for(key), http=http)
    blob = json.dumps(doc)
    for private in ("laptop-home", "desktop", "guest-phone", "10.1.10.50", "203.0.113.7"):
        assert private not in blob


def test_401_is_an_auth_failure_not_a_dead_gateway(tmp_path):
    key = write_key(tmp_path / "unifi.key")
    http = fake_http({"/v1/sites": U.UnifiError("HTTP 401"), "/api/system": SYSTEM})
    doc = U.collect_unifi(cfg_for(key), http=http)
    assert doc["up"] is False
    assert doc["err"] == "sites: HTTP 401"


def test_one_failed_endpoint_keeps_the_rest_and_names_itself(tmp_path):
    key = write_key(tmp_path / "unifi.key")
    http = fake_http({
        "/v1/sites": {"data": [SITE]},
        "/v1/info": INFO,
        "/api/system": SYSTEM,
        "/devices?limit=200": DEVICES,
        "/clients?limit=200": U.UnifiError("HTTP 500"),
        "/wans": WANS,
    })
    doc = U.collect_unifi(cfg_for(key), http=http)
    assert doc["up"] is True
    assert len(doc["devices"]) == 2
    assert doc["clients"]["total"] is None
    assert doc["wan"] and doc["err"] == "clients: HTTP 500"


def test_devices_failure_means_the_read_is_not_up(tmp_path):
    key = write_key(tmp_path / "unifi.key")
    http = fake_http({
        "/v1/sites": {"data": [SITE]},
        "/v1/info": INFO,
        "/api/system": SYSTEM,
        "/devices?limit=200": U.UnifiError("HTTP 500"),
        "/clients?limit=200": CLIENTS,
        "/wans": WANS,
    })
    doc = U.collect_unifi(cfg_for(key), http=http)
    assert doc["up"] is False and doc["err"] == "devices: HTTP 500"


def test_site_is_picked_by_name_when_configured():
    payload = {"data": [{"id": "a", "name": "Default"}, {"id": "b", "name": "Lab"}]}
    assert U.pick_site(payload, "Lab")["id"] == "b"
    assert U.pick_site(payload)["id"] == "a"
    assert U.pick_site({"data": []}) == {}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        return

    def do_GET(self):  # noqa: N802
        if self.path == "/ok":
            body = b'{"data": [1, 2]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/unauth":
            body = b'{"error": {"code": 401}}'
            self.send_response(401)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/empty":
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()


@pytest.fixture()
def server():
    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


def test_transport_parses_json_and_turns_failures_into_unifi_error(server):
    assert U.http_json(server + "/ok", "k", 2.0, False) == {"data": [1, 2]}
    with pytest.raises(U.UnifiError) as exc:
        U.http_json(server + "/unauth", "k", 2.0, False)
    assert str(exc.value) == "HTTP 401"
    with pytest.raises(U.UnifiError) as exc:
        U.http_json(server + "/empty", "k", 2.0, False)
    assert "empty response body" in str(exc.value)
    with pytest.raises(U.UnifiError) as exc:
        U.http_json(server + "/missing", "k", 2.0, False)
    assert str(exc.value) == "HTTP 404"

# ---- measured payload shapes (UCG Fiber, UniFi Network 11.1.61, 2026-12-16) ----
GW_DEVICES = {"totalCount": 2, "data": [
    {"id": "dev-ap", "macAddress": "aa:bb:cc:dd:ee:01", "ipAddress": "10.1.10.60",
     "name": "AP Lab", "model": "U7 Pro XGS", "state": "ONLINE", "supported": True,
     "firmwareVersion": "8.8.16", "features": ["accessPoint"], "interfaces": ["radios"]},
    {"id": "dev-gw", "macAddress": "aa:bb:cc:dd:ee:02", "ipAddress": "10.1.10.1",
     "name": "DemoGateway", "model": "UCG Fiber", "state": "ONLINE", "supported": True,
     "firmwareVersion": "6.0.19", "features": ["switching"], "interfaces": ["ports"]},
]}
GW_CLIENTS = {"totalCount": 2, "data": [
    {"id": "c1", "name": "laptop", "type": "WIRELESS", "ipAddress": "10.1.10.70",
     "macAddress": "aa:bb:cc:dd:ee:10", "connectedAt": "2026-12-16T10:00:00Z",
     "uplinkDeviceId": "dev-ap", "access": {"type": "DEFAULT"}},
    {"id": "c2", "name": "kiosk", "type": "WIRED", "ipAddress": "10.1.10.71",
     "macAddress": "aa:bb:cc:dd:ee:11", "connectedAt": "2026-12-16T10:00:00Z",
     "uplinkDeviceId": "dev-gw", "access": {"type": "GUEST"}},
]}
GW_WANS = {"totalCount": 2, "data": [{"id": "w1", "name": "Internet 1"}, {"id": "w2", "name": "Internet 2"}]}


def test_measured_shape_features_type_uplink_counts_and_stats_uptime(tmp_path):
    key = write_key(tmp_path / "unifi.key")
    http = fake_http({
        "/v1/sites": {"data": [SITE]},
        "/v1/info": {"applicationVersion": "11.1.61"},
        "/api/system": SYSTEM,
        "/devices?limit=200": GW_DEVICES,
        "/clients?limit=200": GW_CLIENTS,
        "/wans": GW_WANS,
        "/devices/dev-ap/statistics/latest": {"uptimeSec": 110421},
        "/devices/dev-gw/statistics/latest": {"uptimeSec": 1503105},
    })
    doc = U.collect_unifi(cfg_for(key), http=http)
    assert doc["up"] is True and doc["err"] is None
    ap = next(d for d in doc["devices"] if d["id"] == "dev-ap")
    assert ap["type"] == "accessPoint", "role comes from features[0] — the API has no `type`"
    assert ap["firmware"] == "8.8.16"
    assert ap["uptime_s"] == 110421, "uptime comes from devices/<id>/statistics/latest"
    assert ap["clients"] == 1, "per-device clients counted from clients[].uplinkDeviceId"
    gw = next(d for d in doc["devices"] if d["id"] == "dev-gw")
    assert gw["clients"] == 1
    # the gateway's own device row upgrades the /api/system label
    assert doc["gateway"] == {"name": "DemoGateway", "model": "UCG Fiber", "state": "ONLINE"}
    # client type WIRELESS/WIRED, and a GUEST access type is classified guest (over wired)
    assert doc["clients"] == {"total": 2, "listed": 2, "wired": 0, "wireless": 1, "guest": 1}
    # /wans on this gateway carries no status: names only, no invented DOWN anomaly
    assert [w["name"] for w in doc["wan"]] == ["Internet 1", "Internet 2"]
    assert all(w["status"] is None for w in doc["wan"])
    assert doc["anomalies"] == []


def test_stats_failure_leaves_uptime_null_not_an_error(tmp_path):
    key = write_key(tmp_path / "unifi.key")
    http = fake_http({
        "/v1/sites": {"data": [SITE]},
        "/v1/info": INFO,
        "/api/system": SYSTEM,
        "/devices?limit=200": GW_DEVICES,
        "/clients?limit=200": GW_CLIENTS,
        "/wans": GW_WANS,
        "/devices/dev-ap/statistics/latest": U.UnifiError("HTTP 500"),
        "/devices/dev-gw/statistics/latest": U.UnifiError("HTTP 500"),
    })
    doc = U.collect_unifi(cfg_for(key), http=http)
    assert doc["up"] is True and doc["err"] is None
    assert all(d["uptime_s"] is None for d in doc["devices"])
