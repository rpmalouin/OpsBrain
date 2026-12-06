"""
Ops Brain - per-model ollama selection + the `think` capability gate.

Regression cover for the Sep 2026 model swap: the operator replaced the ollama model
set, the old resolver substituted an unconfigured 7B ("any qwen"), and ollama answered
think=true with HTTP 400 "does not support thinking" — so the hourly reasoner stage
failed while actions kept replaying a stale decision doc.

  - reasoner.pick_model / resolve_model    (only config-named models, never a guess)
  - reasoner.fetch_capabilities            (/api/show -> "thinking")
  - reasoner.decide_think / build_body     (think per model, never format=json)
  - reasoner.call_ollama                   (400 -> retry once without think)
  - actions.reasoner_decision_state        (stale snapshot -> LLM half suppressed)

No live ollama, docker, or GPU is touched.

Run:  python3 -m pytest -q   (from /appdata/OpsBrain)
"""
import io
import json
import sys
import urllib.error
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from common import Cfg                      # noqa: E402
import reasoner.reasoner as R               # noqa: E402
import hermes_actions.actions as A          # noqa: E402

PRIMARY = "qwen3:14b-64k"
FALLBACK = "deepseek-r1:7b"
ALT = "qwen2.5-7b-128k:latest"


class _NullLog:
    """The suite must not write into the LIVE logs/opsbrain.log (R.log is the shared logger)."""

    def info(self, *a, **k):
        pass

    def warning(self, *a, **k):
        pass

    def error(self, *a, **k):
        pass

    def debug(self, *a, **k):
        pass


@pytest.fixture(autouse=True)
def cfg(monkeypatch):
    """Config identical in shape to config/ops_brain.yaml (ollama + floor)."""
    monkeypatch.setattr(R, "log", _NullLog())
    monkeypatch.setattr(A, "log", _NullLog())
    monkeypatch.setattr(A, "NOTIF_FILE", Path("/dev/null"), raising=False)
    monkeypatch.setattr(A, "STATE_FILE", Path("/dev/null"), raising=False)
    monkeypatch.setattr(Cfg, "data", {
        "hostname": "testvm",
        "ollama": {
            "url": "http://localhost:11434/api/generate",
            "model": PRIMARY,
            "fallback_model": FALLBACK,
            "alt_models": [ALT],
            "think": True,
            "timeout": 120,
            "options": {"temperature": 0.2, "num_ctx": 65536, "keep_alive": "5m"},
        },
        "actions": {"qwen_confidence_floor": 0.6},
    })
    R._CAP_CACHE.clear()
    R._LAST_CALL.clear()
    yield


# ------------------------------------------------------------------ model selection
def test_pick_model_prefers_primary():
    avail = {PRIMARY, FALLBACK, ALT}
    assert R.pick_model(avail, PRIMARY, FALLBACK, [ALT]) == PRIMARY


def test_pick_model_falls_back_to_configured_secondary():
    assert R.pick_model({FALLBACK, ALT}, PRIMARY, FALLBACK, [ALT]) == FALLBACK


def test_pick_model_uses_configured_alt_last():
    assert R.pick_model({ALT}, PRIMARY, FALLBACK, [ALT]) == ALT


def test_pick_model_never_substitutes_unconfigured_model():
    """The exact Sep 2026 failure: primary+fallback gone, other models installed."""
    avail = {"qwen2.5-7b-128k:latest", "deepseek-r1:7b", "qwen3:8b", "llama3:8b"}
    assert R.pick_model(avail, PRIMARY, "qwen2.5-coder:14b", []) is None


def test_pick_model_normalizes_latest_suffix():
    assert R.pick_model({"qwen3:14b-64k:latest"}, PRIMARY, None, []) == "qwen3:14b-64k:latest"
    assert R.pick_model({"deepseek-r1:7b:latest"}, PRIMARY, FALLBACK, []) == "deepseek-r1:7b:latest"


def test_pick_model_ignores_empty_config_entries():
    assert R.pick_model({ALT}, PRIMARY, None, [None, "", ALT]) == ALT


