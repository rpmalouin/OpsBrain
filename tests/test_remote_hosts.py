"""Tests for collector/remote_hosts.py — second Docker host (the ollama box) over SSH."""
import io
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "collector"))

import remote_hosts as rh  # noqa: E402


def _ps(name, state="running", status="Up 2 hours", image="img:1"):
    return {"Names": name, "ID": ("id-" + name), "Image": image, "State": state,
            "Status": status, "Labels": "com.docker.compose.service=" + name}


def _stats(name, cpu="1.5%", mem="2.0%"):
    return {"Name": name, "CPUPerc": cpu, "MemPerc": mem, "MemUsage": "10MiB / 1GiB",
            "NetIO": "1kB / 2kB", "PIDs": "5"}


def _inspect(name, restarts=0, policy="unless-stopped", exit_code=0):
    return f"/{name}|id-{name}|{exit_code}|false|2026-01-01T00:00:00Z|2026-01-01T00:00:00Z|{restarts}|{policy}"


def _tar_bytes(files):
    """files: {relative_name: text} -> gz tarball bytes."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_build_docker_doc_merges_ps_stats_inspect():
    doc = rh.build_docker_doc(
        [_ps("vllm"), _ps("strata", state="exited", status="Exited (0) 1 hour ago"),
         _ps("paperless-web", status="Up 1 hour (unhealthy)")],
        [_stats("vllm"), _stats("strata")],
        [_inspect("vllm", restarts=2), _inspect("strata", restarts=6, exit_code=1),
         _inspect("paperless-web")],
    )
    assert doc["containers_count"] == 3
    assert doc["running"] == 2
    assert doc["unhealthy"] == ["paperless-web"]
    assert doc["restarting"] == []
    by = {c["name"]: c for c in doc["containers"]}
    assert by["vllm"]["stats"]["cpu_percent"] == "1.5%"
    assert by["vllm"]["restart_count"] == 2
    assert by["vllm"]["id"] == "id-vllm"
    assert by["strata"]["state"] == "exited"
    assert by["strata"]["exit_code"] == 1
    assert by["strata"]["restart_policy"] == "unless-stopped"
    assert by["paperless-web"]["stats"] == {}
    assert doc["manual_stops"] == []


def test_inspect_line_parsing_tolerates_short_lines():
    out = rh._parse_inspect_lines(["/a|id|0|false", "", "/b|x|1|true|f|s|3|always"])
    assert set(out) == {"a", "b"}
    assert out["a"]["restart_count"] == 0
    assert out["a"]["restart_policy"] is None
    assert out["b"]["oom_killed"] is True
    assert out["b"]["exit_code"] == 1


def test_rewrite_remote_paths_only_touches_remote_absolute(tmp_path):
    mirror = tmp_path / "remote"
    mirror.mkdir()
    docked = {"stack_sources": [
        {"compose_path": str(mirror / "appdata/A--docker_stacks/x/compose.yaml"),
         "env_path": ""},
        {"compose_path": "/appdata/dockhand/compose.yml",
         "env_path": "/appdata/A--docker_stacks/y/.env"},
    ]}
    rh.rewrite_remote_paths(docked, str(mirror))
    a, b = docked["stack_sources"]
    assert a["compose_path"] == str(mirror / "appdata/A--docker_stacks/x/compose.yaml")
    assert b["compose_path"] == str(mirror) + "/appdata/dockhand/compose.yml"
    assert b["env_path"] == str(mirror) + "/appdata/A--docker_stacks/y/.env"


def test_remote_script_embeds_sql_and_inspect_format():
    script = rh.remote_script("/appdata/dockhand/sqlite/db/dockhand.db")
    assert "container_events" in script
    assert "mode=ro" in script
    assert "docker" in script
    compile(script, "<remote>", "exec")  # must be valid python for the far side


def test_build_remote_block_end_to_end_with_mirror(tmp_path):
    mirror = tmp_path / "remote"
    tar = _tar_bytes({
        "A--docker_stacks/demo/docker-compose.yaml":
            "services:\n  web:\n    image: nginx:1.27\n    restart: unless-stopped\n",
        "dockhand/compose.yml": "services:\n  dockhand:\n    image: fnsys/dockhand:latest\n"
                                "    restart: unless-stopped\n",
    })
    appdata = rh.extract_mirror(tar, mirror)
    assert (appdata / "A--docker_stacks/demo/docker-compose.yaml").is_file()
    assert (appdata / "dockhand/compose.yml").is_file()

    # container_events are newest-first here (read_dockhand_rows order); assemble reverses
    rows = {
        "environments": [{"id": 1, "name": "Ollama", "host": None,
                          "connection_type": "socket", "socket_path": "/var/run/docker.sock"}],
        "stack_sources": [
            {"stack_name": "demo", "environment_id": 1, "source_type": "internal",
             "compose_path": "/app/data/stacks/demo/docker-compose.yaml", "env_path": None,
             "git_repository_id": None, "git_stack_id": None},
            {"stack_name": "dockhand", "environment_id": 1, "source_type": "internal",
             "compose_path": "/appdata/dockhand/compose.yml", "env_path": None,
             "git_repository_id": None, "git_stack_id": None},
        ],
        "container_events": [],
        "settings": [],
        "git_repositories": [],
        "git_stacks": [],
    }
    payload = {
        "docker": {
            "ps": [_ps("demo-web", image="nginx:1.27"),
                   _ps("dockhand", image="fnsys/dockhand:latest"),
                   _ps("stray", image="busybox:1")],
            "stats": [_stats("demo-web")],
            "inspect": [_inspect("demo-web"), _inspect("dockhand"), _inspect("stray")],
        },
        "rows": rows,
        "errors": [],
    }
    sd = {"enabled": True, "compose_root": "/appdata/A--docker_stacks",
          "environment_id": 1, "storm_min_events": 3, "storm_window_s": 1800,
          "flap_min_transitions": 2}
    block = rh.build_remote_block("Ollama", payload, mirror, sd)
    assert block["up"] is True
    assert block["label"] == "Ollama"
    assert block["docker"]["containers_count"] == 3
    dh = block["dockhand"]
    assert dh["up"] is True
    assert dh["normalize"] == {"stacks": 2, "services": 2, "compose_ready": 2}
    assert dh["classify"]["drift_count"] == 0
    assert dh["dashboard"]["orphaned_containers"] == ["stray"]


def test_build_remote_block_marks_drift_from_exited_service(tmp_path):
    mirror = tmp_path / "remote"
    tar = _tar_bytes({"A--docker_stacks/demo/docker-compose.yaml":
                      "services:\n  web:\n    image: nginx:1.27\n    restart: unless-stopped\n"})
    rh.extract_mirror(tar, mirror)
    payload = {
        "docker": {"ps": [_ps("demo-web", state="exited", status="Exited (0) 5 min ago")],
                   "stats": [], "inspect": [_inspect("demo-web")]},
        "rows": {"environments": [], "container_events": [], "settings": [],
                 "git_repositories": [], "git_stacks": [],
                 "stack_sources": [{"stack_name": "demo", "environment_id": 1,
                                    "source_type": "internal",
                                    "compose_path": "/appdata/A--docker_stacks/demo/docker-compose.yaml",
                                    "env_path": None, "git_repository_id": None,
                                    "git_stack_id": None}]},
        "errors": [],
    }
    sd = {"enabled": True, "compose_root": "/appdata/A--docker_stacks", "environment_id": 1}
    block = rh.build_remote_block("Ollama", payload, mirror, sd)
    dh = block["dockhand"]
    assert dh["classify"]["drift_count"] >= 1
    assert "demo" in dh["dashboard"]["stack_drift"]


def test_build_remote_block_docker_error_skips_drift():
    payload = {"docker": {"err": "permission denied"}, "rows": {"settings": []}, "errors": []}
    sd = {"enabled": True, "compose_root": "/appdata/A--docker_stacks"}
    block = rh.build_remote_block("Ollama", payload, "/tmp/unused", sd)
    assert block["up"] is False
    assert block["docker"] is None
    assert block["dockhand"]["up"] is False
    assert "permission denied" in block["err"]


def test_build_remote_block_rows_missing_reports_unreachable_registry():
    payload = {"docker": {"ps": [], "stats": [], "inspect": []}, "rows": None,
               "errors": ["missing tables: stack_sources"]}
    sd = {"enabled": True, "compose_root": "/appdata/A--docker_stacks"}
    block = rh.build_remote_block("Ollama", payload, "/tmp/unused", sd)
    assert block["up"] is True
    assert block["dockhand"]["up"] is False
    assert "missing tables" in block["dockhand"]["err"]


def test_collect_remote_host_unreachable_never_raises(monkeypatch):
    monkeypatch.setattr(rh, "fetch_payload", lambda *a, **k: (None, "ssh ollama timed out after 1s"))
    block = rh.collect_remote_host("ollama", {"enabled": True, "label": "Ollama",
                                              "ssh_host": "ollama"})
    assert block["enabled"] is True
    assert block["up"] is False
    assert "timed out" in block["err"]
    assert block["docker"] is None
    assert block["dockhand"]["up"] is False


def test_collect_remote_hosts_disabled_host_is_skipped(monkeypatch):
    class FakeCfg:
        data = {"sources": {"remote_hosts": {"ollama": {"enabled": False, "label": "Ollama"}}}}

        @classmethod
        def get(cls, dotted, default=None):
            node = cls.data
            for k in dotted.split("."):
                if not isinstance(node, dict) or k not in node:
                    return default
                node = node[k]
            return node

    out = rh.collect_remote_hosts(FakeCfg)
    assert out == {"ollama": {"enabled": False, "label": "Ollama"}}
