"""
Ops Brain - unit tests for decision-critical pure logic.

Covers the exact code that decides whether to `docker restart` / `prune` / `kill` /
notify, WITHOUT touching a live docker daemon, GPU, or Ollama:
  - actions.allow_container / allow_service   (the whitelist gate)
  - actions.pct                               (percent parser)
  - actions.deterministic_rules               (CPU sustain, mem creep, GPU, restart loop, disk)
  - actions._merge_warnings                   (dedupe)
  - reasoner.sanitize / extract_json          (Qwen -> structured decisions, verb filtering)
  - reasoner.summarize_collector / pct        (digest trimming)
  - common.Cfg.resolve / read_json/write_json (path + persistence helpers)

Run:  python3 -m pytest -q   (from /appdata/OpsBrain)
"""
import json
import os
import sys
import pytest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
os.environ.setdefault("OPSBRAIN_REPO", str(REPO))

from common import Cfg, write_json, read_json          # noqa: E402
import hermes_actions.actions as A                     # noqa: E402
import reasoner.reasoner as R                          # noqa: E402
import collector.collector as C                        # noqa: E402


# --------------------------------------------------------------------------- fixtures
class _NullLog:
    """The actions/reasoner loggers write to the LIVE logs/opsbrain.log — silence them here."""

    def info(self, *a, **k):
        pass

    def warning(self, *a, **k):
        pass

    def error(self, *a, **k):
        pass

    def debug(self, *a, **k):
        pass


@pytest.fixture(autouse=True)
def base_config(tmp_path, monkeypatch):
    """Point every module at a minimal, reproducible config."""
    cfg = {
        "hostname": "testvm",
        "interval_seconds": 120,
        "actions": {
            "cpu_restart_threshold_percent": 80.0,
            "cpu_restart_minutes": 5,
            "mem_creep_threshold_percent": 20.0,
            "gpu_mem_threshold_percent": 90.0,
            "disk_threshold_percent": 85.0,
            "qwen_confidence_floor": 0.6,
            "restart_limit_per_run": 3,
            "allow_restart_containers": ["homepage", "dozzle", "netdata"],
            "allow_gpu_kill": True,
            "allow_prune": True,
        },
        "gpu_drift": {
            "enabled": True,
            "vram_creep_mb": 250,
            "vram_max_percent": 90,
            "stuck_pid_cycles": 5,
            "util_threshold": 10,
            "power_idle_max_watts": 40,
            "temp_idle_max_c": 55,
        },
        "paths": {
            "collector_json": str(tmp_path / "collector.json"),
            "gpu_baseline": str(tmp_path / "gpu_baseline.json"),
            "gpu_drift_events": str(tmp_path / "gpu_drift_events.jsonl"),
            "gpu_daily_stats": str(tmp_path / "gpu_daily_stats.json"),
        },
    }
    monkeypatch.setattr(Cfg, "data", cfg)
    # keep notifications out of the real repo during drift tests
    monkeypatch.setattr(A, "notify", lambda *a, **k: None)
    # ...and keep the suite out of the live logs/opsbrain.log
    monkeypatch.setattr(A, "log", _NullLog())
    monkeypatch.setattr(R, "log", _NullLog())
    # stub subprocess execution so unit tests never touch docker/kill/systemctl
    monkeypatch.setattr(A, "run", lambda *a, **k: {"ok": True, "rc": 0, "out": "ok", "err": ""})
    return cfg


def make_container(name, state="running", restarting=False, restart_count=0, stats=None):
    return {"name": name, "state": state, "restarting": restarting,
            "restart_count": restart_count, "stats": stats or {}}


def rules_coll(containers, netdata=None, gpu=None, vm=None, disk=None):
    coll = {
        "docker": {"containers": containers,
                   "restarting": [c["name"] for c in containers if c.get("restarting")]},
        "netdata": {"alarms_active": netdata or []},
        "gpu": gpu or {"gpus": [], "compute_processes": []},
        "vm": {"disk_used_percent": disk},
    }
    if vm:
        coll["vm"].update(vm)
    return coll


# --------------------------------------------------------------------------- whitelist gate
class TestAllowContainer:
    def test_whitelisted(self, base_config):
        assert A.allow_container("homepage") is True
        assert A.allow_container("dozzle") is True

    def test_non_whitelisted_blocked(self, base_config):
        assert A.allow_container("plex") is False
        assert A.allow_container("jellyfin") is False
        assert A.allow_container("ollama") is False

    def test_case_insensitive(self, base_config):
        # Docker may report "Firefox"; whitelist has "firefox"
        assert A.allow_container("Firefox") is False   # not in THIS cfg whitelist
        # add uppercase variant to whitelist
        base_config["actions"]["allow_restart_containers"].append("Firefox")
        assert A.allow_container("firefox") is True
        assert A.allow_container("FIREFOX") is True

    def test_empty_whitelist_means_allow_all(self, base_config):
        base_config["actions"]["allow_restart_containers"] = []
        assert A.allow_container("anything") is True

    def test_allow_service_requires_exact(self, base_config):
        base_config["actions"]["allow_service_restart"] = ["opsbrain"]
        assert A.allow_service("opsbrain") is True
        assert A.allow_service("other") is False


# --------------------------------------------------------------------------- pct
class TestPct:
    def test_parses_percent_strings(self):
        assert A.pct("2.31%") == 2.31
        assert A.pct("90%") == 90.0
        assert A.pct("0.00%") == 0.0

    def test_none_for_garbage(self):
        assert A.pct("N/A") is None
        assert A.pct("abc") is None
        assert A.pct(None) is None


# --------------------------------------------------------------------------- deterministic rules
class TestDeterministicRules:
    def test_clean_system_no_actions(self, base_config):
        coll = rules_coll([make_container("homepage", stats={"cpu_percent": "1.0%", "mem_percent": "10%"})])
        rules, warns = A.deterministic_rules(coll, {}, {})
        assert rules == []
        assert warns == []

    def test_cpu_sustain_requires_window(self, base_config):
        # one observation doesn't trip the 5-min sustain rule
        coll = rules_coll([make_container("web", stats={"cpu_percent": "95%"})])
        st = {}
        rules, _ = A.deterministic_rules(coll, st, {})
        assert rules == []
        assert "cpu_high:web" in st  # counter accumulates

    def test_cpu_sustain_trips_after_window(self, base_config):
        # pre-seed counter just below the 5*60 threshold
        coll = rules_coll([make_container("web", stats={"cpu_percent": "95%"})])
        st = {"cpu_high:web": 5 * 60 - 1}
        rules, _ = A.deterministic_rules(coll, st, {})
        assert any(r["type"] == "docker_restart" and r["target"] == "web" for r in rules)
        # counter reset after firing
        assert "cpu_high:web" not in st

    def test_memory_creep_over_baseline(self, base_config):
        baseline = {"web": {"mem_percent": 30.0}}
        coll = rules_coll([make_container("web", stats={"mem_percent": "40%"})])
        rules, _ = A.deterministic_rules(coll, {}, baseline)
        # 33% creep > 20% threshold
        assert any(r["type"] == "docker_restart" and r["target"] == "web" for r in rules)

    def test_memory_within_baseline_no_action(self, base_config):
        baseline = {"web": {"mem_percent": 40.0}}
        coll = rules_coll([make_container("web", stats={"mem_percent": "45%"})])
        rules, _ = A.deterministic_rules(coll, {}, baseline)
        # 12.5% creep < 20%
        assert not any(r["type"] == "docker_restart" for r in rules)

    def test_restart_loop(self, base_config):
        coll = rules_coll([make_container("cron", restarting=True),
                           make_container("ok", restarting=False)])
        rules, warns = A.deterministic_rules(coll, {}, {})
        assert any(r["type"] == "docker_restart" and r["target"] == "cron" for r in rules)
        assert any("cron" in w and "restart loop" in w for w in warns)

    def test_gpu_high_mem_flagged(self, base_config):
        gpu = {"gpus": [{"name": "GPU0", "mem_used_mb": "9500", "mem_total_mb": "10000"}],
               "compute_processes": [{"pid": "1234", "name": "foo"}]}
        coll = rules_coll([], gpu=gpu)
        rules, warns = A.deterministic_rules(coll, {}, {})
        # 95% > 90% -> gpu_kill proposed (gating happens at Engine.dispatcher)
        assert any(r["type"] == "gpu_kill" and r["target"] == "1234" for r in rules)

    def test_gpu_under_threshold_no_action(self, base_config):
        gpu = {"gpus": [{"name": "GPU0", "mem_used_mb": "5000", "mem_total_mb": "10000"}],
               "compute_processes": []}
        coll = rules_coll([], gpu=gpu)
        rules, _ = A.deterministic_rules(coll, {}, {})
        assert not any(r["type"] == "gpu_kill" for r in rules)

    def test_disk_over_threshold_prune(self, base_config):
        coll = rules_coll([], disk="90")
        rules, warns = A.deterministic_rules(coll, {}, {})
        prune = [r for r in rules if r["type"] == "docker_prune"]
        assert prune
        # the tag the Engine's prune gate looks for
        assert prune[0]["evidence"] == "disk_threshold"
        assert any("disk" in w for w in warns)

    def test_disk_under_threshold_no_prune(self, base_config):
        coll = rules_coll([], disk="30")
        rules, _ = A.deterministic_rules(coll, {}, {})
        assert not any(r["type"] == "docker_prune" for r in rules)

    def test_netdata_alarms_become_warnings(self, base_config):
        netdata = [{"status": "CRITICAL", "name": "disk_fill_rate", "component": "disk"}]
        coll = rules_coll([], netdata=netdata)
        rules, warns = A.deterministic_rules(coll, {}, {})
        assert any("CRITICAL" in w and "disk" in w for w in warns)
        # alarms do NOT directly cause actions
        assert not any(r["type"] == "docker_restart" for r in rules)


