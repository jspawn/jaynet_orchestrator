# Operating JayNet day to day

*Operators — day to day: logs, traces, spend, backups, troubleshooting.*

Logs, traces, spend, and the "why is it doing that" workflow. Install lives in
[setup_installation.md](setup_installation.md) (guided) /
[manual_installation.md](manual_installation.md) (by hand), upgrades in
[upgrading.md](upgrading.md), the
security posture in [security.md](security.md).

## Services and logs

Two systemd user units do everything:

- `jaynet-web.service` — the Python service (web console, agent loop,
  tool registry) **and** the supervised local model servers (llama.cpp, Saber,
  vLLM, radiance, whisper, and plugin sidecars). Managed processes spawn with a
  secret-scrubbed environment (`scrub_env`) and terminate as full process groups
  (`pgid`) on stop/exit; stopping the service also kills stray model servers
  (`KillMode=mixed`).
- `litellm-proxy.service` — the OpenAI-compatible proxy on `:4000` that
  unifies local and cloud models.

```bash
systemctl --user status jaynet-web litellm-proxy
journalctl --user -u jaynet-web -f          # web console + agent loop logs
scripts/orch --doctor                       # env, paths, ports, services
```

Model server stdout/stderr is captured in the process manager's in-memory ring
buffer (not `journalctl`) and viewed in **Admin → Models → Servers** (per-server
cards with auto-refreshing log tails, a one-click **copy logs** button for the
latest 200 lines, on-demand **usage** probes, and start/stop/restart). Live
service health, hardware, and run replay live in **Admin → Status & Usage**
(Overview and Recent runs). Overview also warns about recent
LiteLLM model fallbacks (requested → served alias, since the web restart), so a
successful brain fallback cannot silently hide a specialist backend/template error.

## The chat console

Small mechanics worth knowing:

- **Model access (`Local only` / `All models`, `Alt+M`).** Both settings run
  the full harness. Every reload, new chat, or reopened chat defaults to
  **Local only** (zero cloud LLM calls; adopted LAN presets count as local;
  web tools keep working). Switch to **All models** to enable cloud brains
  (via `/imp` or the sidebar Brain selector) and strength-ranked cloud
  specialists while keeping taint and approval checks active.
- **Turn actions.** Every finished response gets a button row after it:
  **✎ edit** drops all later turns (with a confirm) and puts the prompt back
  in the composer; **↻ retry** appears on empty answers and re-fires the
  same prompt.
- **Message queue & stream resume.** While a run is live (including while the
  first submit request is still pending), typing text and hitting Enter queues
  it as a removable chip above the composer — it auto-fires when the run
  finishes, errors or is cancelled. Sending with an empty composer is still
  **Stop**. SSE streams resume from integer cursors, ignore late events from
  prior chats, and preserve prompts on reconnect; logging out clears saved
  drafts.
- **Job announcements.** Background jobs (`job.start`, defaulting to
  `notify=True`) inject non-blocking completion notices with bounded log tails
  into active runs at turn start, and post a chat line when they reach a
  terminal state ("✔ job succeeded (exit 0)") with the log tail and a one-click
  **"Inspect & continue"** button (which preserves your composer draft, queued
  attachments, and pinned skill). Pass `notify=False` to mute both.
- **Delegation feed.** When the brain hands work to a specialist, the
  `◇ coder` row narrates the child's progress live — route decision, model
  swap out/in, tool ✓/✗ lines, thinking — and auto-collapses when the child
  finishes (re-expand via `▸ activity`).
- **Requirements panel.** Explicit output requirements ("spell it out",
  "answer in German") are tracked as `[must]`/`[should]`/`[nice]` entries in
  the Requirements section of the ToDos side panel; an open `[must]` bounces
  the final answer once instead of letting it slide. Turn-0 seeds from
  `agent.exactness_gate`, `agent.output_spec_gate` (format constraints with
  concrete scale-accurate `OK / NOT` examples), and `/goal`'s "done when"
  persist there immediately before the first model turn. Independently of todos,
  `agent.output_validation` checks final answers for JSON syntax,
  numbers-in-words, and decimal precision (retrying once or keeping the answer
  as `unverified`), while `agent.task_state` surfaces bounded progress snapshots
  and repeated-evidence advice in the chat timeline.

## Runs and traces

Every run — web chat, CLI, chains, scheduled jobs — is logged step by step to
`trace.db` in your data dir (`JAYNET_DATA`), two tables:

- `runs` — one row per request: owner, message, final answer, status
  (`ok` / `error` / `budget_exceeded` / `stalled` / `stuck` / `cancelled` /
  `unverified`), tokens, cost.
- `events` — one row per step: `model_turn`, `tool_call`, `tool_result`,
  `error`, with iteration number and payload.

