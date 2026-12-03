# Security notes

*Operators — the security posture and the accepted risks, stated plainly.*

Posture in one paragraph: all HTTP is behind a deny-by-default auth middleware
(sessions are HMAC-signed cookies; `/api/admin/*` needs `is_admin`); passwords
are PBKDF2-HMAC-SHA256 (600k for new hashes; the iteration count is stored
per-hash, so older 200k hashes keep verifying) with optional TOTP; all SQL is
parameterized;
admin-grade tools (`ops.run`, `job.*`, `serve.*`, `model.use`, `model.measure`,
`git.push`, `mcp.call`, `schedule.add`, `test.run`, `code.deps` —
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
(including the `/ops.run` slash path, which bypasses the loop); `test.run`
and `code.deps` are on that list because they execute host shell / install
arbitrary packages as the service user, and confirmation is not a
cross-account boundary — the same person approves their own run (the `all_owners=true` cross-user read escape on the knowledge stores and
loading a stopped local preset via `/imp` or `POST /api/chat/model` are
likewise admin-only, not just confirmation-gated — non-admins can switch to
already-live local presets or confirmation-gated cloud aliases only); personal
remote MCP servers (`user_mcp.list` / `user_mcp.call`) are strictly
owner-scoped, HTTP/HTTPS-only (never stdio), SSRF-checked on every connect,
private-tainted, and confirmation-gated on every call, while global `mcp.*`
remains `admin_only`; self-service user schedules stamp `created_by = owner`
(disabled automatically if `schedules_allowed` is revoked; only explicit
`created_by = "admin"` entries survive revocation) and enforce per-user account
budget ceilings (tighten-only);
Studio-authored `custom.*` tools are arbitrary Python, but the authoring
routes (`/api/admin/studio`) are admin-gated — at runtime they are as
trusted as any built-in and stay invocable by all accounts;
file tools are confined to the run's workspace; URL tools resolve and block
loopback/link-local/CGNAT targets and re-check every redirect hop;
`deliver.files` only hands over workspace files; inline previews use an explicit
media allowlist, HTML/SVG get `Content-Security-Policy: sandbox`, and unknown
markup-capable suffixes download as octet-stream attachments. Sandboxed Python
uses Firejail whitelists for only its work/artifact paths and configured venv.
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
  the loop. `| check:` is refused for non-admins — it ran unsandboxed as
  the service user, so it is an admin trust decision. The command string is
  parsed only from the user's own slash message — prompt injection cannot
  reach it — so this is the same trust shape as a schedule you planted
  yourself: only `| check:` commands you would trust to fire unattended.
- **Private-tainted web calls need explicit approval.** Cloud LLM and
  web/browser calls are privacy-gated after private tool results, including
  GET/HEAD and admin auto-confirm runs. `share_private` is the blanket opt-in.
  Untainted outbound GETs remain ungated; POST+ keeps its normal confirmation.
- **Self-re-injection amplifies planted content.** `note.set`, `context.pin`,
  the working anchor and the `todos` list re-feed model-authored text to
  every later turn, even after the source message is compacted away. That
  keeps the agent on-plan — and, symmetrically, keeps injected instructions
  that made it into those channels alive. Same trust domain as the
  transcript itself (local brain by default).
- **`processes:` children inherit the orchestrator env.** Managed processes
  from the runtime.yaml `processes:` block see the full service environment
  (including cloud API keys and `LITELLM_MASTER_KEY`) — they need none of it,
  but they are operator-chosen local binaries, so this is accepted. (Model
  servers launched through the serve/preset layer get a secret-scrubbed
  environment instead.) Don't point the launcher at binaries you wouldn't
  hand your environment to.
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
  read tools take `all_owners=true` as the cross-user escape, confirmation-
  gated exactly like `trace.query`/`trace.mine`. The ownerless CLI/token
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
  caches live on shared named volumes, and idle containers are reaped.
  Network is on by default (dependency registries) but ALWAYS cut on
  private-tainted runs, so a snippet can't curl workspace data out. The
  container holds no orchestrator secrets (the podman client env is
  scrubbed too). Accepted risk: the cargo/go/npm/nuget cache volumes are
  shared by every run, so one run's poisoned dependency cache can affect
  later runs — same-user trust domain, named here deliberately.
- **Admin is a trusted role.** An admin can edit preset fields that flow into
  launcher commands and process configs — admin access ≈ host access by
  design. Admin-only XSS self-interpolation in the admin UI is out of scope.
