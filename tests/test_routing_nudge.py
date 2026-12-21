"""Deterministic routing nudge (AgentRuntime._routing_nudge).

The standing Route-don't-do doctrine in the gate prompt is not enough for
small brains (eval runs kept showing coding tasks done inline, never
delegated). The nudge adds a just-in-time system note right before the user
turn when the request smells like routed work — keyword-driven, no LLM call.
"""
import pytest
import yaml

from runtime.loop import AgentRuntime


def _rt(tmp_path, extra_cfg=None, overrides=None):
    (tmp_path / "prompts").mkdir(exist_ok=True)
    (tmp_path / "prompts" / "sys.md").write_text("SYS")
    cfg = {
        "orchestrator": {"litellm_base": "http://127.0.0.1:1",
                         "model": "local-orchestrator",
                         "system_prompt": "prompts/sys.md"},
        "trace": {"db_path": str(tmp_path / "trace.db"), "log_content": False},
        "costs": {},
        "budgets": {},
    }
    if extra_cfg:
        cfg.update(extra_cfg)
    cdir = tmp_path / "config"
    cdir.mkdir(exist_ok=True)
    (cdir / "runtime.yaml").write_text(yaml.safe_dump(cfg))
    return AgentRuntime(cdir / "runtime.yaml", config_overrides=overrides)


@pytest.mark.asyncio
async def test_coding_request_nudges_delegate(tmp_path):
    rt = _rt(tmp_path)
    note, _meta = await rt._routing_nudge("Please implement a retry parser and fix this code.")
    assert note is not None
    assert "specialist.delegate" in note
    assert "Do NOT" in note  # the no-inline-implementation clause


@pytest.mark.asyncio
async def test_plain_question_gets_no_nudge(tmp_path):
    rt = _rt(tmp_path)
    assert (await rt._routing_nudge("what is the capital of France?"))[0] is None
    # Tool-loading keywords that are NOT nudge keywords must stay silent:
    # "run" loads the code namespace but must not talk the brain into
    # delegating a non-coding request.
    assert (await rt._routing_nudge("run a web search for today's news"))[0] is None


@pytest.mark.asyncio
async def test_security_tag_with_preset_not_live(tmp_path):
    """The delegate owns the swap and restoration of the previous model."""
    rt = _rt(tmp_path, {
        "models": {
            "presets": {
                "dolphin": {
                    "alias": "local-dolphin",
                    "port": 1,          # nothing answers here → not live
                    "strengths": ["security"],
                },
            },
        },
    })
    note, _meta = await rt._routing_nudge("check this app for sql injection vulnerabilities")
    assert note is not None
    assert "security" in note
    assert "specialist.delegate" in note and "model.use" not in note
    assert "dolphin" in note


@pytest.mark.asyncio
async def test_security_tag_without_preset_stays_silent(tmp_path):
    rt = _rt(tmp_path)  # no presets at all → no honest route to offer
    assert (await rt._routing_nudge("check this for exploits"))[0] is None


@pytest.mark.asyncio
async def test_nudge_can_be_disabled(tmp_path):
    rt = _rt(tmp_path, {"tool_selection": {"routing_nudge": {"enabled": False}}})
    assert (await rt._routing_nudge("implement a function"))[0] is None


@pytest.mark.asyncio
async def test_short_acronyms_need_word_boundaries(tmp_path):
    """'source code' contains the substring 'rce' — without word boundaries
    every coding question would get a spurious security nudge."""
    rt = _rt(tmp_path, {
        "models": {"presets": {"dolphin": {
            "alias": "local-dolphin", "port": 1, "strengths": ["security"]}}},
    })
    note, _meta = await rt._routing_nudge("review this source code for style")
    assert note is None or "security" not in note
    # a real acronym mention still fires
    note, _meta = await rt._routing_nudge("is this endpoint open to RCE?")
    assert note is not None and "security" in note


@pytest.mark.asyncio
async def test_intrusion_keywords_route_security(tmp_path):
    """tb-intrusion-detection style phrasing must hit the security tag."""
    rt = _rt(tmp_path, {
        "models": {"presets": {"dolphin": {
            "alias": "local-dolphin", "port": 1, "strengths": ["security"]}}},
    })
    note, _meta = await rt._routing_nudge(
        "Create an intrusion detection system for security threats in logs.")
    assert note is not None and "security" in note


