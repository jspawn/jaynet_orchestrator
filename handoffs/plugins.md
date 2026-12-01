# Handoff: writing a JayNet plugin

Paste this into a fresh AI session when building a new plugin (an optional,
toggleable capability bundle). The complete manifest/hook/route contract lives
in **[docs/plugins.md](../docs/plugins.md)** — treat that as the source of
truth rather than duplicating it here.

## Quick shape (copy `plugins/graphify/`)

```
myplugin/
  plugin.yaml     # name, version, description, requires_jaynet, dependencies[], requires_bins[]
  README.md       # optional; rendered in Admin → Studio → Plugins
  tools/          # <ns>/<verb>.py — runtime.tool_base.Tool subclasses
  skills/         # <name>/SKILL.md — merged into skill catalog as plugin:<name>
  hooks.py        # functions named after runtime.hooks.HOOK_NAMES
  routes.py       # register(app, s) — FastAPI routes, registered AFTER core
  ui/             # optional static admin UI pane served by the Plugins subtab
```

- Builtins live in `$JAYNET_HOME/plugins/` (default disabled); installed
  plugins live in `$JAYNET_DATA/plugins/` (default enabled; same name wins).
  **Disabled = never imported.**

## Rules that bite if missed

- **File-path imports, not package imports:** plugins load via
  `spec_from_file_location`. Import sibling helpers relative to `__file__` and
  cache them in `sys.modules` under one fixed name (copy `_load_runner()` in
  `plugins/graphify/tools/graph.py`) so module globals aren't duplicated across
  entry points.
- **Core boundary:** never import `web/*` from tools or hooks. Only touch
  `runtime.hooks`, `runtime.tool_base`, `register(app, s)`, and
  `ctx.config["plugins"]["<name>"]`.
- **Tool tiers & privacy:** set `private = True` when output derives from
  user/project data; set `admin_only = True` on any tool spawning host
  processes or managing serve/model/job lifecycle (`tests/test_tool_tiers.py`
  enforces this in CI).
- **Hooks:** keep them fast and exception-safe (`route_request` and
  `on_run_end` run via `asyncio.to_thread`; all others run synchronously on
  the caller's thread). See `runtime/hooks.py` and
  [docs/plugins.md](../docs/plugins.md#writing-a-plugin) for all 7 hooks.
- **Routes:** put admin APIs under `/api/admin/plugins/<name>/api/` so the
  admin auth middleware covers them automatically; scope user data by
  `s._owner(request)` and validate path params with `os.path.basename`.

## Enable & verify

1. Drop into `$JAYNET_DATA/plugins/myplugin/` (or add under `plugins/`).
2. Toggle live in **Admin → Studio → Plugins** — enable/disable applies **live**
   (`enable_live`/`disable_live`, no restart needed unless you installed new
   pip dependencies).
3. Add tests modeled on `tests/test_plugins.py`, `tests/test_plugin_hotreload.py`,
   and `tests/test_graphify_plugin.py`.
4. Run `.venv/bin/python -m pytest tests/ -q -n 2` and
   `.venv/bin/python -m ruff check runtime web tools scripts tests plugins`.
