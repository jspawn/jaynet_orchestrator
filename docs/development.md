# Development

*Contributors — running the suite, CI gates, conventions, helper scripts.*

Run the suite from the checkout with its own venv (created by
`scripts/setup.sh` / `scripts/quickstart.sh`, or `uv venv .venv` +
`uv pip install -r requirements-test.txt ...` by hand):

```
cd <checkout> && .venv/bin/python -m pytest tests/ -q
# faster (~half the wall time) and what CI runs — each xdist worker gets a
# private data dir from conftest, so serial and parallel are equivalent:
cd <checkout> && .venv/bin/python -m pytest tests/ -q -n 2
```

CI runs the same suite on GitHub (`.github/workflows/ci.yml`, per-push on
Python 3.14 with `-n 2`; the 3.11 floor arm runs weekly + on manual
dispatch — the support promise stays tested without paying dual-matrix on
every push; ruff first — RUF006 and the ASYNC rules are enabled, scope
includes plugins/, plus `scripts/check_ruff_hygiene.sh` for coverage-gated
security rules and `shellcheck -S error scripts/*.sh` for shell scripts). Generated
docs have freshness gates: `scripts/gen_catalog.py` + `git diff` for
docs/catalog.md, `scripts/gen_rails.py --check` for docs/rails.md (the rail
registry — regenerate after adding/renaming/reordering a guard or editing
the curated dispatch table in the script), and
`scripts/check_doc_tools.py` (every backticked tool name in docs/*.md +
README.md must exist in the registry; config keys and record fields are
filtered heuristically, residuals via its SKIP set). The
config-help ↔ runtime.yaml ↔ typed-schema chain is covered by the pytest
suite itself (tests/test_config_help.py, tests/test_config_schema.py) — no
separate script, deliberately. Two baseline gates keep existing
hotspots grandfathered while failing NEW or GROWING violations:
`scripts/check_mypy.sh` against `tests/mypy-baseline.txt`, and
`scripts/check_complexity.py` against `tests/complexity-baseline.txt`
(ruff C901, ceiling 25 from ruff.toml's lint.mccabe — refresh either with
its `--write` mode). `scripts/check_prompt_size.py` adds the same gate for
prompt word counts (`tests/prompt-budget.txt`) — the gate prompt only ever
grew, so it now has a ceiling too. **Growth discipline:** all three
baselines are *shrink-only by default*. Raising one must be a deliberate
act: the commit message needs a `baseline-bump: <what> (<reason>)` line
(e.g. `baseline-bump: complexity (loop.run: bounce-cap state)`), or
`scripts/check_baseline_bump.py` fails CI on the pushed range. Pure shrinks
(banked fixes) pass unmarked. For the gate prompt the working rule is
one-in-one-out: fold a new clause into an existing rule or cut equivalent
words; net growth is the exception and must be justified in the bump
reason. And
`scripts/check_dep_audit.sh` runs pip-audit over all three lockfiles (litellm's
under Python 3.13 in CI; `requirements-litellm.lock` is also pinned for
Python 3.14). Local green does
not guarantee CI green — the dev box has
system packages the runner lacks. The pre-push dry run replicates the runner
in a clean container (pristine checkout, only git added):

```
git archive HEAD | tar -x -C /tmp/ci-checkout   # fresh dir
podman run --rm -v /tmp/ci-checkout:/src:Z -w /src python:3.14-slim bash -c "
  apt-get -qq update && apt-get -qq install -y git
  pip -q install uv && uv venv .venv
  uv pip install --python .venv/bin/python \
    -r requirements.txt -r requirements-web.txt -r requirements-test.txt
  .venv/bin/python -m pytest tests/ -q -n 2"
```

(The pattern for a separate live install: never edit the live checkout
directly — develop elsewhere, deploy = git pull +
`systemctl --user restart`. When `requirements-litellm.lock` moves — e.g.
the `litellm==1.113.3` / `meteorjson` bump (migrating off `orjson`, zero known
advisories) — re-run `scripts/setup.sh` first: it re-syncs the existing
`litellmenv` from the lock.)

Conventions: no cross-test imports (copy helpers), monkeypatch instead of
network, comments short and plain. Shelling out and background tasks are
solved problems — use `runtime/proc.py`: `proc.run()` (one async subprocess
helper; on timeout it kills the whole process group and reaps, so no
orphaned grandchildren) instead of hand-written
`wait_for(communicate())` copies, and `spawn_background()` /
`shutdown_background()` (tracked tasks, exceptions logged, cancelled on
server shutdown, same-loop only) instead of bare `asyncio.create_task`.
For workspace file I/O use `runtime/workspace_io.py` (`open_regular`/
`replace_regular` with `O_NOFOLLOW`), and for tools use the helpers in
`runtime/tool_base.py` (`scrub_env`, `empty_lookup_is_private`,
`Tool.gpu_exclusive`).
See `docs/testing.md` for the suite
layout (what every test file covers) and `docs/testing-harness.md` for the
`test.run` harness; `ToDos_for_later.md` holds parked ideas.

Modifying JayNet *with* an AI assistant? `handoffs/` has ready-to-paste
briefings per task type (web UI, skills, chains, tools) — they give a fresh
session the key paths, conventions and verification steps up front.

## CLI (`scripts/orch`)

A console driver for local tests — runs the agent loop directly (model
servers + LiteLLM proxy must be up, but not the web service). Uses the
checkout it lives in (`JAYNET_HOME` overrides):

```bash
.venv/bin/python scripts/orch "What's the weather in Zurich?"
.venv/bin/python scripts/orch --max-cost 0.10 --tools web "cheap quick question"
.venv/bin/python scripts/orch --list-tools          # registry dump, no servers needed
.venv/bin/python scripts/orch --trace <run_id>      # replay a run's trace
.venv/bin/python scripts/orch --details "…"         # per-tool call/error/latency tally
```

Other flags: `--max-iterations`, `--max-wall-clock`, `--share-private`,
`--json-output` (full result dict for scripting). For HTTP-level scripting
use the API (`docs/api.md`) instead — the CLI is the same-process shortcut.
`--doctor` doesn't run the agent at all: it validates the install (env
file, paths, ports, proxy, DBs, GPU, linger, units) with fix hints.

Sibling scripts: `scripts/pull-model` (interactive HuggingFace GGUF
downloader), `scripts/setup.sh` / `scripts/quickstart.sh` (installers —
see README quick start / `docs/setup_installation.md`).

`scripts/slash-run.py` drives the **live** API instead of the loop
in-process — the same pattern as `eval-peek.py`/`eval-delta.sh` (live API,
never the live checkout). It fires a slash command at `/api/chat`, streams
`/api/stream/{run_id}`, auto-approves `confirmation_request` events via
`/api/approve/{run_id}` (`--no-approve` to just watch), and prints the
final answer:

```bash
.venv/bin/python scripts/slash-run.py "/model.measure preset=cybertiel-35b-a3b"
```

Built for confirmation-gated ops tools like `model.measure` that run for
minutes and must not die on the 300 s confirmation timeout; overall watch
timeout `--timeout` (default 2400 s). Same env as the other live-ops
scripts: `JAYNET_ENV_FILE` (for `JAYNET_WEB_TOKEN`), `JAYNET_ADMIN`.

`scripts/tool_value.py` reads the live trace DB (read-only) and prints
per-tool telemetry — calls, error rate, share of runs, ok-rate with vs
without — the trim/develop candidates list behind docs/playbook.md §6.
`--min-calls N` drops the tail, `--errors` sorts by error rate.

## Versioning

SemVer. Single source of truth: `runtime/__init__.py` (`__version__`),
surfaced in `GET /api/health` and the admin Status page. Tests pin the version,
CHANGELOG top entry and current release-record heading together. Cut **one
version per release commit**: commit the metadata surfaces (`runtime/__init__.py`,
`CHANGELOG.md`, `docs/releases/vX.Y.Z.md`, and the prose version markers in
`README.md`, `LEARNING_GUIDE.md`, `docs/development.md`), then run
`.venv/bin/python scripts/tag_release.py vX.Y.Z` instead of bare `git tag`.
The wrapper reads the committed HEAD, refuses mismatches and existing tags,
and only then creates the lightweight tag; `--check` validates without tagging.
Current: **1.80.x**.

**1.0+ posture = "I found most of the quirks by using it."** It means a stranger can
install, run and rely on JayNet:

- **Stable API contract** ✅ — `docs/api.md` defines the native-client
  surface and the change policy (additive-only within a version; breaking =
  minor bump + CHANGELOG), pinned by `tests/test_api_contract.py`.
- **Stable config & data** ✅ — `docs/upgrading.md`: DB schemas auto-migrate
  additively on boot (rollback-safe), the Studio custom layer lives outside
  the git tree, breaking changes land in `CHANGELOG.md`.
- **Installable from scratch** ✅ — the README quick start plus
  `docs/setup_installation.md` take you from clone to running services
  without tribal knowledge; no hardcoded hostnames/IPs/paths. Proven
  2026-08 by fresh installs (setup.sh on a clean machine, quickstart.sh on
  fresh WSL Ubuntu).
- **Repo hygiene** — git history swept for secrets ✅ (2026-08: no keys or
  tokens ever committed; early history holds only harmless personal files),
  license ✅ (MIT).
