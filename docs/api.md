# JayNet HTTP API — stable contract (v1.0)

*Integrators — the stable HTTP API contract for external clients.*

The surface native/CLI clients code against. **Stable** means: no field is
removed, renamed, or changes meaning without a minor version bump and a
`CHANGELOG.md` entry. Additive changes (new optional request fields, new
response fields, new SSE event types) may ship in any release — **clients
must ignore unknown fields and event types**.

Everything not listed here (admin routes, pages, studio, projects) is
internal to the web UI and may change without notice. Admin-only routes
worth knowing about for ops: `GET /api/admin/backup` downloads a `.tar.gz`
of the data stores, and `POST /api/admin/restore` (multipart `file`; requires
a browser cookie session or `JAYNET_WEB_TOKEN`, not a personal `jn_…` token)
replaces them from such an archive (requires a service restart afterwards). Three
more that automation tends to touch: `PUT /api/admin/preset-slots`
(`{"updates": {slot: preset}}`) assigns the boot model slots and re-renders
the proxy config; `GET /api/admin/flags` and `GET /api/admin/flags/{id}`
return the privacy-scrubbed flagged sessions (structure only — message
texts and tool contents are stripped, unless the user opted in to
`include_private` on the flag, which keeps the first message and final
answer capped); `GET /api/admin/evals/run-status`
reports the eval suite in flight (`running`, `current`, `last`,
`cancelling`).