@pytest.mark.asyncio
async def test_shipped_config_keywords_cover_the_fallback(tmp_path):
    """Drift guard (audit #12 D2): runtime.yaml's routing_nudge lists are a
    pure OVERRIDE of the code fallback — if they lag it, live installs
    silently lose nudges the tests demonstrate. The shipped lists must
    trigger on the fallback's canonical phrasings."""
    from pathlib import Path

    import yaml as _yaml

    shipped = _yaml.safe_load((Path(__file__).resolve().parent.parent
                               / "config" / "runtime.yaml")
                              .read_text(encoding="utf-8"))
    routing = (shipped.get("tool_selection") or {}).get("routing_nudge") or {}
    rt = _rt(tmp_path, {
        "tool_selection": {"routing_nudge": routing},
        "models": {"presets": {"dolphin": {
            "alias": "local-dolphin", "port": 1, "strengths": ["security"]}}},
    })
    # fallback-only code keyword
    note, _meta = await rt._routing_nudge("write a small shell script that pings the NAS")
    assert note is not None and "specialist.delegate" in note
    # fallback-only security stems
    note, _meta = await rt._routing_nudge(
        "Create an intrusion detection system for security threats.")
    assert note is not None and "security" in note
    note, _meta = await rt._routing_nudge("walk me through the incident response plan")
    assert note is not None and "security" in note


# ---- route_request plugin hook ---------------------------------------------

@pytest.fixture
def _hook_cleanup():
    from runtime import hooks
    yield
    hooks.clear()


@pytest.mark.asyncio
async def test_route_request_hook_routes(tmp_path, _hook_cleanup):
    """A plugin returning a strength tag routes the run on it — same
    delegate/swap-in wording as the keyword path, no keyword matching."""
    from runtime import hooks
    hooks.register("route_request", lambda msg, cfg: "security")
    rt = _rt(tmp_path, {
        "models": {"presets": {"dolphin": {
            "alias": "local-dolphin", "port": 1, "strengths": ["security"]}}},
    })
    note, _meta = await rt._routing_nudge("what is the weather today?")
    assert note is not None and "security" in note and "dolphin" in note


@pytest.mark.asyncio
async def test_route_request_hook_replaces_keywords(tmp_path, _hook_cleanup):
    """Classifier-routed runs skip the keyword router: 'implement' would
    keyword-route to coding, but the plugin's tag wins alone."""
    from runtime import hooks
    hooks.register("route_request", lambda msg, cfg: "research")
    rt = _rt(tmp_path, {
        "models": {"presets": {"scholar": {
            "alias": "local-scholar", "port": 1, "strengths": ["research"]}}},
    })
    note, _meta = await rt._routing_nudge("implement a parser and fix this code")
    assert note is not None and "research" in note
    assert "Do NOT" not in note        # the coding keyword clause did not fire


@pytest.mark.asyncio
async def test_route_request_none_falls_back_to_keywords(tmp_path):
    from runtime import hooks
    try:
        hooks.register("route_request", lambda msg, cfg: None)
        rt = _rt(tmp_path)
        note, _meta = await rt._routing_nudge("Please implement a retry parser and fix this code.")
        assert note is not None and "specialist.delegate" in note
    finally:
        hooks.clear()


@pytest.mark.asyncio
async def test_route_request_raising_hook_is_swallowed(tmp_path):
    from runtime import hooks

    def _boom(msg, cfg):
        raise RuntimeError("plugin exploded")

    try:
        hooks.register("route_request", _boom)
        rt = _rt(tmp_path)
        assert (await rt._routing_nudge("what is the capital of France?"))[0] is None
    finally:
        hooks.clear()


@pytest.mark.asyncio
async def test_unavailable_hook_tag_remains_telemetry_pick(tmp_path, _hook_cleanup):
    from runtime import hooks
    hooks.register("route_request", lambda msg, cfg: "research")
    rt = _rt(tmp_path)                         # no research preset/live route
    note, meta = await rt._routing_nudge("implement a parser and fix this code")
    assert note is not None and "coding work" in note
    assert meta["tag"] == "research"
    assert meta["note_source"] == "keyword"
    assert meta["keyword_tags"] == ["coding"]


def test_dotted_override_replaces_null_intermediate(tmp_path):
    rt = _rt(tmp_path, {"security": None},
             overrides={"security.admin_only_tools": ["custom.tool"]})
    assert rt.config["security"] == {"admin_only_tools": ["custom.tool"]}


# ---- route_decision telemetry (audit #23 follow-up) ------------------------