# --------------------------------------------------------------------------- warning merge
class TestMergeWarnings:
    def test_dedupes_qwen_and_rule_warnings(self):
        m = A._merge_warnings(["a", "b"], ["b", "c"])
        assert m == ["a", "b", "c"]

    def test_empty(self):
        assert A._merge_warnings([], []) == []


# --------------------------------------------------------------------------- reasoner
class TestSanitize:
    def test_accepts_type_key(self):
        obj = {"warnings": ["w"], "actions": [{"type": "docker_restart", "target": "x", "reason": "r"}],
               "summary": "s", "confidence": 0.8}
        out = R.sanitize(obj)
        assert out["actions"][0]["type"] == "docker_restart"
        assert out["confidence"] == 0.8

    def test_accepts_action_key_alias(self):
        # qwen sometimes emits "action" instead of "type"
        obj = {"actions": [{"action": "docker_prune", "target": "x"}], "confidence": 0.9}
        out = R.sanitize(obj)
        assert out["actions"][0]["type"] == "docker_prune"

    def test_drops_unknown_verb(self):
        obj = {"actions": [{"type": "rm_rf", "target": "/"}], "confidence": 0.9}
        out = R.sanitize(obj)
        assert out["actions"] == []

    def test_clamps_confidence(self):
        assert R.sanitize({"confidence": 1.7})["confidence"] == 1.0
        assert R.sanitize({"confidence": -0.2})["confidence"] == 0.0

    def test_warnings_defaults_to_list(self):
        out = R.sanitize({"warnings": "oops", "actions": None, "summary": None, "confidence": None})
        assert out["warnings"] == []
        assert out["actions"] == []
        # null confidence must not crash (see fix in sanitize) and flattens to 0.0
        assert out["confidence"] == 0.0

    def test_sanitize_tolerates_null_confidence(self):
        out = R.sanitize({"confidence": None, "actions": []})
        assert out["confidence"] == 0.0

    def test_sanitize_tolerates_non_dict(self):
        out = R.sanitize(None)
        assert out == {"warnings": [], "summary": "", "confidence": 0.0,
                       "gpu_drift": [], "manual_stops": [], "actions": []}

    def test_sanitize_preserves_manual_stops_list(self):
        out = R.sanitize({"manual_stops": ["web", "db", ""], "confidence": 0.9})
        assert out["manual_stops"] == ["web", "db"]  # empties dropped

    def test_sanitize_preserves_valid_gpu_drift(self):
        out = R.sanitize({"gpu_drift": ["vram_drift", "stuck_process", "bogus"], "confidence": 0.9})
        assert out["gpu_drift"] == ["vram_drift", "stuck_process"]  # unknown flag dropped

    def test_sanitize_defaults_gpu_drift_empty(self):
        out = R.sanitize({"confidence": 0.5})
        assert out["gpu_drift"] == []


class TestExtractJson:
    def test_clean_json(self):
        assert R.extract_json('{"a": 1}') == {"a": 1}

    def test_fenced_json(self):
        raw = "```json\n{\"warnings\": []}\n```"
        assert R.extract_json(raw) == {"warnings": []}

    def test_strips_surrounding_text(self):
        raw = "Here is my analysis...\n{\"actions\": [{\"type\":\"notify\"}]}\nHope that helps."
        out = R.extract_json(raw)
        assert out["actions"][0]["type"] == "notify"

    def test_raises_on_no_json(self):
        with pytest.raises(ValueError):
            R.extract_json("no json here")

    def test_raises_on_invalid(self):
        with pytest.raises(ValueError):
            R.extract_json("{\"broken\": ")


class TestSummarizeCollector:
    def test_flags_anomalous_containers_only(self):
        c = {
            "host": "h", "timestamp": "t",
            "netdata": {"up": True, "alarms_active": [], "alarms_count": 0},
            "dozzle": {"up": True}, "dockpeek": {"up": True, "container_running": True},
            "docker": {"containers_count": 3, "running": 2, "restarting": [],
                       "containers": [
                           make_container("good", state="running", stats={"cpu_percent": "1%", "mem_percent": "5%"}),
                           make_container("loop", state="exited", restart_count=4),
                           make_container("hot", state="running", stats={"cpu_percent": "95%", "mem_percent": "99%"}),
                       ]},
            "gpu": {"gpus": [], "compute_processes": []},
            "vm": {"disk_used_percent": "27", "uptime_load": {}, "top_by_mem_top5": [], "syslog_error_count_2min": 0},
        }
        out = R.summarize_collector(c)
        flagged = {f["name"] for f in out["docker"]["flagged_containers"]}
        assert "loop" in flagged       # exited, restart_count 4
        assert "good" not in flagged   # healthy
        over = {f["name"] for f in out["docker"]["over_dev_containers"]}
        assert "hot" in over           # cpu 95% / mem 99% over thresholds

    def test_pct_helper(self):
        from reasoner.reasoner import pct
        assert pct("80%") == 80.0
        assert pct("n/a") is None

    def test_summarize_collector_dockhand_digest(self):
        c = {
            "host": "vm", "timestamp": "t", "netdata": {"up": True, "alarms_active": []},
            "dozzle": {"up": True}, "dockpeek": {"up": True},
            "docker": {"containers": [], "containers_count": 0, "running": 0},
            "gpu": {"gpus": [], "compute_processes": []},
            "vm": {"disk_used_percent": "27"},
            "dockhand": {
                "up": True,
                "context_nodes": {"attention": "high", "drift_summary": "1 stack drifting: yamtrack (state)"},
                "classify": {"drift_count": 1,
                             "state_drift_items": [{"stack": "yamtrack", "service": "yamtrack", "cause": "missing"}],
                             "image_drift_items": []},
                "correlate": {"restart_storms": [{"service": "web", "count": 4}], "health_flaps": []},
                "dashboard": {"orphaned_containers": ["Firefox"]},
            },
        }
        out = R.summarize_collector(c)
        dh = out["dockhand"]
        assert dh["up"] is True
        assert dh["attention"] == "high"
        assert "yamtrack" in dh["drift_summary"]
        assert dh["drift_count"] == 1
        assert dh["orphaned"] == ["Firefox"]
        # up:false propagates a minimal digest, never crashes
        out2 = R.summarize_collector({"netdata": {}, "dozzle": {}, "dockpeek": {}, "docker": {},
                                      "gpu": {}, "vm": {}, "dockhand": {"up": False}})
        assert out2["dockhand"] == {"up": False}

    def test_summarize_collector_vault_drift_counts_are_totals_not_list_lengths(self):
        """A capped sample list must never be the only number: the model read
        "4 orphaned notes" off a 4-item sample of 10, then blamed all 15 findings on orphans."""
        orphans = [{"path": f"n{i}.md", "issue": "orphan note: no inbound links"} for i in range(10)]
        c = {
            "host": "vm", "timestamp": "t", "netdata": {"up": True, "alarms_active": []},
            "dozzle": {"up": True}, "dockpeek": {"up": True},
            "docker": {"containers": [], "containers_count": 0, "running": 0},
            "gpu": {"gpus": [], "compute_processes": []},
            "vm": {"disk_used_percent": "27"},
            "vault_drift": {
                "up": True, "stale": False,
                "context_nodes": {"attention": "needs_review", "drift_count": 15,
                                  "needs_review_count": 5, "orphans": orphans,
                                  "broken_links": []},
                "classify": {"counts": {"broken_links": 0, "orphans": 10,
                                        "stale_metadata": 0, "needs_review": 5}},
            },
        }
        vd = R.summarize_collector(c)["vault_drift"]
        assert vd["findings_total"] == 15
        assert vd["counts"] == {"orphans": 10, "broken_links": 0,
                                "stale_metadata": 0, "needs_review": 5}
        assert len(vd["orphans_sample"]) == 4    # sample stays capped, and says so in its key
        assert "orphans" not in vd               # no bare list a model can mistake for a count
        # degrades honestly when the producer ships no counts block
        c["vault_drift"]["classify"] = {}
        vd2 = R.summarize_collector(c)["vault_drift"]
        assert vd2["counts"]["orphans"] == 10     # falls back to the list it has
        assert vd2["counts"]["needs_review"] == 5  # from context_nodes