The Admin UI reads `GET /api/admin/evals/strategies` with optional
`days` (30 by default, 0 for all history) and `brain` (comma-separated
labels). Without labels it excludes benchmark variants. The response
contains grouped `rows` and a count of `unknown` runs. See
[execution strategies](testing.md#execution-strategies) for comparison rules.

## Auth

All endpoints except `GET /api/health` require a **per-user API token**
(minted in Account → Security → API tokens):

```
Authorization: Bearer jn_…
```

The token acts as that user: budgets, tool toggles, chat/project ownership
apply. Personal `jn_…` tokens are rejected with `403` (`cookie session
required`) on sensitive admin routes (`/api/admin/users*`, `/api/admin/studio*`,
`/api/admin/plugins*`, `/api/admin/restore`) and account-security routes
(`/api/2fa/*` except `GET /api/2fa/status`, `/api/account/tokens*`,
`/api/account/password`, `/api/account/logout-all`); changing your password or
calling `POST /api/account/logout-all` immediately revokes all personal API
tokens for that account. `JAYNET_WEB_TOKEN` (server env) is a separate global
*admin* bearer for server automation — never embed it in client apps.

Errors: `401` missing/invalid token · `403` forbidden / cookie session required · `404` unknown run · `409` conflict (e.g. cloud brain selected in `model_scope="local"`) · `422` invalid body.

## Endpoints

### `GET /api/health` — no auth

```json
{"ok": true, "version": "<__version__>", "tools": <registry size>}
```

(`version` is `runtime.__version__`; `tools` counts the registered core tools —
130 on a core-only boot: 124 advertised + 6 hidden legacy aliases. The example shows shapes, not pinned values:
two release cuts shipped this block one version behind — audit #24/#25 D1.)

### `POST /api/chat` — start an agent run (web-UI style, client-managed history)

```json
{"message": "…",
 "history": [{"role": "user", "content": "…"}, {"role": "assistant", "content": "…"}],
 "think": true, "model_scope": "local", "project_id": null, "conversation_id": null}
→ {"run_id": "…"}
```

`history` is optional and client-managed; omit it for a stateless turn.
`model_scope` defaults to `"local"` and applies to the whole turn, including
slash tools and child agents. `"all"` allows cloud models and strength-based
cloud delegation under the existing confirmation and privacy rules. Both
settings use the full harness by default. A cloud brain selected through
`/imp` or the model selector requires `"all"`. A conflicting selection returns
HTTP 409 before generation. Use `/impstop` to restore the default brain.

Advanced per-run overrides (`tools`, `budget_overrides`, `sampling`,
`compaction`, `parallel_tools`, `sub_budget`, `architect_threshold`,
`architect_mode`, `share_private`, `auto_confirm`, `attachments`) mirror the
web quick settings — optional, ignore them unless you know you need them.
`architect_mode` is `auto`, `plan`, or `direct`.
Messages starting with `/` are slash commands (`/goal`, `/compact`, …) and
also return `{"run_id"}`. `/selftest` shows help without a model;
`/selftest all|tools|skills|<names…>` starts a scoped agent self-test.

### `POST /api/chat/prewarm` — warm the reusable local prompt prefix

```json
{"project_id": null, "chat_id": null, "think": true,
 "architect_threshold": null}
→ {"ok": true, "status": "started"}       // also: running | cached
→ {"ok": false, "reason": "busy"}         // also: non-local | offline
```

Best-effort one-token prefill for the static system prompt and default tool
schemas. It sends no user/history/workspace content and creates no run, trace,
chat or budget entry. Cloud and offline models are skipped; an active run or
model makes it return `busy`. Sending `/api/chat` cancels an in-flight pre-warm.
The browser debounces calls from New Chat, empty page load, project switches,
and thinking/architect-threshold changes. `chat_id` is accepted for client
symmetry but deliberately does not partition the shared prefix cache.

### `GET /api/stream/{run_id}` — SSE feed of a run

One `event:` frame per event; the stream ends after `run_finish`. A `ping`
keepalive arrives every ~15 s. Supports the `Last-Event-ID` header or `?after=<int>`
query parameter (resuming from `max(after, Last-Event-ID)`) to resume after the
given integer sequence number.

Events a client should handle:

| event | data highlights |
|---|---|
| `token` | streaming text delta of the reply |
| `run_finish` | final `answer`, `status` (e.g. `completed`, `unverified`, `failed`, `cancelled`, `budget_exceeded`), budget stats — then close |
| `confirmation_request` | agent asks approval → answer via `/api/approve` |
| `questions_request` | ask.user questions → answer via `/api/answer` |

Everything else (`run_start`, `model_start`, `model_turn`, `tool_result`,
`cost`, `compaction`, `output`, `subagent_*`, `progress`, …) is optional
activity detail — safe to ignore.

### `POST /api/cancel/{run_id}`

```json
→ {"ok": true, "cancelled": true}     // false if the run already finished
```

Unknown run → `404`.

### `POST /api/approve/{run_id}` · `POST /api/answer/{run_id}`

```json
{"confirmation_id": "…", "approved": true}   → {"ok": true}
{"ask_id": "…", "answers": {"q": "a"}}       → {"ok": true}
```

### `POST /api/voice` — native-client turn, server-managed conversation

(Gated by `voice.enabled` in runtime.yaml — on by default; a disabled
channel answers `404`.)

```json
{"text": "…", "conversation_id": null, "stream": false, "voice": false}
```

- The server holds the thread: send only the new message, pass the returned
  `conversation_id` to continue. Foreign/unknown ids are ignored and a fresh
  one is minted (IDOR-safe).
- `voice: true` (default): short spoken-style answers, thinking off, tight
  budget. `voice: false` (chat clients): full markdown, thinking on, normal
  budgets. Both use a safe unattended toolset (no confirmation-gated tools,
  no cloud `llm.call`).
- `stream: false` → `{"conversation_id", "run_id", "text", "status"}`
- `stream: true` → `{"conversation_id", "run_id"}`; open `/api/stream`.

### `GET /api/tools`

```json
{"tools": [{"name": "web.search", "namespace": "web", "description": "…",
            "private": false, "requires_confirmation": false,
            "parameters": {"type": "object", "…": "…"}, "enabled": true}]}
```

## Protocol v1

The typed, versioned client/run protocol (design: `docs/harness-lessons.md`
§2). Two pieces: a typed event registry (`runtime/protocol.py` — the source
of truth) and a versioned REST surface (`/api/v1/*`). The unversioned paths
above remain supported aliases with identical behavior; `/api/v1` is where
the typed contract is guaranteed.

### Event envelope

Every run event — on `/api/stream/{run_id}` and
`/api/v1/runs/{id}/events` alike — travels in one envelope, built only by
`build_envelope()` in `runtime/protocol.py`:

```json
{"v": 1, "run_id": "…", "seq": 7, "ts": 1792400000.0,
 "type": "model_turn", "iteration": 3, "data": {…}}
```

`seq` is a per-run, monotonically increasing **integer** cursor (startup
notices reserve an integer replay slot rather than using fractional sequence
numbers; compare with `>`). `iteration` is the agent-loop turn the event
belongs to (0 for run-level events). The registry validates every payload at
the emit seam — warn-only in production, strict in tests — so the following
types are exhaustive for `v: 1`:

| group | event types |
|---|---|
| run lifecycle | `run_start`, `run_finish` (terminal; closes the stream) |
| model traffic | `model_start`, `model_turn`, `token` (streamed delta; deliberately NOT in the trace), `cost` |
| tools | `tool_selection`, `tool_result`, `output` (downloadable artifact) |
| sub-agents | `subagent_start`, `subagent_finish`, `subcall`, `auto_delegate` |
| human-in-the-loop | `confirmation`, `confirmation_request`, `questions_request` |
| progress/planning | `progress` (free-form), `todos`, `task_state`, `ledger_check`, `badge`, `compaction` |
| routing/setup | `route_decision` (free-form), `procedure_autoload`, `skill_autoload`, `plan_gate`, `architect_autostart`, `strength_gate` |
| guard telemetry | `guard_fired` (uniform per-rail) plus the rails' own events: `budget_warning`, `context_warning`, `stall_check`, `stall_hard_stop`, `deliverable_warn`, `repeat_blocked`, `fresh_retry`, `bounce_cap`, `requirements_gate`, `deliverable_check`, `verify_check`, `just_reply_check`, `procedure_check`, `output_validation`, `markup_leak`, `empty_final`, `model_turn_capped`, `model_turn_truncated` |
| verify gate | `verify`, `verify_giveup` |

Per-type `data` fields: `runtime/protocol.py` `EVENTS` is the authoritative
spec (required + known-optional fields per type). New event types and new
fields are additive — ignore what you don't know.

### Versioned endpoints

Same auth (session cookie or `Bearer jn_…`), same bodies as the unversioned
aliases.

- `POST /api/v1/runs` — start a plain agent run. Body mirrors `POST
  /api/chat` (`message` required; `history`, `think`, `model_scope` defaulting
  to `"local"` or `"all"` for cloud access, `project_id`, `conversation_id`,
  plus the advanced overrides; a cloud `/imp` brain in `"local"` returns `409`).
  Slash commands are a `/api/chat` feature — a `message` starting with `/` gets
  `422`. → `{"run_id": "…", "v": 1}`
- `GET /api/v1/runs/{run_id}` — status from the trace store:
  `{"run_id", "v", "status", "started_at", "finished_at", "total_tokens",
  "cost_usd", "owner"}` (`status` may be `"unverified"` when final output
  validation fails after retry while retaining a nonempty answer).
  `final_answer` is included only when the caller
  owns the run (admins get metadata, not another user's content). Unknown
  or foreign run → `404`.
- `GET /api/v1/runs/{run_id}/events` — SSE, same semantics as
  `/api/stream/{run_id}` (ping ~15 s, closes after `run_finish`). Resume via
  `Last-Event-ID` or the additive `?after_seq=` query parameter.
- `POST /api/v1/runs/{run_id}/cancel` → `{"ok", "cancelled"}`;
  `POST /api/v1/runs/{run_id}/approve` and `POST
  /api/v1/runs/{run_id}/answer` — same request bodies as the unversioned
  routes.

## OpenAI-compatible API (`/v1/*`)

For drop-in use with external chat UIs, IDE plugins, and scripts using standard
OpenAI SDKs (`Authorization: Bearer jn_…` per-user API token):

### `GET /v1/models`

Lists selectable targets for the authenticated user: `jaynet` (default
orchestrator), `jaynet-chat` (fast chat mode), every configured local preset
with an alias, and each of the user's personal personas as `persona:<name>`.

### `POST /v1/chat/completions`

```json
{"model": "jaynet",
 "messages": [{"role": "user", "content": "Summarize README.md"}],
 "stream": false, "temperature": 0.6}
```

- **Targets:** `jaynet` (default brain), `jaynet-chat`, any configured local
  preset name/alias, or `persona:<name>` (applies that persona's instructions,
  model, skills, and tool subset). Named local presets route to their exact
  `local-preset-<name>` deployment (never silently falling back to whichever
  preset currently occupies a shared alias such as `local-orchestrator` or
  `local-specialist`), while explicit shared aliases continue to route to the
  shared slot. Unrecognized model IDs return `404` (`model_not_found`) rather
  than falling back silently.
- **Sync mode (`stream: false`):** Returns an OpenAI `"chat.completion"` JSON
  object with `choices[0].message.content` and `usage`. All error responses
  (`400`, `404`, `429`, `500`) return a top-level
  `{"error": {"message", "type", "code"}}` envelope (never nested under
  FastAPI's `detail` wrapper). Unexpected server exceptions are logged with
  their `run_id` and returned generically without exposing internal paths or
  tracebacks.
- **Streaming mode (`stream: true`):** Emits OpenAI `"chat.completion.chunk"`
  SSE frames ending with `finish_reason: "stop"` and `data: [DONE]`. If a run
  fails mid-stream, emits `data: {"error": ...}` and closes without claiming
  `finish_reason: "stop"` or `[DONE]`.
- **Unverified answers.** A retained, nonempty answer with run status
  `unverified` is a completion. The top-level extension `jaynet_status`
  is set to `"unverified"` on the sync response or the final stop chunk.
  Treat this as a caution about verification. An empty unverified result
  still uses the error path.
- Optional sampling overrides: `temperature`, `top_p`, `seed`. Per-user budgets,
  custom instructions, privacy taint, and tool policies apply identically to
  web runs.
