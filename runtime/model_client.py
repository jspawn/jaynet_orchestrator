"""Model-call plumbing for the agent loop.

Everything that talks to LiteLLM: request-body construction (sampler params,
the local-only jinja thinking switch), the shared keep-alive httpx client,
per-backend concurrency gates, and the two model-turn paths (buffered and
streaming) with their stall/timeout watchdogs.

Split out of runtime/loop.py — AgentRuntime composes this via ModelClientMixin,
so the host class must provide: self.config, self.model, self.litellm_base,
self._local_concurrency, self._model_sems, self._local_aliases,
self._think_switch_aliases.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import deque
from contextvars import ContextVar

import httpx

from . import eval_backend

log = logging.getLogger(__name__)

# Eval fallback attribution: while a case's turns execute, the eval runner
# holds the case's ledger tag here so _note_served_model can attribute a
# silent LiteLLM fallback to THAT case's run tree instead of a wall-clock
# window — a concurrent chat's fallback on the same runtime must not
# invalidate a case. A ContextVar because delegate children (tasks spawned
# mid-case) inherit it while unrelated chats don't; the loop never touches
# it, so model_client stays the only writer-side reader.
EVAL_RUN_TAG: ContextVar[str | None] = ContextVar("eval_run_tag", default=None)

# Qwen3-family brains wrap chain-of-thought in <think>…</think>. That reasoning
# must never reach the user's answer, the conversation history, or the trace as
# answer text — it belongs in the UI's collapsible "thinking" view (routed live
# via the "reasoning" token scope). These helpers strip/split it.
_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)

# Gemma4-family brains wrap chain-of-thought in channel frames:
# <|channel>thought\n<channel|>…<channel|> — same treatment as <think>.
# llama.cpp's PEG parser fails on EMPTY thought frames (the model opens and
# immediately closes the channel on trivial replies) and falls back to raw
# text, so the markup leaks into content — strip it here like <think>.
_G4_THINK_OPEN = "<|channel>thought\n<channel|>"
_G4_THINK_CLOSE = "<channel|>"
_G4_THINK_RE = re.compile(r"<\|channel>thought\s*<channel\|>.*?<channel\|>",
                          re.DOTALL)


def _think_tag_pairs(family: str) -> list[tuple[str, str]]:
    """(open, close) think-markup tags to strip/split for a model family
    (harness lessons §4b — the preset profile's think_strip). 'both' is the
    historical unconditional behavior; 'none' passes text through untouched.
    """
    pairs = []
    if family in ("both", "qwen3"):
        pairs.append((_THINK_OPEN, _THINK_CLOSE))
    if family in ("both", "gemma4"):
        pairs.append((_G4_THINK_OPEN, _G4_THINK_CLOSE))
    return pairs


def think_family_for(config: dict, model: str | None) -> str:
    """Which think-markup family to strip/split for `model`: the serving
    preset's profile.think_strip (qwen3|gemma4|both|none), default 'both' —
    an unconfigured preset behaves exactly as before profiles existed."""
    from runtime.preset_store import profile_for
    v = str(profile_for(config, model).get("think_strip") or "both").lower()
    return v if v in ("qwen3", "gemma4", "both", "none") else "both"
_G4_MARKERS_RE = re.compile(r"<\|channel>[^<]*<channel\|>|<\|channel>|<channel\|>")


_SAMPLER_KEYS = ("temperature", "top_p", "top_k", "min_p", "repeat_penalty",
                 "presence_penalty", "frequency_penalty", "seed", "max_tokens")
# LiteLLM Router controls, not sampler params. Strength-routed children carry
# a verified request-scoped fallback chain; disable_fallbacks remains the hard
# stop when no safe target survives an eviction/allowlist filter.
_ROUTER_CONTROL_KEYS = ("disable_fallbacks", "fallbacks")


class _NullAsyncCtx:
    """No-op async context manager — stand-in when a model call is ungated
    (cloud aliases, or a local backend with no configured concurrency limit)."""
    async def __aenter__(self): return self
    async def __aexit__(self, *exc): return False


_NULL_ASYNC_CTX = _NullAsyncCtx()


class ModelTurnStalled(Exception):
    """A model turn hit its liveness bound: the stall watchdog saw no streamed
    output for budgets.stall_s (zombie backend), or the turn ran past the total
    orchestrator.turn_timeout_s cap. Raised from the model-turn paths; the loop
    ends the run gracefully as "stalled" — partial results and trajectory are
    preserved, exactly like the budget_exceeded path."""


class ContextWindowExceeded(RuntimeError):
    """The request exceeded the serving model's context window (HTTP 400)."""


def _is_context_window_error(status: int, body: str) -> bool:
    text = body.lower()
    return status == 400 and (
        "contextwindowexceedederror" in text
        or "maximum context length" in text
        or ("context window" in text and "exceed" in text))


def _sampler_body(sampling: dict | None) -> dict:
    """Whitelist sampler params and explicit LiteLLM Router controls, dropping
    None/unset keys. An empty/None input yields {} — i.e. send no overrides,
    so the server and proxy use their own defaults."""
    s = sampling or {}
    return {k: s[k] for k in _SAMPLER_KEYS + _ROUTER_CONTROL_KEYS
            if s.get(k) is not None}


def _is_local_model(model: str | None,
                    extra_local: frozenset = frozenset()) -> bool:
    """True for local llama.cpp aliases (local-orchestrator, local-specialist, …).

    Only these honor `chat_template_kwargs` (the jinja thinking switch). Cloud
    providers reject unknown params — Anthropic 400s with "Extra inputs are not
    permitted" — so that key must never be sent to a cloud model. `extra_local`
    covers local aliases without the local- prefix — by convention the keys of
    orchestrator.local_concurrency (add a serve.start'd model there when it is
    registered under a custom alias).
    """
    return bool(model) and (model.startswith("local-") or model in extra_local)


def _system_first_for(config: dict, model: str | None) -> bool:
    """Strict templates (Saber Flash-Next) accept system text only at index 0."""
    from runtime.preset_store import profile_for
    return bool(profile_for(config, model).get("system_first"))


def _system_first_messages(messages: list[dict]) -> list[dict]:
    """Keep the static system prefix intact on strict templates.

    Later system notes stay in their original positions as explicitly marked
    user notes. Hoisting them into messages[0] would change the rendered prefix
    whenever the datetime, budget, or guards change, defeating the KV cache.
    """
    out = []
    for i, m in enumerate(messages):
        content = m.get("content")
        if m.get("role") == "system":
            if not content:
                continue
            if i == 0:
                out.append({"role": "system", "content": content})
            else:
                out.append({**m, "role": "user",
                            "content": "[System note]\n" + str(content)})
            continue
        # Flash-Next's template tests `content is iterable` before checking for
        # none/undefined. Tool-only assistant turns therefore need an empty
        # string, not null content from the OpenAI streaming assembly.
        out.append({**m, "content": "" if content is None else content})
    return out


def _turn_body(model: str, messages: list[dict], tools_schema: list[dict],
               sampling: dict | None, think: bool, stream: bool,
               extra_local: frozenset = frozenset(),
               think_switch: frozenset | None = None,
               reasoning_budget: int | None = None,
               system_first: bool = False) -> dict:
    """Build the /v1/chat/completions body shared by both model-turn paths.

    `chat_template_kwargs` (the llama.cpp jinja thinking switch) is added ONLY for
    local models; cloud sub-agents run at the provider's default thinking mode
    (any reasoning is stripped from the answer downstream). `think_switch`
    narrows further which local aliases understand the kwarg — adopted vLLM /
    Ollama endpoints are excluded unless the admin opts in via preset caps
    (None = every local alias, the llama-only behavior).

    `reasoning_budget_tokens` (llama.cpp force-closes the think block at the
    budget, verified live: engages per-request even where the --reasoning-budget
    server flag did not) follows the same local-only gate — cloud providers
    reject unknown params. Capping thinking makes overthinking VISIBLE content
    the loop guards can nudge, instead of invisible reasoning burning the whole
    completion cap (live: 2x8192 tokens, empty answer).

    `system_first` is a per-preset compatibility mode for strict chat templates:
    the initial system directive stays at index 0; later system notes become
    marked user notes instead of being rejected or hoisted into the prefix.
    """
    body: dict = {
        "model": model,
        "messages": _system_first_messages(messages) if system_first else messages,
        **_sampler_body(sampling),
    }
    # Strict OpenAI-compatible providers reject an empty tools array. Tool-less
    # and wrap-up turns must omit tool_choice along with it.
    if tools_schema:
        body["tools"] = tools_schema
        body["tool_choice"] = "auto"
    if stream:
        body["stream"] = True
        body["stream_options"] = {"include_usage": True}
    if _is_local_model(model, extra_local):
        if think_switch is None or model in think_switch:
            body["chat_template_kwargs"] = {"enable_thinking": think}
        if reasoning_budget:
            body["reasoning_budget_tokens"] = reasoning_budget
    return body


def _strip_think(text: str, family: str = "both") -> str:
    """Remove complete <think>…</think> and gemma4 channel-thought blocks from a
    finished string. Used on the non-streaming path and as a safety net on the
    assembled streaming content. An UNTERMINATED block (a truncated turn) is
    stripped to end-of-string too — otherwise raw chain-of-thought leaks into
    the answer. Stray gemma4 channel frames/markers (empty thought frames,
    channel switches) are removed as well — they are never answer text.

    `family` (harness lessons §4b — preset profile.think_strip) narrows the
    markup to the model's own family; 'none' passes text through untouched."""
    if not text or family == "none":
        return text
    out = text
    stripped = False
    if family in ("both", "gemma4") \
            and ("<|channel>" in out or "<channel|>" in out):
        out = _G4_THINK_RE.sub("", out)
        idx = out.find(_G4_THINK_OPEN)
        if idx != -1:
            out = out[:idx]
        out = _G4_MARKERS_RE.sub("", out)
        stripped = True
    if family not in ("both", "qwen3"):
        return out.strip() if stripped else out
    if _THINK_OPEN not in out:
        # Preserve the historical pass-through: text without any think markup
        # is returned byte-identical (whitespace-only answers included).
        return out.strip() if stripped else out
    out = _THINK_RE.sub("", out)
    idx = out.find(_THINK_OPEN)
    if idx != -1:
        out = out[:idx]
    return out.strip()


def _suffix_prefix_len(s: str, tag: str) -> int:
    """Longest suffix of s that is a proper prefix of tag — i.e. how many trailing
    chars to hold back in case a tag is split across streamed chunks."""
    for k in range(min(len(s), len(tag) - 1), 0, -1):
        if s[-k:] == tag[:k]:
            return k
    return 0


_TOOLCALL_JSON_NUDGE = (
    "Your previous response was rejected by the server: a tool call's "
    "arguments were not valid JSON (a long string lost its closing quote). "
    "Re-emit your response — and keep each tool-call argument SHORT: write "
    "large file contents as several smaller fs.write calls, not one big "
    "argument.")


def _is_toolcall_json_500(status: int, body: str) -> bool:
    """llama.cpp parses tool-call arguments server-side and answers HTTP 500
    when the model's argument string isn't valid JSON (unterminated string,
    bad escaping — almost always a multi-KB fs.write payload). Distinct from
    other 500s: the generation is discarded, so a nudged retry is safe."""
    return status == 500 and "tool call" in body and "parse" in body


class _ToolcallJson500(Exception):
    """Internal signal: streaming turn died on a malformed tool-call JSON 500 —
    the wrapper retries it once with _TOOLCALL_JSON_NUDGE."""


def _served_mismatch(requested: str | None, served: str | None) -> bool:
    """True when the proxy answered a request from a DIFFERENT model than the
    alias asked for (the litellm `fallbacks:` chain fired — e.g. specialist
    down, brain silently serving its turns). Suffix tolerance absorbs
    provider prefixes ("z-ai/glm-5.2" serving "glm-5.2"), same rule the eval
    judge's fallback note uses."""
    if not requested or not served:
        return False
    return not (served == requested or served.endswith("/" + requested))


class ModelClientMixin:
    """The LiteLLM-facing half of AgentRuntime (see module docstring for the
    attributes the host class must provide)."""
    config: dict
    _http: httpx.AsyncClient | None

    @property
    def _think_aliases(self) -> frozenset | None:
        # Explicit override (tests) wins; otherwise compute LIVE from
        # self.config so DB presets loaded after AgentRuntime.__init__()
        # (web/server.py load_into_config) and hot-applied Admin edits take
        # effect immediately on both slot and local-preset-* aliases.
        override = getattr(self, "_think_switch_aliases", None)
        if override is not None:
            return override
        if not getattr(self, "_think_switch_live", False):
            # Test harnesses and embedders that bypass AgentRuntime.__init__ get
            # the legacy behavior (every local alias receives the thinking switch).
            return None
        from runtime.preset_store import think_switch_aliases
        return think_switch_aliases(
            getattr(self, "config", None) or {},
            getattr(self, "_local_aliases", frozenset()))

    def _think_family(self, model: str | None) -> str:
        """The serving preset's think-markup family (profile.think_strip) —
        narrows strip/split to the model's own markup (harness lessons §4b).
        """
        return think_family_for(getattr(self, "config", None) or {}, model)

    def _reasoning_budget_for(self, model: str | None) -> int | None:
        """Per-request thinking cap, read LIVE each turn so the admin Runtime
        editor (Harness → Runtime) override hot-applies without a restart.
        Harness lessons §4b: the serving preset's
        profile.reasoning_budget_tokens wins over the global
        orchestrator.reasoning_budget_tokens — including an explicit 0 (this
        model never gets a cap). 0/unset = send nothing."""
        from runtime.preset_store import profile_for
        prof = profile_for(getattr(self, "config", None) or {}, model)
        if "reasoning_budget_tokens" in prof:
            try:
                v = int(prof["reasoning_budget_tokens"] or 0)
            except (TypeError, ValueError):
                v = 0
            return v or None
        try:
            v = int(((getattr(self, "config", None) or {})
                     .get("orchestrator") or {})
                    .get("reasoning_budget_tokens", 0) or 0)
        except (TypeError, ValueError):
            v = 0
        return v or None

    def _model_sem(self, model: str):
        """Concurrency gate (asyncio.Semaphore) for in-flight calls to `model`,
        or None if unbounded. Preset `profile.concurrency` wins (so multi-slot
        swarm presets carry their own `--parallel` slot count cleanly); else
        falls back to `orchestrator.local_concurrency` (inheriting the preset's
        public alias limit for `local-preset-*` targets). Cloud aliases stay
        unset → None → off-box parallelism is unthrottled."""
        from runtime.preset_store import (
            INTERNAL_ALIAS_PREFIX,
            parse_internal_preset_alias,
            profile_for,
        )
        cfg = getattr(self, "config", None) or {}
        prof_limit = profile_for(cfg, model).get("concurrency")
        if isinstance(prof_limit, int) and prof_limit > 0:
            limit: int | None = prof_limit
        else:
            conc = self._local_concurrency
            limit = conc.get(model)
            if not isinstance(limit, int) or limit <= 0:
                if isinstance(model, str) and model.startswith(INTERNAL_ALIAS_PREFIX):
                    presets = (cfg.get("models") or {}).get("presets") or {}
                    pname, _ = parse_internal_preset_alias(model, presets)
                    p = presets.get(pname)
                    if isinstance(p, dict) and p.get("alias"):
                        limit = conc.get(p["alias"])
        if not isinstance(limit, int) or limit <= 0:
            return None
        sem = self._model_sems.get(model)
        if sem is None:
            sem = asyncio.Semaphore(limit)
            self._model_sems[model] = sem
        return sem

    def _mark_model_call(self, model: str) -> None:
        """Advance per-model prompt activity for pre-warm dedup invalidation."""
        activity: dict[str, int] | None = getattr(self, "_model_activity", None)
        if activity is None:
            activity = {}
            self._model_activity: dict[str, int] = activity
        activity[model] = activity.get(model, 0) + 1

    def _note_served_model(self, requested: str, served: str) -> None:
        """Ledger entry when the proxy served a turn from a different model
        than requested (silent fallback — the eval bakeoff's invisible
        specialist→brain case, code-audit P1). The turn's `served_model` is
        also returned to the loop; this bounded per-runtime log is what the
        eval runner reads to tag result rows, since the loop's model_turn
        trace event pre-dates the capture. Entries carry the active eval
        case's tag (EVAL_RUN_TAG, None outside eval cases) so the runner can
        attribute the fallback to a case's run tree instead of a wall-clock
        window. Bounded: only mismatches are kept, and a proxy stuck on
        fallback would otherwise grow it forever.
        """
        if not _served_mismatch(requested, served):
            return
        log.warning("model fallback: requested '%s' but served by '%s'",
                    requested, served)
        ledger = getattr(self, "_served_model_log", None)
        if ledger is None:
            ledger = deque(maxlen=200)
            self._served_model_log = ledger
        ledger.append({"ts": time.time(), "requested": str(requested),
                       "served": str(served), "tag": EVAL_RUN_TAG.get()})

    def _turn_timeout_s(self) -> float:
        """Total cap for ONE model turn (orchestrator.turn_timeout_s, default 900).
        Local models generate ~40 tok/s, so a legitimately long turn needs many
        minutes — this is a hang backstop, not a pacing limit. 0 disables."""
        raw = (self.config.get("orchestrator") or {}).get("turn_timeout_s", 900)
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            return 900.0

    def _stall_s(self) -> float:
        """Silence watchdog for STREAMING model turns (budgets.stall_s, default
        180): no SSE line at all for this long — or only keepalive/empty
        traffic with no content/tool-call delta — means the backend is hung
        (zombie). Applies to model turns ONLY — never during tool execution,
        where a long silent stretch is legitimate (a specialist.delegate child can
        run for many quiet minutes). 0 disables."""
        raw = (self.config.get("budgets") or {}).get("stall_s", 180)
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            return 180.0

    def _http_client(self) -> httpx.AsyncClient:
        """The shared keep-alive client for model turns. Created lazily (tests
        monkeypatch httpx.AsyncClient, so construction must happen at call
        time, not in __init__) and reused across turns — one connection pool
        per runtime instead of a fresh TCP handshake per model turn."""
        c = getattr(self, "_http", None)
        if c is None:
            c = httpx.AsyncClient()
            self._http = c
        return c

    async def aclose(self) -> None:
        """Close the shared connection pool during runtime/app shutdown."""
        client = getattr(self, "_http", None)
        if client is not None:
            await client.aclose()
            self._http = None

    def _retry_delays_s(self) -> list[float]:
        """Backoff between retried model turns on transient backend failures
        (orchestrator.transport_retry_delays_s, default [2, 5, 10]). A proxy
        restart's dead window is ~15s; the default spans it (readiness audit
        BE-3: un-retried ConnectErrors killed 172 runs in 14 days)."""
        raw = (self.config.get("orchestrator") or {}).get(
            "transport_retry_delays_s", [2, 5, 10])
        try:
            return [max(0.0, float(d)) for d in raw]
        except (TypeError, ValueError):
            return [2.0, 5.0, 10.0]

    @staticmethod
    def _is_retryable_transport(exc: BaseException) -> bool:
        """Transient backend failures worth a backoff retry: the proxy down/
        restarting (ConnectError/ConnectTimeout), a dropped connection
        (ReadError/RemoteProtocolError), or a 5xx from proxy/backend. NOT
        timeouts of a live turn (those are stalls) and NOT 4xx, and never
        the deterministic malformed-tool-call double failure."""
        if isinstance(exc, (eval_backend.GenerationAborted, httpx.ConnectError, httpx.ConnectTimeout,
                            httpx.ReadError, httpx.RemoteProtocolError)):
            return True
        if isinstance(exc, RuntimeError):
            msg = str(exc)
            # The deterministic malformed-tool-call double failure is NOT a
            # transient blip (llama.cpp's parse error says "tool call", the
            # rescue's own hard error says "tool-call" — exclude both).
            low = msg.lower()
            return (msg.startswith("LiteLLM 5")
                    and "tool-call" not in low and "tool call" not in low)
        return False

    async def _model_turn(self, messages: list[dict], tools_schema: list[dict],
                          model: str | None = None, think: bool = True,
                          sampling: dict | None = None,
                          _retried_toolcall: bool = False) -> dict:
        """One call to a model via LiteLLM (local brain or a cloud sub-agent)."""
        model = model or self.model
        self._mark_model_call(model)
        body = _turn_body(model, messages, tools_schema, sampling, think,
                          stream=False, extra_local=self._local_aliases,
                          think_switch=self._think_aliases,
                          reasoning_budget=self._reasoning_budget_for(model),
                          system_first=_system_first_for(self.config, model))
        from runtime.cloud_gate import guard_model_request
        guard_model_request(self.config, body)
        timeout_s = self._turn_timeout_s()
        guard = self._model_sem(model) or _NULL_ASYNC_CTX
        delays = self._retry_delays_s()
        attempt = 0
        while True:
            # Times the successful attempt only (retries reset it) —
            # turn_s telemetry, docs/harness-lessons.md #4a. No TTFT on
            # this path: the response arrives whole.
            req_started = time.monotonic()
            try:
                # Only the POST itself holds the model semaphore: the
                # 400-handling (incl. the toolcall-JSON retry below) runs
                # AFTER release, so a retry can re-acquire — nesting the
                # recursive call inside the guard would deadlock a limit=1
                # semaphore.
                async with guard:
                    r = await self._http_client().post(
                        f"{self.litellm_base}/v1/chat/completions",
                        json=body,
                        headers=self._auth_headers(),
                        timeout=httpx.Timeout(timeout_s or None, connect=10.0),
                    )
            except httpx.ConnectTimeout as e:
                # A TIMEOUT subclass — must precede TimeoutException: an
                # unreachable proxy (restart window) is retryable, not a
                # stalled live turn.
                if attempt >= len(delays):
                    raise
                log.warning("model turn connect timeout for %s — retrying "
                            "in %gs", model, delays[attempt])
                await asyncio.sleep(delays[attempt])
                await eval_backend.before_retry(self.config, model or getattr(self, "model", None), e)
                attempt += 1
                continue
            except httpx.TimeoutException:
                # No token heartbeat exists on this path — the total turn
                # timeout is its only liveness bound, so expiry means
                # "stalled", not an error.
                raise ModelTurnStalled(
                    f"model turn exceeded the {timeout_s:g}s total turn timeout "
                    "(orchestrator.turn_timeout_s); ending the run with work so far "
                    "preserved") from None
            except httpx.HTTPError as e:
                # Transport failure before/without a response (proxy restart,
                # dropped connection): retry with backoff, then surface.
                if not self._is_retryable_transport(e) or attempt >= len(delays):
                    raise
                log.warning("model turn transport failure for %s (%s) — "
                            "retrying in %gs", model, e, delays[attempt])
                await asyncio.sleep(delays[attempt])
                await eval_backend.before_retry(self.config, model or getattr(self, "model", None), e)
                attempt += 1
                continue
            try:
                out = await self._handle_turn_response(
                    r, messages, tools_schema, model, think, sampling,
                    _retried_toolcall)
                out["turn_s"] = round(time.monotonic() - req_started, 3)
                return out
            except RuntimeError as e:
                if not self._is_retryable_transport(e) or attempt >= len(delays):
                    raise
                log.warning("model turn backend 5xx for %s — retrying in %gs",
                            model, delays[attempt])
                await asyncio.sleep(delays[attempt])
                await eval_backend.before_retry(self.config, model or getattr(self, "model", None), e)
                attempt += 1
                continue

    async def _handle_turn_response(self, r, messages, tools_schema, model,
                                    think, sampling, _retried_toolcall) -> dict:
        """Status handling + payload assembly for one finished POST (split out
        of _model_turn so transport retries wrap the whole exchange)."""
        if r.status_code >= 400:
            # Surface the proxy's actual explanation instead of a bare code.
            body_txt = r.text[:1000]
            log.error("model turn failed: HTTP %s from %s — %s",
                      r.status_code, model, body_txt)
            if not _retried_toolcall and _is_toolcall_json_500(
                    r.status_code, body_txt):
                # llama.cpp parses tool-call args server-side and 500s
                # when the model mangles a long JSON argument — the
                # generation is discarded, so the turn never happened.
                # One nudged retry saves the run (5/118 eval cases
                # died to this); a second failure is a real error.
                log.warning("malformed tool-call JSON from %s — "
                            "retrying the turn once with a nudge", model)
                return await self._model_turn(
                    messages + [{"role": "user",
                                 "content": _TOOLCALL_JSON_NUDGE}],
                    tools_schema, model=model, think=think,
                    sampling=sampling, _retried_toolcall=True)
            error_message = (f"LiteLLM {r.status_code} for model "
                             f"'{model}': {body_txt}")
            if _is_context_window_error(r.status_code, body_txt):
                raise ContextWindowExceeded(error_message)
            raise RuntimeError(error_message)
        data = r.json()
        eval_backend.check_abort(data)
        # A degenerate/empty completion (or a misbehaving backend — e.g. a
        # brain that returned nothing) can come back with no choices or a
        # null message. Coerce to a safe empty assistant turn so the loop
        # ends the run cleanly instead of crashing on message.get(...).
        _choices = data.get("choices") or []
        _msg = (_choices[0].get("message") if _choices else None) \
            or {"role": "assistant", "content": None}
        out = {"message": _msg, "usage": data.get("usage", {}),
               "finish_reason": (_choices[0].get("finish_reason")
                                 if _choices else None)}
        # Server-parsed reasoning (llama.cpp reasoning_content) — keep a
        # bounded tail so the loop's completion-cap nudge can show the model
        # where its own chain-of-thought broke off instead of letting it
        # re-derive the whole chain on the retry (live: 2x full-cap turns).
        _rc = (_msg.get("reasoning_content") or "")
        if _rc:
            out["reasoning_tail"] = _rc[-1200:]
        # The model id the proxy ACTUALLY served — with a `fallbacks:` chain
        # configured this can differ from the requested alias (specialist
        # down → brain answers, invisible upstream).
        out["served_model"] = str(data.get("model") or "")
        self._note_served_model(model, out["served_model"])
        return out

    async def complete(self, messages: list[dict], *, think: bool = False,
                       sampling: dict | None = None) -> dict:
        """One-shot, tool-free completion on the brain — for out-of-loop calls
        like /compact summarization. Returns {"content", "usage"}; any residual
        <think> block is stripped defensively (think is off, but a finetune can
        still emit one)."""
        r = await self._model_turn(messages, [], model=self.model, think=think,
                                   sampling=sampling)
        # think_family_for on a bare config (not self._think_family): duck-
        # typed harnesses driving this unbound have no mixin methods
        # (test_compact's _FakeRuntime); no config → the 'both' default.
        content = _strip_think(r["message"].get("content") or "",
                               think_family_for(
                                   getattr(self, "config", None) or {},
                                   self.model))
        return {"content": content, "usage": r.get("usage") or {}}

    async def _model_turn_streaming(self, messages: list[dict],
                                    tools_schema: list[dict], on_token,
                                    model: str | None = None,
                                    think: bool = True,
                                    sampling: dict | None = None) -> dict:
        """Streaming model turn with the same malformed-tool-call-JSON rescue
        as _model_turn: llama.cpp 500s when a long argument loses its closing
        quote (almost always a multi-KB fs.write); the generation is discarded
        server-side, so one nudged retry is safe. A second failure is real.

        Transient transport failures (proxy restart, dropped connection, 5xx)
        are retried with backoff — but ONLY while nothing has been streamed
        to the UI yet: once tokens were delivered, a retry would duplicate
        visible output, so the error surfaces instead (readiness audit BE-3).
        """
        delays = self._retry_delays_s()
        attempt = 0
        emitted = False

        async def tracked_on_token(text, kind):
            nonlocal emitted
            emitted = True
            if on_token:
                await on_token(text, kind)

        while True:
            try:
                return await self._stream_with_toolcall_rescue(
                    messages, tools_schema, tracked_on_token,
                    model=model, think=think, sampling=sampling)
            except (httpx.HTTPError, RuntimeError) as e:
                if (emitted or not self._is_retryable_transport(e)
                        or attempt >= len(delays)):
                    raise
                log.warning("streamed model turn failed before any output "
                            "for %s (%s) — retrying in %gs",
                            model or self.model, e, delays[attempt])
                await asyncio.sleep(delays[attempt])
                await eval_backend.before_retry(self.config, model or getattr(self, "model", None), e)
                attempt += 1

    async def _stream_with_toolcall_rescue(self, messages, tools_schema,
                                           on_token, model=None, think=True,
                                           sampling=None) -> dict:
        try:
            return await self._model_turn_stream(
                messages, tools_schema, on_token, model=model, think=think,
                sampling=sampling)
        except _ToolcallJson500:
            log.warning("malformed tool-call JSON from %s — retrying the "
                        "streamed turn once with a nudge", model or self.model)
            try:
                return await self._model_turn_stream(
                    messages + [{"role": "user",
                                 "content": _TOOLCALL_JSON_NUDGE}],
                    tools_schema, on_token, model=model, think=think,
                    sampling=sampling)
            except _ToolcallJson500:
                raise RuntimeError(
                    f"LiteLLM 500 for model '{model or self.model}': tool-call "
                    "arguments were not valid JSON twice in a row") from None

    async def _model_turn_stream(self, messages: list[dict],
                                 tools_schema: list[dict], on_token,
                                 model: str | None = None,
                                 think: bool = True,
                                 sampling: dict | None = None) -> dict:
        """Like _model_turn, but streams the response. Calls `await on_token_wrapper(text)`
        for each content delta, assembles the streamed chunks back into the same
        {message, usage} shape the non-streaming path returns, and asks the proxy
        for usage via stream_options so cost still gets charged."""
        model = model or self.model
        self._mark_model_call(model)
        body = _turn_body(model, messages, tools_schema, sampling, think,
                          stream=True, extra_local=self._local_aliases,
                          think_switch=self._think_aliases,
                          reasoning_budget=self._reasoning_budget_for(model),
                          system_first=_system_first_for(self.config, model))
        from runtime.cloud_gate import guard_model_request
        guard_model_request(self.config, body)
        content_parts: list[str] = []     # answer text only (think stripped)
        tool_calls: dict[int, dict] = {}   # index -> assembled tool call
        usage: dict = {}
        finish_reason: str | None = None
        served_model = ""     # model id the proxy actually served (fallbacks:)
        # Bounded tail of everything routed to the reasoning channel (server-
        # parsed reasoning_content AND inline <think> blocks) — the loop's
        # completion-cap nudge replays it so the model continues its chain
        # instead of re-deriving it from scratch on the retry turn.
        reasoning_tail = ""
        _raw_on_token = on_token

        async def on_token_wrapper(text, kind):
            nonlocal reasoning_tail
            if kind == "reasoning" and text:
                reasoning_tail = (reasoning_tail + text)[-1200:]
            if _raw_on_token:
                await _raw_on_token(text, kind)

        # Streaming <think>/channel-thought splitter state. `pend` holds a
        # trailing fragment that might be the start of a split tag; `in_think`
        # is None outside a thought block, else the close tag to watch for
        # (</think> or the gemma4 channel close). The tag set is the serving
        # preset's think_strip family (harness lessons §4b); an empty set
        # ('none') streams everything through as content.
        pend = ""
        in_think: str | None = None
        tag_pairs = _think_tag_pairs(self._think_family(model))
        tag_map = dict(tag_pairs)

        async def consume(text: str):
            nonlocal pend, in_think
            pend += text
            while pend:
                if not in_think:
                    hits = [(pend.find(op), op) for op, _ in tag_pairs]
                    hits = [(i, op) for i, op in hits if i != -1]
                    if not hits:
                        # max default: an empty tag set ('none') holds nothing
                        # back — everything streams through as content.
                        keep = max((_suffix_prefix_len(pend, op)
                                    for op, _ in tag_pairs), default=0)
                        emit = pend[:len(pend) - keep]
                        if emit:
                            content_parts.append(emit)
                            if on_token:
                                await on_token_wrapper(emit, "brain")
                        pend = pend[len(pend) - keep:]
                        return
                    idx, open_tag = min(hits)
                    if idx > 0:
                        seg = pend[:idx]
                        content_parts.append(seg)
                        if on_token:
                            await on_token_wrapper(seg, "brain")
                    close = tag_map[open_tag]
                    pend = pend[idx + len(open_tag):]
                    in_think = close
                else:
                    idx = pend.find(in_think)
                    if idx == -1:
                        keep = _suffix_prefix_len(pend, in_think)
                        emit = pend[:len(pend) - keep]
                        if emit and on_token:
                            await on_token_wrapper(emit, "reasoning")
                        pend = pend[len(pend) - keep:]
                        return
                    if idx > 0 and on_token:
                        await on_token_wrapper(pend[:idx], "reasoning")
                    pend = pend[idx + len(in_think):]
                    in_think = None

        stall_s = self._stall_s()
        timeout_s = self._turn_timeout_s()
        guard = self._model_sem(model) or _NULL_ASYNC_CTX
        # Telemetry (docs/harness-lessons.md #4a): req_started times the WHOLE
        # exchange (connect + prefill + decode) for turn_s; first_payload the
        # first content/reasoning/tool-call delta for ttft_s (prompt-cache
        # hits show up as a small ttft).
        req_started = time.monotonic()
        first_payload: float | None = None
        async with guard:
            try:
                async with self._http_client().stream(
                    "POST", f"{self.litellm_base}/v1/chat/completions", json=body,
                    headers=self._auth_headers(),
                    timeout=httpx.Timeout(timeout_s or None, connect=10.0),
                ) as r:
                    if r.status_code >= 400:
                        raw = await r.aread()
                        body_txt = raw.decode("utf-8", "replace")[:1000]
                        if _is_toolcall_json_500(r.status_code, body_txt):
                            raise _ToolcallJson500
                        log.error("streaming model turn failed: HTTP %s — %s",
                                  r.status_code, body_txt)
                        error_message = (f"LiteLLM {r.status_code} for model "
                                         f"'{model}': {body_txt}")
                        if _is_context_window_error(r.status_code, body_txt):
                            raise ContextWindowExceeded(error_message)
                        raise RuntimeError(error_message)
                    # Stall watchdog (zombie detector), bounding MODEL TURNS
                    # only — it can never fire during tool execution, where
                    # a long silent stretch (e.g. a specialist.delegate child) is
                    # legitimate. Two liveness rules:
                    #  1. absolute silence — no SSE line at all within
                    #     stall_s (the wait_for below): a wedged backend;
                    #  2. payload silence — lines keep arriving (proxy
                    #     keepalives, role-only/empty chunks) but no
                    #     content or tool-call delta for stall_s: alive on
                    #     the wire, not generating. Keepalives deliberately
                    #     do NOT count as liveness, or a zombie behind a
                    #     chatty proxy would only surface at timeout_s.
                    # The whole turn is additionally capped at timeout_s.
                    lines = r.aiter_lines()
                    turn_started = time.monotonic()
                    last_payload = turn_started
                    while True:
                        try:
                            if stall_s > 0:
                                line = await asyncio.wait_for(anext(lines), timeout=stall_s)
                            else:
                                line = await anext(lines)
                        except StopAsyncIteration:
                            break
                        except TimeoutError:
                            raise ModelTurnStalled(
                                f"model '{model}' produced no streamed output for "
                                f"{stall_s:g}s (budgets.stall_s) — treating the hung "
                                "turn as stalled; work so far is preserved") from None
                        now = time.monotonic()
                        if 0 < timeout_s < now - turn_started:
                            raise ModelTurnStalled(
                                f"model turn exceeded the {timeout_s:g}s total turn "
                                "timeout (orchestrator.turn_timeout_s); work so far "
                                "is preserved")
                        if stall_s > 0 and now - last_payload > stall_s:
                            raise ModelTurnStalled(
                                f"model '{model}' streamed no completion content for "
                                f"{stall_s:g}s (budgets.stall_s) — only keepalive/"
                                "empty traffic; treating the hung turn as stalled, "
                                "work so far is preserved") from None
                        if not line or not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            break
                        try:
                            chunk = json.loads(payload)
                        except json.JSONDecodeError:
                            continue
                        eval_backend.check_abort(chunk)
                        if chunk.get("usage"):
                            usage = chunk["usage"]
                        if not served_model and chunk.get("model"):
                            served_model = str(chunk["model"])
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        if choices[0].get("finish_reason"):
                            finish_reason = choices[0]["finish_reason"]
                        delta = choices[0].get("delta") or {}
                        # Server-parsed chain-of-thought (llama.cpp splits the
                        # template-prefilled <think> block into reasoning_content;
                        # LiteLLM passes the field through). Route it to the UI's
                        # thinking view — and count it as liveness, or a long
                        # thinking stretch (empty content) would trip the stall
                        # watchdog's payload-silence rule.
                        rc = delta.get("reasoning_content")
                        if rc:
                            last_payload = now
                            # `or`: monotonic() is never 0.0 in practice —
                            # keeps the first-payload stamp branch-free
                            first_payload = first_payload or now
                            if on_token:
                                await on_token_wrapper(rc, "reasoning")
                        if delta.get("content"):
                            last_payload = now
                            first_payload = first_payload or now
                            await consume(delta["content"])
                        for tc in (delta.get("tool_calls") or []):
                            last_payload = now
                            first_payload = first_payload or now
                            i = tc.get("index", 0)
                            slot = tool_calls.setdefault(i, {
                                "id": None, "type": "function",
                                "function": {"name": "", "arguments": ""}})
                            if tc.get("id"):
                                slot["id"] = tc["id"]
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                slot["function"]["name"] += fn["name"]
                            if fn.get("arguments"):
                                slot["function"]["arguments"] += fn["arguments"]
            except httpx.ConnectTimeout:
                # Re-raise untranslated: the proxy is unreachable (restart
                # window), not a stalled live turn — _model_turn_streaming
                # retries it while nothing has been emitted yet.
                raise
            except httpx.TimeoutException:
                raise ModelTurnStalled(
                    f"model turn exceeded the {timeout_s:g}s total turn timeout "
                    "(orchestrator.turn_timeout_s); work so far is preserved") from None
            # Flush any held-back fragment (no further chunks to disambiguate it).
            if pend:
                if in_think:
                    if on_token:
                        await on_token_wrapper(pend, "reasoning")
                else:
                    content_parts.append(pend)
                    if on_token:
                        await on_token_wrapper(pend, "brain")
            message: dict = {"role": "assistant",
                             "content": _strip_think("".join(content_parts),
                                                     self._think_family(model)).strip() or None}
            if tool_calls:
                message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
            out = {"message": message, "usage": usage,
                   "finish_reason": finish_reason,
                   "served_model": served_model,
                   "turn_s": round(time.monotonic() - req_started, 3),
                   "ttft_s": (round(first_payload - req_started, 3)
                              if first_payload is not None else None)}
            if reasoning_tail:
                out["reasoning_tail"] = reasoning_tail
            self._note_served_model(model, served_model)
            return out

    def _auth_headers(self) -> dict:
        """Authorization headers for the LiteLLM proxy. Empty when
        LITELLM_MASTER_KEY is unset — the shipped proxy config omits
        master_key then (runtime/cloud_store.render), which is fine for the
        default localhost-only bind. NOTE: a keyless proxy bound to anything
        but localhost is wide open — set a key before exposing it."""
        key = os.environ.get("LITELLM_MASTER_KEY")
        if not key:
            log.debug("LITELLM_MASTER_KEY unset — calling the proxy without "
                      "an Authorization header (keyless localhost mode)")
            return {}
        return {"Authorization": f"Bearer {key}"}
