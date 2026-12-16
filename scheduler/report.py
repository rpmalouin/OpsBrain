"""
Ops Brain - daily ops report generator.

Reads the day's collector / reasoner / actions outputs and produces a readable
markdown report at <repo>/reports/YYYY-MM-DD.md.

Usage:
    python3 scheduler/report.py [--config <path>] [--date 2026-08-27] [--out <path>]
"""
import argparse
import json
import sys
import time as _time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from common import Cfg, REPO, get_logger, read_json  # noqa: E402

log = get_logger("report")


def remote_hosts_section(coll):
    """Render the '## Remote hosts' report section from `collector.remote_hosts`.

    One block per enabled remote docker host (the ollama box): its containers (table), its
    Dockhand drift, its Netdata alarm state and its Dozzle liveness — the same data the
    dashboard cards and the reasoner digest read. Returns '' when there is no remote-host
    data (or every entry is disabled), so a single-host install renders exactly as before.
    """
    hosts = coll.get("remote_hosts") or {}
    if not isinstance(hosts, dict):
        return ""
    blocks = []
    for key, b in hosts.items():
        if not isinstance(b, dict) or b.get("enabled") is False:
            continue
        label = b.get("label") or key
        L = [f"### {label} (`{key}`)", ""]
        docker = b.get("docker") or {}
        if not docker:
            L.append(f"- **Unreachable**: {b.get('err') or 'no data'}")
            L.append("")
            blocks.append("\n".join(L))
            continue
        conts = docker.get("containers") or []
        not_running = [f"{c.get('name')} ({c.get('state')})" for c in conts
                       if c.get("state") != "running"]
        unhealthy = docker.get("unhealthy") or []
        L.append(f"- Containers: **{docker.get('containers_count', '?')} total, "
                 f"{docker.get('running', '?')} running**")
        if not_running:
            L.append(f"    - not running: {', '.join(not_running)}")
        if unhealthy:
            L.append(f"    - unhealthy: {', '.join(unhealthy)}")
        if docker.get("restarting"):
            L.append(f"    - restarting: {', '.join(docker.get('restarting') or [])}")
        if conts:
            L.append("")
            L.append("| Container | State | CPU | RAM | Restarts |")
            L.append("|---|---|--:|--:|--:|")
            for c in conts:
                st = c.get("stats") or {}
                L.append(f"| {c.get('name')} | {c.get('state')} | "
                         f"{st.get('cpu_percent') or '—'} | {st.get('mem_percent') or '—'} | "
                         f"{c.get('restart_count') or 0} |")
        L.append("")
        # Dockhand drift
        dh = b.get("dockhand") or {}
        if dh.get("enabled") is False:
            L.append("- Dockhand: disabled")
        elif dh.get("up"):
            cl = dh.get("classify") or {}
            dash = dh.get("dashboard") or {}
            corr = dh.get("correlate") or {}
            ctx = dh.get("context_nodes") or {}
            L.append(f"- Dockhand drift: **{cl.get('drift_count', 0)}** — "
                     f"{ctx.get('drift_summary') or 'no drift'}")
            if dash.get("stack_drift"):
                L.append(f"    - stacks drifting: {', '.join(dash.get('stack_drift') or [])}")
            for s in (corr.get("restart_storms") or [])[:4]:
                L.append(f"    - restart storm: {s.get('service')} ({s.get('count')} in {s.get('window_min')}m)")
            for f in (corr.get("health_flaps") or [])[:3]:
                L.append(f"    - health flap: {f.get('service')} ({f.get('toggle_count')} toggles in {f.get('window_min')}m)")
            if dash.get("orphaned_containers"):
                L.append(f"    - orphaned containers: {', '.join(dash.get('orphaned_containers') or [])}")
            if dash.get("missing_resources"):
                L.append(f"    - missing resources: **{len(dash.get('missing_resources') or [])}**")
        else:
            L.append(f"- Dockhand: unreachable ({dh.get('err') or 'no data'})")
        # Netdata
        nd = b.get("netdata") or {}
        if nd.get("enabled") is False:
            L.append("- Netdata: disabled")
        elif nd.get("up"):
            L.append(f"- Netdata active alarms: **{nd.get('alarms_count', 0)}**")
            for a in (nd.get("alarms_active") or [])[:6]:
                L.append(f"    - [{a.get('status')}] {a.get('name')} ({a.get('component')})")
        else:
            L.append(f"- Netdata: **unreachable** ({nd.get('err') or 'no response'})")
        # Dozzle
        dz = b.get("dozzle") or {}
        if dz.get("enabled") is False:
            L.append("- Dozzle: disabled")
        elif dz.get("up"):
            detail = " (auth-gated)" if dz.get("auth") else (
                f" (v{dz.get('version')})" if dz.get("version") else "")
            L.append(f"- Dozzle: **up**{detail}")
        else:
            L.append(f"- Dozzle: **down** ({dz.get('err') or 'no response'})")
        L.append("")
        blocks.append("\n".join(L))
    if not blocks:
        return ""
    return "## Remote hosts\n\n" + "\n".join(blocks)


