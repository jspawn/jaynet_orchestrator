# Security notes

*Operators — the security posture and the accepted risks, stated plainly.*

Posture in one paragraph: all HTTP is behind a deny-by-default auth middleware
(sessions are HMAC-signed cookies; `/api/admin/*` needs `is_admin`; personal
`jn_…` API tokens are rejected with `403` on sensitive admin routes —
`/api/admin/users*`, `/api/admin/studio*`, `/api/admin/plugins*`,
`/api/admin/restore` — and account-security routes, and are automatically
revoked on password change or logout-all); passwords
are PBKDF2-HMAC-SHA256 (600k for new hashes; the iteration count is stored
per-hash, so older 200k hashes keep verifying; login hashing is
concurrency-bounded with per-IP throttling) with optional TOTP (new backup
codes include a 4-hex lookup prefix while legacy codes continue verifying); all
SQL is parameterized;
admin-grade tools (`ops.run`, `job.*`, `serve.*`, `model.use`, `model.measure`,
`git.push`, `mcp.call`, `test.run`, `code.deps` —
`security.admin_only_tools`, which extends a code-side floor in
`runtime/loop.py` `DEFAULT_ADMIN_ONLY_TOOLS` — a missing/misspelled
`security` key can never silently turn the policy off, and `is_admin` fails
closed everywhere: `ToolContext` and `AgentRuntime.run` default it to False,
the CLI/eval/boot/reflect paths pass True explicitly; additionally each
lifecycle tool DECLARES `admin_only = True` on its class — the capability
tier (audit 2026-10-11) — and the declared tier is enforced even when no
config pattern names the tool, with `tests/test_tool_tiers.py` refusing any
process-spawning tool that neither declares the tier nor carries a
justified exception)
are hidden from tool selection AND refused at dispatch for non-admin accounts
(including slash commands, which enforce cloud and role policies); `test.run`
and `code.deps` are on that list because they execute host shell / install
arbitrary packages as the service user, and confirmation is not a
cross-account boundary — the same person approves their own run (the
`all_owners=true` cross-user read escape on the knowledge stores, loading a
stopped local preset via `/imp` or `POST /api/chat/model`, GPU slot swaps via
`image.generate`, and keeping plugin GPU daemons warm after calls are likewise
admin-only, not just confirmation-gated — non-admins can switch to
already-live local presets or confirmation-gated cloud aliases only, and
using a selected cloud brain requires `model_scope="all"` — otherwise
`POST /api/chat` and `POST /api/v1/runs` reject with HTTP `409`); personal
remote MCP servers (`user_mcp.list` / `user_mcp.call`), h5i browser sessions,
and OmniVoice cloned voices are strictly owner-scoped (`user_mcp.*` is
HTTP/HTTPS-only, never stdio, SSRF-checked on every connect, private-tainted,
and confirmation-gated on every call, while global `mcp.*` remains
`admin_only`); Admin → Recent runs (`/api/admin/logs`) redacts other users'
run content; self-service user schedules stamp `created_by = owner`
(disabled automatically if `schedules_allowed` is revoked; only explicit
`created_by = "admin"` entries survive revocation) and enforce per-user account
budget ceilings (tighten-only);
Studio-authored `custom.*` tools are arbitrary Python, but the authoring
routes (`/api/admin/studio`) are admin-gated — at runtime they are as
trusted as any built-in and stay invocable by all accounts;
file tools are confined to the run's workspace and reject unsafe symlinks via
`O_NOFOLLOW` regular-file operations (`runtime/workspace_io.py`); git tools
verify `.git`/`gitdir:`/`commondir` metadata stays within workspace roots and
SSRF-check SSH/git clone remotes; imported preset `.jaypack` archives strip
host launch directives and `/api/admin/restore` enforces archive entry/size/
regular-file caps; URL tools resolve and block
loopback/link-local/CGNAT targets and re-check every redirect hop;
`deliver.files` only hands over workspace files; inline previews use an explicit
media allowlist, HTML/SVG get `Content-Security-Policy: sandbox`, and unknown
markup-capable suffixes download as octet-stream attachments. Sandboxed Python
and verifier checks (`runtime/verify.py`) use hardened Firejail whitelists
(`--noprofile`, `--private-home`, `--read-only=/`, home blacklists) for only
their work/artifact paths and configured venv. On systemd user sessions with
cgroup v2, default verifier, lint, quick test and host shell jobs check a
per-job `TasksMax=256` scope before starting Firejail. A scope or limit
check failure stops the job. Without a user bus or systemd-run, and for
host shell calls with caller-supplied environment variables, the default
uses Firejail's UID-wide `--rlimit-nproc=256` instead. Custom sandbox
prefixes keep their configured limits.
Opt-in scoped confirmation rules (`runtime/confirm_policy.py`:
`confirmation.auto_approve_workspace_edits` for in-workspace `fs.write`/
`fs.edit`/`code.patch`; `confirmation.allow_command_prefixes` strictly for
single metacharacter-free `bash`/`sh` commands on sandboxed `code.run` inside
the workspace, never `test.run`/`ops.run`/unsandboxed fallbacks/`env`/
`network` overrides) never bypass `PrivacyGate` or cloud gates.
The LiteLLM proxy binds 127.0.0.1
only, so `LITELLM_MASTER_KEY` is optional for localhost-only installs — set it
if the proxy is ever exposed beyond localhost. The session cookie's Secure
flag (`web.cookie_secure`) defaults to false so the plain-HTTP console keeps
working; set it true only when serving HTTPS (e.g. behind the nginx example).

