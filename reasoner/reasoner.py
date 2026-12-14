"""
Ops Brain - reasoner.

Loads the latest collector output, renders the Qwen prompt template, calls
Ollama (http://localhost:11434/api/generate) for Qwen3 14B local inference,
and normalizes the response into a strict structured decision doc.

Writes <repo>/logs/reasoner_result.json.

Usage:
    python3 reasoner/reasoner.py [--config <path>] [--collector <path>] [--raw]
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from common import Cfg, REPO, get_logger, read_json, write_json  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "common"))
from manual_stops import ManualStops  # noqa: E402

log = get_logger("reasoner")

TEMPLATE_PATH = REPO / "reasoner" / "prompt.txt"
ALLOWED_VERBS = {"docker_restart", "docker_prune", "service_restart", "gpu_kill", "notify"}
GPU_DRIFT_FLAGS = {"vram_drift", "vram_overload", "stuck_process", "power_drift", "temp_drift"}
LOW_CONF_FILE = "reasoner_low_conf.jsonl"
RAW_KEEP_CHARS = 4000        # model text kept per below-floor record


def capture_low_confidence(resp, decision, model, snapshot, floor):
    """Keep the raw model text + eval count for a below-floor decision.

    A decision under the action floor suppresses the LLM half for that cycle, and the only
    artefact it left behind was `confidence: 0.0` — the raw text was never kept (only the
    manual ``--raw`` flag saved it, and the scheduler never passes it), so a degenerate
    answer could not be read back afterwards. Measured 2026-10-10: the live reasoner
    answered `0.00` with an "all healthy, no findings" summary on a digest that yields
    0.75-0.85 in fresh runs on the same input, and across 6,243 logged cycles 7.2 % sat
    below the floor (1-5/day since the hourly retune). This appends one record per such
    cycle — the parse-failure path (also confidence 0.0) included, which is what makes the
    difference between "the model said nothing useful" and "we could not read it"
    decidable later. Diagnostic only: it changes no decision and notifies nobody.
    """
    raw = str(resp.get("response", "") or "")
    rec = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "snapshot": snapshot,
        "model": model,
        "thinking": bool(_LAST_CALL.get("thinking")),
        "confidence": decision.get("confidence"),
        "floor": floor,
        "eval_count": resp.get("eval_count"),
        "warnings": len(decision.get("warnings") or []),
        "actions": len(decision.get("actions") or []),
        "summary": str(decision.get("summary") or "")[:500],
        "raw_chars": len(raw),
        "raw": raw[:RAW_KEEP_CHARS],
    }
    path = REPO / "logs" / LOW_CONF_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError as e:
        log.warning("could not append %s: %s", LOW_CONF_FILE, e)
    return rec


def load_manual_stop_names():
    path = Cfg.resolve("paths.manual_stops") if Cfg.get("paths.manual_stops") else REPO / "logs" / "manual_stops.json"
    if not path.exists():
        return []
    try:
        return ManualStops(path).protected_names()
    except Exception:
        return []


# ------------------------------------------------------------ model / ollama plumbing
# Model choice and the `think` flag are decided PER MODEL, from ollama itself:
#   GET /api/tags  -> which configured model is installed
#   POST /api/show -> capabilities, incl. "thinking"
# Two hard-won facts this replaces (Sep 2026 model swap):
#  1. think=true is MANDATORY for thinking models here (without it this ollama
#     short-circuits a large prompt to a bare {}), and FATAL for non-thinking ones
#     (HTTP 400 "does not support thinking") — so it cannot be a global switch.
#  2. A loose "any qwen" resolution silently ran the pipeline on an unconfigured 7B
#     after the operator removed the primary model. Only config-named models are ever
#     used now; otherwise the stage fails loudly (rc=3).
_CAP_CACHE = {}
_LAST_CALL = {}


def _api_base():
    url = str(Cfg.get("ollama.url", "http://localhost:11434/api/generate"))
    return url.rsplit("/api/", 1)[0] if "/api/" in url else "http://localhost:11434"


def fetch_available_models(timeout=5):
    """Names installed in ollama (GET /api/tags)."""
    with urllib.request.urlopen(f"{_api_base()}/api/tags", timeout=timeout) as r:
        return {m["name"] for m in json.loads(r.read().decode()).get("models", [])}


def fetch_capabilities(model, timeout=5):
    """Capability set from /api/show — {'completion','tools','thinking',...}.

    None means ollama could not tell us (older build, missing model); callers then
    keep the configured behaviour and rely on the 400 retry rather than guessing.
    """
    if model in _CAP_CACHE:
        return _CAP_CACHE[model]
    caps = None
    try:
        req = urllib.request.Request(f"{_api_base()}/api/show",
                                     data=json.dumps({"model": model}).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = json.loads(r.read().decode()).get("capabilities")
        caps = set(raw) if isinstance(raw, list) else None
    except Exception as e:
        log.warning("capability probe failed for %s: %s", model, e)
    _CAP_CACHE[model] = caps
    return caps


def _norm(name):
    """Normalize a tag for comparison: 'qwen3:14b:latest' == 'qwen3:14b'."""
    n = str(name or "").strip()
    return n[:-len(":latest")] if n.endswith(":latest") else n


def pick_model(avail, primary, fallback=None, alts=()):
    """Pick ONLY from models the config names, in priority order; else None.

    Never substitute an unvetted model: reasoning with a model nobody chose is worse
    than failing the stage where it is visible in the log.
    """
    by_norm = {}
    for name in avail or []:
        by_norm.setdefault(_norm(name), name)
    for idx, want in enumerate([primary, fallback, *list(alts or [])]):
        if not want:
            continue
        hit = by_norm.get(_norm(want))
        if hit:
            if idx == 1:
                log.info("primary model %s absent, using configured fallback %s", primary, hit)
            elif idx > 1:
                log.info("primary/fallback absent, using configured alt model %s", hit)
            return hit
    return None


def resolve_model():
    """Configured primary, else configured fallback/alt, else None (loud failure)."""
    try:
        avail = fetch_available_models()
    except Exception as e:
        log.warning("model resolution failed: %s", e)
        return None
    primary = Cfg.get("ollama.model", "qwen2.5-7b-128k:latest")
    fallback = Cfg.get("ollama.fallback_model")
    alts = Cfg.get("ollama.alt_models", []) or []
    picked = pick_model(avail, primary, fallback, alts)
    if not picked:
        log.error("no configured ollama model installed (primary=%s fallback=%s alts=%s); "
                  "installed=%s", primary, fallback, list(alts), sorted(avail))
    return picked


def decide_think(model, cfg_think=True, supports_thinking=None):
    """(send_think, why) — whether thinking should be ON for this call.

    supports_thinking is either None (unknown -> keep sending, the 400 retry protects),
    a bool, or the capability set returned by /api/show.

    2026-11-22: `send_think` is now also used to EMIT `think: false` for a model we know is
    thinking-capable (see build_body). Omitting the field is NOT "thinking off": ollama's
    default for a thinking model is thinking ON, and on qwen3.5:27b that burned the entire
    num_predict budget in reasoning and returned an empty `response` (measured twice).
    """
    if not cfg_think:
        return False, "think disabled in config"
    if supports_thinking is None:
        return True, "thinking capability unknown; sending think (400-retry protects)"
    if isinstance(supports_thinking, bool):
        supports = supports_thinking
    else:
        supports = "thinking" in set(supports_thinking)
    if not supports:
        return False, f"{model} has no 'thinking' capability (ollama would 400)"
    return True, "thinking model"


def build_body(model, prompt, opts, keep, send_think, supports_thinking=None):
    """Body for /api/generate.

    Never add format=json: alongside think=true it makes this ollama short-circuit to a
    bare {} (prompt already mandates JSON). See MEMORY.md.

    2026-11-22 — the `think` field is now written EXPLICITLY (`true` or `false`) whenever the
    model is known to declare the capability, because omitting it means "use the server
    default", and this server's default for a thinking model is thinking ON. Measured on
    qwen3.5:27b with the reasoner's own prompt: field absent -> the whole num_predict budget
    went to reasoning and `response` came back empty; `think: false` -> valid JSON in ~12 s.
    A model we know does NOT declare `thinking` keeps the field out entirely (ollama 400s on
    models without the capability), which is what `known_thinking is False` encodes.
    """
    body = {"model": model, "prompt": prompt, "stream": False,
            "options": opts, "keep_alive": keep}
    if supports_thinking is None:
        if send_think:
            body["think"] = True
    else:
        supports = supports_thinking if isinstance(supports_thinking, bool) \
            else "thinking" in set(supports_thinking)
        if supports:
            body["think"] = bool(send_think)
    return body


def _post_ollama(url, body, timeout):
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def call_ollama(prompt, model, supports_thinking=None):
    url = str(Cfg.get("ollama.url", "http://localhost:11434/api/generate"))
    opts = dict(Cfg.get("ollama.options", {}) or {})
    keep = opts.pop("keep_alive", None) or "5m"
    timeout = int(Cfg.get("ollama.timeout", 120))
    send_think, why = decide_think(model, bool(Cfg.get("ollama.think", True)),
                                   supports_thinking)
    body = build_body(model, prompt, opts, keep, send_think, supports_thinking)
    log.info("ollama %s: think=%s (%s)", model, send_think, why)
    try:
        resp = _post_ollama(url, body, timeout)
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode()[:300]
        except Exception:
            pass
        # Belt & braces for ollama builds that don't advertise capabilities: the only
        # 400 we may safely reinterpret is "does not support thinking".
        if send_think and e.code == 400 and "think" in detail.lower():
            log.warning("model %s rejected think=true (%s); retrying without it",
                        model, detail.strip())
            body.pop("think", None)
            send_think = False
            resp = _post_ollama(url, body, timeout)
        else:
            log.error("ollama HTTP %s: %s", e.code, detail.strip())
            raise
    _LAST_CALL.clear()
    _LAST_CALL.update({"model": model, "thinking": send_think, "reason": why})
    return resp


# ------------------------------------------------------------ vLLM (OpenAI-compatible)
# 2026-12-06: the ollama box's cards belong to vLLM since 2026-12-05, so ollama serves
# qwen3.5:27b on CPU and a cycle measured 240-296 s. vLLM serves the SAME model on the
# cards over the OpenAI API. Its reply is mapped back onto the /api/generate shape this
# stage already reads (`response`, `eval_count`, `done_reason`), so everything downstream
# — parse, sanitize, low-confidence capture — stays untouched. Ollama remains the fallback
# backend: a dead vLLM must not silence the monitor.
def _vllm_cfg(key, default=None):
    return Cfg.get(f"ollama.vllm.{key}", default)


def _vllm_key():
    """Bearer key from a file OUTSIDE the repo (the repo is published). '' when absent."""
    path = str(_vllm_cfg("api_key_file", "") or "")
    if not path:
        return ""
    try:
        return Path(path).read_text().strip()
    except OSError as e:
        log.warning("vLLM key file %s unreadable: %s", path, e)
        return ""


def _vllm_post(path_suffix="", body=None, timeout=None):
    """One authenticated JSON call to the vLLM OpenAI API. Never retries a 4xx."""
    base = str(_vllm_cfg("url", "http://10.1.10.30:8091/v1/chat/completions"))
    if path_suffix:
        base = base.rsplit("/v1/", 1)[0] + "/v1/" + path_suffix.lstrip("/")
    key = _vllm_key()
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(base, data=json.dumps(body).encode() if body is not None else None,
                                 headers=headers,
                                 method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout or int(_vllm_cfg("timeout", 180) or 180)) as r:
        return json.loads(r.read().decode())


def fetch_vllm_models(timeout=5):
    """Served ids (`{"data":[{"id":...}]}`) — the OpenAI equivalent of /api/tags."""
    doc = _vllm_post("models", timeout=timeout)
    return {m.get("id") for m in doc.get("data", []) if isinstance(m, dict)}


def resolve_vllm_model(timeout=5):
    """The configured served id, confirmed present; None when the endpoint cannot say.

    Same doctrine as pick_model: only a model the config names is ever used, and a name the
    server does not serve is a loud failure, not a silent substitution.
    """
    want = str(_vllm_cfg("model", "qwen3.5-27b"))
    try:
        served = fetch_vllm_models(timeout=timeout)
    except Exception as e:  # noqa: BLE001 - any transport/auth failure means "not usable"
        log.warning("vLLM model probe failed (%s): %s", _vllm_cfg("url"), e)
        return None
    if want in served:
        return want
    log.error("vLLM does not serve %r (served: %s)", want, sorted(s for s in served if s))
    return None


def build_chat_body(model, prompt):
    """OpenAI-shaped body for one deterministic turn.

    The prompt template is a single instruction block with the digest embedded, so it goes
    in ONE user message — splitting it would change what the model is asked. `enable_thinking`
    is sent per request (false) as well as set on the server: a server restarted without
    --default-chat-template-kwargs would otherwise spend max_tokens reasoning and answer with
    EMPTY content, the exact trap that made ollama need an explicit think:false.
    """
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "max_tokens": int(_vllm_cfg("max_tokens", 2048) or 2048),
        "temperature": float(_vllm_cfg("temperature", 0.2) or 0.0),
    }
    thinking = _vllm_cfg("enable_thinking", False)
    if thinking is not None:
        body["chat_template_kwargs"] = {"enable_thinking": bool(thinking)}
    return body


def _from_chat(resp):
    """Map an OpenAI reply onto the /api/generate shape the rest of this stage reads."""
    choices = resp.get("choices") or []
    ch = choices[0] if isinstance(choices, list) and choices else {}
    msg = ch.get("message") or {}
    text = msg.get("content")
    if isinstance(text, list):  # content-parts form, seen on some builds
        text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
    text = str(text or "")
    reasoning = str(msg.get("reasoning_content") or "")
    if not text.strip() and reasoning:
        # thinking ran and the answer never started — fall back rather than parse nothing
        raise ValueError("vLLM returned reasoning with empty content "
                         f"(finish_reason={ch.get('finish_reason')})")
    usage = resp.get("usage") or {}
    return {
        "response": text,
        "eval_count": usage.get("completion_tokens"),
        "prompt_tokens": usage.get("prompt_tokens"),
        "done_reason": ch.get("finish_reason"),
        "backend": "vllm",
    }


def call_vllm(prompt, model):
    resp = _vllm_post("chat/completions", body=build_chat_body(model, prompt))
    out = _from_chat(resp)
    _LAST_CALL.clear()
    _LAST_CALL.update({"model": model, "thinking": False, "reason": "vLLM backend"
                       " (enable_thinking=false)", "backend": "vllm"})
    log.info("vllm %s: %s chars in, %s completion tokens, finish=%s",
             model, len(prompt), out.get("eval_count"), out.get("done_reason"))
    return out


def backend_order():
    """Backends to try, in order. The configured one first; ollama after it when allowed."""
    first = str(Cfg.get("ollama.backend", "ollama") or "ollama").strip().lower()
    if first not in ("vllm", "ollama"):
        log.warning("unknown ollama.backend %r — using ollama", first)
        first = "ollama"
    if first == "vllm" and Cfg.get("ollama.fallback_on_error", True):
        return ["vllm", "ollama"]
    return [first]


def call_model(prompt, order, pinned=None):
    """Try each backend in order: (resp, model, backend, tried_a_model).

    `pinned` is an operator-supplied ollama tag, so it bypasses model resolution. A backend
    with no usable configured model is skipped (tried_a_model stays False, which the caller
    turns into rc=3); a backend that resolves a model and then fails is logged and the next
    one is tried (rc=4 if none answers). This split is what keeps a dead vLLM from silencing
    the monitor while still failing loudly when NOTHING can answer.
    """
    tried = False
    for backend in order:
        m = pinned if pinned else (resolve_vllm_model() if backend == "vllm" else resolve_model())
        if not m:
            log.error("%s backend has no usable configured model", backend)
            continue
        tried = True
        log.info("invoking %s via %s (prompt %s chars)", m, backend, len(prompt))
        try:
            if backend == "vllm":
                return call_vllm(prompt, m), m, backend, True
            return call_ollama(prompt, m, supports_thinking=fetch_capabilities(m)), m, backend, True
        except Exception as e:  # noqa: BLE001 - any failure means "try the next backend"
            log.error("%s call failed: %s", backend, e)
    return None, pinned, order[-1] if order else "ollama", tried


def render_prompt(collector_json):
    tpl = Path(TEMPLATE_PATH).read_text()
    return tpl.replace("{{ collector_json }}", collector_json) \
              .replace("{host}", Cfg.get("hostname", "dockerVM"))


def _json_objects(s):
    """Yield balanced-brace substrings of s, in order of appearance."""
    depth, start = 0, None
    for i, ch in enumerate(s):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                yield s[start:i + 1]


DECISION_KEYS = ("confidence", "summary", "actions", "warnings")


def extract_json(raw):
    """Recover the decision object from model output.

    Models fence their JSON, wrap it in prose, or emit a couple of objects in a row
    (deepseek-r1 does all three at different times). Try the widest {...} span first,
    then balanced objects — preferring one that carries a decision key, latest first.
    """
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.M)
    start, end = s.find("{"), s.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in model output")
    span = s[start:end + 1]
    objs = [o for o in _json_objects(s) if o != span]

    def _tries():
        yield span
        for o in reversed(objs):
            if any(k in o for k in DECISION_KEYS):
                yield o
        yield from reversed(objs)

    for cand in _tries():
        try:
            obj = json.loads(cand)
        except Exception:
            continue
        if isinstance(obj, dict):
            return obj
    raise ValueError("could not parse JSON from model output")


def sanitize(obj):
    if not isinstance(obj, dict):
        obj = {}
    conf_raw = obj.get("confidence", 0.0)
    try:
        conf = float(conf_raw) if conf_raw is not None else 0.0
    except (TypeError, ValueError):
        conf = 0.0
    out = {
        "warnings": list(obj.get("warnings", [])) if isinstance(obj.get("warnings", []), list) else [],
        "summary": str(obj.get("summary", ""))[:500],
        "confidence": min(1.0, max(0.0, conf)),
        "gpu_drift": [],
        "manual_stops": [],
        "actions": [],
    }
    # carry only known GPU-drift flags
    gd = obj.get("gpu_drift", [])
    if isinstance(gd, list):
        out["gpu_drift"] = [str(f) for f in gd if str(f) in GPU_DRIFT_FLAGS]
    # carry the manual-stop list if the model echoed it (list of names)
    ms = obj.get("manual_stops", [])
    if isinstance(ms, list):
        out["manual_stops"] = [str(n) for n in ms if str(n).strip()]
    for a in obj.get("actions", []) or []:
        if not isinstance(a, dict):
            continue
        typ = str(a.get("type") or a.get("action") or "").strip()   # accept both keys
        if typ not in ALLOWED_VERBS:
            log.warning("dropping unknown action verb: %r", typ)
            continue
        out["actions"].append({
            "type": typ,
            "target": str(a.get("target") or a.get("arg") or a.get("message") or ""),
            "reason": str(a.get("reason", ""))[:200],
        })
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=None)
    ap.add_argument("--collector", default=None)
    ap.add_argument("--raw", action="store_true", help="also save raw model text")
    ap.add_argument("--model", default=None, help="override ollama model")
    args = ap.parse_args()

    Cfg.load(args.config)
    if args.model:
        os.environ["OPSBRAIN_MODEL"] = args.model

    collector_path = Path(args.collector) if args.collector else \
        Cfg.resolve("paths.collector_json")
    collector = read_json(collector_path, {})
    if not collector:
        log.error("collector data missing at %s — run collector first", collector_path)
        return 2

    risk_summary = summarize_collector(collector)
    # HARD INVARIANT: surface protected (manually-stopped) containers to Qwen so it
    # never proposes restarting them. (Enforcement is authoritative in hermes_actions.)
    manual_names = load_manual_stop_names()
    risk_summary["manual_stops"] = manual_names

    prompt = render_prompt(json.dumps(risk_summary, indent=1))
    # A pinned --model / OPSBRAIN_MODEL is an OLLAMA tag, so it forces that backend. Otherwise
    # the configured order applies: vLLM first (the cards, ~1 s), ollama second (CPU, ~250 s).
    pinned = args.model or os.environ.get("OPSBRAIN_MODEL")
    order = ["ollama"] if pinned else backend_order()
    resp, model, used_backend, tried_model = call_model(prompt, order, pinned)
    if resp is None:
        log.error("no backend answered the reasoner prompt (tried %s)", order)
        return 4 if tried_model else 3
    raw = resp.get("response", "")
    if args.raw:
        write_json(REPO / "logs" / "reasoner_raw.json", {"raw": raw, "model": model,
                                                         "eval_count": resp.get("eval_count")})
    try:
        decision = sanitize(extract_json(raw))
    except Exception as e:
        log.error("decision parse failed: %s", e)
        decision = {"warnings": ["reasoner failed to parse Qwen output"],
                    "actions": [], "gpu_drift": [],
                    "summary": f"parse error: {e}", "confidence": 0.0}

    # HARD INVARIANT (defense-in-depth): never let Qwen propose a restart of a
    # manually-stopped container. The authoritative block lives in hermes_actions,
    # but self-censoring here keeps the decision doc clean too.
    if manual_names:
        protected = {n.lower() for n in manual_names}
        kept = []
        for a in decision.get("actions", []):
            tgt = str(a.get("target", "")).lower()
            if a.get("type") == "docker_restart" and tgt in protected:
                continue  # drop the proposal
            kept.append(a)
        decision["actions"] = kept

    decision["manual_stops"] = sorted(manual_names)
    decision["model"] = model
    decision["backend"] = used_backend
    # Which model actually answered and whether `think` was usable — the field that
    # would have made the Sep 2026 model-swap failure obvious in one glance.
    decision["thinking"] = bool(_LAST_CALL.get("thinking"))
    decision["timestamp"] = collector.get("timestamp")
    out = Cfg.resolve("paths.reasoner_json")
    write_json(out, decision)
    # Below the floor the LLM half is suppressed for this cycle, so nothing downstream will
    # show WHY: keep the raw text (and the eval count) for the after-the-fact read.
    floor_raw = Cfg.get("actions.qwen_confidence_floor", 0.6)
    floor = float(floor_raw) if isinstance(floor_raw, (int, float, str)) else 0.6
    conf = float(decision.get("confidence") or 0.0)
    if conf < floor:
        rec = capture_low_confidence(resp, decision, model, decision["timestamp"], floor)
        log.warning("confidence %.2f < floor %.2f — raw model text kept in logs/%s "
                    "(eval_count=%s, %s chars)", conf, floor,
                    LOW_CONF_FILE, rec["eval_count"], rec["raw_chars"])
    log.info("decision: conf=%.2f warnings=%s actions=%s",
             decision["confidence"], len(decision["warnings"]), len(decision["actions"]))
    return 0


def trim(v, n=None):
    if isinstance(v, list):
        return v[:n] if n else v
    return v


def pct(v):
    """'2.31%' -> 2.31 or None."""
    try:
        return float(str(v).strip().rstrip("%"))
    except Exception:
        return None


def _docker_digest(dock):
    """Compact docker-section digest: counts, plus only the containers that look wrong."""
    dock = dock or {}
    containers = dock.get("containers", []) or []
    restarting = [co["name"] for co in containers if co.get("restarting")]
    unhealthy = [co["name"] for co in containers
                 if co.get("state") == "running" and "unhealthy" in (co.get("status") or "").lower()]
    with_loops = [co["name"] for co in containers if (co.get("restart_count") or 0) >= 3]
    # threshold anomalies
    hot = []
    for co in containers:
        st = co.get("stats") or {}
        cpu, mem = pct(st.get("cpu_percent")), pct(st.get("mem_percent"))
        if (cpu is not None and cpu > 80) or (mem is not None and mem > 90):
            hot.append({"name": co["name"], "cpu_percent": cpu, "mem_percent": mem})
    return {
        "containers_count": dock.get("containers_count"), "running": dock.get("running"),
        "restarting": restarting, "unhealthy": unhealthy,
        "restart_loops (>=3)": with_loops,
        "over_dev_containers": hot[:10],
        # only flag containers in a problematic state, not the full fleet
        "flagged_containers": [{"name": co["name"], "state": co.get("state"),
                                "restart_count": co.get("restart_count")}
                               for co in containers
                               if co.get("restarting") or co.get("state") == "exited"
                               or (co.get("restart_count") or 0) >= 2][:30],
    }


def _dockhand_digest(dh):
    """Compact Dockhand drift digest (used for the local doc and each remote host's)."""
    if isinstance(dh, dict) and dh.get("up"):
        ctx = dh.get("context_nodes", {}) or {}
        dash = dh.get("dashboard", {}) or {}
        cls = dh.get("classify", {}) or {}
        return {
            "up": True,
            "attention": ctx.get("attention"),
            "drift_summary": ctx.get("drift_summary"),
            "drift_count": cls.get("drift_count", 0),
            "state_drift": (cls.get("state_drift_items") or [])[:10],
            "image_drift": (cls.get("image_drift_items") or [])[:5],
            "restart_storms": (dh.get("correlate", {}) or {}).get("restart_storms", [])[:5],
            "health_flaps": (dh.get("correlate", {}) or {}).get("health_flaps", [])[:5],
            "orphaned": dash.get("orphaned_containers", [])[:10],
        }
    return {"up": bool(isinstance(dh, dict) and dh.get("up"))}


def _remote_hosts_digest(c):
    """Compact digest of `collector.remote_hosts` (other docker hosts, read over SSH).

    Per host: its docker digest (same shape as the local one), its Dockhand digest (same
    helper), its Netdata alarms and its Dozzle liveness. An unreachable host says so and
    carries nothing else — never invent health from absent data.
    """
    out = {}
    for key, b in (c.get("remote_hosts") or {}).items():
        if not isinstance(b, dict) or b.get("enabled") is False:
            continue
        entry = {"host": b.get("label") or key, "up": bool(b.get("up"))}
        if b.get("err"):
            entry["err"] = str(b.get("err"))[:200]
        if not b.get("up"):
            entry["docker"] = None
            out[key] = entry
            continue
        dock = b.get("docker") or {}
        if dock:
            entry["docker"] = _docker_digest(dock)
        dh = b.get("dockhand")
        if isinstance(dh, dict):
            entry["dockhand"] = _dockhand_digest(dh)
        nd = b.get("netdata") or {}
        if isinstance(nd, dict) and nd.get("enabled") is not False:
            entry["netdata"] = {"up": bool(nd.get("up")),
                                "alarms_count": nd.get("alarms_count", 0),
                                "alarms_active": (nd.get("alarms_active") or [])[:30]}
            if nd.get("err") and not nd.get("up"):
                entry["netdata"]["err"] = str(nd.get("err"))[:160]
        dz = b.get("dozzle") or {}
        if isinstance(dz, dict) and dz.get("enabled") is not False:
            entry["dozzle"] = {"up": bool(dz.get("up")), "auth": dz.get("auth")}
            if dz.get("err"):
                entry["dozzle"]["err"] = str(dz.get("err"))[:160]
        out[key] = entry
    return out


def summarize_collector(c):
    """Build a compact risk digest so Qwen's context stays small (avoids the 9k-token short-circuit)."""
    out = {"host": c.get("host"), "timestamp": c.get("timestamp")}
    net = c.get("netdata", {})
    out["netdata"] = {"up": net.get("up"), "alarms_count": net.get("alarms_count", 0),
                      "alarms_active": net.get("alarms_active", [])[:30]}
    out["dozzle"] = {"up": c.get("dozzle", {}).get("up", False)}
    # 2026-11-22: a DISABLED source is not a fault. dockpeek was retired 2026-11-13 and its
    # source is off in config; feeding the digest `api_up: false` made the model report
    # "dockpeek service is down" every cycle, which is a finding about our own config.
    peek = c.get("dockpeek", {}) or {}
    out["dockpeek"] = ({"enabled": True, "api_up": peek.get("up", False),
                        "container_running": peek.get("container_running")}
                       if peek.get("enabled", True)
                       else {"enabled": False, "note": "source disabled — not a finding"})

    dock = c.get("docker", {})
    out["docker"] = _docker_digest(dock)
    # 2026-11-22: a host with NO GPU must not hand the model an error to reason about. The
    # collector still runs its probe (and reports `available: false` + "No such file or
    # directory: 'nvidia-smi'"), which read as "GPU monitoring unavailable" every cycle. When
    # gpu_drift is off, say it is OFF and point at where the cards actually are.
    if not Cfg.get("gpu_drift.enabled", True):
        out["gpu"] = {"enabled": False,
                      "note": "GPU monitoring is disabled on this host (no NVIDIA device); the "
                              "ollama box's cards are covered by the federation node 'ollamabox'"}
    else:
        out["gpu"] = c.get("gpu", {})
    # Dockhand desired-state drift — compact so it stays out of the token budget.
    out["dockhand"] = _dockhand_digest(c.get("dockhand", {}))
    # Other docker hosts (the ollama box): containers, Dockhand drift, Netdata alarms, Dozzle.
    # Informational only — every action verb acts on THIS host (see prompt.txt).
    remote = _remote_hosts_digest(c)
    if remote:
        out["remote_hosts"] = remote
    # Hatchdoor vault drift — compact so it stays out of the token budget.
    vd = c.get("vault_drift", {})
    if isinstance(vd, dict) and vd.get("up"):
        ctx = vd.get("context_nodes", {}) or {}
        vcounts = (vd.get("classify", {}) or {}).get("counts", {}) or {}
        vorphans = ctx.get("orphans", []) or []
        vbroken = ctx.get("broken_links", []) or []
        counts = {k: int(vcounts.get(k) or 0)
                  for k in ("orphans", "broken_links", "stale_metadata", "needs_review")}
        if not vcounts:
            # Producer shipped no counts block: fall back to what is visible, never invent.
            counts["orphans"] = len(vorphans)
            counts["broken_links"] = len(vbroken)
            counts["needs_review"] = int(ctx.get("needs_review_count") or 0)
        out["vault_drift"] = {
            "up": True,
            "attention": ctx.get("attention"),
            "findings_total": int(ctx.get("drift_count") or 0),
            "counts": counts,
            # `*_sample` names the cap in the KEY, and `counts` carries the real totals: a bare
            # `orphans` list cut to 4 read to the model as "4 orphaned notes" against 10
            # (measured 2026-12-03), and it then blamed all 15 findings on orphans.
            "orphans_sample": vorphans[:4],
            "broken_links_sample": vbroken[:6],
            "stale": bool(vd.get("stale")),
        }
    else:
        out["vault_drift"] = {"up": bool(isinstance(vd, dict) and vd.get("up"))}
    # GPU driver reconcile: the apt hook's log + the LIVE module comparison. Carries the
    # state even when the log is unreadable, because a live mismatch is the actionable half.
    gr = c.get("gpu_reconcile", {})
    grc = (gr.get("context_nodes") or {}) if isinstance(gr, dict) else {}
    out["gpu_reconcile"] = {
        "up": bool(isinstance(gr, dict) and gr.get("up")),
        "state": grc.get("state"),
        "attention": grc.get("attention"),
        "loaded": grc.get("loaded"),
        "disk": grc.get("disk"),
        "last_event": grc.get("last_event_kind"),
        "holders": (grc.get("holders") or [])[:4],
        "remedy": (grc.get("remedy") or "")[:200],
    }
    vm = c.get("vm", {})
    out["vm"] = {"uptime_load": vm.get("uptime_load"), "disk_used_percent": vm.get("disk_used_percent"),
                 "memory": (vm.get("memory") or "")[:160],
                 "top_by_mem_top5": vm.get("top_by_mem_top5", [])[:5],
                 "syslog_error_count_2min": vm.get("syslog_error_count_2min"),
                 "syslog_last2min_error_lines": (vm.get("syslog_last2min_error_lines") or [])[:20]}
    return out


if __name__ == "__main__":
    sys.exit(main())