def test_resolve_model_accepts_declared_alt(monkeypatch):
    monkeypatch.setattr(R, "fetch_available_models",
                        lambda timeout=5: {"qwen2.5-7b-128k:latest", "deepseek-r1-7b-128k:latest"})
    # alt_models also declares qwen2.5-7b-128k, so this config DOES accept it
    assert R.resolve_model() == ALT


def test_resolve_model_none_when_nothing_configured_matches(monkeypatch):
    monkeypatch.setattr(R, "fetch_available_models", lambda timeout=5: {"llama3:8b"})
    assert R.resolve_model() is None


def test_resolve_model_none_when_tags_unreachable(monkeypatch):
    def boom(timeout=5):
        raise OSError("connection refused")
    monkeypatch.setattr(R, "fetch_available_models", boom)
    assert R.resolve_model() is None


# ------------------------------------------------------------- thinking capability
def test_decide_think_thinking_model():
    send, why = R.decide_think(PRIMARY, True, {"completion", "tools", "thinking"})
    assert send is True and "thinking model" in why


def test_decide_think_non_thinking_model_is_omitted():
    """qwen2.5 has no thinking capability -> ollama 400s if we send think."""
    send, why = R.decide_think("qwen2.5-7b-128k:latest", True, {"completion", "tools"})
    assert send is False and "thinking" in why


def test_decide_think_unknown_capability_keeps_config_behaviour():
    send, _ = R.decide_think(PRIMARY, True, None)
    assert send is True


def test_decide_think_config_can_disable():
    send, why = R.decide_think(PRIMARY, False, {"thinking"})
    assert send is False and "disabled" in why


def test_build_body_sends_think_but_never_format_json():
    body = R.build_body(PRIMARY, "p", {"num_ctx": 65536}, "5m", True)
    assert body["think"] is True
    assert "format" not in body          # format=json + think=true -> bare {}
    assert body["options"] == {"num_ctx": 65536}
    assert body["keep_alive"] == "5m" and body["stream"] is False


def test_build_body_omits_think_for_non_thinking():
    assert "think" not in R.build_body(ALT, "p", {}, "5m", False)


# ------------------------------------------------------------------- call_ollama
class _Resp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_error(code, detail):
    return urllib.error.HTTPError("http://localhost:11434/api/generate", code,
                                  "Bad Request", {}, io.BytesIO(detail.encode()))


def test_call_ollama_sends_think_for_thinking_model(monkeypatch):
    bodies = []

    def urlopen(req, timeout=None):
        bodies.append(json.loads(req.data.decode()))
        return _Resp({"response": "{}", "eval_count": 2})

    monkeypatch.setattr(R.urllib.request, "urlopen", urlopen)
    R.call_ollama("prompt", PRIMARY, supports_thinking={"completion", "thinking"})
    assert bodies[0]["think"] is True
    assert R._LAST_CALL["thinking"] is True


def test_call_ollama_omits_think_for_non_thinking_model(monkeypatch):
    bodies = []

    def urlopen(req, timeout=None):
        bodies.append(json.loads(req.data.decode()))
        return _Resp({"response": '{"confidence": 0.9}'})

    monkeypatch.setattr(R.urllib.request, "urlopen", urlopen)
    R.call_ollama("prompt", ALT, supports_thinking={"completion", "tools"})
    assert "think" not in bodies[0]
    assert R._LAST_CALL["thinking"] is False


def test_call_ollama_retries_once_without_think_on_400(monkeypatch):
    """Belt & braces for ollama builds that don't advertise capabilities."""
    bodies = []

    def urlopen(req, timeout=None):
        body = json.loads(req.data.decode())
        bodies.append(body)
        if body.get("think"):
            raise _http_error(400, '{"error":"\\"m:latest\\" does not support thinking"}')
        return _Resp({"response": '{"confidence": 0.8}'})

    monkeypatch.setattr(R.urllib.request, "urlopen", urlopen)
    resp = R.call_ollama("prompt", "m:latest", supports_thinking=None)  # capability unknown
    assert len(bodies) == 2 and bodies[0]["think"] is True and "think" not in bodies[1]
    assert resp["response"].startswith("{")
    assert R._LAST_CALL["thinking"] is False