def unifi_section(coll):
    """Render the '## UniFi network' report section from `collector.unifi`.

    Returns '' when the source is absent or disabled (so a host without a UniFi
    gateway renders exactly as before), and names the error when the gateway could not
    be read instead of printing empty-but-healthy lines.
    """
    u = coll.get("unifi")
    if not isinstance(u, dict) or u.get("enabled") is False:
        return ""
    if not u.get("up"):
        return "## UniFi network\n\n- **Unreachable**: " + str(u.get("err") or "no data") + "\n"

    gw = u.get("gateway") or {}
    L = ["## UniFi network", ""]
    gw_line = f"- Gateway: **{gw.get('name') or '?'}**"
    if gw.get("model"):
        gw_line += f" ({gw['model']})"
    if gw.get("state"):
        gw_line += f" · state {gw['state']}"
    if u.get("site"):
        gw_line += f" · site {u['site']}"
    if u.get("app_version"):
        gw_line += f" · Network {u['app_version']}"
    L.append(gw_line)

    wan = u.get("wan") or []
    if wan:
        parts = []
        for w in wan:
            name = w.get("name") or "WAN"
            parts.append(f"{name} {w['status']}" if w.get("status") else name)
        L.append("- WAN: " + " · ".join(parts))

    devices = u.get("devices") or []
    if devices:
        off = [f"{d.get('name')} ({(d.get('state') or '?')})" for d in devices
               if (d.get("state") or "").upper() != "ONLINE"]
        L.append(f"- Devices: **{len(devices)} adopted, {len(devices) - len(off)} online**")
        if off:
            L.append("    - not online: " + ", ".join(off))
        L.append("")
        L.append("| Device | Model | Type | State | Clients | Firmware |")
        L.append("| --- | --- | --- | --- | --- | --- |")
        for d in devices:
            L.append(f"| {d.get('name') or '?'} | {d.get('model') or '?'} | {d.get('type') or '?'} "
                     f"| {d.get('state') or '?'} | {d.get('clients') if d.get('clients') is not None else '—'} "
                     f"| {d.get('firmware') or '—'} |")

    cl = u.get("clients") or {}
    if cl.get("total") is not None:
        L.append("")
        L.append(f"- Clients: **{cl.get('total')} connected** "
                 f"(wired {cl.get('wired', 0)}, wireless {cl.get('wireless', 0)}, guest {cl.get('guest', 0)})")

    anomalies = u.get("anomalies") or []
    if anomalies:
        L.append("")
        L.append("- Anomalies:")
        for a in anomalies:
            L.append(f"    - {a}")

    if u.get("err"):
        L.append("")
        L.append(f"- Partial read: {u['err']}")
    L.append("")
    return "\n".join(L)


