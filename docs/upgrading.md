# Upgrading JayNet

*Operators — how to upgrade an install and what to watch.*

How a deploy moves from one version to the next, and what migrates on its
own. Applies to the reference layout (install root `$JAYNET_HOME`, data in
`$JAYNET_DATA`, systemd `--user` services).

## Procedure

```bash
set -a; source ~/.config/jaynet.env; set +a   # loads JAYNET_HOME
cd "$JAYNET_HOME"               # the live checkout
git pull                        # or: git fetch && git checkout vX.Y.Z
systemctl --user restart jaynet-web litellm-proxy
scripts/orch --doctor           # post-flight: env, paths, ports, services, disk
```

Then check **Admin → Status & Usage → Overview** (services up, version tile shows the new
number) and run a short chat turn.

Notes:
- A restart **drops runs in flight** (they are marked `interrupted` in
  **Admin → Status & Usage → Recent runs**) — deploy when the household is quiet.
- **Admin overrides survive `git checkout <tag>`**: config keys persisted
  via *Admin → Harness → Runtime → Persist as overrides* live in users.db, not in
  runtime.yaml, so a rollback does not revert them. The merged result is
  visible (and resettable per key) in Admin → Harness → Runtime.
- Changed Python dependencies? Reinstall from the lockfiles BEFORE the restart
  (or re-run `scripts/setup.sh`, which syncs both venvs):
  ```bash
  uv pip install --python .venv/bin/python -r requirements.lock          # or requirements-tools.lock
  uv pip install --python litellmenv/bin/python -r requirements-litellm.lock
  ```

If the checkout has local edits you want to keep, `git stash` before the
pull and `git stash pop` after.

## Legacy 0.9.x rename: orchestrator → jaynet

Early pre-1.0 installs used `~/.config/orchestrator.env`,
`orchestrator-web.service`, and `ORCH_*` env vars. Modern installs use
`~/.config/jaynet.env`, `jaynet-web.service`, and `JAYNET_*`. Python code
still dual-reads `ORCH_*` as a deprecated fallback (logging a one-time
warning per name; planned for removal in a future major/cleanup release),
while the systemd units read `${JAYNET_*}` directly — rename any remaining
`ORCH_*` keys in `~/.config/jaynet.env` and re-copy `systemd/*.service` if
upgrading from a very old checkout.

## What migrates automatically

- **SQLite schemas** (`$JAYNET_DATA/*.db`): every store runs
  `CREATE TABLE IF NOT EXISTS` plus additive `ALTER TABLE … ADD COLUMN`
  migrations on service start. Booting the new version upgrades the DBs in
  place — no manual step. Migrations are **additive only**: old code can
  still open a newer DB, so a rollback (`git checkout <old tag>` + restart)
  is safe.
- **Preset catalog** (`presets.db`): seeded from `runtime.yaml` on first
  boot; afterwards it's admin-managed in the UI and untouched by upgrades.
- **Custom layer** (`$JAYNET_DATA/custom/`): Studio-created skills, chains,
  tools and connectors live outside the git tree — pulls never touch them.

## What you must check yourself

- **`config/runtime.yaml` is tracked in git.** A pull brings new/changed
  keys and may conflict with local edits (`git stash` flow above). Skim
  `git diff <old>..<new> -- config/runtime.yaml` after pulling; new keys
  ship with comments explaining themselves.
- **New Python dependencies**: compare `requirements*.lock` / `requirements*.txt`
  changes in the pull and reinstall into `.venv` and `litellmenv` (e.g.
  `uv pip install --python .venv/bin/python -r requirements-tools.lock` and
  `uv pip install --python litellmenv/bin/python -r requirements-litellm.lock`,
  or re-run `scripts/setup.sh`).
- **Chart dependencies.** Existing environments keep packages removed from
  lockfiles. For a dedicated JayNet runtime, use
  `uv pip sync --python .venv/bin/python requirements-tools.lock --dry-run`
  to review removals, then repeat without `--dry-run` if appropriate.
  Sync removes all unlisted packages, including development tools. For a
  shared environment, create a fresh environment instead. See
  [charts in Python snippets](manual_installation.md#charts-in-python-snippets)
  for SVG examples and optional Matplotlib setup.
- **Breaking changes** are listed in `CHANGELOG.md` under the version —
  read it before upgrading across a minor bump (e.g. `1.56 → 1.57`), not just
  patches.

## Data safety

Everything that matters lives in `$JAYNET_DATA` (chats, users, projects,
wiki, memory, trace, uploads, custom layer). Back it up before a version
jump you're unsure about (export `JAYNET_DATA` first — its value is the
`JAYNET_DATA=` line in `~/.config/jaynet.env`):

```bash
systemctl --user stop jaynet-web
tar -czf jaynet-data-backup-$(date +%F).tgz \
    -C "$(dirname "$JAYNET_DATA")" "$(basename "$JAYNET_DATA")"
systemctl --user start jaynet-web
```