# --------------------------------------------------------------------------- common
class TestCommon:
    def test_cfg_resolve_relative_and_absolute(self, tmp_path, base_config):
        base_config["paths"]["relative"] = "logs/x.json"
        base_config["paths"]["absolute"] = str(tmp_path / "abs.json")
        rel = Cfg.resolve("paths.relative")
        assert rel.name == "x.json"
        assert str(rel).endswith("OpsBrain/logs/x.json")
        abs_p = Cfg.resolve("paths.absolute")
        assert str(abs_p) == str(tmp_path / "abs.json")

    def test_write_read_json_roundtrip(self, tmp_path, base_config):
        p = tmp_path / "sub" / "doc.json"
        write_json(p, {"k": [1, 2, 3]})
        assert read_json(p) == {"k": [1, 2, 3]}
        assert read_json(tmp_path / "missing.json", "fallback") == "fallback"


# --------------------------------------------------------------------------- GPU drift (collector)
def _gpu(mem_used=500, total=16303, util=0, temp=40, power=20):
    return [{"index": 0, "name": "GPU", "mem_used_mb": mem_used, "mem_total_mb": total,
             "util_gpu_percent": util, "temp_c": temp, "power_w": power}]


def _procs(pid="123"):
    return [{"pid": str(pid), "name": "proc", "mem_mb": "100"}] if pid else []


def _drift_cfg(**over):
    base = {"vram_creep_mb": 250, "vram_max_percent": 90, "stuck_pid_cycles": 5,
            "util_threshold": 10, "power_idle_max_watts": 40, "temp_idle_max_c": 55}
    base.update(over)
    return base


class TestGpuDriftCollector:
    def test_no_drift_healthy(self, base_config):
        g = _gpu(mem_used=500, util=5, temp=40, power=15)
        flags, newb = C.evaluate_gpu_drift(g, _procs(), {}, {"gpu_drift": _drift_cfg()})
        assert flags == []
        assert newb["last_vram"] == 500

    def test_vram_drift_when_creep_exceeds(self, base_config):
        prev = {"last_vram": 500, "last_pid": "123", "last_power": 15, "last_temp": 40, "cycles_with_same_pid": 1}
        g = _gpu(mem_used=900)  # +400 > 250 creep
        flags, _ = C.evaluate_gpu_drift(g, _procs(), prev, {"gpu_drift": _drift_cfg()})
        assert "vram_drift" in flags

    def test_no_vram_drift_within_limit(self, base_config):
        prev = {"last_vram": 500, "last_pid": "123", "last_power": 15, "last_temp": 40, "cycles_with_same_pid": 1}
        g = _gpu(mem_used=600)  # +100 < 250
        flags, _ = C.evaluate_gpu_drift(g, _procs(), prev, {"gpu_drift": _drift_cfg()})
        assert "vram_drift" not in flags

    def test_vram_overload_over_90pct(self, base_config):
        g = _gpu(mem_used=16000, total=16303)  # 98%
        flags, _ = C.evaluate_gpu_drift(g, _procs(), {}, {"gpu_drift": _drift_cfg()})
        assert "vram_overload" in flags

    def test_stuck_process_after_cycles_and_busy(self, base_config):
        prev = {"last_vram": 500, "last_pid": "123", "last_power": 15, "last_temp": 40, "cycles_with_same_pid": 4}
        g = _gpu(util=90)
        flags, newb = C.evaluate_gpu_drift(g, _procs("123"), prev, {"gpu_drift": _drift_cfg()})
        assert "stuck_process" in flags
        assert newb["cycles_with_same_pid"] == 5

    def test_stuck_process_gate_idle_util(self, base_config):
        # same pid many cycles but util idle (2 < 10) -> NOT stuck
        prev = {"last_vram": 500, "last_pid": "123", "last_power": 15, "last_temp": 40, "cycles_with_same_pid": 10}
        g = _gpu(util=2)
        flags, _ = C.evaluate_gpu_drift(g, _procs("123"), prev, {"gpu_drift": _drift_cfg()})
        assert "stuck_process" not in flags

    def test_ollama_llama_server_never_stuck(self, base_config):
        # ollama's llama-server is a PERMANENT GPU resident: same pid forever with
        # busy util — must NEVER be flagged stuck_process or counted in cycles.
        procs = [{"pid": "999", "name": "/usr/lib/ollama/llama-server", "mem_mb": "14000"}]
        prev = {"last_vram": 14000, "last_pid": "999", "last_power": 20, "last_temp": 40, "cycles_with_same_pid": 20}
        g = _gpu(mem_used=14000, util=90)
        flags, newb = C.evaluate_gpu_drift(g, procs, prev, {"gpu_drift": _drift_cfg()})
        assert "stuck_process" not in flags
        assert newb["cycles_with_same_pid"] == 0   # ollama pid never counted
        assert newb["last_pid"] == "0"             # nothing trackable on the GPU

    def test_stuck_tracks_real_pid_alongside_ollama(self, base_config):
        # a genuine stuck job sitting next to ollama is still tracked + flagged
        procs = [
            {"pid": "999", "name": "/usr/lib/ollama/llama-server", "mem_mb": "14000"},
            {"pid": "777", "name": "ffmpeg", "mem_mb": "300"},
        ]
        prev = {"last_vram": 14000, "last_pid": "777", "last_power": 20, "last_temp": 40, "cycles_with_same_pid": 4}
        g = _gpu(mem_used=14100, util=90)
        flags, newb = C.evaluate_gpu_drift(g, procs, prev, {"gpu_drift": _drift_cfg()})
        assert "stuck_process" in flags
        assert newb["last_pid"] == "777"
        assert newb["cycles_with_same_pid"] == 5

    def test_power_drift_when_idle_but_high_power(self, base_config):
        g = _gpu(util=2, power=150)  # idle util, high draw
        flags, _ = C.evaluate_gpu_drift(g, _procs(), {}, {"gpu_drift": _drift_cfg()})
        assert "power_drift" in flags

    def test_temp_drift_when_idle_but_hot(self, base_config):
        g = _gpu(util=2, temp=80)  # idle util, hot
        flags, _ = C.evaluate_gpu_drift(g, _procs(), {}, {"gpu_drift": _drift_cfg()})
        assert "temp_drift" in flags

    def test_resident_container_pid_never_stuck(self, base_config):
        # docling-serve: a model server holding VRAM, idle at 0% util, same pid for
        # 62 cycles. nvidia-smi names it after the interpreter, so the exclusion is
        # by container pid -> never flagged, never counted.
        procs = [{"pid": "699476", "name": "/opt/app-root/bin/python3", "mem_mb": "1182"}]
        prev = {"last_vram": 1208, "last_pid": "699476", "last_power": 10.75,
                "last_temp": 40, "cycles_with_same_pid": 62}
        g = _gpu(mem_used=1208, util=0, temp=40, power=11)
        flags, newb = C.evaluate_gpu_drift(g, procs, prev, {"gpu_drift": _drift_cfg()},
                                           resident_pids={"699476"})
        assert "stuck_process" not in flags
        assert newb["last_pid"] == "0"
        assert newb["cycles_with_same_pid"] == 0

    def test_resident_container_still_flagged_when_busy(self, base_config):
        # ...and the exclusion is per-PID, not a blanket "ignore everything": an
        # unrelated busy pid is still tracked while a resident holds the card.
        procs = [{"pid": "699476", "name": "/opt/app-root/bin/python3", "mem_mb": "1182"},
                 {"pid": "777", "name": "ffmpeg", "mem_mb": "300"}]
        prev = {"last_vram": 1208, "last_pid": "777", "last_power": 20,
                "last_temp": 40, "cycles_with_same_pid": 4}
        g = _gpu(mem_used=1300, util=90, temp=60, power=200)
        flags, newb = C.evaluate_gpu_drift(g, procs, prev, {"gpu_drift": _drift_cfg()},
                                           resident_pids={"699476"})
        assert "stuck_process" in flags
        assert newb["last_pid"] == "777"

    def test_resident_container_pids_from_docker(self, base_config, monkeypatch):
        base_config["gpu_drift"]["resident_containers"] = ["docling-serve", "gone"]
        out = "/docling-serve|699476\n/gone|0\n"
        monkeypatch.setattr(C.subprocess, "run",
                            lambda *a, **k: type("R", (), {"stdout": out})())
        assert C.resident_container_pids(None) == {"699476"}
        base_config["gpu_drift"]["resident_containers"] = []
        assert C.resident_container_pids(None) == set()


