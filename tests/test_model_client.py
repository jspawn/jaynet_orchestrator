"""Retry-on-500 for llama.cpp's server-side tool-call JSON parse failures.

The backend discards the whole generation when a long tool-call argument
isn't valid JSON (unterminated string in a multi-KB fs.write payload) and
answers HTTP 500. One nudged retry saves the run; anything else, and a
second failure, stays a hard error (live: 5/118 eval cases died to this).
"""
import asyncio

import httpx
import pytest

from runtime.model_client import (
    ContextWindowExceeded,
    ModelClientMixin,
    _is_toolcall_json_500,
    _served_mismatch,
)

_LLAMACPP_500 = ('{"error":{"message":"litellm.InternalServerError: '
                 'OpenAIException - Failed to parse tool call arguments as '
                 'JSON: [json.exception.parse_error.101] parse error: '
                 'invalid string: missing closing quote"}}')


class _Resp:
    def __init__(self, status, text="", payload=None):
        self.status_code = status
        self.text = text
        self._payload = payload or {}

    def json(self):
        return self._payload


def _ok(content="done"):
    return _Resp(200, payload={
        "choices": [{"message": {"role": "assistant", "content": content},
                     "finish_reason": "stop"}],
        "usage": {"total_tokens": 3}})


class _FakeRT(ModelClientMixin):
    def __init__(self, responses):
        self.config = {}
        self.model = "local-orchestrator"
        self.litellm_base = "http://litellm"
        self._local_concurrency = {}
        self._model_sems = {}
        self._local_aliases = frozenset()
        self._responses = list(responses)
        self.posts = []
        self.timeouts = []
        self._stream_responses = []
        self.stream_posts = []

    def _auth_headers(self):
        return {}

    def _http_client(self):
        host = self

        class _C:
            async def post(self, url, json=None, headers=None, timeout=None):
                host.posts.append(json)
                host.timeouts.append(timeout)
                return host._responses.pop(0)

            def stream(self, method, url, json=None, headers=None, timeout=None):
                host.stream_posts.append(json)
                host.timeouts.append(timeout)
                return _StreamCtx(host._stream_responses.pop(0))

        return _C()


class _StreamResp:
    def __init__(self, status, text="", lines=()):
        self.status_code = status
        self._text = text.encode()
        self._lines = list(lines)

    async def aread(self):
        return self._text

    def aiter_lines(self):
        async def _gen():
            for line in self._lines:
                yield line
        return _gen()


class _StreamCtx:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *exc):
        return False


_OK_STREAM = [
    'data: {"choices":[{"delta":{"content":"done"},'
    '"finish_reason":"stop"}]}',
    'data: {"usage":{"total_tokens":3}}',
    'data: [DONE]',
]


def _turn(rt, messages):
    return asyncio.run(rt._model_turn(messages, []))


def test_toolcall_json_500_retries_once_with_nudge():
    rt = _FakeRT([_Resp(500, _LLAMACPP_500), _ok()])
    messages = [{"role": "user", "content": "write the file"}]
    out = _turn(rt, messages)
    assert out["message"]["content"] == "done"
    assert len(rt.posts) == 2
    retry_msgs = rt.posts[1]["messages"]
    assert retry_msgs[-1]["role"] == "user"
    assert "not valid JSON" in retry_msgs[-1]["content"]
    assert "smaller fs.write" in retry_msgs[-1]["content"]
    # the caller's history is not polluted with the nudge
    assert messages == [{"role": "user", "content": "write the file"}]


def test_toolcall_json_500_twice_is_a_hard_error():
    rt = _FakeRT([_Resp(500, _LLAMACPP_500), _Resp(500, _LLAMACPP_500)])
    with pytest.raises(RuntimeError, match="LiteLLM 500"):
        _turn(rt, [{"role": "user", "content": "hi"}])
    assert len(rt.posts) == 2   # exactly one retry, never a loop


def test_other_500s_retry_with_backoff_then_raise():
    """Readiness audit BE-3: a generic 5xx (proxy restarting, backend blip)
    IS retried with backoff — un-retried backend blips discarded 172 answers
    in 14 days. The attempts are bounded, then the error surfaces."""
    rt = _FakeRT([_Resp(500, '{"error":{"message":"backend exploded"}}')] * 4)
    rt.config = {"orchestrator": {"transport_retry_delays_s": [0, 0, 0]}}
    with pytest.raises(RuntimeError, match="LiteLLM 500"):
        _turn(rt, [{"role": "user", "content": "hi"}])
    assert len(rt.posts) == 4          # 1 initial + 3 retries, then raise


