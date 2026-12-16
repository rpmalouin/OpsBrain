"""Tests for remote-host reporting: daily report, reasoner digest, actions, federation."""
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from common import Cfg  # noqa: E402
import reasoner.reasoner as R  # noqa: E402
import hermes_actions.actions as A  # noqa: E402
from federation import ollama_node as ON  # noqa: E402
from federation import federation_collector as FC  # noqa: E402


def _load_report_module():
    # scheduler/ is a plain script dir (no __init__), and putting it on sys.path would shadow
    # the `scheduler` package test_scheduler_cadence imports — load report.py by file.
    spec = importlib.util.spec_from_file_location("opsbrain_report", REPO / "scheduler" / "report.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


RP = _load_report_module()


class _NullLog:
    def info(self, *a, **k): pass
    def warning(self, *a, **k): pass
    def error(self, *a, **k): pass
    def debug(self, *a, **k): pass


@pytest.fixture(autouse=True)
def base_config(tmp_path, monkeypatch):
    cfg = {
        "hostname": "testvm",
        "actions": {
            "cpu_restart_threshold_percent": 80.0, "cpu_restart_minutes": 5,
            "mem_creep_threshold_percent": 20.0, "gpu_mem_threshold_percent": 90.0,
            "disk_threshold_percent": 85.0, "qwen_confidence_floor": 0.6,
            "restart_limit_per_run": 3,
            "allow_restart_containers": ["homepage", "dozzle"],
            "allow_gpu_kill": False, "allow_prune": False,
        },
        "gpu_drift": {"enabled": False},
        "paths": {
            "collector_json": str(tmp_path / "collector.json"),
            "gpu_baseline": str(tmp_path / "gpu_baseline.json"),
            "gpu_drift_events": str(tmp_path / "gpu_drift_events.jsonl"),
            "gpu_daily_stats": str(tmp_path / "gpu_daily_stats.json"),
        },
    }
    monkeypatch.setattr(Cfg, "data", cfg)
    monkeypatch.setattr(A, "notify", lambda *a, **k: None)
    monkeypatch.setattr(A, "log", _NullLog())
    monkeypatch.setattr(R, "log", _NullLog())
    monkeypatch.setattr(A, "run", lambda *a, **k: {"ok": True, "rc": 0, "out": "ok", "err": ""})
    return cfg


def _remote_block(**over):
    block = {
        "enabled": True, "up": True, "label": "Ollama",
        "docker": {
            "containers_count": 2, "running": 1,
            "restarting": [], "unhealthy": [],
            "containers": [
                {"name": "vllm", "state": "running", "status": "Up 3 days",
                 "restart_count": 0, "stats": {"cpu_percent": "4.0%", "mem_percent": "12.5%"}},
                {"name": "strata", "state": "exited", "status": "Exited (0) 5 h ago",
                 "restart_count": 6, "stats": {}},
            ],
        },
        "dockhand": {
            "enabled": True, "up": True,
            "classify": {"drift_count": 1,
                         "state_drift_items": [{"stack": "strata", "service": "strata",
                                                "cause": "not running (exited)"}],
                         "image_drift_items": [], "health_drift_items": []},
            "correlate": {"restart_storms": [], "health_flaps": []},
            "dashboard": {"stack_drift": ["strata"], "orphaned_containers": [],
                          "missing_resources": []},
            "context_nodes": {"attention": "high",
                              "drift_summary": "1 stack drifting: strata (state)"},
        },
        "netdata": {"enabled": True, "up": True, "hostname": "ollama", "alarms_count": 1,
                    "alarms_active": [{"name": "ram_usage", "status": "WARNING",
                                       "class": "System", "component": "Memory",
                                       "value": 91}]},
        "dozzle": {"enabled": True, "up": True, "image": "dozzle", "version": None,
                   "auth": True, "note": "auth-gated (HTTP 401 on /api/version)"},
    }
    block.update(over)
    return block


def _coll(**over):
    coll = {"timestamp": "2026-12-14T14:00:00+00:00", "host": "testvm",
            "docker": {"containers_count": 2, "running": 2, "restarting": [],
                       "containers": [{"name": "homepage", "state": "running",
                                       "restart_count": 0, "stats": {}},
                                      {"name": "netdata", "state": "running",
                                       "restart_count": 0, "stats": {}}]},
            "netdata": {"up": True, "alarms_count": 0, "alarms_active": []},
            "dozzle": {"up": True}, "dockpeek": {"enabled": False},
            "gpu": {"enabled": False}, "vm": {}, "remote_hosts": {"ollama": _remote_block()}}
    coll.update(over)
    return coll


# ------------------------------------------------- Daily report
def test_report_remote_section_lists_containers_dockhand_netdata_dozzle():
    sec = RP.remote_hosts_section({"remote_hosts": {"ollama": _remote_block()}})
    assert sec.startswith("## Remote hosts")
    assert "### Ollama (`ollama`)" in sec
    assert "| vllm | running | 4.0% | 12.5% | 0 |" in sec
    assert "| strata | exited | — | — | 6 |" in sec
    assert "not running: strata (exited)" in sec
    assert "Dockhand drift: **1** — 1 stack drifting: strata (state)" in sec
    assert "stacks drifting: strata" in sec
    assert "Netdata active alarms: **1**" in sec
    assert "[WARNING] ram_usage (Memory)" in sec
    assert "Dozzle: **up** (auth-gated)" in sec


def test_report_remote_section_unreachable_and_empty():
    dead = {"enabled": True, "up": False, "label": "Ollama", "docker": None,
            "err": "unreachable: ssh timed out"}
    sec = RP.remote_hosts_section({"remote_hosts": {"ollama": dead}})
    assert "**Unreachable**: unreachable: ssh timed out" in sec
    assert RP.remote_hosts_section({}) == ""
    assert RP.remote_hosts_section({"remote_hosts": {"x": {"enabled": False}}}) == ""


def test_report_body_includes_remote_hosts_section():
    body = RP.render_report("2026-12-14", _coll(),
                            {"confidence": 0.9, "summary": "ok", "warnings": []},
                            {"executed": [], "skipped": [], "blocked": [], "warnings": []})
    assert "## Remote hosts" in body
    assert "| vllm | running |" in body
    assert "Netdata active alarms: **1**" in body


# ------------------------------------------------- reasoner digest
def test_digest_carries_remote_hosts_containers_netdata_dozzle_dockhand():
    out = R.summarize_collector(_coll())
    rem = out["remote_hosts"]["ollama"]
    assert rem["host"] == "Ollama" and rem["up"] is True
    assert rem["docker"]["containers_count"] == 2
    assert rem["docker"]["running"] == 1
    assert rem["docker"]["flagged_containers"] == [
        {"name": "strata", "state": "exited", "restart_count": 6}]
    assert rem["dockhand"]["drift_count"] == 1
    assert rem["netdata"]["up"] is True
    assert rem["netdata"]["alarms_active"][0]["name"] == "ram_usage"
    assert rem["dozzle"] == {"up": True, "auth": True}


def test_digest_remote_unreachable_does_not_invent_health():
    dead = {"enabled": True, "up": False, "label": "Ollama", "docker": None,
            "dockhand": {"up": False, "err": "x"}, "err": "unreachable: boom",
            "netdata": {"enabled": True, "up": False, "err": "boom", "alarms_active": [],
                        "alarms_count": 0},
            "dozzle": {"enabled": True, "up": False, "err": "boom"}}
    out = R.summarize_collector(_coll(remote_hosts={"ollama": dead}))
    rem = out["remote_hosts"]["ollama"]
    assert rem["up"] is False
    assert rem["docker"] is None
    assert "docker" in rem and "netdata" not in rem and "dozzle" not in rem
    assert "Unreachable" in rem["err"] or "unreachable" in rem["err"]


def test_digest_omits_remote_hosts_key_when_absent():
    out = R.summarize_collector({"docker": {}, "netdata": {}, "dozzle": {}, "dockpeek": {}})
    assert "remote_hosts" not in out


# ------------------------------------------------- actions
def test_deterministic_rules_warns_on_remote_netdata_restart_and_dozzle():
    coll = _coll()
    coll["remote_hosts"]["ollama"]["docker"]["restarting"] = ["dozzle"]
    coll["remote_hosts"]["ollama"]["dozzle"]["up"] = False
    rules, warns = A.deterministic_rules(coll, {}, {})
    assert any("Ollama netdata[WARNING] ram_usage (Memory)" in w for w in warns)
    assert any("Ollama container dozzle in restart loop" in w for w in warns)
    assert any("Ollama dozzle service is down" in w for w in warns)
    # never a remediation rule for a remote host's container
    assert not any(r.get("type") == "docker_restart" and r.get("target") == "dozzle"
                   for r in rules)


def test_deterministic_rules_warns_on_unreachable_remote_host():
    dead = {"enabled": True, "up": False, "label": "Ollama", "docker": None,
            "err": "unreachable: ssh timed out", "dockhand": {"up": False}}
    _, warns = A.deterministic_rules(_coll(remote_hosts={"ollama": dead}), {}, {})
    assert any("Ollama host unreachable (unreachable: ssh timed out)" in w for w in warns)


def test_remote_host_actions_prefixes_host_and_stays_notify_only():
    e = A.Engine(True)
    recs = A.remote_host_actions(_coll(), e)
    assert recs and all(r["verb"] == "notify_dockhand_drift" for r in recs)
    assert all(r["state"] == "notified" for r in recs)
    assert "Ollama: Dockhand drift (1)" in str(recs[0].get("reason"))
    # the local dockhand pass is untouched (no remote in the local doc)
    assert A.dockhand_drift_actions(_coll(), A.Engine(True)) == []


def test_local_dockhand_notifications_have_no_host_prefix():
    local = {"dockhand": {"up": True, "classify": {"drift_count": 1,
                                                   "state_drift_items": [{"service": "web", "cause": "exited"}]},
                          "correlate": {}, "dashboard": {"stack_drift": ["s"]}}}
    recs = A.dockhand_drift_actions(local, A.Engine(True))
    assert recs and str(recs[0]["reason"]).startswith("Dockhand drift (1)")


def test_filter_llm_notices_drops_restart_of_remote_only_container():
    coll = _coll()
    actions = [
        {"type": "docker_restart", "target": "strata", "reason": "not running"},
        {"type": "docker_restart", "target": "homepage", "reason": "fault"},
        {"type": "notify", "target": "Ollama containers look fine", "reason": ""},
    ]
    kept, dropped = A.filter_llm_notices(actions, coll, set())
    assert [a["target"] for a in dropped] == ["strata"]
    assert [a["target"] for a in kept] == ["homepage", "Ollama containers look fine"]


def test_remote_only_containers_excludes_names_also_local():
    coll = _coll()
    coll["remote_hosts"]["ollama"]["docker"]["containers"].append(
        {"name": "netdata", "state": "running", "restart_count": 0, "stats": {}})
    names = A.remote_only_containers(coll)
    assert "strata" in names and "vllm" in names
    assert "netdata" not in names and "homepage" not in names


# ------------------------------------------------- federation
def test_merge_remote_sets_containers_alarms_and_dozzle():
    node = {"online": True, "type": "gpu", "anomalies": 0, "alerts_count": 0,
            "containers": {"running": 0, "total": 0}, "restart_events": 0,
            "raw": {"collector": {"netdata": {"alarms_active": []}, "gpu": {"drift_flags": []}}}}
    out = ON.merge_remote(node, _remote_block())
    assert out["containers"] == {"running": 1, "total": 2}
    assert out["netdata"] == {"up": True, "alarms_count": 1}
    assert out["anomalies"] == 1 and out["alerts_count"] == 1
    names = [a["name"] for a in out["raw"]["collector"]["netdata"]["alarms_active"]]
    assert "ram_usage" in names
    assert out["dozzle"] == {"up": True}


def test_merge_remote_disabled_is_a_noop():
    node = {"containers": {"running": 3, "total": 3}}
    out = ON.merge_remote(node, {"enabled": False})
    assert out == {"containers": {"running": 3, "total": 3}}


def test_federation_finds_remote_block_from_collector(tmp_path, monkeypatch):
    collp = tmp_path / "collector.json"
    collp.write_text('{"remote_hosts": {"ollama": {"label": "Ollama", "up": true}}}')
    monkeypatch.setattr(Cfg, "data", {"paths": {"collector_json": str(collp)}})
    assert FC._remote_host_block({"name": "ollamabox", "ssh_host": "ollama"})["label"] == "Ollama"
    assert FC._remote_host_block({"name": "other", "remote_host": "ollama"})["label"] == "Ollama"
    assert FC._remote_host_block({"name": "nope"}) is None


# ------------------------------------------------- UniFi network section
def _unifi_block(**over):
    block = {
        "enabled": True, "up": True, "err": None, "site": "Default", "app_version": "10.3.58",
        "gateway": {"name": "DemoGateway", "model": "UCGF", "state": "setup"},
        "wan": [{"name": "Internet 1", "type": "DHCP", "status": "UP"}],
        "devices": [
            {"name": "Gateway", "model": "UDMA6A8", "type": "ugw", "state": "ONLINE",
             "clients": 12, "firmware": "4.2.8"},
            {"name": "AP Office", "model": "U7PG2", "type": "uap", "state": "OFFLINE",
             "clients": None, "firmware": None},
        ],
        "clients": {"total": 5, "listed": 3, "wired": 1, "wireless": 1, "guest": 1},
        "anomalies": ["device AP Office is OFFLINE"],
    }
    block.update(over)
    return block


def test_report_unifi_section_renders_gateway_devices_clients_anomalies():
    sec = RP.unifi_section({"unifi": _unifi_block()})
    assert sec.startswith("## UniFi network")
    assert "Gateway: **DemoGateway** (UCGF) · state setup · site Default · Network 10.3.58" in sec
    assert "- WAN: Internet 1 UP" in sec
    assert "- Devices: **2 adopted, 1 online**" in sec
    assert "not online: AP Office (OFFLINE)" in sec
    assert "| Gateway | UDMA6A8 | ugw | ONLINE | 12 | 4.2.8 |" in sec
    assert "Clients: **5 connected** (wired 1, wireless 1, guest 1)" in sec
    assert "    - device AP Office is OFFLINE" in sec


def test_report_unifi_section_is_silent_when_absent_or_disabled():
    assert RP.unifi_section({}) == ""
    assert RP.unifi_section({"unifi": {"enabled": False}}) == ""
    assert RP.unifi_section({"unifi": "not a block"}) == ""


def test_report_unifi_section_unreachable_names_the_error():
    sec = RP.unifi_section({"unifi": _unifi_block(up=False, err="sites: HTTP 401")})
    assert "**Unreachable**: sites: HTTP 401" in sec


def test_report_unifi_section_notes_a_partial_read():
    sec = RP.unifi_section({"unifi": _unifi_block(err="clients: HTTP 500")})
    assert "Partial read: clients: HTTP 500" in sec
    assert "| Gateway |" in sec


def test_report_body_includes_the_unifi_section():
    body = RP.render_report("2026-12-16", _coll(unifi=_unifi_block()),
                            {"confidence": 0.9, "summary": "ok", "warnings": []},
                            {"executed": [], "skipped": [], "blocked": [], "warnings": []})
    assert "## UniFi network" in body
    assert "Gateway: **DemoGateway**" in body
    # and the section stays away when the source is off
    body_off = RP.render_report("2026-12-16", _coll(unifi={"enabled": False}),
                                {"confidence": 0.9, "summary": "ok", "warnings": []},
                                {"executed": [], "skipped": [], "blocked": [], "warnings": []})
    assert "## UniFi network" not in body_off

def test_report_unifi_wan_without_a_status_is_named_not_marked_unknown():
    sec = RP.unifi_section({"unifi": _unifi_block(
        wan=[{"name": "Comcast", "type": None, "status": None}])})
    assert "- WAN: Comcast\n" in sec
    assert "Comcast ?" not in sec