# ------------------------------------------------------------------ GPU drift (two cards)
def _cards(*specs):
    """Build the GPU list collect_gpu would emit: (used, total, util, temp, power, name, uuid)."""
    out = []
    for i, s in enumerate(specs):
        used, total, util, temp, power, name, uuid = (list(s) + [None] * 7)[:7]
        out.append({"index": i, "name": name or "GPU%d" % i,
                    "uuid": uuid if uuid is not None else "GPU-uuid-%d" % i,
                    "mem_used_mb": used, "mem_total_mb": total,
                    "util_gpu_percent": util, "temp_c": temp, "power_w": power})
    return out


class TestGpuDriftMultiGpu:
    """dockerVM has two cards (5070 Ti 16303 MiB + 3060 12288 MiB). Before this, only
    index 0 was evaluated, so the second card could sit at 100% for hours unseen."""

    def test_second_gpu_gets_its_own_baseline(self, base_config):
        gpus = _cards((500, 16303, 5, 40, 15, "GPU0", "GPU-aaa"),
                      (300, 12288, 5, 40, 10, "GPU1", "GPU-bbb"))
        flags, newb = C.evaluate_gpu_drift(gpus, _procs(), {}, {"gpu_drift": _drift_cfg()})
        assert flags == []
        assert set(newb["per_gpu"]) == {"0", "1"}
        assert newb["per_gpu"]["0"]["last_vram"] == 500
        assert newb["per_gpu"]["1"]["last_vram"] == 300
        assert newb["per_gpu"]["1"]["gpu_name"] == "GPU1"
        # top level still describes GPU 0, unchanged shape
        assert newb["last_vram"] == 500 and newb["gpu_name"] == "GPU0"

    def test_second_gpu_flags_are_suffixed(self, base_config):
        gpus = _cards((500, 16303, 5, 40, 15, "GPU0", "GPU-aaa"),
                      (12000, 12288, 5, 40, 10, "GPU1", "GPU-bbb"))   # 97% of the 3060
        flags, _ = C.evaluate_gpu_drift(gpus, _procs(), {}, {"gpu_drift": _drift_cfg()})
        assert "vram_overload:gpu1" in flags
        assert "vram_overload" not in flags      # primary stays clean
        assert "vram_overload:gpu0" not in flags

    def test_primary_flag_stays_bare_with_two_cards(self, base_config):
        gpus = _cards((16000, 16303, 5, 40, 15, "GPU0", "GPU-aaa"),
                      (300, 12288, 5, 40, 10, "GPU1", "GPU-bbb"))
        flags, _ = C.evaluate_gpu_drift(gpus, _procs(), {}, {"gpu_drift": _drift_cfg()})
        assert "vram_overload" in flags
        assert not [f for f in flags if ":" in f]

    def test_per_gpu_baseline_survives_second_cycle(self, base_config):
        gpus = _cards((500, 16303, 5, 40, 15, "GPU0", "GPU-aaa"),
                      (1000, 12288, 5, 40, 10, "GPU1", "GPU-bbb"))
        _, b1 = C.evaluate_gpu_drift(gpus, _procs(), {}, {"gpu_drift": _drift_cfg()})
        gpus2 = _cards((500, 16303, 5, 40, 15, "GPU0", "GPU-aaa"),
                       (1000 + 400, 12288, 5, 40, 10, "GPU1", "GPU-bbb"))  # +400 > creep
        flags, b2 = C.evaluate_gpu_drift(gpus2, _procs(), b1, {"gpu_drift": _drift_cfg()})
        assert "vram_drift:gpu1" in flags
        assert "vram_drift" not in flags
        assert b2["per_gpu"]["1"]["last_vram"] == 1400
        assert b2["per_gpu"]["0"]["last_vram"] == 500

    def test_process_attributed_by_gpu_uuid(self, base_config):
        # a busy foreign process living on the SECOND card must not be tracked as the
        # primary card's pid (and vice versa).
        gpus = _cards((500, 16303, 5, 40, 15, "GPU0", "GPU-aaa"),
                      (9000, 12288, 95, 60, 150, "GPU1", "GPU-bbb"))
        procs = [{"pid": "777", "name": "ffmpeg", "mem_mb": "8000", "gpu_uuid": "GPU-bbb"}]
        prev = {"per_gpu": {"0": {"last_vram": 500, "last_pid": "0", "cycles_with_same_pid": 0},
                            "1": {"last_vram": 9000, "last_pid": "777", "last_power": 150,
                                  "last_temp": 60, "cycles_with_same_pid": 4}}}
        flags, newb = C.evaluate_gpu_drift(gpus, procs, prev, {"gpu_drift": _drift_cfg()})
        assert newb["per_gpu"]["0"]["last_pid"] == "0"      # not attributed to GPU0
        assert newb["per_gpu"]["1"]["last_pid"] == "777"
        assert newb["per_gpu"]["1"]["cycles_with_same_pid"] == 5
        assert "stuck_process:gpu1" in flags

    def test_no_gpu_uuid_rows_still_work(self, base_config):
        # collect_gpu on an older nvidia-smi (no gpu_uuid column) must behave as before.
        gpus = _cards((500, 16303, 5, 40, 15, "GPU0", ""),
                      (300, 12288, 5, 40, 10, "GPU1", ""))
        procs = [{"pid": "777", "name": "ffmpeg", "mem_mb": "300"}]
        flags, newb = C.evaluate_gpu_drift(gpus, procs, {}, {"gpu_drift": _drift_cfg()})
        assert newb["last_pid"] == "777"
        assert set(newb["per_gpu"]) == {"0", "1"}


# --------------------------------------------------------------------------- GPU drift (actions)
def _drift_coll(flags=None, gpu=None, procs=None):
    return {"gpu": {"drift_flags": flags or [], "gpus": gpu or _gpu(), "compute_processes": procs or _procs()},
            "timestamp": "t"}


