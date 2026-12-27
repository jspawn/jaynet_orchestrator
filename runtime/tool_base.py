"""Tool base class and standard result envelope.

Every tool in $JAYNET_HOME/tools/ subclasses `Tool` and is auto-discovered
at startup. Tools are async, declare their JSON schema, and return a normalized
`ToolResult` so the runtime can treat them uniformly.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

    from runtime.budget import Budget

# ----------------------------------------------------------------------------
# Env scrubbing — model-influenced shell commands must not inherit the
# orchestrator's own secrets. Drop a small denylist of known secret names plus
# ANY var whose name ends in _KEY/_TOKEN/_SECRET/_PASSWORD/_PASSPHRASE/_PAT/
# _DSN; keep PATH, HOME, LANG and ordinary tooling vars. Deliberately simple
# and conservative. Shared by code.run, the verifier's check command
# (runtime/loop.py) and the serving layer's server launches
# (runtime/serving.py).
# ----------------------------------------------------------------------------
_SECRET_ENV_NAMES = {
    "LITELLM_MASTER_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "TAVILY_API_KEY",
    "AWS_SECRET_ACCESS_KEY",
    # DSN-with-embedded-credentials shapes (audit D8).
    "DATABASE_URL", "REDIS_URL", "AMQP_URL",
}
_SECRET_ENV_SUFFIXES = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD",
                        "_PASSPHRASE", "_PAT", "_DSN")


def scrub_env(env: dict) -> dict:
    """Return a copy of `env` with secrets stripped (rule above)."""
    return {k: v for k, v in env.items()
            if k.upper() not in _SECRET_ENV_NAMES
            and not k.upper().endswith(_SECRET_ENV_SUFFIXES)}


def sandbox_missing(prefix: list | None) -> str | None:
    """The sandbox binary's name when a configured prefix can't actually run
    (binary not on PATH), else None. A missing sandbox must NOT silently
    degrade to bare execution — callers gate the call behind confirmation or
    refuse instead (code.run / code.execute / the verifier share this rule)."""
    import shutil
    if prefix and not shutil.which(prefix[0]):
        return prefix[0]
    return None


# Terminal statuses of a sub-agent that ran out of room mid-work. The partial
# answer such a child returns is mid-thought by definition — handing it back
# verbatim lets a failed approach anchor the parent's next attempt (the GVS5H
# cut-off worker pattern: cap the partial, bias toward a SIMPLER approach).
CUTOFF_CHILD_STATUSES = frozenset({"budget_exceeded", "stalled"})

# Prefix of the agent.final_synthesis product (loop.py writes it onto the
# answer of a max_iterations-killed run that gathered material). A synthesized
# partial is a deliberate findings+unverified summary — resumable material,
# not a raw mid-thought — so cutoff_child_answer treats it differently.
PARTIAL_SYNTHESIS_MARKER = "[Partial — iteration budget exhausted]"

# Synthesized partials get a roomier cap than raw mid-thoughts (4000 vs the
# default 1500): the findings+unverified list is exactly what the parent
# needs to continue, and cutting it mid-list wastes the synthesis.
SYNTHESIZED_PARTIAL_MAX_CHARS = 4000


def cutoff_child_answer(child: dict, max_chars: int = 1500) -> tuple[str, str | None]:
    """Shape a sub-agent result for the parent. If the child died on its
    budget/stall limit, cap its partial answer hard and attach a
    strategy-change hint; otherwise pass the answer through untouched.
    A SYNTHESIZED partial (agent.final_synthesis marker) is the exception:
    it's structured findings, so it gets a roomier cap and continue-oriented
    advice instead of the change-strategy hint.
    Returns (answer, hint|None)."""
    answer = child.get("answer") or ""
    if child.get("status") not in CUTOFF_CHILD_STATUSES:
        return answer, None
    if answer.startswith(PARTIAL_SYNTHESIS_MARKER):
        capped = answer[:SYNTHESIZED_PARTIAL_MAX_CHARS]
        if len(answer) > SYNTHESIZED_PARTIAL_MAX_CHARS:
            capped += "\n…[partial answer truncated]"
        hint = ("the sub-agent ran out of iterations and summarized its work "
                "so far — the partial above is structured findings, not a "
                "failed approach. Continue with a follow-up delegation (pass "
                "a higher budget and name what's still unverified), or "
                "deliver the findings with the caveats stated.")
        return capped, hint
    capped = answer[:max_chars]
    if len(answer) > max_chars:
        capped += "\n…[partial answer truncated]"
    hint = ("the sub-agent hit its budget/stall limit before finishing — its "
            "partial answer above is capped so it cannot anchor you on the "
            "failed approach. Do NOT resume the same approach unchanged: "
            "split the task into smaller pieces, or pick a simpler approach.")
    return capped, hint


def role_sampling(config: dict, tag: str | None,
                  model: str | None = None) -> dict | None:
    """Per-role sampler override for a delegated child, keyed by the strength
    tag it was routed on (config agent.role_temperature). Executive work runs
    cold, ideation warm (the GVS5H per-role temperature pattern). Returns
    {"temperature": t} or None when the tag has no valid configured value.

    Harness lessons §4b: with `model` (the child's resolved alias), the
    serving preset's profile.role_temperature wins over the global table —
    per-model role tuning without touching the other models' defaults."""
    if not tag:
        return None
    tables = []
    if model:
        from runtime.preset_store import profile_for
        tables.append(profile_for(config, model)
                      .get("role_temperature") or {})
    tables.append(((config or {}).get("agent") or {})
                  .get("role_temperature") or {})
    # Per-tag fallback (§4b): the preset's table wins for the tags it pins;
    # everything else behaves exactly as before profiles existed.
    for table in tables:
        try:
            t = float(table.get(str(tag)))
        except (TypeError, ValueError):
            continue
        if 0.0 <= t <= 2.0:
            return {"temperature": t}
    return None


@dataclass
class ToolResult:
    """Normalized envelope every tool returns."""

    status: str                              # "ok" | "error"
    result: Any                              # tool-specific payload
    tool_name: str = ""
    error: str | None = None
    # Bookkeeping the runtime fills in:
    tokens_used: dict[str, int] = field(default_factory=dict)  # {prompt, completion, cached}
    cost_usd: float = 0.0
    latency_ms: int = 0
    # Privacy flag — declared by the tool or set dynamically on its result;
    # the runtime ORs both so sensitive output won't reach a remote LLM.
    private: bool = False
    # Image payloads as data URLs (data:image/png;base64,…). The loop shows them
    # to the model as image blocks when the serving brain has vision; otherwise
    # they are dropped. Deliberately NOT part of to_model_message (text-only).
    images: list[str] = field(default_factory=list)

    routing: dict = field(default_factory=dict)

    def to_model_message(self) -> str:
        """Serialize for the LLM. Truncates huge results to keep context lean."""
        import json
        if self.status == "error":
            return json.dumps({"status": "error", "error": self.error or "unknown"})
        # Keep payloads bounded — protects orchestrator context window.
        payload = self.result
        s = json.dumps({"status": "ok", "result": payload}, ensure_ascii=False, default=str)
        if len(s) > 20000:
            # Soft cap: tools should pre-summarize, but be defensive. Re-serialize
            # the head as a string field so the truncated message stays VALID JSON
            # (string-splicing the raw dump produced unparseable output).
            head = json.dumps(payload, ensure_ascii=False, default=str)[:20000]
            s = json.dumps({"status": "ok", "result": head + "…", "__truncated__": True},
                           ensure_ascii=False)
        return s


class Tool(ABC):
    """Base class for all tools. Subclass and place in $JAYNET_HOME/tools/<namespace>/."""

    # Tool identity — must be unique. Convention: "<namespace>.<verb>"
    name: str = ""
    description: str = ""

    # JSON Schema for arguments (OpenAI tool-call format).
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {},
        "required": [],
    }

    # Privacy: if True, results may not be passed to remote LLM tools
    # unless the request has share_private=True.
    private: bool = False

    # Confirmation: if True, runtime pauses for human approval before executing.
    requires_confirmation: bool = False

    # Poll-safe: idempotent status/wait tools (e.g. job.status, job.wait) that the
    # agent legitimately calls repeatedly with identical args while waiting on
    # work. These are exempt from the duplicate-call loop guard.
    poll_safe: bool = False

    # Read-only: a pure query — a successful call changes nothing that other
    # tools could observe (files, stores, services). Only successful calls by
    # NON-read-only tools bump the loop guard's mutation generation, which
    # invalidates earlier identical calls. Default False is the safe direction:
    # an unmarked tool merely invalidates more often; it can never make the
    # guard block a legitimate re-read after a change.
    read_only: bool = False

    # Hidden: registered and callable (old prompts, skills, direct calls keep
    # working) but NOT advertised in the model-facing tool schema. For legacy
    # aliases absorbed by another tool (code.execute → code.run, web.render →
    # web.fetch js=true …) — one less near-duplicate name for small brains to
    # confuse.
    hidden: bool = False

    # Admin-only (capability tier, audit Tier 1): an intrinsic floor for
    # lifecycle/host-control tools (serve.*, model.use, job.*, ops.run, …).
    # Non-admin runs never see the tool (selection), can't call it (dispatch
    # gate), and can't reach it via slash — regardless of the
    # security.admin_only_tools config list, which stays as the operator's
    # way to restrict MORE tools. Completeness test: tests/test_tool_tiers.py
    # requires this flag (or a justified exception) on any tool that spawns
    # host processes or drives ServeStart/ModelUse/JobStart.
    admin_only: bool = False
    # True for tools that mutate live GPU / model-server state (evicting the
    # brain, swapping/measuring models, starting/stopping GPU servers). Any
    # batch containing a gpu_exclusive tool runs sequentially instead of via
    # asyncio.gather so sibling inference calls cannot collide on VRAM/tenants.
    gpu_exclusive: bool = False

    def needs_confirmation(self, args: dict[str, Any], context: ToolContext) -> bool:
        """Whether THIS call needs human approval. Defaults to the static
        `requires_confirmation` flag, but a tool may override to decide per-call
        from its args/config — e.g. code.run requires approval only when its
        sandbox is disabled. Keeping the default tied to the attribute means
        existing tools are unaffected."""
        return self.requires_confirmation

    def result_is_private(self, result: ToolResult, args: dict[str, Any],
                          context: ToolContext) -> bool:
        """Whether THIS executed call's result must taint the run as private.

        Defaults to the static `private` flag, except bare error results with
        no payload or images (e.g. a browser timeout) do not introduce private
        data. Tools that can prove a sandboxed call had no access to private
        files may override this while keeping `private = True` fail-closed.
        """
        if result.private:
            return True
        if not self.private:
            return False
        return (result.status == "ok"
                or result.result is not None
                or bool(result.images))

    @abstractmethod
    async def execute(self, args: dict[str, Any], context: ToolContext) -> ToolResult:
        """Execute the tool. Must be async; may call external services."""
        raise NotImplementedError

    def to_openai_schema(self) -> dict[str, Any]:
        """Render as an OpenAI tool definition for the chat completion API."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


@dataclass
class ToolContext:
    """Per-request context passed to every tool.execute() call."""

    request_id: str
    config: dict[str, Any]                 # parsed runtime.yaml
    budget: Budget                       # forward ref; runtime.budget.Budget
    share_private: bool = False            # may private results leave the box?
    # Set by the loop before each tool-execution batch: the conversation already
    # holds private tool results. Cloud-reaching tools (council.debate,
    # eval.compare) must refuse cloud targets when this is True and
    # share_private is False — see runtime/cloud_gate.py (audit S1).
    private_taint: bool = False
    # Set by the loop at run start: True unless the run has a provably empty,
    # non-project scratch workspace with no pre-existing files, extra host
    # roots, attachments, or prior taint. Fail-closed default True.
    has_private_files: bool = True
    # Resolved paths saved during THIS run by unauthenticated public web
    # downloads (web.request save_path with sensitive_request=False). Lets
    # doc.extract read those public downloads untainted when the run has no
    # private files or prior taint.
    public_downloads: set[str] = field(default_factory=set)
    # Streaming hooks (set by the loop when a UI wants live output). A tool that
    # makes an LLM call (e.g. llm.call) may stream its tokens by awaiting
    # on_token(text, scope, model) for each delta. None on the CLI path.
    on_token: Any = None                   # async callable(text, scope, model)
    stream: bool = False
    # Whether the serving brain can consume image blocks (has a vision
    # projector). Set by the loop. Tools that can return images (e.g.
    # browser.screenshot return_image) should check this before attaching them.
    vision_enabled: bool = False
    # Sub-agent seam (set by the loop). A tool may launch a nested, bounded agent
    # run via `await ctx.spawn(task, ...)`; the loop owns the wiring (budget
    # carve-out, depth cap, confirmation routing). None when nesting isn't set up.
    spawn: Any = None                      # async callable(task, **kw) -> dict
    # Detached job notification hook (set by the loop): job.start registers a
    # job_id so the running loop delivers a reactive completion notice at the
    # next turn without blocking on job.wait.
    watch_job: Any = None                  # callable(job_id: str) -> None
    # Who is driving this run (web username, or None on the CLI/token path).
    # Used by tools that produce user-scoped artifacts (e.g. deliver.files).
    owner: Any = None
    # Role of the account behind this run (security.admin_only_tools). Direct
    # tool-execution paths that bypass the loop's dispatch (slash commands)
    # refuse admin-only tools when this is False. Defaults FALSE — fail
    # closed (claude audit 2026-10-06 tier-1 #1): the CLI, eval, boot posture,
    # reflect and other operator-driven paths pass True explicitly; the web
    # layer sets the session's role.
    is_admin: bool = False
    # The project this run is bound to (web path only; None on CLI/scratch
    # runs). Lets project-scoped tools (e.g. the graphify plugin's graph.*)
    # resolve their per-project storage without re-deriving it from work_root.
    project_id: Any = None
    # Per-run skill exclusion (eval A/B benchmark variants, e.g. "same brain
    # ± the long-document skill"). The catalog hides these and skill.load
    # refuses them. Empty = everything available.
    disabled_skills: frozenset = frozenset()
    # Run-scoped skill-body additions (admin harness experiments). The live
    # skill files stay untouched; skill.load appends the candidate text.
    skill_additions: dict[str, str] = field(default_factory=dict)
    # The agent's writable working directory for THIS run — the active project's
    # files dir, or (no project) a per-chat scratch dir. fs.* / code.* / archives
    # are confined here: this is the structural boundary, replacing any shared
    # global root. None only on the CLI path (falls back to tools.fs.allowed_roots).
    work_root: Any = None                  # str | Path | None
    # Ephemeral per-run scratch, auto-deleted when the run ends. For mid-run temp
    # files that shouldn't persist in the project/chat workspace.
    tmp_root: Any = None                   # str | Path | None
    # Extra read/write roots granted on top of work_root for THIS run — e.g. a
    # /llmwiki run also gets its wiki dir. Same confinement rules as work_root.
    extra_roots: Any = None                # list[str | Path] | None
    # Emit a transport-neutral event to any live listener (the web stream),
    # `await ctx.emit(type, data)`. None on the CLI path. Tools use it sparingly,
    # e.g. to surface a download. The loop owns the wiring (trace + seq + sink).
    emit: Any = None                       # async callable(type: str, data: dict)
    # Human-question seam (set by the loop when a UI is attached). A tool may ask
    # the user structured questions and await their answers via
    # `await ctx.ask_user(questions) -> {qid: {value, text}}`. None on the CLI path.
    ask_user: Any = None                   # async callable(questions: list[dict]) -> dict | None
    # Progress-note seam (set by the loop). `note.set` calls ctx.set_note(text) to
    # write the agent's scratchpad; the note itself lives in the transcript via
    # the tool call. The loop only re-injects it per turn when the working anchor
    # is enabled (agent.anchor.mode, default off).
    set_note: Any = None                   # callable(text: str) -> None
    # Compaction-pin seam (set by the loop). `context.pin` calls ctx.pin_last() to
    # protect the most recent tool result from being stubbed by compaction.
    pin_last: Any = None                   # callable(reason: str) -> dict | None
    # Goal-declaration seam (set by the loop only when a /goal supervisor drives
    # this run). goal.complete / goal.blocked call ctx.goal_declare(status, text)
    # to record the verdict; the supervisor reads it after the run. None on any
    # ordinary run — the tools then tell the model there's no active goal.
    goal_declare: Any = None               # callable(status: str, text: str) -> None
    # Toolset-expansion seam (set by the loop). tools.load calls
    # `await ctx.expand_tools(namespaces)` to add tool categories mid-run; the
    # loop owns the per-run cap, caller-fixed/disabled rules and the schema
    # rebuild. None when the runtime doesn't support expansion.
    expand_tools: Any = None               # async callable(namespaces: list[str]) -> dict
    # Todo-list seam (set by the loop). The todos tool calls
    # `await ctx.todos_update(payload)`; the loop validates/applies it against
    # the per-run TodoList, emits a full-snapshot `todos` event for the UI
    # panel, and re-injects the list each turn so it survives compaction.
    todos_update: Any = None               # async callable(payload: dict) -> dict
    # Subcall seam (set by the loop when tools.code.subcalls.enabled). code.run
    # (language=python) mints a per-execution grant via `await ctx.subcall_grant({})` ->
    # {sock, token, max_calls, used} and injects them into the sandbox; the loop's
    # unix-socket SubcallServer mediates the snippet's llm_query calls (budget-
    # billed, taint-gated, trace-logged — see runtime/subcall.py). None = the
    # snippet runs without llm_query helpers.
    subcall_grant: Any = None              # async callable(limits: dict) -> dict
    subcall_revoke: Any = None             # async callable(grant: dict) -> None
    # Internal state shared by nested runs, separate from model overrides.
    run_tree: Any = None
    run_depth: int = 0
    search_state: Any = None  # standalone tool calls without a run tree


# ----------------------------------------------------------------------------
# Workspace resolution — the SINGLE place every file tool resolves its root.
# fs.*, code.*, and archives all funnel through these so the work_root boundary
# is enforced uniformly (no per-tool copies, no shared global default).
# ----------------------------------------------------------------------------
def translate_container_command(command: str,
                                mounts: list[tuple[str, str]]) -> tuple[str, list[str]]:
    """Rewrite HOST path prefixes in a shell command to their in-container
    mount points. fs.* show the model host paths, so `cd <host work_root>`
    is the natural thing to write — and fails inside the container ('No such
    file or directory'), invisibly retried for dozens of iterations (live
    eval evidence: delegate-strength-routing spun 17× on exactly this).
    `mounts` is [(host_prefix, container_prefix)]; a prefix only matches at a
    path boundary (/, whitespace, quote, shell operator or end) so /tmp/eval-x
    never rewrites inside /tmp/eval-x2. Returns (command, rewritten host
    prefixes)."""
    import re
    rewritten = []
    for host, ctr in mounts:
        host = str(host).rstrip("/")
        if not host or host == ctr:
            continue
        pat = re.compile(re.escape(host) + r"(?=[/\"'\s|;&)]|$)")
        if pat.search(command):
            command = pat.sub(ctr, command)
            rewritten.append(host)
    return command, rewritten


def work_roots(ctx: ToolContext) -> list[Path]:
    """Directories a file tool may touch in THIS run, in order: the run's
    work_root (project files dir, or a per-chat scratch dir), any extra_roots
    granted by the caller (e.g. a /llmwiki run's wiki dir), plus its ephemeral
    tmp_root. Falls back to tools.fs.allowed_roots ONLY when no work_root is set
    (the CLI path). There is no shared global default."""
    out: list[Path] = []
    for r in (getattr(ctx, "work_root", None), getattr(ctx, "tmp_root", None)):
        if r:
            out.append(Path(r).expanduser().resolve())
    for r in (getattr(ctx, "extra_roots", None) or []):
        if r:
            out.append(Path(r).expanduser().resolve())
    if out:
        return out
    cfg = (ctx.config.get("tools", {}).get("fs", {}) or {})
    return [Path(r).expanduser().resolve() for r in (cfg.get("allowed_roots") or [])]


def resolve_in_roots(roots: list[Path], path: str, must_exist: bool = True) -> Path:
    """Resolve `path` and confine it to `roots`; raise if it escapes.

    A RELATIVE path is resolved against the workspace (the first root, i.e. the
    work_root), NOT the process CWD — so "notes.txt" means "<work_root>/notes.txt"
    and the agent can use bare relative paths exactly as the prompt tells it to.
    Absolute paths are taken as-is. Either way the result must land inside a root.

    One soft redirect: an absolute path whose FIRST component doesn't exist on
    this host (/app/..., /workspace/...) is almost always a container path the
    model copied verbatim from a task statement — and the workspace IS that
    directory from the model's perspective. Rebasing it onto the work_root
    (first component dropped) turns a guaranteed hard fail into the file the
    model actually meant. Real absolute paths (/etc, /home, /srv — first
    component exists) keep the hard PermissionError; confinement is unchanged.
    """
    raw = Path(path).expanduser()
    if raw.is_absolute():
        first = raw.parts[1] if len(raw.parts) > 1 else ""
        if first and roots and not Path("/", first).exists():
            p = (roots[0] / Path(*raw.parts[2:])).resolve()
        else:
            p = raw.resolve()
    else:
        base = roots[0] if roots else Path.cwd()
        p = (base / raw).resolve()
    if not any(p == r or r in p.parents for r in roots):
        allowed = ", ".join(str(r) for r in roots) or "(no workspace configured)"
        raise PermissionError(
            f"{p} is outside your workspace. You can only read/write under: "
            f"{allowed}. Work there; read any path you've been given directly.")
    if must_exist and not p.exists():
        raise FileNotFoundError(f"no such file or directory: {p}{_not_found_hint(p)}")
    return p


def _not_found_hint(p: Path) -> str:
    """A short, actionable hint for a path that doesn't exist: name the first
    missing component and, if the directory that should contain it holds a
    case-/whitespace-similar name, suggest it (paths here are exact-match, so a
    space-vs-underscore or trailing-space difference is the usual culprit)."""
    try:
        missing = p
        while missing.parent != missing and not missing.parent.exists():
            missing = missing.parent          # walk up to the first existing ancestor
        parent = missing.parent
        if not (parent.exists() and parent.is_dir()):
            return ""
        from itertools import islice
        names = [e.name for e in islice(parent.iterdir(), 500)]
        match = _closest_name(missing.name, names)
        if match and match != missing.name:
            return (f" — no '{missing.name}' in '{parent}', but a similar name "
                    f"exists: '{match}'. Paths are case- and whitespace-sensitive; "
                    f"copy names exactly from fs.list.")
        return f" — '{missing.name}' does not exist in '{parent}' (list it to see exact names)"
    except Exception:
        return ""


def _closest_name(target: str, candidates: list[str]) -> str | None:
    """Best case-/whitespace-insensitive match for `target` among `candidates`."""
    import difflib
    import re

    def norm(s: str) -> str:
        # collapse runs of whitespace AND underscores to one space, fold case —
        # so '3_Custodian activities' == '3 Custodian activities' == '3  custodian_activities'
        return " ".join(re.split(r"[\s_]+", s.strip())).casefold()

    nt = norm(target)
    for c in candidates:
        if norm(c) == nt:                          # exact match after normalization
            return c
    m = difflib.get_close_matches(target, candidates, n=1, cutoff=0.8)
    return m[0] if m else None


def empty_lookup_is_private(
    tool: Tool, result: ToolResult, args: dict[str, Any],
    context: ToolContext, *, list_key: str,
    extra_leak_check: Callable[[dict[str, Any]], bool] | None = None,
) -> bool:
    """Fail-closed `result_is_private` helper for read-only list/search tools.

    Returns False ONLY when the lookup returned an empty list with no images,
    no explicit `result.private` flag, no `privacy.private_tool_namespaces`
    override for the tool's namespace, and no extra side-channel payload
    reported by `extra_leak_check`. Any non-empty result still taints.
    """
    if not Tool.result_is_private(tool, result, args, context):
        return False
    if result.private or result.images:
        return True
    ns = (tool.name or "").split(".", 1)[0]
    extra_priv = set(((context.config or {}).get("privacy") or {})
                     .get("private_tool_namespaces") or ())
    if ns and ns in extra_priv:
        return True
    payload = result.result
    if isinstance(payload, dict) and payload.get(list_key) == []:
        if extra_leak_check is None or not extra_leak_check(payload):
            return False
    return True


def strategy_options(ctx, strength):
    """Preserve compatibility with external spawn adapters lacking strategy support."""
    import inspect
    if strength:
        try:
            if "strategy_strength" in inspect.signature(ctx.spawn).parameters:
                return {"strategy_strength": strength}
        except (TypeError, ValueError):
            pass
    return {}