def render_report(datestr, coll, qwen, ad, gpu_section=""):
    now = datetime.now().strftime("%Y-%m-%d %H:%M UTC")
    L = []
    L.append("# Ops Brain Daily Report")
    L.append("")
    L.append(f"- Date: {datestr}")
    L.append(f"- Generated: {now}")
    L.append(f"- Host: {Cfg.get('hostname', 'dockerVM')}")
    L.append("")

    summary = (qwen.get("summary") or ad.get("summary") or "No summary issued.").strip()
    L.append("## Executive summary")
    L.append("")
    L.append(summary)
    L.append("")

    conf = qwen.get("confidence", 0.0)
    L.append(f"## Qwen decision confidence: **{conf:.2f}** (floor "
             f"{ad.get('confidence_floor', 0.6)})")
    L.append("")
    L.append("### Actions executed")
    ex = ad.get("executed", [])
    L.append("\n".join(f"- {e.get('state')} `{e.get('verb')} {e.get('target')}` — {e.get('detail','')}"
                       for e in ex) if ex else "- _none_")
    L.append("")
    L.append("### Actions skipped (dry-run / gates)")
    sk = ad.get("skipped", [])
    L.append("\n".join(f"- {e.get('detail')}" for e in sk) if sk else "- _none_")
    L.append("")
    L.append("### Blocked actions")
    bl = ad.get("blocked", [])
    L.append("\n".join(f"- `{e.get('verb')} {e.get('target')}` — {e.get('detail')}" for e in bl)
             if bl else "- _none_")
    L.append("")
    L.append(f"- _remediation engine ran in dry-run:_ **{ad.get('dry_run', True)}** "
             "(set `actions.dry_run: false` to take live action)")
    L.append("")

    warnings = ad.get("warnings", []) or qwen.get("warnings", [])
    L.append(f"## Warnings ({len(warnings)})")
    L.append("")
    if warnings:
        L.append("\n".join(f"- {w}" for w in warnings))
    else:
        L.append("- none")
    L.append("")

    L.append("## System snapshot")
    L.append("")
    vm = coll.get("vm", {})
    dock = coll.get("docker", {})
    L.append(f"- Containers: {dock.get('containers_count','?')} total, "
             f"{dock.get('running','?')} running / restarting {dock.get('restarting') or 'none'}")
    L.append(f"- Disk root: {vm.get('disk_used_percent','?')}% used")
    L.append(f"- Load: {vm.get('uptime_load',{}).get('load','?')}")
    for g in coll.get("gpu", {}).get("gpus", []):
        L.append(f"- GPU {g.get('name')}: mem {g.get('mem_used_mb')}/{g.get('mem_total_mb')} MB, "
                 f"util {g.get('util_gpu_percent')}%, temp {g.get('temp_c')}C")
    al = coll.get("netdata", {}).get("alarms_active", [])
    L.append(f"- Netdata active alarms: {coll.get('netdata',{}).get('alarms_count',0)}")
    for a in al[:6]:
        L.append(f"    - [{a.get('status')}] {a.get('name')} ({a.get('component')})")
    L.append("")

    if gpu_section and gpu_section.strip():
        L.append(gpu_section.strip())
        L.append("")

    # ---- Other docker hosts (the ollama box): containers, Dockhand, Netdata, Dozzle ----
    remote_section = remote_hosts_section(coll)
    if remote_section:
        L.append(remote_section.strip())
        L.append("")

    # ---- UniFi gateway: WAN, adopted devices, client counts ----
    unifi_sec = unifi_section(coll)
    if unifi_sec:
        L.append(unifi_sec.strip())
        L.append("")

    # ---- Cluster Summary (federation) ----
    cluster_section = cluster_summary_section()
    if cluster_section:
        L.append(cluster_section.strip())
        L.append("")

    # ---- Manual Stop Protection summary ----
    L.append("## Manual Stop Protection Summary")
    L.append("")
    ms = read_json(Cfg.resolve("paths.manual_stops"), {}) or {}
    ms_stops = ms.get("stops", {}) if isinstance(ms, dict) else {}
    ms_names = sorted({r.get("name", k) for k, r in ms_stops.items()})
    blocked_ms = 0
    for e in (ad.get("blocked", []) or []):
        if e.get("reason") == "blocked_manual_stop" or "blocked_manual_stop" in str(e.get("detail", "")):
            blocked_ms += 1
    # which protected containers are still exited
    protected_still_stopped = []
    for c in (coll.get("docker", {}).get("containers") or []):
        if c.get("manual_stop_protected") and c.get("state") == "exited":
            protected_still_stopped.append(c.get("name"))
    L.append(f"- Containers manually stopped: **{len(ms_names)}**")
    L.append(f"- Containers protected from restart: **{', '.join(ms_names) if ms_names else 'none'}**")
    L.append(f"- Actions blocked due to manual stop protection: **{blocked_ms}**")
    L.append(f"- Protected containers still stopped: **{', '.join(protected_still_stopped) if protected_still_stopped else 'none'}**")
    L.append("")

    L.append("---")
    L.append("_Generated by Ops Brain — Qwen3 14B local Ollama inference_")
    L.append("")
    return "\n".join(L)