class TestGpuDriftActions:
    def test_no_flags_noop(self, base_config):
        e = A.Engine(True)
        events, rem = A.gpu_drift_actions(_drift_coll(), {"gpu_drift": []}, 0.9, e, {})
        assert events == [] and rem == []

    def test_stuck_highconf_dispatches_kill(self, base_config):
        e = A.Engine(False)  # not dry-run
        qwen = {"gpu_drift": ["stuck_process"]}
        coll = _drift_coll(flags=["stuck_process"])
        coll["gpu"]["baseline"] = {"last_pid": "123"}  # tracked stuck pid == procs[0].pid
        events, rem = A.gpu_drift_actions(coll, qwen, 0.9, e, {})
        kill = [r for r in rem if isinstance(r, dict) and r.get("verb") == "gpu_kill"]
        assert kill and kill[0].get("target") == "123"
        assert e.executed  # gpu_kill executed (allow_gpu_kill true, live, run() stubbed)

    def test_stuck_never_kills_ollama(self, base_config):
        # collector shows ollama's llama-server as the tracked process -> must NOT kill
        from hermes_actions.actions import _killable_stuck_pid
        procs = [{"pid": "999", "name": "/usr/lib/ollama/llama-server", "mem_mb": "14000"}]
        assert _killable_stuck_pid(procs, "999") is None
        # even with high confidence + live engine, no gpu_kill is dispatched
        e = A.Engine(False)
        coll = _drift_coll(flags=["stuck_process"], gpu=_gpu(), procs=procs)
        # baseline.last_pid must equal the ollama pid so it's the tracked stuck pid
        coll["gpu"]["baseline"] = {"last_pid": "999"}
        events, rem = A.gpu_drift_actions(coll, {"gpu_drift": ["stuck_process"]}, 0.95, e, {})
        assert not any(r.get("verb") == "gpu_kill" for r in e.executed)
        assert not any(isinstance(r, dict) and r.get("verb") == "gpu_kill" for r in rem)

    def test_stuck_ollama_notify_spam_suppressed(self, base_config):
        # a stale collector that still lists stuck_process for ollama's llama-server
        # must NOT notify, must NOT record a drift event, must NOT accumulate its
        # pid in gpu_stuck_pids state (this was the constant false-positive loop).
        procs = [{"pid": "999", "name": "/usr/lib/ollama/llama-server", "mem_mb": "14000"}]
        coll = _drift_coll(flags=["stuck_process"], gpu=_gpu(), procs=procs)
        # post-fix collector baseline: ollama excluded -> last_pid "0"
        coll["gpu"]["baseline"] = {"last_pid": "0"}
        st = {"gpu_stuck_pids": ["976644"]}
        e = A.Engine(False)
        events, rem = A.gpu_drift_actions(coll, {"gpu_drift": ["stuck_process"]}, 0.95, e, {})
        assert events == []                      # flag dropped, nothing logged
        assert rem == []                         # no notify-only remediation either
        assert st["gpu_stuck_pids"] == ["976644"]  # stale pid NOT appended/replaced
        # and the tracked-pid path (last_pid still naming the llama-server) is
        # suppressed too, instead of falling into the notify-only branch
        coll2 = _drift_coll(flags=["stuck_process"], gpu=_gpu(), procs=procs)
        coll2["gpu"]["baseline"] = {"last_pid": "999"}
        events2, rem2 = A.gpu_drift_actions(coll2, {"gpu_drift": ["stuck_process"]}, 0.95, e, {})
        assert events2 == [] and rem2 == []

    def test_stuck_kill_requires_baseline_match(self, base_config):
        # baseline.last_pid differs from the only current process -> no kill
        from hermes_actions.actions import _killable_stuck_pid
        procs = [{"pid": "999", "name": "some-app", "mem_mb": "10"}]
        assert _killable_stuck_pid(procs, "111") is None  # tracked pid gone
        e = A.Engine(False)
        coll = _drift_coll(flags=["stuck_process"], gpu=_gpu(), procs=procs)
        coll["gpu"]["baseline"] = {"last_pid": "111"}
        events, rem = A.gpu_drift_actions(coll, {"gpu_drift": ["stuck_process"]}, 0.95, e, {})
        assert not any(r.get("verb") == "gpu_kill" for r in e.executed)

    def test_stuck_no_none_pid_string(self, base_config):
        # procs entry without a pid key must not yield the string "None"
        procs = [{"name": "x", "mem_mb": "5"}]
        e = A.Engine(False)
        coll = _drift_coll(flags=["stuck_process"], gpu=_gpu(), procs=procs)
        events, rem = A.gpu_drift_actions(coll, {"gpu_drift": ["stuck_process"]}, 0.95, e, {})
        assert not any(r.get("verb") == "gpu_kill" for r in e.executed)

    def test_stuck_lowconf_notify_only(self, base_config):
        base_config["actions"]["qwen_confidence_floor"] = 0.6
        e = A.Engine(False)
        qwen = {"gpu_drift": ["stuck_process"], "confidence": 0.7}
        events, rem = A.gpu_drift_actions(_drift_coll(), qwen, 0.7, e, {})
        # conf 0.7 <= 0.8 -> NO kill dispatched
        assert not any(isinstance(r, dict) and r.get("verb") == "gpu_kill" for r in rem)
        assert not any(r.get("verb") == "gpu_kill" for r in e.executed)

    def test_vram_overload_notify_only(self, base_config):
        e = A.Engine(False)
        qwen = {"gpu_drift": ["vram_overload"]}
        events, rem = A.gpu_drift_actions(_drift_coll(), qwen, 0.3, e, {})
        assert not any(r.get("verb") == "gpu_kill" for r in e.executed)
        # pure overload must not attempt a kill, only notify
        assert not any(isinstance(r, dict) and r.get("verb") == "gpu_kill" for r in rem)

    def test_flag_union_of_qwen_and_deterministic(self, base_config):
        # qwen silent, collector deterministic says vram_drift -> handled
        e = A.Engine(False)
        coll = _drift_coll(flags=["vram_drift"])
        events, rem = A.gpu_drift_actions(coll, {"gpu_drift": []}, 0.9, e, {})
        assert events and "vram_drift" in events[0]["flags"]

    # ---- LLM-only NOTIFY-ONLY flags (2026-10-27 Telegram spam) ----
    def test_qwen_only_notify_flags_are_dropped(self, base_config):
        """The 7B asserted drift flags from the digest's numbers with thresholds it
        invented ("8.93 W exceeds the idle max of 8.5 W" against a 40 W rule); every one
        became a critical alert + a drift event. A flag the deterministic detector did
        not raise must not notify and must not be recorded."""
        sent = []
        orig = A.notify
        A.notify = lambda m, c=None: sent.append((m, c))
        try:
            e = A.Engine(False)
            coll = _drift_coll(flags=[], gpu=_gpu(mem_used=842, util=0, temp=29, power=9))
            events, rem = A.gpu_drift_actions(
                coll, {"gpu_drift": ["vram_drift", "power_drift", "temp_drift", "vram_overload"]},
                0.0, e, {})
        finally:
            A.notify = orig
        assert events == [] and rem == []
        assert sent == []

    def test_qwen_flag_cannot_widen_a_corroborated_one(self, base_config):
        # collector flagged power_drift; the model adds three more -> only the real one
        # is notified, and the event logs only the corroborated flag set.
        sent = []
        orig = A.notify
        A.notify = lambda m, c=None: sent.append((m, c))
        try:
            e = A.Engine(False)
            coll = _drift_coll(flags=["power_drift"], gpu=_gpu(mem_used=842, util=0, temp=29, power=9))
            events, rem = A.gpu_drift_actions(
                coll, {"gpu_drift": ["vram_drift", "temp_drift", "vram_overload"]}, 0.0, e, {})
        finally:
            A.notify = orig
        assert len(events) == 1 and events[0]["flags"] == ["power_drift"]
        msgs = [m for m, _ in sent]
        assert msgs == ["GPU drift flag: power_drift (9 W while util 0%)"]  # measurement, not a bare word

    def test_flag_measure_reports_the_move(self, base_config):
        # a bare flag name is not actionable: vram_drift must say FROM WHAT.
        coll = _drift_coll(flags=["vram_drift"], gpu=_gpu(mem_used=9517, util=0, temp=37, power=11))
        coll["gpu"]["baseline_prev"] = {"last_vram": 842}
        assert A._flag_measure(coll, "vram_drift") == "vram 9517 MB (was 842, +8675)"
        # no previous baseline (first cycle, or a reset) -> current value only, no crash
        assert A._flag_measure(coll, "vram_drift").startswith("vram 9517")
        coll["gpu"].pop("baseline_prev")
        assert A._flag_measure(coll, "vram_drift") == "vram 9517 MB"
        assert A._flag_measure(coll, "temp_drift") == "37 C while util 0%"

    # ---- the LLM-only `stuck_process` incident (2026-10-14): docling-serve ----
    def _resident_coll(self, flags=None):
        """Live shape that produced the false alarm: a resident model server holding
        1.2 GB, 0% util, same pid for 62 cycles, NO deterministic flag."""
        coll = _drift_coll(flags=flags or [],
                           gpu=_gpu(mem_used=1208, util=0, temp=40, power=11),
                           procs=[{"pid": "699476", "name": "/opt/app-root/bin/python3",
                                   "mem_mb": "1182"}])
        coll["gpu"]["baseline"] = {"last_pid": "699476", "cycles_with_same_pid": 62}
        coll["gpu"]["resident_pids"] = ["699476"]
        return coll

    def test_qwen_only_stuck_process_is_dropped(self, base_config):
        # Qwen asserts stuck_process off the cycle count alone while the collector
        # (the rule's authority) flags nothing: no notify, no event, no state.
        e = A.Engine(False)
        st = {"gpu_stuck_pids": ["111"]}
        sent = []
        import hermes_actions.actions as _A
        orig = _A.notify
        _A.notify = lambda m, c=None: sent.append((m, c))
        try:
            events, rem = A.gpu_drift_actions(self._resident_coll(), {"gpu_drift": ["stuck_process"]},
                                              0.85, e, st)
        finally:
            _A.notify = orig
        assert events == [] and rem == []
        assert sent == []
        assert st["gpu_stuck_pids"] == ["111"]   # pid not accumulated
        assert not any(r.get("verb") == "gpu_kill" for r in e.executed + e.blocked)

    def test_engine_blocks_llm_only_gpu_kill(self, base_config):
        # Qwen's OWN action list proposes `gpu_kill` directly (a second, separate
        # dispatch path) -> the Engine's evidence gate must block it.
        e = A.Engine(False, gpu_kill_corroborated=False)
        rec = e.dispatch("gpu_kill", "699476",
                         "Process has been running for 62 cycles with 0% GPU utilization, "
                         "indicating potential stuck state")
        assert rec["state"] == "blocked"
        assert rec["reason"] == "blocked_no_stuck_evidence"
        assert not e.executed
        # ...and with corroborating evidence the same call is allowed through the gate
        e2 = A.Engine(False, gpu_kill_corroborated=True)
        assert e2.dispatch("gpu_kill", "699476", "stuck")["state"] == "executed"

    def test_resident_pid_not_killed(self, base_config):
        # Even WITH the deterministic flag (e.g. a long batch keeps util up for two
        # cycles), a configured resident is never the kill target.
        from hermes_actions.actions import _killable_stuck_pid
        procs = [{"pid": "699476", "name": "/opt/app-root/bin/python3", "mem_mb": "1182"}]
        assert _killable_stuck_pid(procs, "699476", {"699476"}) is None
        e = A.Engine(False)
        coll = self._resident_coll(flags=["stuck_process"])
        events, rem = A.gpu_drift_actions(coll, {"gpu_drift": ["stuck_process"]}, 0.95, e, {})
        assert events == [] and rem == []
        assert not any(r.get("verb") == "gpu_kill" for r in e.executed + e.blocked)

    def test_blocked_kill_is_not_announced_as_a_kill(self, base_config):
        # allow_gpu_kill false + genuine evidence: the notification must report the
        # engine's refusal, not claim a kill that never happened.
        base_config["actions"]["allow_gpu_kill"] = False
        e = A.Engine(False)
        coll = _drift_coll(flags=["stuck_process"],
                           gpu=_gpu(mem_used=9000, util=95),
                           procs=[{"pid": "777", "name": "ffmpeg", "mem_mb": "300"}])
        coll["gpu"]["baseline"] = {"last_pid": "777", "cycles_with_same_pid": 4}
        sent = []
        orig = A.notify
        A.notify = lambda m, c=None: sent.append((m, c))
        try:
            events, rem = A.gpu_drift_actions(coll, {"gpu_drift": []}, 0.95, e, {})
        finally:
            A.notify = orig
        assert any(r.get("state") == "blocked" for r in rem)
        msgs = [m for m, _ in sent]
        assert msgs and "NOT applied" in msgs[0] and "killed pid" not in msgs[0]
        assert "gpu kill disabled" in msgs[0]