def test_call_ollama_propagates_unrelated_400(monkeypatch):
    def urlopen(req, timeout=None):
        raise _http_error(400, '{"error":"invalid options"}')

    monkeypatch.setattr(R.urllib.request, "urlopen", urlopen)
    with pytest.raises(urllib.error.HTTPError):
        R.call_ollama("prompt", PRIMARY, supports_thinking={"thinking"})


# ------------------------------------------------- stale reasoner decision guard
def _coll(ts="2026-09-14T15:39:00Z"):
    return {"timestamp": ts, "docker": {"containers": []}}


def test_reasoner_decision_state_fresh_snapshot():
    ok, why = A.reasoner_decision_state({"timestamp": "2026-09-14T15:39:00Z", "confidence": 0.9},
                                        _coll())
    assert ok is True and why == ""


def test_reasoner_decision_state_detects_stale_snapshot():
    ok, why = A.reasoner_decision_state({"timestamp": "2026-09-14T12:39:00Z", "confidence": 0.85},
                                        _coll("2026-09-14T15:39:00Z"))
    assert ok is False and "12:39" in why and "15:39" in why


def test_reasoner_decision_state_rejects_missing_or_empty():
    assert A.reasoner_decision_state({}, _coll())[0] is False
    assert A.reasoner_decision_state({"confidence": 0.9}, _coll())[0] is False
    assert A.reasoner_decision_state(None, _coll())[0] is False


def test_reasoner_decision_state_tolerates_missing_collector_timestamp():
    """A collector doc without a timestamp must not disable the LLM half outright."""
    assert A.reasoner_decision_state({"timestamp": "2026-09-14T15:39:00Z"}, {})[0] is True


# ------------------------------------------------- extract_json resilience
def test_extract_json_plain_object():
    assert R.extract_json('{"confidence": 0.9}')["confidence"] == 0.9


def test_extract_json_fenced_block():
    raw = 'Here you go:\n```json\n{"confidence": 0.7, "warnings": ["a"]}\n```\n'
    assert R.extract_json(raw)["warnings"] == ["a"]


def test_extract_json_recovers_from_prose_wrapped_objects():
    """deepseek-r1 intermittently emits a scratch object before the real answer."""
    raw = ('Reviewing {"note": "scratch"}\nFinal answer:\n'
           '{"confidence": 0.82, "summary": "ok", "actions": []}')
    assert R.extract_json(raw)["confidence"] == 0.82


def test_extract_json_prefers_latest_decision_object():
    raw = ('{"confidence": 0.1, "summary": "first"}\n{"confidence": 0.9, "summary": "second"}')
    assert R.extract_json(raw)["summary"] == "second"


def test_extract_json_raises_without_object():
    with pytest.raises(ValueError):
        R.extract_json("no json here at all")


# ------------------------------------------------- below-floor raw capture (diagnostics)
class _StubCfg:
    """Hermetic Cfg for main(): the real Cfg.load would read the repo config and, worse,
    write the LIVE logs/reasoner_result.json."""

    def __init__(self, out_path):
        self._out = out_path
        self.data = {"hostname": "testvm", "actions": {"qwen_confidence_floor": 0.6},
                     "paths": {}}

    def load(self, path=None):
        return self.data

    def get(self, dotted, default=None):
        node = self.data
        for key in dotted.split("."):
            if not isinstance(node, dict) or key not in node:
                return default
            node = node[key]
        return node

    def resolve(self, dotted, base=None):
        return self._out