Ways to look:

- **Admin → Status & Usage → Recent runs** — click a run for the step-by-step
  view (other users' run messages, errors, and event payloads are redacted;
  full content is visible only for the admin's own runs).
- **CLI:** `scripts/orch --trace <run_id_prefix>` replays a run;
  `scripts/orch --details "<msg>"` adds a per-tool usage breakdown to a fresh
  one.
- **SQL**, when you want the shape of things:

```bash
sqlite3 "$JAYNET_DATA/trace.db"

-- most recent runs
SELECT id, status, cost_usd, total_tokens, user_message
  FROM runs ORDER BY started_at DESC LIMIT 10;

-- cost and iterations per run
SELECT id, status, cost_usd, total_tokens,
       json_extract(summary_json, '$.iterations') AS iters
  FROM runs ORDER BY started_at DESC LIMIT 20;

-- step-by-step replay of one run
SELECT iteration, kind, payload_json
  FROM events WHERE run_id LIKE 'abc%' ORDER BY id;

-- which tools actually fire
SELECT json_extract(payload_json, '$.name') AS tool, COUNT(*) n
  FROM events WHERE kind = 'tool_call'
  GROUP BY 1 ORDER BY n DESC LIMIT 15;
```

The trace stores what `trace.log_content` in `config/runtime.yaml` allows —
full content while developing, metadata-only if you'd rather not keep
sensitive text in a SQLite file.

## Usage and spend

- **Local runs are free** but still counted (tokens, iterations).
- **Cloud spend** is accounted per run in `trace.db` (`cost_usd`, priced from
  `runtime.yaml`) — the proxy itself is deliberately stateless.
- Per-user view: **account menu → Usage** (totals, by month/year, recent runs
  with per-run cost). Admin → Status & Usage → Usage shows the same across
  all users; budgets are set per account in the account menu.

## When things go wrong

| Symptom | Likely cause | Where to look |
|---|---|---|
| console unreachable | service down | `systemctl --user status jaynet-web`, `journalctl --user -u jaynet-web -e` |
| `connection refused :4000` | proxy down | `journalctl --user -u litellm-proxy -e` |
| model card red in Admin → Models → Servers | server crashed / OOM | its log tail in the Servers subtab; [llama-ops.md](llama-ops.md#when-a-server-misbehaves) |
| run ends `budget_exceeded` | ceilings too tight for the task | raise per-run (CLI flags / quick settings) or per-user budget |
| `PrivacyViolation` | cloud tool called on a tainted conversation | expected behavior — opt in with `share_private` or restructure |
| `HTTP 409` / `Local only blocks…` | cloud brain selected via `/imp` or Brain selector while chat is in **Local only** | switch header toggle to **All models** (`Alt+M`), send `model_scope="all"`, or run `/impstop` |
| tool missing from the registry | import error in a tool file | boot log: "Failed to import tools.…"; `orch --list-tools` |
| cloud call 5xx | key invalid / rate-limited / model id drifted | `~/.config/jaynet.env`; litellm.yaml header warns ids drift |
| slow first request after restart | KV cache cold | normal; warms after one query |

## Backups

**Admin → Harness → Data** streams one full data-dir snapshot (users, chats,
projects, wiki, memory, Studio layer) to your browser — the server keeps
nothing; the archive is only where you save it.

**Scheduled backups** ship as a user timer (readiness audit OPS-2 — nothing
used to take one automatically):

```bash
cp systemd/jaynet-backup.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now jaynet-backup.timer
```

That writes one archive nightly (03:17 local) into `/srv/backups` (override
with `JAYNET_BACKUPS`), keeps 7 dailies + 4 Sunday weeklies, mode 0600.
`scripts/backup.sh` runs the same job by hand. **Move copies off this disk** —
a backup on the same filesystem as `/srv/data` dies in the same event
(rsync to another box is enough).

Restore procedure (archive extraction enforces entry-count, size, and
regular-file limits) and what migrates automatically on upgrade:
[upgrading.md](upgrading.md#data-safety). The archive deliberately excludes
secrets: a bare-metal rebuild also needs `~/.config/jaynet.env`,
`~/.config/systemd/user/*.service` and the live `config/runtime.yaml` — keep
copies of those with the backups. Keep the data dir out of any git
checkout — it is live state, not source.

## Container storage

Eval/benchlab runs build container images and the devbox spawns per-run
containers; nothing prunes them automatically and they share the filesystem
with `/srv/data`. Check with `podman system df`, reclaim with:

```bash
scripts/prune-containers.sh           # dry run
scripts/prune-containers.sh --apply   # actually reclaim (keeps base images)
```

`scripts/orch --doctor` WARNs under 50 GB free and FAILs under 5 GB.