class TestPruneEvidenceGate:
    """`docker_prune` ignores its target and runs `docker system prune -af` on the whole
    host. 2026-10-27: the LLM read "Dockhand orphan: clamav not in any stack" and proposed
    `docker_prune`/`clamav` at conf 0.95, and the engine pruned every unused image + the
    build cache. Only the deterministic disk rule may trigger it."""

    def test_llm_only_prune_is_blocked(self, base_config):
        base_config["actions"]["allow_prune"] = True      # even with prune enabled
        e = A.Engine(False, prune_corroborated=False)
        rec = e.dispatch("docker_prune", "clamav", "Orphaned container, no active services")
        assert rec["state"] == "blocked"
        assert rec["reason"] == "blocked_no_prune_evidence"
        assert not e.executed

    def test_disk_rule_evidence_allows_prune(self, base_config):
        base_config["actions"]["allow_prune"] = True
        e = A.Engine(False, prune_corroborated=True)
        assert e.dispatch("docker_prune", "", "disk 92% > 85%")["state"] == "executed"

    def test_unsupplied_gate_stays_permissive(self, base_config):
        # a directly constructed Engine (unit tests, ad-hoc runs) is not gated; main()
        # always supplies the value, which is what protects the live pipeline
        base_config["actions"]["allow_prune"] = True
        e = A.Engine(False)
        assert e.dispatch("docker_prune", "", "disk high")["state"] == "executed"

    def test_allow_prune_false_is_the_brake(self, base_config):
        base_config["actions"]["allow_prune"] = False
        e = A.Engine(False, prune_corroborated=True)      # even with disk evidence
        rec = e.dispatch("docker_prune", "", "disk 92% > 85%")
        assert rec["state"] == "blocked" and rec["detail"] == "prune disabled"


class TestOllamaGuard:
    def test_never_restarts_ollama(self, base_config):
        base_config["actions"]["allow_restart_containers"] = ["ollama"]  # even if allow-listed
        e = A.Engine(False)
        rec = e.dispatch("docker_restart", "ollama", "x")
        assert rec["state"] == "blocked"
        assert not e.executed

    def test_allowlisted_other_container_ok(self, base_config):
        e = A.Engine(False)
        rec = e.dispatch("docker_restart", "homepage", "x")
        assert rec["state"] in ("executed",)  # dry_run False, allow-listed


class TestStormGuard:
    def test_never_restarts_container_in_storm(self, base_config):
        # Firefox was allow-listed AND storming: qwen's "restart to stabilize"
        # proposal executed every cycle, which produced more restarts and
        # re-armed the storm detector — an autonomous restart loop. A container
        # already flagged in a dockhand restart storm must be left alone.
        base_config["actions"]["allow_restart_containers"] = ["firefox"]
        e = A.Engine(False, storming=["Firefox"])   # service name case differs
        rec = e.dispatch("docker_restart", "firefox", "4 restarts in 30m")
        assert rec["state"] == "blocked"
        assert rec["reason"] == "blocked_restart_storm"
        assert not e.executed

    def test_storm_guard_leaves_other_containers_alone(self, base_config):
        base_config["actions"]["allow_restart_containers"] = ["homepage", "firefox"]
        e = A.Engine(False, storming=["firefox"])
        rec = e.dispatch("docker_restart", "homepage", "memory creep")
        assert rec["state"] == "executed"

    def test_storm_guard_no_storming_default(self, base_config):
        e = A.Engine(False)   # no storm context -> normal gates apply
        assert e.storming == set()