def cluster_summary_section():
    """Render the '## Cluster Summary' report section from federation outputs.
    Returns '' if federation is disabled or no cluster data exists."""
    if not Cfg.get("federation.enabled", False):
        return ""
    cr = read_json(Cfg.resolve("paths.cluster_reasoner"), {}) or {}
    if not cr:
        return ""
    snap = read_json(Cfg.resolve("paths.cluster_snapshot"), {}) or {}
    L = ["## Cluster Summary", ""]
    score = cr.get("cluster_stability_score")
    L.append(f"- Cluster stability score: **{score if score is not None else '—'}** / 100")
    L.append(f"- Cluster confidence: **{cr.get('cluster_confidence', '—')}**")
    ranking = cr.get("node_ranking") or []
    if ranking:
        stab = cr.get("node_stability", {}) or {}
        ranked = ", ".join(f"{n} ({stab.get(n)})" for n in ranking)
        L.append(f"- Node rankings (best first): **{ranked}**")
    cross = cr.get("cross_node", {}) or {}
    anom = cross.get("anomaly_correlations") or []
    drift = cross.get("drift_correlations") or []
    if anom:
        L.append(f"- Cross-node anomalies: **{len(anom)}**")
        for c in anom[:5]:
            L.append(f"    - `{', '.join(c.get('nodes', []))}` shared {c.get('shared_anomaly')}")
    else:
        L.append("- Cross-node anomalies: none")
    if drift:
        L.append(f"- Cross-node drift patterns: **{len(drift)}**")
        for c in drift[:5]:
            L.append(f"    - `{' '.join(c.get('nodes', []))}` shared {c.get('shared_flag')}")
    else:
        L.append("- Cross-node drift patterns: none")
    recs = cr.get("recommendations") or []
    if recs:
        L.append("- Recommended cluster actions:")
        for r in recs:
            L.append(f"    - `{r.get('type')}` {r.get('reason')}")
    L.append("")
    if snap.get("nodes"):
        nodes = snap["nodes"]
        online = sum(1 for n in nodes.values() if n.get("online"))
        L.append(f"- Nodes: {online}/{len(nodes)} online:")
        for name, nd in nodes.items():
            L.append(f"    - `{name}` ({nd.get('type','?')}) {'online' if nd.get('online') else 'OFFLINE'}"
                     f" conf={nd.get('confidence')}")
    L.append("")
    return "\n".join(L)


def _gpu_drift_section(coll, ad):
    """Assemble the GPU-drift inputs for the daily report.

    Reads last-24h drift events, the current GPU snapshot, and remediation actions
    (daily accumulator preferred, else this cycle's actions_result)."""
    events_path = Cfg.resolve("paths.gpu_drift_events")
    drift_events = []
    if events_path.exists():
        cutoff = _time.time() - 24 * 3600
        for line in events_path.read_text().splitlines():
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("ts", 0) >= cutoff:
                drift_events.append(ev)
    current_gpu = (coll.get("gpu", {}).get("gpus") or [None])[0]
    remediations = []
    stats = read_json(Cfg.resolve("paths.gpu_daily_stats"), {})
    if stats.get("date") == _time.strftime("%Y-%m-%d"):
        remediations = stats.get("remediations", []) or []
    else:
        remediations = ((ad.get("gpu_drift", {}) or {}).get("remediations", []) or [])
    return render_gpu_drift_section(drift_events, current_gpu, remediations)