def test_500_then_ok_recovers_the_turn():
    rt = _FakeRT([_Resp(500, '{"error":{"message":"backend exploded"}}'),
                  _ok()])
    rt.config = {"orchestrator": {"transport_retry_delays_s": [0, 0, 0]}}
    out = _turn(rt, [{"role": "user", "content": "hi"}])
    assert out["message"]["content"] == "done"
    assert len(rt.posts) == 2


def test_connect_error_retries_then_raises():
    """The dominant live failure: httpx.ConnectError while the proxy
    restarts (~11 bounces/day, ~15s dead window each)."""
    import httpx

    class _ConnFailRT(_FakeRT):
        def _http_client(self):
            host = self

            class _C:
                async def post(self, url, json=None, headers=None,
                               timeout=None):
                    host.posts.append(json)
                    raise httpx.ConnectError("All connection attempts failed")
            return _C()

    rt = _ConnFailRT([])
    rt.config = {"orchestrator": {"transport_retry_delays_s": [0, 0]}}
    with pytest.raises(httpx.ConnectError):
        _turn(rt, [{"role": "user", "content": "hi"}])
    assert len(rt.posts) == 3          # 1 initial + 2 retries


def test_4xx_is_never_retried():
    rt = _FakeRT([_Resp(400, '{"error":{"message":"bad request"}}')])
    rt.config = {"orchestrator": {"transport_retry_delays_s": [0, 0, 0]}}
    with pytest.raises(RuntimeError, match="LiteLLM 400"):
        _turn(rt, [{"role": "user", "content": "hi"}])
    assert len(rt.posts) == 1


_CTX_400 = ('{"error":{"message":"litellm.ContextWindowExceededError: '
            'OpenAIException - maximum context length is 65536 tokens"}}')


def test_context_window_400_has_specific_type_and_no_retry():
    rt = _FakeRT([_Resp(400, _CTX_400)])
    rt.config = {"orchestrator": {"transport_retry_delays_s": [0, 0, 0]}}
    with pytest.raises(ContextWindowExceeded, match="LiteLLM 400"):
        _turn(rt, [{"role": "user", "content": "hi"}])
    assert len(rt.posts) == 1


def test_detector_is_specific():
    assert _is_toolcall_json_500(500, _LLAMACPP_500)
    assert not _is_toolcall_json_500(408, _LLAMACPP_500)      # timeout ≠ parse
    assert not _is_toolcall_json_500(500, "model not found")
    assert not _is_toolcall_json_500(429, "tool call parse rate limit")


def test_toolcall_retry_releases_limit1_semaphore():
    """Regression: the retry used to recurse INSIDE `async with guard` — a
    nested acquire of the same semaphore, i.e. a deadlock at limit=1."""
    rt = _FakeRT([_Resp(500, _LLAMACPP_500), _ok()])
    rt._local_concurrency = {"local-orchestrator": 1}
    out = asyncio.run(asyncio.wait_for(
        rt._model_turn([{"role": "user", "content": "x"}], []), timeout=5))
    assert out["message"]["content"] == "done"
    assert len(rt.posts) == 2


def test_streaming_toolcall_json_500_retries_once_with_nudge():
    rt = _FakeRT([])
    rt._stream_responses = [
        _StreamResp(500, _LLAMACPP_500),
        _StreamResp(200, lines=_OK_STREAM),
    ]
    messages = [{"role": "user", "content": "write the file"}]
    out = asyncio.run(rt._model_turn_streaming(messages, [], None))
    assert out["message"]["content"] == "done"
    assert len(rt.stream_posts) == 2
    retry_msgs = rt.stream_posts[1]["messages"]
    assert retry_msgs[-1]["role"] == "user"
    assert "not valid JSON" in retry_msgs[-1]["content"]
    assert messages == [{"role": "user", "content": "write the file"}]


def test_streaming_toolcall_json_500_twice_is_a_hard_error():
    rt = _FakeRT([])
    rt._stream_responses = [
        _StreamResp(500, _LLAMACPP_500),
        _StreamResp(500, _LLAMACPP_500),
    ]
    with pytest.raises(RuntimeError, match="LiteLLM 500"):
        asyncio.run(rt._model_turn_streaming(
            [{"role": "user", "content": "hi"}], [], None))
    assert len(rt.stream_posts) == 2   # exactly one retry, never a loop


def test_streaming_context_window_400_has_specific_type():
    rt = _FakeRT([])
    rt._stream_responses = [_StreamResp(400, _CTX_400)]
    with pytest.raises(ContextWindowExceeded, match="LiteLLM 400"):
        asyncio.run(rt._model_turn_streaming(
            [{"role": "user", "content": "hi"}], [], None))
    assert len(rt.stream_posts) == 1