Accepted risks — deliberate tradeoffs, known and not (yet) fixed:

- **Cleartext HTTP on a LAN bind.** The shipped unit binds `0.0.0.0` over
  plain HTTP, so logins, session cookies, API tokens and chat content cross
  the LAN readable by anyone on it, and `web.cookie_secure` defaults off so
  the plain-HTTP console keeps working. Accepted for a trusted home LAN; the
  app prints a loud boot warning in this configuration. For anything beyond,
  terminate TLS in front (example_configs/nginx.conf.example) and set
  `web.cookie_secure: true`.
- **Prompt injection is the real threat model.** Web content the agent reads
  can steer the model. The confinement above limits the blast radius, but a
  steered agent can still act *within* a user's workspace and tools. Treat
  confirmation prompts as the last real gate, not a formality.
- **`auto_confirm` is client-supplied — for admins.** An admin can bypass
  confirmation gating for their own runs; for non-admin sessions
  (chat, goals, voice, schedules) the server forces it off. The privacy gate
  (what may leave the box) is *not* bypassable either way. **Scheduled runs
  auto-approve only the tools named in each entry's `auto_approve_tools` list**,
  and only for an admin owner with global `tools.schedule.auto_confirm` enabled.
  Empty and legacy lists decline every gated call; non-admin entries always
  decline. Keep that list minimal: it applies on every firing, indefinitely.
  **A goal's
  `| check:` command runs unattended too** — `/loop`/`/goal` with a
  `| check: <cmd>` executes that
  shell command as the service user (cwd = the goal's workspace, env
  scrubbed to PATH+HOME, bounded by `goal.check_timeout_s`, 120 s default
  with no unbounded mode) on every completion declaration, with no human in
  the loop. `| check:` is refused for non-admins (and resuming a stored goal
  with `| check:` re-verifies current admin rights) — it runs unsandboxed as
  the service user, so it is an admin trust decision. The command string is
  parsed only from the user's own slash message — prompt injection cannot
  reach it — so this is the same trust shape as a schedule you planted
  yourself: only `| check:` commands you would trust to fire unattended.
- **Per-chat model access (`Local only` / `All models`).** Every new or
  reopened chat and every `POST /api/chat` / `POST /api/v1/runs` call defaults
  to `model_scope="local"`, blocking cloud LLM calls across the turn, slash
  commands, sub-agents, direct LiteLLM tools, and cloud plugins (adopted LAN
  presets count as local; local-only request guards strip any non-local proxy
  fallback chain). Background `/goal` supervisors clear per-turn `chat_scope`
  so autonomous turns never silently inherit an `"all"` turn. Switching to
  **All models** (`Alt+M` / `model_scope="all"`) unlocks cloud brains and
  strength-ranked cloud specialists while keeping `PrivacyGate` taint tracking
  and human confirmation checks active.