@pytest.mark.asyncio
async def test_meta_keyword_source_and_baseline(tmp_path):
    """Keyword-routed note: meta names source=keyword, the first tag, and
    the full keyword hit list."""
    rt = _rt(tmp_path)
    note, meta = await rt._routing_nudge("Please implement a retry parser and fix this code.")
    assert note is not None
    assert meta["source"] == "keyword" and meta["tag"] == "coding"
    assert "coding" in meta["keyword_tags"]


@pytest.mark.asyncio
async def test_meta_none_for_plain_chat(tmp_path):
    rt = _rt(tmp_path)
    note, meta = await rt._routing_nudge("what is the capital of France?")
    assert note is None
    assert meta["source"] == "none" and meta["keyword_tags"] == []


@pytest.mark.asyncio
async def test_meta_hook_dict_carries_confidence_and_keyword_baseline(
        tmp_path, _hook_cleanup):
    """A dict-returning hook (jev shape) routes with its tag + confidence in
    meta — and the keyword baseline is STILL computed, so hook-vs-keyword
    agreement is measurable from the route_decision event alone."""
    from runtime import hooks
    hooks.register("route_request", lambda msg, cfg: {
        "tag": "research", "confidence": 0.93, "source": "jev"})
    rt = _rt(tmp_path, {
        "models": {"presets": {"scholar": {
            "alias": "local-scholar", "port": 1, "strengths": ["research"]}}},
    })
    note, meta = await rt._routing_nudge("implement a parser and fix this code")
    assert note is not None and "research" in note
    assert meta["source"] == "jev" and meta["tag"] == "research"
    assert meta["confidence"] == 0.93
    assert "coding" in meta["keyword_tags"]     # the baseline that lost
    assert isinstance(meta["latency_ms"], int)


@pytest.mark.asyncio
async def test_meta_hook_str_still_accepted(tmp_path, _hook_cleanup):
    """Backcompat: a bare-string hook return routes with no confidence."""
    from runtime import hooks
    hooks.register("route_request", lambda msg, cfg: "security")
    rt = _rt(tmp_path, {
        "models": {"presets": {"dolphin": {
            "alias": "local-dolphin", "port": 1, "strengths": ["security"]}}},
    })
    note, meta = await rt._routing_nudge("check this for exploits")
    assert note is not None and "security" in note
    assert meta["tag"] == "security" and "confidence" not in meta


@pytest.mark.asyncio
async def test_writing_uses_automatic_swap(tmp_path):
    rt = _rt(tmp_path, {"models": {"presets": {"writer": {
        "alias": "local-writer", "port": 1, "strengths": ["writing"],
    }}}})
    note, _ = await rt._routing_nudge("Please draft an email to Sam.")
    assert 'strength="writing"' in note and "specialist.delegate" in note
    assert "model.use" not in note


@pytest.mark.asyncio
@pytest.mark.parametrize("gpu", ["0", "0,1", ""])
async def test_cold_coder_arms_delegate_gate_on_any_topology(tmp_path, monkeypatch, gpu):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from tools.model import catalog

    rt = _rt(tmp_path)
    monkeypatch.setattr(catalog, "_live_routes", AsyncMock(return_value=[]))
    monkeypatch.setattr(rt.registry, "get", lambda name: object())
    config = {"models": {"presets": {
        "brain": {"alias": "local-orchestrator", "gpu": gpu},
        "best": {"alias": "local-specialist", "gpu": gpu, "strengths": ["coding"]},
    }, "slots": {"brain": "brain"}}}
    state = SimpleNamespace(allowed={"specialist.delegate"}, delegate_ok=False)
    await rt._arm_delegate_gates(state, user_message="implement this", depth=0,
                                 emit=AsyncMock(), config=config)
    assert state.delegate_ok
    assert config["models"]["slots"] == {"brain": "brain"}


@pytest.mark.asyncio
async def test_note_prefers_stopped_writer_to_live_generalist(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from tools.model import catalog

    rt = _rt(tmp_path)
    live = {"alias": "local-general", "strengths": ["allround"]}
    config = {"models": {"presets": {
        "general": live, "preferred": {"alias": "local-specialist", "strengths": ["writing"]}}}}
    monkeypatch.setattr(catalog, "_live_routes", AsyncMock(return_value=[dict(live, preset="general")]))
    note = await rt._strength_route_note("writing", config)
    assert "preferred" in note and "specialist.delegate" in note
    assert "local-general" not in note and "model.use" not in note