def test_streaming_other_500s_retry_then_raise():
    """Streaming variant of the BE-3 contract: a 5xx before any output is
    retried with backoff, then surfaces."""
    rt = _FakeRT([])
    rt.config = {"orchestrator": {"transport_retry_delays_s": [0, 0]}}
    rt._stream_responses = [
        _StreamResp(500, '{"error":{"message":"boom"}}')] * 3
    with pytest.raises(RuntimeError, match="LiteLLM 500"):
        asyncio.run(rt._model_turn_streaming(
            [{"role": "user", "content": "hi"}], [], None))
    assert len(rt.stream_posts) == 3   # 1 initial + 2 retries


def test_streaming_failure_after_output_is_not_retried():
    """Once tokens reached the UI a retry would duplicate visible output —
    the error must surface instead of restarting the stream."""
    rt = _FakeRT([])
    rt.config = {"orchestrator": {"transport_retry_delays_s": [0, 0, 0]}}

    class _BoomMidStream:
        status_code = 200

        async def aread(self):
            return b""

        def aiter_lines(self):
            async def _gen():
                yield 'data: {"choices":[{"delta":{"content":"par"}}]}'
                raise RuntimeError("LiteLLM 500 for model 'x': boom")
            return _gen()

    class _Ctx:
        async def __aenter__(self):
            return _BoomMidStream()

        async def __aexit__(self, *exc):
            return False

    host = rt

    class _C:
        async def post(self, *a, **kw):
            raise AssertionError("not used")

        def stream(self, method, url, json=None, headers=None, timeout=None):
            host.stream_posts.append(json)
            return _Ctx()

    rt._http_client = lambda: _C()
    seen = []

    async def on_token(text, kind):
        seen.append(text)

    with pytest.raises(RuntimeError, match="LiteLLM 500"):
        asyncio.run(rt._model_turn_streaming(
            [{"role": "user", "content": "hi"}], [], on_token))
    assert len(rt.stream_posts) == 1   # NO retry after partial output
    assert seen == ["par"]


# ---- served-model capture (silent litellm fallback visibility) ----------------

def test_served_model_returned_and_mismatch_logged():
    """A turn served by a DIFFERENT model than requested (fallbacks: chain)
    surfaces the served id in the return value AND lands in the mismatch
    ledger the eval runner tags rows from."""
    rt = _FakeRT([_Resp(200, payload={
        "model": "local-orchestrator",          # brain served it, not the...
        "choices": [{"message": {"role": "assistant", "content": "done"},
                     "finish_reason": "stop"}],
        "usage": {"total_tokens": 3}})])
    out = asyncio.run(rt._model_turn([{"role": "user", "content": "hi"}], [],
                                     model="local-specialist"))  # ...specialist
    assert out["served_model"] == "local-orchestrator"
    ledger = list(rt._served_model_log)
    assert len(ledger) == 1
    assert ledger[0]["requested"] == "local-specialist"
    assert ledger[0]["served"] == "local-orchestrator"


def test_served_model_match_is_not_logged():
    rt = _FakeRT([_ok()])
    out = asyncio.run(rt._model_turn([{"role": "user", "content": "hi"}], []))
    assert out["served_model"] == ""             # fake payload has no model id
    assert getattr(rt, "_served_model_log", None) is None


def test_served_model_provider_prefix_is_not_a_mismatch():
    """OpenRouter-style provider prefixes ("z-ai/glm-5.2" serving "glm-5.2")
    are the same model, not a fallback."""
    rt = _FakeRT([_Resp(200, payload={
        "model": "z-ai/glm-5.2",
        "choices": [{"message": {"role": "assistant", "content": "done"},
                     "finish_reason": "stop"}],
        "usage": {"total_tokens": 3}})])
    out = asyncio.run(rt._model_turn([{"role": "user", "content": "hi"}], [],
                                     model="glm-5.2"))
    assert out["served_model"] == "z-ai/glm-5.2"
    assert getattr(rt, "_served_model_log", None) is None


def test_served_model_captured_on_streaming_path():
    lines = [
        'data: {"model":"local-orchestrator","choices":'
        '[{"delta":{"content":"done"},"finish_reason":"stop"}]}',
        'data: {"usage":{"total_tokens":3}}',
        'data: [DONE]',
    ]
    rt = _FakeRT([])
    rt._stream_responses = [_StreamResp(200, lines=lines)]
    out = asyncio.run(rt._model_turn_streaming(
        [{"role": "user", "content": "hi"}], [], None,
        model="local-specialist"))
    assert out["served_model"] == "local-orchestrator"
    assert list(rt._served_model_log)[0]["served"] == "local-orchestrator"


