"""Model-turn body construction: chat_template_kwargs is llama.cpp-only.

Anthropic (and other cloud providers) reject that param — "Extra inputs are not
permitted" — so it must be sent to local models only. These lock the gating.
"""
from runtime.loop import _is_local_model, _turn_body

MSGS = [{"role": "user", "content": "hi"}]
TOOLS = [{"type": "function", "function": {"name": "x"}}]


def test_is_local_model():
    assert _is_local_model("local-orchestrator")
    assert _is_local_model("local-specialist")
    assert not _is_local_model("claude-haiku")
    assert not _is_local_model("qwen-max")
    assert not _is_local_model("gemini-pro")
    assert not _is_local_model(None) and not _is_local_model("")


def test_local_gets_chat_template_kwargs():
    b = _turn_body("local-orchestrator", MSGS, TOOLS, None, think=False, stream=False)
    assert b["chat_template_kwargs"] == {"enable_thinking": False}
    assert b["model"] == "local-orchestrator" and b["tool_choice"] == "auto"


def test_empty_tools_omit_tool_fields():
    b = _turn_body("local-orchestrator", MSGS, [], None, think=False, stream=False)
    assert "tools" not in b
    assert "tool_choice" not in b
    b = _turn_body("local-orchestrator", MSGS, TOOLS, None, think=False, stream=False)
    assert b["tools"] == TOOLS and b["tool_choice"] == "auto"


def test_cloud_omits_chat_template_kwargs():
    # the exact case from the incident: a sub-agent on claude-haiku
    b = _turn_body("claude-haiku", MSGS, TOOLS, None, think=True, stream=False)
    assert "chat_template_kwargs" not in b
    for m in ("qwen-max", "gemini-pro", "claude-sonnet"):
        assert "chat_template_kwargs" not in _turn_body(m, MSGS, TOOLS, None, True, False)


def test_streaming_adds_stream_keys_but_still_gates_template():
    local = _turn_body("local-orchestrator", MSGS, TOOLS, None, True, stream=True)
    assert local["stream"] is True and local["stream_options"] == {"include_usage": True}
    assert "chat_template_kwargs" in local
    cloud = _turn_body("claude-haiku", MSGS, TOOLS, None, True, stream=True)
    assert cloud["stream"] is True and "chat_template_kwargs" not in cloud


def test_sampler_params_merge():
    b = _turn_body("local-orchestrator", MSGS, TOOLS, {"temperature": 0.5}, True, False)
    assert b["temperature"] == 0.5


def test_disable_fallbacks_is_an_explicit_router_control():
    b = _turn_body("local-specialist", MSGS, TOOLS,
                   {"disable_fallbacks": True}, True, False)
    assert b["disable_fallbacks"] is True
    b = _turn_body("local-specialist", MSGS, TOOLS, None, True, False)
    assert "disable_fallbacks" not in b


def test_request_scoped_fallback_chain_is_forwarded():
    chain = [{"local-specialist": ["local-preset-coder", "local-preset-brain"]}]
    b = _turn_body("local-specialist", MSGS, TOOLS,
                   {"fallbacks": chain}, True, False)
    assert b["fallbacks"] == chain
    b = _turn_body("local-specialist", MSGS, TOOLS, None, True, False)
    assert "fallbacks" not in b


def test_extra_local_aliases_count_as_local():
    # serve.start'd models under a custom (non local-*) alias get the thinking
    # switch via the extra_local set (the local_concurrency keys by convention).
    extra = frozenset({"tess", "orchestrator-dev"})
    assert _is_local_model("tess", extra)
    assert not _is_local_model("tess")                     # prefix rule alone misses it
    assert not _is_local_model("glm-5.2", extra)
    b = _turn_body("tess", MSGS, TOOLS, None, True, False, extra_local=extra)
    assert b["chat_template_kwargs"] == {"enable_thinking": True}
    b = _turn_body("tess", MSGS, TOOLS, None, True, False)
    assert "chat_template_kwargs" not in b


