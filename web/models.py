"""Pydantic request models for the web API (split out of web/server.py)."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class ChatRequest(BaseModel):
    skill: str | None = None
    message: str
    model_scope: Literal["local", "all"] = "local"
    share_private: bool = False
    auto_confirm: bool = False
    think: bool = True                       # Qwen3 chain-of-thought on/off
    tools: list[str] | None = None
    budget_overrides: dict | None = None
    compaction: dict | None = None           # per-run context compaction override
    parallel_tools: dict | None = None       # per-run parallel-execution override
    sampling: dict | None = None             # per-run sampler override (temperature, top_p, …)
    sub_budget: dict | None = None           # per-run sub-agent (agent.spawn) budget override
    architect_threshold: int | None = None    # legacy complexity nudge (0-4); None uses config default
    architect_mode: str | None = None         # auto | plan | direct; None uses config default
    history: list[dict] | None = None
    attachments: list[str] | None = None   # uploaded file ids (owner-scoped)
    project_id: str | None = None           # work inside this project's files
    conversation_id: str | None = None       # stable chat id -> per-chat scratch work_root
    mode: str = "orch"                       # orch | chat (local-chat conversational mode)
    temporary: bool = False                  # incognito turn: blocks memory writes
    disabled_tools: list[str] | None = None  # per-chat tighten-only tool disables (supports ns.*)
    persona: str | None = None               # owner's saved persona slug


class PrewarmRequest(BaseModel):
    project_id: str | None = None
    chat_id: str | None = None
    think: bool = True
    architect_threshold: int | None = None
    mode: str = "orch"


class ChatModeRequest(BaseModel):
    mode: str                                # orch | chat


class ApproveRequest(BaseModel):
    confirmation_id: str
    approved: bool


class FlagRequest(BaseModel):
    comment: str = ""                          # user's own words: what went wrong
    conversation_id: str | None = None
    chat_title: str | None = None
    run_ids: list[str] = []                    # trace runs of this session
    include_private: bool = False              # opt in: admin may see message/answer content


class FlagResolveRequest(BaseModel):
    resolved: bool = True


class AnswerRequest(BaseModel):
    ask_id: str
    answers: dict   # {qid: {value: str|list, text: str}}


# Run ids are minted server-side as uuid4 hex; a saved-chat turn carrying
# anything else is forged, and rejecting it here keeps the id from ever
# reaching the filesystem (outputs/<run_id>/).
_MINTED_RUN_ID = re.compile(r"[0-9a-f]{32}\Z")

# Usernames become path components (uploads/projects/chat-scratch owner dirs),
# so admin-created names must be a single, boring, traversal-free component.
_USERNAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")


class TurnModel(BaseModel):
    user_message: str
    answer: str = ""
    run_id: str | None = None
    status: str | None = None
    events: list[dict] | None = None
    # Attachments as [{id, name, kind}] — persisted so the user message still
    # shows its images/files on replay (the /api/upload/<id> download is
    # owner-scoped in routes_uploads, so a forged id can't leak another
    # user's file). Capped and key-stripped so a bloated turn can't balloon
    # the chat row.
    atts: list[dict] | None = None
    # Client-side turn timestamp (ISO string, e.g. the separator label
    # "— turn 3 · 14:02 —"). Optional: older turns simply show no time.
    time: str | None = None

    @field_validator("run_id")
    @classmethod
    def _check_run_id(cls, v: str | None) -> str | None:
        if v is not None and not _MINTED_RUN_ID.match(v):
            raise ValueError("run_id must be a server-minted id")
        return v

    @field_validator("atts")
    @classmethod
    def _check_atts(cls, v: list[dict] | None) -> list[dict] | None:
        if v is None:
            return v
        return [{"id": str(a.get("id") or "")[:160],
                 "name": str(a.get("name") or "")[:240],
                 "kind": str(a.get("kind") or "")[:16]}
                for a in v[:24] if isinstance(a, dict)]

    @field_validator("time")
    @classmethod
    def _check_time(cls, v: str | None) -> str | None:
        # Same parity as atts: it renders as textContent today, but an
        # unbounded string is a hole the day someone renders it into HTML.
        if v is None:
            return v
        return str(v)[:64]


class SaveChatRequest(BaseModel):
    id: str | None = None
    title: str | None = None
    turns: list[TurnModel]
    project_id: str | None = None


class RenameRequest(BaseModel):
    title: str


class CurrentChatRequest(BaseModel):
    # The client's whole active-chat snapshot (same shape the browser keeps in
    # localStorage: {id,cid,title,saved,turns:[...]}). Opaque to the server —
    # it stores the dict verbatim, so new client fields need no schema change.
    chat: dict | None = None
    active_run: str | None = None

    @field_validator("chat")
    @classmethod
    def _check_chat(cls, v: dict | None) -> dict | None:
        if v is not None and not isinstance(v.get("turns", []), list):
            raise ValueError("chat.turns must be a list")
        return v

    @field_validator("active_run")
    @classmethod
    def _check_active_run(cls, v: str | None) -> str | None:
        if v is not None and not _MINTED_RUN_ID.match(v):
            raise ValueError("active_run must be a server-minted id")
        return v


class LoginRequest(BaseModel):
    # Length-capped (readiness audit SEC-3): an unbounded username became a
    # throttle-map key retained for 300s — 4MB request bodies aimed at
    # multi-GB retention from the internet.
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)
    code: str | None = Field(default=None, max_length=16)


class TwoFACodeRequest(BaseModel):
    code: str


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str


class BudgetDefaultsRequest(BaseModel):
    max_iterations: int | None = None
    max_wall_clock_s: int | None = None
    max_cost_usd: float | None = None
    max_total_tokens: int | None = None


class TimezoneRequest(BaseModel):
    timezone: str = ""                       # IANA name; "" = house default


class SaveChatsDefaultRequest(BaseModel):
    enabled: bool = False


class ApiTokenRequest(BaseModel):
    name: str = ""


class VoiceRequest(BaseModel):
    text: str
    conversation_id: str | None = None
    stream: bool = False
    voice: bool = True    # False = chat client: markdown persona, thinking, normal budgets


class PromptRequest(BaseModel):
    content: str


class NewUserRequest(BaseModel):
    username: str
    password: str
    is_admin: bool = False


class PasswordRequest(BaseModel):
    password: str


class AdminFlagRequest(BaseModel):
    is_admin: bool


# ---- Studio (admin-created skills/chains/connectors/tools) ----

class StudioPutRequest(BaseModel):
    content: str                             # full artifact text (SKILL.md / YAML / .py)

class StudioValidateRequest(BaseModel):
    kind: str                                # skill | chain | connector | tool
    name: str
    content: str

class StudioDraftRequest(BaseModel):
    kind: str
    description: str                         # plain-language brief for the local drafter


# ---- Eval harness (admin eval cases, runs, proposals) ----

class EvalPutRequest(BaseModel):
    yaml: str                                # full case YAML text

class EvalValidateRequest(BaseModel):
    yaml: str

class EvalDraftRequest(BaseModel):
    prompt: str                              # plain-language brief for the local drafter

class EvalRunRequest(BaseModel):
    public_research: bool | None = None
    id: str | None = None                    # one case id …
    ids: list[str] | None = None             # … or an explicit multi-selection …
    tag: str | None = None                   # … or every case carrying this tag
    all: bool | None = None                  # … or the whole library
    skip_stable: bool | None = None          # bulk only: skip cases that passed the last 3 runs

class EvalExperimentRequest(BaseModel):
    id: str                                # one scripted eval case
    reps: int = 1                          # matched repetitions per arm (1-3)
    steps: int = 1                         # sequential PPC cycles (1-2)


class EvalBenchmarkVariant(BaseModel):
    strategy_level: Literal["auto", "off", "lightweight", "standard", "deep"] | None = None
    label: str                               # recorded as the result's brain
    model: str | None = None                 # LiteLLM alias; None = current brain
    allowed_presets: list[str] | None = None  # local model routing allowlist; None = all
    sampling: dict | None = None             # e.g. {"temperature": 0, "seed": 42}
    reps: int = 3                            # repetitions per case
    harness: str = "full"                    # "full" | "brain" (no delegation tools)
    disabled_skills: list[str] | None = None  # A/B: run WITHOUT these skills
                                             # (e.g. ["long-document"]) — hidden
                                             # from the catalog, skill.load refuses
    guards_off: list[str] | None = None      # guard ablation: run WITHOUT these
                                             # guards (registry names, e.g.
                                             # ["just_reply", "stall_check"])
    tools_only: list[str] | None = None      # control arms: run with ONLY these
                                             # tools (intersected with the
                                             # unattended-safe set) — e.g.
                                             # ["code.run"] = the bash-only
                                             # control (docs/harness-lessons.md)
    base_system: str | None = None           # replace the whole system prompt
                                             # with prompts/<name>.md (e.g.
                                             # "eval-bash-agent")

class EvalBenchmarkRequest(BaseModel):
    public_research: bool | None = None
    id: str | None = None                    # one case id …
    ids: list[str] | None = None             # … or an explicit multi-selection …
    tag: str | None = None                   # … or every case carrying this tag
    variants: list[EvalBenchmarkVariant]

class EvalScheduleRequest(BaseModel):
    selector: str                            # "case:<id>" or "tag:<tag>"
    every_hours: float                       # 1 … 720 (30 d)


class ScheduleCreateRequest(BaseModel):
    owner: str                               # the account the run fires as
    prompt: str                              # standalone task (inert for observe mode)
    kind: str                                # once | every | cron
    when: str | None = None                  # kind=once: '+30m' or ISO-8601
    every: str | None = None                 # kind=every: '30m', '2h', '1d', '1w'
    cron: str | None = None                  # kind=cron: 5-field local-time cron
    project_id: str | None = None            # run inside this project's files
    source: str | None = None                # arxiv = observe-only source watch
    query: str | None = None                 # fixed-source query, never a URL
    # Only these confirmation-gated tools may run unattended (admin owners).
    auto_approve_tools: list[str] = []
    enabled: bool = True


class ScheduleEnabledRequest(BaseModel):
    enabled: bool


class SchedulesAllowedRequest(BaseModel):
    allowed: bool                            # per-user schedule.add/remove gate