def _run_reasoner_main(tmp_path, monkeypatch, response, eval_count=11):
    """Exercise R.main() end to end with a stubbed ollama and a temp output path."""
    (tmp_path / "logs").mkdir(exist_ok=True)
    coll = tmp_path / "collector.json"
    coll.write_text(json.dumps({"timestamp": "2026-10-10T19:02:31+00:00"}))
    out = tmp_path / "logs" / "reasoner_result.json"
    monkeypatch.setattr(R, "REPO", tmp_path)
    monkeypatch.setattr(R, "Cfg", _StubCfg(out))
    monkeypatch.setattr(R, "resolve_model", lambda *a, **k: PRIMARY)
    monkeypatch.setattr(R, "fetch_capabilities", lambda *a, **k: {"completion", "thinking"})
    monkeypatch.setattr(R, "summarize_collector", lambda c: {"host": "testvm"})
    monkeypatch.setattr(R, "call_ollama",
                        lambda *a, **k: {"response": response, "eval_count": eval_count})
    monkeypatch.setattr(sys, "argv", ["reasoner.py", "--collector", str(coll)])
    monkeypatch.delenv("OPSBRAIN_MODEL", raising=False)
    assert R.main() == 0
    return out, tmp_path / "logs" / R.LOW_CONF_FILE


def test_low_confidence_capture_writes_the_raw_text(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "REPO", tmp_path)
    (tmp_path / "logs").mkdir()
    raw = '{"confidence": 0.0, "summary": "The system is in a healthy state"}'
    rec = R.capture_low_confidence({"response": raw, "eval_count": 37},
                                   {"confidence": 0.0, "warnings": [], "actions": [],
                                    "summary": "healthy"},
                                   PRIMARY, "2026-10-10T19:02:31+00:00", 0.6)
    line = json.loads((tmp_path / "logs" / R.LOW_CONF_FILE).read_text().strip())
    assert line["confidence"] == 0.0 and line["floor"] == 0.6
    assert line["model"] == PRIMARY and line["eval_count"] == 37
    assert line["snapshot"] == "2026-10-10T19:02:31+00:00"
    assert line["raw"] == raw and line["raw_chars"] == len(raw)
    assert rec["raw"] == raw


def test_low_confidence_capture_appends_and_truncates(tmp_path, monkeypatch):
    """The model text is capped but the file grows: a below-floor pattern is the point."""
    monkeypatch.setattr(R, "REPO", tmp_path)
    (tmp_path / "logs").mkdir()
    R.capture_low_confidence({"response": "x" * (R.RAW_KEEP_CHARS + 500), "eval_count": 1},
                             {"confidence": 0.1}, PRIMARY, "s1", 0.6)
    R.capture_low_confidence({"response": "short", "eval_count": 2},
                             {"confidence": 0.2}, PRIMARY, "s2", 0.6)
    lines = (tmp_path / "logs" / R.LOW_CONF_FILE).read_text().strip().splitlines()
    assert len(lines) == 2
    assert len(json.loads(lines[0])["raw"]) == R.RAW_KEEP_CHARS
    assert json.loads(lines[0])["raw_chars"] == R.RAW_KEEP_CHARS + 500
    assert json.loads(lines[1])["raw"] == "short"


def test_main_keeps_raw_text_when_the_decision_is_below_the_floor(tmp_path, monkeypatch):
    """A 0.00 cycle suppresses the LLM half; without this the reason could never be read back."""
    out, low = _run_reasoner_main(
        tmp_path, monkeypatch,
        '{"confidence": 0.0, "summary": "The system is in a healthy state, no findings"}')
    assert low.exists()
    rec = json.loads(low.read_text().strip())
    assert rec["confidence"] == 0.0 and rec["eval_count"] == 11
    assert "healthy state" in rec["raw"]
    assert json.loads(out.read_text())["confidence"] == 0.0      # decision still written


def test_main_captures_nothing_when_the_decision_is_healthy(tmp_path, monkeypatch):
    out, low = _run_reasoner_main(
        tmp_path, monkeypatch,
        '{"confidence": 0.85, "summary": "restart storm on roonserver", "warnings": ["x"]}')
    assert json.loads(out.read_text())["confidence"] == 0.85
    assert not low.exists()


# --- 2026-11-22: the `think` field must be written, not omitted, for a thinking model --------
def test_build_body_sends_think_false_for_a_thinking_model_when_disabled():
    """Omitting `think` is NOT "off" — ollama's default for a thinking model is thinking ON.

    Measured on qwen3.5:27b with the reasoner's own prompt: field absent -> the whole
    num_predict budget went to reasoning and `response` came back empty (twice); with
    `think: false` the same prompt returned valid JSON in ~12 s.
    """
    from reasoner import reasoner as R
    body = R.build_body("qwen3.5:27b", "p", {}, "5m", send_think=False,
                        supports_thinking=["completion", "tools", "thinking"])
    assert body["think"] is False