# --------------------------------------------------------------------------- source collectors (dozzle / dockpeek)
class TestSourceCollectors:
    """Probe logic for the log-viewer / dashboard sources. Network is stubbed:
    the collector must stay truthful about up/down and survive version drift."""

    def test_dozzle_v10_version_fallback(self, base_config, monkeypatch):
        # dozzle v10 removed /api/config -> must fall back to /api/version
        # (which answers "<pre>v10.7.4</pre>") and report up.
        def fake_get(url, timeout=10, max_bytes=200000):
            if url.endswith("/api/config"):
                return {"ok": False, "err": "HTTP 404", "code": 404}
            return {"ok": True, "text": "<pre>v10.7.4</pre>"}
        monkeypatch.setattr(C, "http_get", fake_get)
        out = C.collect_dozzle(base_config)
        assert out["up"] is True
        assert out["version"] == "10.7.4"

    def test_dozzle_legacy_config_probe(self, base_config, monkeypatch):
        # older dozzle still answers /api/config with name/version/features
        def fake_get(url, timeout=10, max_bytes=200000):
            return {"ok": True, "json": {"name": "dozzle", "version": "v7",
                                         "features": {"auth": True}}}
        monkeypatch.setattr(C, "http_get", fake_get)
        out = C.collect_dozzle(base_config)
        assert out["up"] is True and out["version"] == "v7" and out["auth"] is True

    def test_dozzle_auth_gated_401_is_up(self, base_config, monkeypatch):
        # dozzle with its own login answers 401 on /api/version (and 404s /api/config);
        # that is a live server, not a down service.
        def fake_get(url, timeout=10, max_bytes=200000):
            if url.endswith("/api/config"):
                return {"ok": False, "err": "HTTP 404", "code": 404}
            return {"ok": False, "err": "HTTP 401", "code": 401}
        monkeypatch.setattr(C, "http_get", fake_get)
        out = C.collect_dozzle(base_config)
        assert out["up"] is True and out["auth"] is True

    def test_dozzle_down_when_both_routes_fail(self, base_config, monkeypatch):
        monkeypatch.setattr(C, "http_get", lambda *a, **k: {"ok": False, "err": "conn refused"})
        out = C.collect_dozzle(base_config)
        assert out["up"] is False and "conn refused" in out["err"]

    def test_dockpeek_health_probe(self, base_config, monkeypatch):
        # dockpeek has no docker-API proxy: /health is the liveness route
        def fake_get(url, timeout=10, max_bytes=200000):
            assert url.endswith("/health")
            return {"ok": True, "json": {"status": "ok", "version": "1.7.2"}}
        monkeypatch.setattr(C, "http_get", fake_get)
        monkeypatch.setattr(C, "run", lambda *a, **k: {"ok": True, "rc": 0, "out": "true\n", "err": ""})
        out = C.collect_dockpeek(base_config)
        assert out["up"] is True and out["api_http_ok"] is True
        assert out["container_running"] is True

    def test_dockpeek_down(self, base_config, monkeypatch):
        monkeypatch.setattr(C, "http_get", lambda *a, **k: {"ok": False, "err": "HTTP 500"})
        out = C.collect_dockpeek(base_config)
        assert out["up"] is False and out["api_http_ok"] is False


# --------------------------------------------------------------------------- Dockhand drift actions
class TestDockhandDriftActions:
    def _dh_coll(self, drift=True, storms=0, flaps=0, orphans=0, up=True):
        if not up:
            return {"dockhand": {"up": False}}
        return {"dockhand": {
            "up": True,
            "classify": {
                "drift_count": 2 if drift else 0,
                "state_drift_items": [{"stack": "yamtrack", "service": "yamtrack",
                                       "cause": "missing container"}],
                "image_drift_items": [{"stack": "immich", "service": "server",
                                       "cause": "image mismatch old vs new"}],
                "dependency_drift_items": [],
                "health_drift_items": [],
            },
            "correlate": {
                "restart_storms": [{"service": "web", "count": 4, "window_min": 30}]
                                   if storms else [],
                "health_flaps": [{"service": "db", "toggle_count": 3}] if flaps else [],
            },
            "dashboard": {
                "stack_drift": ["yamtrack", "immich"],
                "orphaned_containers": ["Firefox"] if orphans else [],
            },
        }}

    def test_notify_only_when_drift(self, base_config):
        e = A.Engine(True)  # dry run (still notifies)
        recs = A.dockhand_drift_actions(self._dh_coll(), e)
        # drift always yields a notify record, never a docker_restart
        assert recs
        assert all(r["verb"] == "notify_dockhand_drift" for r in recs)
        assert all(r["state"] == "notified" for r in recs)
        assert "Dockhand drift" in str(recs[0].get("reason"))

    def test_noop_when_dockhand_down(self, base_config):
        e = A.Engine(True)
        assert A.dockhand_drift_actions(self._dh_coll(up=False), e) == []

    def test_noop_when_no_drift(self, base_config):
        e = A.Engine(True)
        assert A.dockhand_drift_actions(self._dh_coll(drift=False), e) == []

    def test_storms_flaps_orphans_notify(self, base_config):
        e = A.Engine(True)
        recs = A.dockhand_drift_actions(
            self._dh_coll(storms=True, flaps=True, orphans=True), e)
        msgs = [str(r.get("reason")) for r in recs]
        assert any("storm" in m for m in msgs)
        assert any("flap" in m for m in msgs)
        assert any("orphan" in m for m in msgs)

    def test_quiet_archive_reports_historical_and_never_a_storm(self, base_config):
        # 2026-11-23: a window frozen on the newest archived event reported a dead
        # throwaway container as a live storm for 13 hourly cycles. A quiet archive
        # must be reported AS stale -- never dressed up as a current storm.
        coll = self._dh_coll(storms=False, drift=False)
        coll["dockhand"]["correlate"]["event_archive"] = {
            "quiet": True, "age_hours": 13.1,
            "newest_event_at": "2026-11-23T01:31:13Z",
            "suppressed_storms": [{"service": "redirprobe", "count": 8}],
        }
        e = A.Engine(True)
        recs = A.dockhand_drift_actions(coll, e)
        assert len(recs) == 1
        msg = str(recs[0].get("reason"))
        assert "event archive quiet 13.1h" in msg
        assert "historical, not current" in msg
        assert "redirprobe (8)" in msg
        assert "restart storm" not in msg.lower()

    def test_no_archive_notice_while_the_archive_is_live(self, base_config):
        coll = self._dh_coll(storms=False, drift=False)
        coll["dockhand"]["correlate"]["event_archive"] = {
            "quiet": False, "age_hours": 0.1, "newest_event_at": "2026-11-23T14:38:48Z",
            "suppressed_storms": [],
        }
        assert A.dockhand_drift_actions(coll, A.Engine(True)) == []

    def test_engine_accepts_dockhand_verb(self, base_config):
        # notify_dockhand_drift is a registered notify-only verb, not "unknown"
        e = A.Engine(True)
        e.dispatch("notify_dockhand_drift", "web", "storm")
        assert e.executed and e.blocked == []

# ------------------------------------------------ the prompt's hard rules (regression guards)
class TestPromptContract:
    """`reasoner/prompt.txt` carries rules the code now depends on. Each one was learned from a
    live incident, and a prompt rewrite that drops one silently re-opens it."""

    def _prompt(self):
        from pathlib import Path
        return (Path(__file__).resolve().parent.parent / "reasoner" / "prompt.txt").read_text()

    def test_confidence_is_defined_not_shown_as_an_answer(self):
        # the template's literal `"confidence": 0.0` was copied into every decision for ten
        # days, so every cycle sat below the floor and the LLM half was inert
        p = self._prompt()
        assert '"confidence": 0.0' not in p
        assert "`confidence` is YOUR OWN certainty" in p

    def test_gpu_drift_must_copy_the_detectors_flags(self):
        p = self._prompt()
        assert "GPU DRIFT IS ALREADY DECIDED" in p
        assert "must be a COPY of it" in p

    def test_pruning_is_never_the_models_call(self):
        # the 2026-10-27 13:55 cycle: an orphan notice -> docker_prune at conf 0.95 ->
        # `docker system prune -af` on the whole host
        p = self._prompt()
        assert "PRUNING IS NEVER YOUR CALL" in p
        assert "NEVER propose `docker_prune`" in p

    def test_stale_model_identity_is_not_hardcoded(self):
        assert "Qwen 3:14B" not in self._prompt()