- **Private-tainted outbound calls need explicit approval.** Cloud LLM,
  `web.*`, `browser.*`, `arxiv.*`, `user_mcp.*`, and connector calls are
  privacy-gated after non-empty private tool results, including `GET`/`HEAD`
  and admin auto-confirm runs (`llm.call` reading workspace images is also
  privacy-gated even without prior taint, and local workspace image analysis
  taints the run; taint propagates monotonically back from nested sub-agents).
  Empty read-only lookups (`fs.list`/`find`/`grep`, `memory.search`/`list`,
  `rag.search`, `mcp.list`) do not taint the run. `share_private` is the
  blanket opt-in. Untainted outbound `GET`/`HEAD` calls remain ungated unless
  saving to disk (`web.request` with `save_path` always requires approval);
  `POST`+ keeps its normal confirmation. BrowseComp **Public research**
  eval runs (automatic for eligible cases) additionally verify selected cases
  against the official CSV hash and confine execution to a fresh empty
  workspace with shell, ledger checks, browser, RFC1918 LAN fetches, skill-doc
  host reads, and cloud models disabled, recording privacy decisions per run.
- **Self-re-injection amplifies planted content.** `note.set`, `context.pin`,
  the working anchor and the `todos` list re-feed model-authored text to
  every later turn, even after the source message is compacted away. That
  keeps the agent on-plan — and, symmetrically, keeps injected instructions
  that made it into those channels alive. Same trust domain as the
  transcript itself (local brain by default).
- **Managed process isolation (`processes:`).** Managed processes launched
  from `runtime.yaml` (`runtime/process_manager.py`) run with a secret-scrubbed
  environment (`scrub_env`) overlaid only with explicit `mp.env`, and are
  terminated as full process groups on stop/exit (same scrubbed-env posture as
  model servers launched through the serve/preset layer). Still treat
  `processes:` entries as trusted host binaries, since they run as the service
  user outside a container.
- **`JAYNET_WEB_TOKEN` is full admin**, non-expiring and unscoped. It's the
  automation path; rotate it (env change + restart) if it may have leaked.
- **Plugins are fully-trusted in-process Python.** There is no sandbox: an
  enabled plugin (repo `plugins/` or `$JAYNET_DATA/plugins/`) runs inside the
  web process with everything that implies — filesystem, network, the
  orchestrator's environment. The mitigation is the loader posture
  (disabled = never imported, dep-gated, admin-only enable), not isolation.
  Only install plugin code you audited, same bar as `$JAYNET_DATA/custom`
  tools.