def test_build_body_keeps_think_true_for_a_thinking_model_when_enabled():
    from reasoner import reasoner as R
    body = R.build_body("qwen3.5:27b", "p", {}, "5m", send_think=True,
                        supports_thinking=["thinking"])
    assert body["think"] is True


def test_build_body_omits_think_for_a_non_thinking_model():
    """A model without the capability 400s on the field, so it must stay out."""
    from reasoner import reasoner as R
    body = R.build_body("qwen2.5-7b-128k", "p", {}, "5m", send_think=False,
                        supports_thinking=["completion", "tools"])
    assert "think" not in body


def test_build_body_unknown_capability_keeps_the_old_shape():
    from reasoner import reasoner as R
    assert "think" not in R.build_body("m", "p", {}, "5m", send_think=False)
    assert R.build_body("m", "p", {}, "5m", send_think=True)["think"] is True


# ------------------------------------------------------------------ vLLM backend (2026-12-06)
# The ollama box's cards went to vLLM on 2026-12-05, so ollama serves qwen3.5:27b on CPU and a
# cycle measured 240-296 s. The reasoner now calls vLLM's OpenAI-compatible endpoint first and
# keeps ollama as the fallback. These tests pin the contract, the mapping back onto the
# /api/generate shape everything downstream reads, and the fallback split (rc=3 vs rc=4).
VLLM = {
    "url": "http://10.1.10.30:8091/v1/chat/completions",
    "model": "qwen3.5-27b",
    "api_key_file": "/dev/null",
    "timeout": 180,
    "max_tokens": 2048,
    "temperature": 0.2,
    "enable_thinking": False,
}


def _cfg_with_vllm(monkeypatch, **over):
    monkeypatch.setattr(Cfg, "data", {
        "hostname": "testvm",
        "ollama": {
            "url": "http://localhost:11434/api/generate",
            "model": PRIMARY,
            "think": True,
            "timeout": 120,
            "options": {"temperature": 0.2},
            "backend": "vllm",
            "vllm": dict(VLLM, **over),
            "fallback_on_error": True,
        },
        "actions": {"qwen_confidence_floor": 0.6},
    })


def test_chat_body_is_one_user_message_with_thinking_off():
    body = R.build_chat_body("qwen3.5-27b", "DIGEST")
    assert body["model"] == "qwen3.5-27b"
    assert body["messages"] == [{"role": "user", "content": "DIGEST"}]
    assert body["stream"] is False
    assert body["max_tokens"] == 2048 and body["temperature"] == 0.2
    # explicit, not inherited: a server restarted without --default-chat-template-kwargs would
    # otherwise spend max_tokens reasoning and answer with empty content
    assert body["chat_template_kwargs"] == {"enable_thinking": False}


def test_chat_body_can_leave_thinking_unspecified(monkeypatch):
    _cfg_with_vllm(monkeypatch, enable_thinking=None)
    assert "chat_template_kwargs" not in R.build_chat_body("m", "p")