def test_think_switch_narrows_local_aliases():
    # Adopted vLLM/Ollama endpoints are excluded from the jinja thinking switch
    # unless the admin opts in (preset caps.thinking) — loop.py computes the set.
    ts = frozenset({"local-orchestrator"})
    b = _turn_body("local-specialist", MSGS, TOOLS, None, True, False,
                   think_switch=ts)
    assert "chat_template_kwargs" not in b
    b = _turn_body("local-orchestrator", MSGS, TOOLS, None, True, False,
                   think_switch=ts)
    assert b["chat_template_kwargs"] == {"enable_thinking": True}
    # None = legacy behavior (every local alias gets the switch)
    b = _turn_body("local-specialist", MSGS, TOOLS, None, True, False,
                   think_switch=None)
    assert "chat_template_kwargs" in b


def test_reasoning_budget_local_only():
    # reasoning_budget_tokens (llama.cpp per-request thinking cap — verified
    # engaging where the --reasoning-budget server flag did not) follows the
    # same local-only gate as chat_template_kwargs: cloud providers reject
    # unknown params. None/0 = send nothing (server default applies).
    b = _turn_body("local-orchestrator", MSGS, TOOLS, None, True, False,
                   reasoning_budget=4096)
    assert b["reasoning_budget_tokens"] == 4096
    b = _turn_body("claude-haiku", MSGS, TOOLS, None, True, False,
                   reasoning_budget=4096)
    assert "reasoning_budget_tokens" not in b
    b = _turn_body("local-orchestrator", MSGS, TOOLS, None, True, False,
                   reasoning_budget=None)
    assert "reasoning_budget_tokens" not in b
    # custom local alias via extra_local also gets it
    b = _turn_body("tess", MSGS, TOOLS, None, True, False,
                   extra_local=frozenset({"tess"}), reasoning_budget=2048)
    assert b["reasoning_budget_tokens"] == 2048


def test_system_first_preserves_prefix_and_keeps_later_notes_in_place():
    messages = [
        {"role": "system", "content": "base"},
        {"role": "system", "content": "date"},
        {"role": "user", "content": "work"},
        {"role": "assistant", "content": "working"},
        {"role": "system", "content": "guard"},
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": "call-1", "type": "function",
                         "function": {"name": "code.run", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call-1"},
        {"role": "user", "content": "continue"},
    ]
    b = _turn_body("local-preset-flash", messages, TOOLS, None, True, False,
                   system_first=True)
    assert b["messages"] == [
        {"role": "system", "content": "base"},
        {"role": "user", "content": "[System note]\ndate"},
        {"role": "user", "content": "work"},
        {"role": "assistant", "content": "working"},
        {"role": "user", "content": "[System note]\nguard"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "call-1", "type": "function",
                         "function": {"name": "code.run", "arguments": "{}"}}]},
        {"role": "tool", "content": "", "tool_call_id": "call-1"},
        {"role": "user", "content": "continue"},
    ]
    assert _turn_body("local-orchestrator", messages, TOOLS, None, True,
                      False)["messages"] is messages


def test_system_first_skips_empty_system_messages():
    messages = [
        {"role": "system", "content": "base"},
        {"role": "system", "content": ""},
        {"role": "system", "content": None},
        {"role": "system", "content": "guard"},
        {"role": "user", "content": "work"},
    ]
    b = _turn_body("local-preset-flash", messages, TOOLS, None, True, False,
                   system_first=True)
    assert b["messages"][0] == {"role": "system", "content": "base"}
    assert b["messages"][1] == {"role": "user", "content": "[System note]\nguard"}
    assert b["messages"][2] == {"role": "user", "content": "work"}


def test_sampler_body_whitelist_and_empty_passthrough():
    from runtime.loop import _sampler_body

    assert _sampler_body(None) == {}
    assert _sampler_body({}) == {}
    assert _sampler_body({"temperature": 0.8, "top_p": 0.95, "top_k": None,
                          "bogus": 1, "seed": 0}) == {
        "temperature": 0.8, "top_p": 0.95, "seed": 0}
    assert _sampler_body({"temperature": 0.2, "top_k": 40, "repeat_penalty": 1.1,
                          "min_p": 0.05, "presence_penalty": 0.5}) == {
        "temperature": 0.2, "top_k": 40, "repeat_penalty": 1.1,
        "min_p": 0.05, "presence_penalty": 0.5}