- **The graphify semantic pass can send project content off-box** — but only
  by deliberate admin choice. Code extraction is local AST; the docs/PDF pass
  talks to `plugins.graphify.model`, which defaults to a local alias. Pointing
  that alias at a cloud model sends doc chunks there, outside the privacy
  gate (it's a subprocess, not a tainted tool call). Listed here next to the
  eval judge, whose shipped default is now local (`local-specialist`):
  pointing either at a cloud model is config-gated egress you opt into,
  documented in `docs/plugins.md` and `docs/admin.md`.
- **Login oracle.** A correct password with 2FA enabled gets a
  distinct `totp_required` reply (confirms the password). Accepted for a
  small self-hosted instance. (The lockout half was fixed 2026-10-12: the
  throttle keys on username+client IP, trusting X-Forwarded-For only from
  the configured proxy, and TOTP codes are single-use per window — a
  replayed code is rejected via the users table's totp_last_counter column.)
- **First-boot admin password lands in the journal.** When no admin exists
  and `JAYNET_ADMIN_PASSWORD` is unset, the generated bootstrap password is
  logged once at WARNING (user-journal-scoped). setup.sh avoids this by
  generating the password itself; quickstart relies on it by design. Rotate
  after first login.
- **Knowledge-store writes are ungated; their deletes gate.** `memory.append`,
  `kg.upsert_entity`/`kg.add_relation` and `rag.index` persist without
  confirmation (fast inner loop — gating them would make the agent unusable),
  so a prompt-injected run can plant content that future runs read back.
  Persistence is the classic injection-survival vector; the deletes gate so
  cleanup at least can't be silenced. Same trust domain as the transcript.
- **Knowledge stores are scoped per account.** `memory.*`, `kg.*` and
  `rag.*` stamp every row with the writing run's owner and filter every
  read/write to it — one account's `memory.search`/`rag.search`/`kg.query`
  can't return another's notes, facts or chunks (privacy-from-cloud is a
  different axis than isolation-between-users; this is the latter). The
  read tools take `all_owners=true` as the cross-user escape — admin-only and
  confirmation-gated, matching `trace.query`/`trace.mine`. The ownerless CLI/token
  path is unfiltered (it already shells on the box as the operator), and
  rows from before the scoping change are assigned to the first admin
  account. pageindex (`doc.index`/`doc.tree`/`doc.pages`) scopes storage
  per account (`<data>/pageindex/<owner>`); indexes built before the
  change stay in the legacy root, reachable from the CLI path — web
  accounts re-index on demand (one rebuild from the source PDF).
- **DNS-rebinding TOCTOU.** The SSRF guard validates resolved IPs before
  connecting, but a hostname can re-resolve differently at connect time.
  Closing that fully needs connect-time IP pinning, which httpx makes
  invasive.
- **`code.deps` option injection.** Model-chosen "package" names are passed
  to pip/uv raw; a `--index-url` entry could redirect installs. Confirmation-
  gated; check the package list before approving.
- **No-firejail fallback.** If the sandbox binary (firejail) is missing,
  `code.run`/`code.execute` require human confirmation instead of silently
  running unsandboxed, and the verifier refuses to run its check bare.
  Explicitly disabling the sandbox (`sandbox_prefix: []` / `sandbox: null`)
  is likewise confirmation-gated — and the gate is decided by the backend
  that ACTUALLY runs: with the devbox enabled but the host sandbox
  disabled, a failed container start no longer waives the prompt.
  Install `/usr/bin/firejail` on Linux hosts to keep code execution sandboxed
  by default.
- **Sandbox scope.** The `code.run` and verifier default firejail prefixes
  cut network (`--net=none`), confine writes to the run workspace, and
  blacklist the
  secret-bearing home dirs (`~/.config`, `~/.ssh`, `~/.gnupg`, `~/.aws`,
  `~/.kube`, `~/.docker`) — `jaynet.env` is therefore unreachable from
  sandboxed code even though the child env is also scrubbed. `test.run`'s
  default prefix (`tools.test.sandbox_prefix`) has the same shape minus
  `--net=none` — tests may need their deps and, occasionally, network; its
  runs are admin-only. The sandbox
  is a code-level barrier, not a VM: keep secrets out of the workspace
  itself and prefer the devbox for heavier isolation.
- **Devbox containers.** When `tools.code.devbox` is enabled, `code.run`
  executes inside a per-run rootless podman container (toolchain image,
  `--rm`, `no-new-privileges`) instead of firejail: the container mounts
  exactly the run's workspace + tmp (same confinement shape), dependency
  caches live on **per-owner, per-network-mode named volumes**
  (`jaynet-devbox-<cache>-<owner_hash>-<online|offline>`), and idle containers
  are reaped. Network is **off by default** — reaching registries requires
  explicit opt-in (`tools.code.devbox.network`, `tools.code.run.allow_network`,
  and `network: true` on the call, plus `share_private: true` when private
  workspace files are mounted) — and private taint forces offline container
  recreation so online cache volumes are detached as well. The container holds
  no orchestrator secrets (the podman client env is scrubbed too). Accepted
  risk: within the same owner and network lane, cargo/go/npm/nuget cache
  volumes persist across runs, so a poisoned dependency cache could affect a
  later run by the same owner in the same network mode.
- **Admin is a trusted role.** An admin can edit preset fields that flow into
  launcher commands and process configs — admin access ≈ host access by
  design. Admin-only XSS self-interpolation in the admin UI is out of scope.