def test_from_chat_maps_onto_the_generate_shape():
    out = R._from_chat({
        "choices": [{"message": {"content": '{"confidence":0.9}'}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 40, "completion_tokens": 135},
    })
    assert out["response"] == '{"confidence":0.9}'
    assert out["eval_count"] == 135, "the low-confidence record reads eval_count"
    assert out["done_reason"] == "stop"
    assert out["backend"] == "vllm"


def test_from_chat_joins_content_parts():
    out = R._from_chat({"choices": [{"message": {"content": [{"text": "a"}, {"text": "b"}]}}]})
    assert out["response"] == "ab"


def test_from_chat_refuses_reasoning_with_empty_content():
    """The ollama think:true trap in OpenAI clothes: nothing to parse, so fall back instead."""
    with pytest.raises(ValueError):
        R._from_chat({"choices": [{"message": {"content": "",
                                               "reasoning_content": "thinking..."},
                                   "finish_reason": "length"}]})


def test_backend_order_puts_vllm_first_then_ollama(monkeypatch):
    _cfg_with_vllm(monkeypatch)
    assert R.backend_order() == ["vllm", "ollama"]


def test_backend_order_honours_fallback_off(monkeypatch):
    _cfg_with_vllm(monkeypatch)
    Cfg.data["ollama"]["fallback_on_error"] = False
    assert R.backend_order() == ["vllm"]


def test_backend_order_defaults_to_and_repairs_ollama(monkeypatch):
    _cfg_with_vllm(monkeypatch)
    del Cfg.data["ollama"]["backend"]
    assert R.backend_order() == ["ollama"], "an older config keeps working untouched"
    Cfg.data["ollama"]["backend"] = "VLLM "
    assert R.backend_order() == ["vllm", "ollama"]
    Cfg.data["ollama"]["backend"] = "openai-ish"
    assert R.backend_order() == ["ollama"], "an unknown backend is named and repaired, not guessed"


def test_resolve_vllm_model_accepts_only_the_configured_id(monkeypatch):
    _cfg_with_vllm(monkeypatch)
    monkeypatch.setattr(R, "fetch_vllm_models", lambda timeout=5: {"qwen3.5-27b"})
    assert R.resolve_vllm_model() == "qwen3.5-27b"
    monkeypatch.setattr(R, "fetch_vllm_models", lambda timeout=5: {"some-other-model"})
    assert R.resolve_vllm_model() is None, "never reason with a model nobody configured"


def test_resolve_vllm_model_reports_an_unreachable_endpoint(monkeypatch):
    _cfg_with_vllm(monkeypatch)

    def boom(timeout=5):
        raise OSError("connection refused")

    monkeypatch.setattr(R, "fetch_vllm_models", boom)
    assert R.resolve_vllm_model() is None


def test_call_model_falls_back_to_ollama_when_vllm_fails(monkeypatch):
    _cfg_with_vllm(monkeypatch)
    monkeypatch.setattr(R, "resolve_vllm_model", lambda timeout=5: "qwen3.5-27b")
    monkeypatch.setattr(R, "resolve_model", lambda: PRIMARY)
    monkeypatch.setattr(R, "fetch_capabilities", lambda m, timeout=5: None)

    def dead_vllm(prompt, model):
        raise OSError("vLLM is down")

    ollama_resp = {"response": '{"confidence":0.8}', "eval_count": 12}
    monkeypatch.setattr(R, "call_vllm", dead_vllm)
    monkeypatch.setattr(R, "call_ollama", lambda p, m, supports_thinking=None: ollama_resp)

    resp, model, backend, tried = R.call_model("p", ["vllm", "ollama"])
    assert resp is ollama_resp and model == PRIMARY and backend == "ollama" and tried is True


def test_call_model_reports_no_model_configured(monkeypatch):
    """rc=3 (nothing configured) is a different failure from rc=4 (configured, unreachable)."""
    _cfg_with_vllm(monkeypatch)
    monkeypatch.setattr(R, "resolve_vllm_model", lambda timeout=5: None)
    monkeypatch.setattr(R, "resolve_model", lambda: None)
    resp, _model, _backend, tried = R.call_model("p", ["vllm", "ollama"])
    assert resp is None and tried is False


def test_call_model_marks_a_failed_call(monkeypatch):
    _cfg_with_vllm(monkeypatch)
    monkeypatch.setattr(R, "resolve_vllm_model", lambda timeout=5: "qwen3.5-27b")
    monkeypatch.setattr(R, "resolve_model", lambda: PRIMARY)
    monkeypatch.setattr(R, "fetch_capabilities", lambda m, timeout=5: None)

    def boom(*a, **k):
        raise OSError("dead")

    monkeypatch.setattr(R, "call_vllm", boom)
    monkeypatch.setattr(R, "call_ollama", boom)
    resp, _model, _backend, tried = R.call_model("p", ["vllm", "ollama"])
    assert resp is None and tried is True