def test_served_model_ledger_tags_active_eval_case():
    """EVAL_RUN_TAG (set by the eval runner around a case's turns) rides into
    the ledger entry so fallbacks attribute to the case's run tree, not a
    wall-clock window. Outside an eval case the tag is None."""
    from runtime.model_client import EVAL_RUN_TAG
    payload = {"model": "local-orchestrator",
               "choices": [{"message": {"role": "assistant",
                                        "content": "done"},
                            "finish_reason": "stop"}],
               "usage": {"total_tokens": 3}}
    rt = _FakeRT([_Resp(200, payload=payload), _Resp(200, payload=payload)])
    tok = EVAL_RUN_TAG.set("case-1-abc")
    try:
        asyncio.run(rt._model_turn([{"role": "user", "content": "hi"}], [],
                                   model="local-specialist"))
    finally:
        EVAL_RUN_TAG.reset(tok)
    asyncio.run(rt._model_turn([{"role": "user", "content": "hi"}], [],
                               model="local-specialist"))
    tags = [e["tag"] for e in rt._served_model_log]
    assert tags == ["case-1-abc", None]


def test_served_mismatch_requires_path_separator_for_suffix_match():
    assert not _served_mismatch("flash", "gemini/flash")
    assert _served_mismatch("flash", "gemini-flash")
    assert _served_mismatch("gpt-4", "my-gpt-4")
    assert not _served_mismatch("gpt-4", "openai/gpt-4")


def test_model_turn_uses_bounded_connect_timeout():
    rt = _FakeRT([_ok()])
    asyncio.run(rt._model_turn([{"role": "user", "content": "hi"}], []))
    timeout = rt.timeouts[0]
    assert isinstance(timeout, httpx.Timeout)
    assert timeout.connect == 10.0
    assert timeout.read == 900.0


def test_aclose_closes_and_clears_shared_client():
    class _Client:
        closed = False

        async def aclose(self):
            self.closed = True

    rt = _FakeRT([])
    client = _Client()
    rt._http = client
    asyncio.run(rt.aclose())
    assert client.closed is True
    assert rt._http is None


def test_keyless_and_keyed_auth_headers(monkeypatch):
    client = ModelClientMixin.__new__(ModelClientMixin)
    monkeypatch.delenv("LITELLM_MASTER_KEY", raising=False)
    assert "Authorization" not in client._auth_headers()
    monkeypatch.setenv("LITELLM_MASTER_KEY", "")
    assert "Authorization" not in client._auth_headers()
    monkeypatch.setenv("LITELLM_MASTER_KEY", "sk-test")
    assert client._auth_headers() == {"Authorization": "Bearer sk-test"}


# ---- per-backend model-call concurrency gate (_model_sem) -----------------

def _max_model_concurrency(cfg, calls):
    import collections

    from runtime.loop import _NULL_ASYNC_CTX, AgentRuntime

    class _Stub:
        _model_sem = AgentRuntime._model_sem

        def __init__(self, c):
            self._local_concurrency = dict(c)
            self._model_sems = {}

    s = _Stub(cfg)
    cur = collections.Counter()
    peak = collections.Counter()

    async def one(model, bucket):
        guard = s._model_sem(model) or _NULL_ASYNC_CTX
        async with guard:
            cur[bucket] += 1
            peak[bucket] = max(peak[bucket], cur[bucket])
            await asyncio.sleep(0.02)
            cur[bucket] -= 1

    async def go():
        await asyncio.gather(*[one(m, b) for m, b in calls])

    asyncio.run(go())
    return peak, s


def test_model_concurrency_gate():
    peak, s = _max_model_concurrency(
        {"local-orchestrator": 1, "local-specialist": 2},
        [("local-orchestrator", "brain")] * 3,
    )
    a = s._model_sem("local-orchestrator")
    assert a is not None and s._model_sem("local-orchestrator") is a
    assert s._model_sem("local-specialist") is not a
    assert s._model_sem("claude-sonnet") is None
    assert peak["brain"] == 1

    overlap, _ = _max_model_concurrency(
        {"local-orchestrator": 1, "local-specialist": 1},
        [("local-orchestrator", "all"), ("local-specialist", "all")],
    )
    assert overlap["all"] == 2

    cloud, _ = _max_model_concurrency(
        {"local-orchestrator": 1, "local-specialist": 1},
        [("claude-sonnet", "cloud")] * 4,
    )
    assert cloud["cloud"] == 4

    two_slots, _ = _max_model_concurrency(
        {"local-specialist": 2},
        [("local-specialist", "c")] * 5,
    )
    assert two_slots["c"] == 2