# ------------------------------------------------ LLM notices the deterministic rules own
class TestOrphanNoticeGate:
    """`dockhand_drift_actions` already dispatches `notify_dockhand_drift` for every orphan,
    every cycle. The model re-reporting one just doubles the ticker (2 of 3 runs still did it
    after the prompt forbade the prune)."""

    def _coll(self, orphaned=("clamav",)):
        coll = rules_coll([make_container("clamav"), make_container("immich_server")])
        coll["dockhand"] = {"dashboard": {"orphaned_containers": list(orphaned)}}
        return coll

    def test_orphan_notice_is_dropped(self, base_config):
        for msg in ("Orphaned containers detected: clamav",
                    "Orphaned containers: clamav",
                    "clamav is an unused container"):
            action = {"type": "notify", "target": msg, "reason": "orphan"}
            kept, dropped = A.filter_llm_notices([action], self._coll(), set())
            assert dropped == [action] and kept == [], msg

    def test_notice_about_an_orphan_for_another_reason_is_kept(self, base_config):
        # naming clamav is not enough: the claim must BE the orphan claim
        action = {"type": "notify", "target": "clamav restarts every 30s", "reason": "loop"}
        kept, dropped = A.filter_llm_notices([action], self._coll(), set())
        assert kept == [action] and dropped == []

    def test_notice_about_a_non_orphan_container_is_kept(self, base_config):
        action = {"type": "notify", "target": "immich_server is orphaned", "reason": "x"}
        kept, dropped = A.filter_llm_notices([action], self._coll(), set())
        assert kept == [action] and dropped == []

    def test_no_dockhand_block_is_safe(self, base_config):
        coll = rules_coll([make_container("clamav")])
        action = {"type": "notify", "target": "Orphaned container: clamav", "reason": "x"}
        kept, dropped = A.filter_llm_notices([action], coll, set())
        assert kept == [action] and dropped == []


# ------------------------------------------------ LLM container-CPU notices need evidence
class TestContainerCpuNoticeGate:
    """The 2026-10-14 ollama notice: one instantaneous `docker stats` sample of a 20-45 s
    inference burst was reported as "consuming excessive CPU resources (634.28%) and may
    require optimization or scaling". The sustained-CPU rule never fired, so the claim
    has no deterministic basis and must not reach the ticker."""

    INCIDENT = ("Ollama container is consuming excessive CPU resources (634.28%) and may "
                "require optimization or scaling.")

    def _coll(self, cpu="634.28%"):
        return rules_coll([make_container("ollama", stats={"cpu_percent": cpu}),
                           make_container("immich_server", stats={"cpu_percent": "30.35%"})])

    def _rule(self, target="ollama"):
        return {"type": "docker_restart", "target": target,
                "reason": "CPU 634% sustained >80% for 120min", "evidence": "sustained_cpu"}

    def test_incident_wording_is_recognised(self, base_config):
        coll = self._coll()
        assert A.is_container_cpu_notice(self.INCIDENT, coll["docker"]["containers"])
        assert A.container_named_in(self.INCIDENT, coll["docker"]["containers"]) == "ollama"

    def test_unrelated_notices_are_untouched(self, base_config):
        coll = self._coll()
        conts = coll["docker"]["containers"]
        # no container named, no CPU token, or no fault claim -> not this class
        assert not A.is_container_cpu_notice("Vault drift (12): 12 finding(s)", conts)
        assert not A.is_container_cpu_notice("immich_server finished its import", conts)
        assert not A.is_container_cpu_notice("ollama is used by the reasoner", conts)

    def test_llm_notice_dropped_without_sustained_evidence(self, base_config):
        action = {"type": "notify", "target": self.INCIDENT,
                  "reason": "High CPU utilization could impact system stability"}
        kept, dropped = A.filter_llm_notices([action], self._coll(), set())
        assert dropped == [action] and kept == []

    def test_llm_notice_kept_when_the_rule_corroborates(self, base_config):
        action = {"type": "notify", "target": self.INCIDENT, "reason": ""}
        sustained = A.sustained_cpu_evidence([self._rule()])
        assert sustained == {"ollama"}
        kept, dropped = A.filter_llm_notices([action], self._coll(), sustained)
        assert kept == [action] and dropped == []

    def test_other_actions_pass_through(self, base_config):
        acts = [{"type": "docker_restart", "target": "ollama", "reason": "x"},
                {"type": "notify", "target": "Disk usage 91% > 85%", "reason": "y"},
                {"type": "gpu_kill", "target": "1234", "reason": "z"}]
        kept, dropped = A.filter_llm_notices(acts, self._coll(), set())
        assert kept == acts and dropped == []

    def test_sustained_rule_tags_its_own_evidence(self, base_config):
        # only the deterministic rule may produce the evidence tag
        coll = rules_coll([make_container("web", stats={"cpu_percent": "95%"})])
        st = {"cpu_high:web": 5 * 60 - 1}
        rules, _ = A.deterministic_rules(coll, st, {})
        assert A.sustained_cpu_evidence(rules) == {"web"}
        # a memory-creep restart is NOT sustained-CPU evidence
        rules2 = [{"type": "docker_restart", "target": "web", "reason": "memory creep 30%"}]
        assert A.sustained_cpu_evidence(rules2) == set()


# --- 2026-11-22 revive findings (each one paged a false alarm on the first live cycles) -------
def test_netdata_alarms_skip_keeps_a_known_benign_alarm_out_of_the_digest(monkeypatch):
    from collector import collector as C
    alarms = {"ok": True, "json": {"alarms": {
        "smbios_memory_confirmed_loss": {"name": "smbios_memory_confirmed_loss",
                                         "status": "CRITICAL", "class": "Availability"},
        "inbound_packets_dropped_ratio": {"name": "inbound_packets_dropped_ratio",
                                          "status": "WARNING", "class": "Errors"}}}}
    monkeypatch.setattr(C, "http_get", lambda url, **k: alarms if "alarms" in url else {"ok": True, "json": {"version": "v2", "hosts-available": 1}})
    monkeypatch.setattr(C.Cfg, "get", lambda key, default=None: (
        ["smbios_memory_confirmed_loss"] if key == "sources.netdata.alarms_skip" else
        "http://localhost:19999" if key == "sources.netdata.base_url" else
        True if key == "sources.netdata.enabled" else default))
    out = C.collect_netdata({})
    names = [a["name"] for a in out["alarms_active"]]
    assert names == ["inbound_packets_dropped_ratio"]
    assert out["alarms_count"] == 1
    assert out["alarms_skipped"] == ["smbios_memory_confirmed_loss"]


def test_dockpeek_absent_from_the_digest_when_the_source_is_disabled():
    from reasoner import reasoner as R
    digest = R.summarize_collector({"dockpeek": {"enabled": False}, "docker": {}, "netdata": {}})
    assert digest["dockpeek"]["enabled"] is False
    assert "api_up" not in digest["dockpeek"]


def test_a_container_whose_name_differs_from_its_service_is_not_an_orphan():
    """Measured: `clamav` (compose service `clamd`, container `clamav`) read as
    "Dockhand orphan: clamav not in any stack" — and that notice is the text the reasoner
    once turned into a `docker_prune`. The merge already paired it, so it is not an orphan."""
    from collector import dockhand_ingest as DI
    merged = [{"stack": "clamav", "service": "clamd", "matched": True,
               "actual": {"name": "clamav", "state": "running"}},
              {"stack": "clamav", "service": "api", "matched": True,
               "actual": {"name": "clamav-api", "state": "running"}}]
    docker_doc = {"containers": [{"name": "clamav", "state": "running"},
                                 {"name": "clamav-api", "state": "running"},
                                 {"name": "stray-tool", "state": "running"}]}
    dash = DI.update_dashboard_snapshot({"up": True}, merged, {"state_drift_items": []}, {}, docker_doc)
    assert dash["orphaned_containers"] == ["stray-tool"]


def test_dockpeek_collector_honours_its_source_switch(monkeypatch):
    """Every other source returns {"enabled": false} when disabled; dockpeek ignored the flag
    and kept reporting up=false, so the retired service read as a DOWN SERVICE every cycle."""
    from collector import collector as C
    monkeypatch.setattr(C.Cfg, "get", lambda key, default=None: (
        False if key == "sources.dockpeek.enabled" else default))
    assert C.collect_dockpeek({}) == {"enabled": False}


def test_gpu_section_is_marked_off_when_gpu_drift_is_disabled(monkeypatch):
    """A host with no NVIDIA device must not hand the model 'nvidia-smi: No such file'."""
    from reasoner import reasoner as R
    monkeypatch.setattr(R.Cfg, "get", lambda key, default=None: (
        False if key == "gpu_drift.enabled" else default))
    digest = R.summarize_collector({"gpu": {"available": False, "error": "No such file"},
                                    "docker": {}, "netdata": {}})
    assert digest["gpu"]["enabled"] is False
    assert "error" not in digest["gpu"]