def render_gpu_drift_section(drift_events, current_gpu, remediations):
    """
    Render a markdown "## GPU drift" section for a daily ops report.

    drift_events: list of dicts {ts, flags:[...], vram_mb, temp_c, pid}
    current_gpu:  dict {mem_used_mb, mem_total_mb, temp_c, power_w} or None
    remediations: list of dicts {verb, target, detail}

    Pure stdlib, robust to empty/None inputs. Returns the markdown string.
    """
    lines = []
    lines.append("## GPU drift")
    lines.append("")

    events = drift_events or []
    gpu = current_gpu or {}
    remediations = remediations or []

    # ---- Summary line ----
    if events:
        n = len(events)
        plural = "s" if n != 1 else ""
        lines.append(f"Detected **{n}** GPU drift event{plural} in the last 24h.")
    else:
        lines.append("No GPU drift events detected in the last 24h.")
    lines.append("")

    # ---- Event list ----
    if events:
        lines.append("### Events")
        lines.append("")
        lines.append("| Time | VRAM (MB) | Temp (°C) | PID | Flags |")
        lines.append("|---|--:|--:|---:|---|")
        for ev in _iter_events(events):
            flags = ", ".join(ev["flags"]) if ev.get("flags") else "—"
            lines.append(
                f"| {_fmt(ev.get('ts'))} | {_fmt(ev.get('vram_mb'))} | "
                f"{_fmt(ev.get('temp_c'))} | {_fmt(ev.get('pid'))} | {flags} |"
            )
        lines.append("")

    # ---- Highest observed values ----
    if events:
        lines.append("### Peaks")
        lines.append("")
        vram_peak, temp_peak = _peaks(events)
        lines.append(f"- Highest VRAM seen: **{_fmt(vram_peak)} MB**")
        lines.append(f"- Highest temp seen: **{_fmt(temp_peak)} °C**")
        lines.append("")

    # ---- Stuck processes ----
    stuck = _stuck_pids(events)
    if stuck:
        lines.append("### Stuck processes")
        lines.append("")
        for pid in sorted(stuck):
            lines.append(f"- PID `{pid}` is flagged as stuck")
        lines.append("")

    # ---- Current GPU ----
    if gpu:
        mem = ""
        if _has(gpu, "mem_used_mb") and _has(gpu, "mem_total_mb"):
            total = gpu["mem_total_mb"]
            pct = (gpu["mem_used_mb"] / total * 100) if total else 0.0
            mem = f" ({pct:.1f}% of {total})"
        lines.append("### Current state")
        lines.append("")
        lines.append(f"- Memory: **{_fmt(gpu.get('mem_used_mb'))} MB{mem}**")
        lines.append(f"- Temp: **{_fmt(gpu.get('temp_c'))} °C**")
        lines.append(f"- Power: **{_fmt(gpu.get('power_w'))} W**")
        lines.append("")

    # ---- Remediations ----
    if remediations:
        lines.append("### Remediation actions taken")
        lines.append("")
        lines.append("| Action | Target | Detail |")
        lines.append("|---|---|---|")
        for r in remediations:
            verb = r.get("verb")
            if isinstance(verb, str):
                verb = verb.capitalize() + "d"
            lines.append(
                f"| {_fmt(verb)} | {_fmt(r.get('target'))} | {_fmt(r.get('detail'))} |"
            )
        lines.append("")

    # Drop trailing blank line before returning.
    if lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


def _iter_events(events):
    """Yield dicts, ignoring non-dict entries safely."""
    for ev in events:
        if isinstance(ev, dict):
            yield ev


def _peaks(events):
    """Return (max_vram_mb, max_temp_c) across events, or (None, None)."""
    vram = [e.get("vram_mb") for e in _iter_events(events)
            if isinstance(e.get("vram_mb"), (int, float))]
    temp = [e.get("temp_c") for e in _iter_events(events)
            if isinstance(e.get("temp_c"), (int, float))]
    vram_peak = max(vram) if vram else None
    temp_peak = max(temp) if temp else None
    return vram_peak, temp_peak


def _stuck_pids(events):
    """Return sorted unique pids of events carrying the `stuck_process` flag."""
    pids = set()
    for ev in _iter_events(events):
        flags = ev.get("flags") or []
        if "stuck_process" in flags and ev.get("pid") is not None:
            pids.add(ev["pid"])
    return pids


def _has(d, key):
    return key in d and d[key] is not None


def _fmt(value):
    """Render a value defensively; None becomes a dash."""
    if value is None:
        return "—"
    return str(value)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=None)
    ap.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"))
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    Cfg.load(args.config)

    coll = read_json(Cfg.resolve("paths.collector_json"), {})
    qwen = read_json(Cfg.resolve("paths.reasoner_json"), {})
    ad = read_json(Cfg.resolve("paths.actions_json"), {})

    # ---- GPU drift section ----
    gpu_section = _gpu_drift_section(coll, ad)

    body = render_report(args.date, coll, qwen, ad, gpu_section=gpu_section)
    if args.out:
        outpath = Path(args.out)
    else:
        repodir = Cfg.resolve("report.dir") or (REPO / "reports")
        outpath = repodir / f"{args.date}.md"
    outpath.parent.mkdir(parents=True, exist_ok=True)
    outpath.write_text(body)
    log.info("daily report written: %s", outpath)
    print(outpath)
    return 0


if __name__ == "__main__":
    main()