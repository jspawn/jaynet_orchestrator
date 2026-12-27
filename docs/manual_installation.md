# Manual install (advanced)

*Operators — step-by-step install without the guided installer (advanced).*

The full, by-hand setup — for when `scripts/setup.sh` (see the
[guided install](setup_installation.md)) or `scripts/quickstart.sh` (README
quick start) are too opaque or you need a custom layout.
Assumptions: Linux, systemd `--user` services, AMD GPUs via ROCm (NVIDIA/CPU
works too — adjust the presets and the llama.cpp build). On Windows use WSL2
and follow this file as-is; macOS is experimental (manual run, no systemd) —
see the README's "Supported platforms". There are no fixed
paths: the install root is wherever you clone (README suggests
`~/jaynet-orchestrator`); the models dir defaults to `$JAYNET_HOME/models`
and the data dir to `~/jaynet-data`, so set `JAYNET_DATA` for any
other layout — `JAYNET_HOME` / `JAYNET_DATA` / `JAYNET_MODELS` in the env
file drive everything (see `runtime/paths.py`, the single source of truth
for paths; the installers always write them, the author's own setup uses
`/srv/jaynet-orchestrator` + `JAYNET_DATA=/srv/data`).

Everything under `config/`, `presets/`, `prompts/`, `systemd/` and
`example_configs/` is a **working example deployment** — adapt it to your
host (the shipped prompt is generic; the cloud aliases in
`config/litellm.yaml` only answer once you uncomment the matching key in
the env file). Secrets never live in the
repo: config files reference env var *names*, values only enter via the env
file (step 4).

After anything install-related, `scripts/orch --doctor` validates the whole
setup. The manual path:

0. **Base packages.** `git`, Python 3.11+ (developed on 3.14) and
   [`uv`](https://docs.astral.sh/uv/) — the Python envs below are uv-managed
   (`pip` works too, just slower). Optional at runtime, install when you
   want the feature: `firejail` (code sandbox), system Chromium or a
   Playwright CDP container (`browser.*`), a SearXNG container
   (`web.search`), ROCm/CUDA drivers for GPU inference (step 1).
1. **llama.cpp.** Build `llama-server` for your hardware — see
   [Preparing llama.cpp](#preparing-llamacpp) (multi-GPU notes included).
   Presets find the binary via their registered binary (Admin → Models →
   Servers → Binaries); the launcher default is `$JAYNET_HOME/bin/llama-server`
   (quickstart drops a prebuilt one there; `LLAMA_BIN` env overrides). For a
   self-contained install use `cmake --install build --prefix <dir>` and
   point JayNet at `<dir>/bin/llama-server` — the launcher automatically
   prepends the sibling `<dir>/lib` to `LD_LIBRARY_PATH`, so the prefix
   keeps working after the build tree is deleted. On
   RDNA4, launches can source your GPU env script first — set `tools.serve`
   → `env_setup` in `runtime.yaml` (or Admin → Harness → Runtime) to its absolute path;
   empty/missing = silently skipped. The service user must be in the
   `video` + `render` groups.
2. **Models.** Download GGUFs into your models dir (`~/jaynet-models` if
   you used the installer defaults; `scripts/pull-model <hf-repo>` does
   this interactively; license-clean picks: [models.md](models.md)) and
   point the presets at them. The shipped
   default catalog: brain = Qwen3-4B (GPU 0 or CPU), embed + rerank = Qwen3
   0.6B (CPU). Adjust `presets/*.conf` to your hardware (ctx size, KV quant,
   VRAM) and the device placement in admin → Models → Presets — e.g. one big brain
   split across all GPUs with the specialist on CPU or stopped.
3. **Python envs.**
   ```
   uv venv .venv && uv pip install --python .venv/bin/python -r requirements.lock          # pinned, tested set — the .txt files are the float-versions fallback
   uv pip install --python .venv/bin/python -r requirements-tools.lock      # recommended for browser rendering and spreadsheets (superset of requirements.lock)
   uv venv litellmenv && uv pip install --python litellmenv/bin/python -r requirements-litellm.lock   # pinned, tested set (litellm 1.113.3 / meteorjson, Python 3.14) — use the .txt only if you must float versions
   uv pip install --python .venv/bin/python -r requirements-test.txt       # dev only
   ```
   `requirements.txt` is the minimal core; `requirements-tools.txt` adds the
   optional extras including Playwright and OpenPyXL. Everything in it is loaded
   lazily — the core runs fine without it. LiteLLM gets its own venv because
   its `[proxy]` extra pins exact versions of httpx/pydantic/tiktoken that
   would otherwise fight the runtime venv.
4. **Env file (secrets + paths).**
   ```
   install -Dm600 example_configs/jaynet.env.example ~/.config/jaynet.env
   # edit: JAYNET_SESSION_SECRET, JAYNET_WEB_TOKEN, first-boot
   # JAYNET_ADMIN_USER/PASSWORD, cloud keys (optional), LITELLM_MASTER_KEY
   # (optional — the proxy binds 127.0.0.1, so localhost-only installs can
   # skip it),
   # ports if 4000/8071 are taken (JAYNET_LITELLM_PORT/JAYNET_WEB_PORT — for the
   # proxy also edit orchestrator.litellm_base in runtime.yaml)
   ```
5. **systemd user units.**
   ```
   mkdir -p ~/.config/systemd/user
   cp systemd/{jaynet-web,litellm-proxy,jaynet-backup}.service systemd/jaynet-backup.timer ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now litellm-proxy jaynet-web
   loginctl enable-linger "$USER"   # keep services up without a login session
   ```
   Two more units ship but are NOT copied here on purpose:
   `jaynet-backup.timer` is installed above but stays disabled until you opt
   in (`systemctl --user enable --now jaynet-backup.timer` — daily data-dir
   backup, see [operations.md](operations.md)); `clm-serve.service` is a
   template for the optional CLM plugin sidecar and needs its own `clmenv`
   venv first (see `plugins/clm/README.md`).
   The web service's process manager boots the models itself (`processes:` in
   `runtime.yaml`) — there are no separate model units anymore.

   ⚠ **Don't skip the `loginctl enable-linger` line.** Without it systemd
   kills your `--user` services at logout — everything looks fine until you
   close the SSH session and the whole stack (proxy, web console, models)
   goes down with it. Check with `loginctl show-user "$USER" | grep Linger`
   (want `Linger=yes`).
6. **First run.** Browse to `http://<host>:8071`, log in with the seeded
   admin, then remove `JAYNET_ADMIN_*` from the env file. The preset catalog
   self-seeds into `$JAYNET_DATA/presets.db`; manage it in **Admin → Models → Presets**.
   Check **Admin → Status & Usage → Overview** for service health — or run
   `scripts/orch --doctor` for a full install validation (env file, paths,
   ports, proxy, DBs, GPU, linger).

   Post-install checklist: change the admin password (Account → Security — this
   also revokes any existing personal API tokens) ·
   set your location + timezone (Account → Settings — used for local queries
   and freshness) · create a per-user API token if you'll use the CLI/API ·
   tune quick settings (nerd mode, theme, run preferences) to taste.

Optional pieces: see step 0 — plus cloud API keys in the env file for
`llm.call` escalation, strength-ranked cloud specialists, or `/imp` cloud
brains in **All models** chats.

## Charts in Python snippets

The core install includes `save_chart` in Python snippets for `code.run` and
`code.execute`. It writes a self-contained SVG into `ORCH_EXEC_OUT` and
returns its path. Use `deliver.files` with the path in `written_files`.

```python
save_chart(["Jan", "Feb", "Mar"], [12, 19, 15], title="Orders", filename="orders.svg")
save_chart(["Jan", "Feb", "Mar"], [-2, 4, 3], kind="line", filename="change.svg")
```

Use 1–200 labels and the same number of finite values. Choose a unique
filename per chart. The default is `chart.svg` and the default kind is `bar`.

### Optional Matplotlib environment

For existing snippets using Matplotlib, create a separate environment
from the installation root. Matplotlib brings in Pillow, including the
ImageMath advisory CVE-2026-137940 in Pillow 13.0.0. Review the selected
versions before enabling this option. The default SVG helper avoids both packages.

```bash
uv venv --python .venv/bin/python .venv-plots
uv pip install --python .venv-plots/bin/python -r requirements-plots.txt
uv pip check --python .venv-plots/bin/python
```

Set `tools.code.python` to `.venv-plots/bin/python` in the runtime configuration.
This selects the interpreter for **all host Python snippets**. Other dependencies
needed by those snippets must also be installed there. JayNet itself continues
to run in `.venv`. Firejail settings still apply. Container and devbox snippets
use the interpreter and packages in their own images. Restore `.venv/bin/python`
to return to the default host interpreter.

## Preparing llama.cpp

Reference build script: `scripts/build_tools.sh`, shipped in this repo
(model downloads use `scripts/pull-model`). It builds llama.cpp,
whisper.cpp (STT), stable-diffusion.cpp (imagegen plugin), piper (TTS)
and omnivoice.cpp (OmniVoice TTS) per backend, plus the patched llama.cpp
forks k2horizon, spark and bonsai, and four opt-in ROCm-only engines:
`saber rocm` (native Rust/HIP engine for RDNA4; verifies and preserves
upstream's native launchers), `vllm rocm` (vLLM from
source — heavy, ~20-40 min), `radiance rocm` (C++/HIP server for RDNA4) and
`strata rocm` (Strata HIP engine). The
forks and opt-in engines are NOT part of `all`. One hard failure mode to
know: the `vllm rocm` preflight refuses the build when ROCm's hipsparselt
cmake config is missing (the ROCm torch wheel's link interface requires
`roc::hipsparselt`) — install the hipsparselt package first. How JayNet
launches the non-llama backends (backend-typed presets): see
[models.md](models.md#backend-typed-presets). Source trees and build dirs
live in a work area OUTSIDE the
checkout (default `~/jaynet-build`, `BUILD_HOME` env overrides). On first
run it asks for an install dir (default `~/jaynet-bin`, persists in
`~/.config/jaynet-build-tools.env`) and installs each build as a
self-contained **versioned prefix** with a stable symlink
(`llama.cpp.rocm-b11282/{bin,lib}` + `llama.cpp.rocm → …`) — a rebuild
never yanks libs from under a running server:

```
scripts/build_tools.sh llama            # backend menu (default: Vulkan)
scripts/build_tools.sh llama rocm       # one backend, skips the menu
scripts/build_tools.sh whisper cpu      # whisper.cpp for the STT helper slot
scripts/build_tools.sh sd vulkan        # stable-diffusion.cpp for the imagegen plugin
scripts/build_tools.sh update           # rebuild everything already built (syncs to latest)
scripts/build_tools.sh --clean llama    # rebuild from scratch
```

- **ROCm/HIP tree** (`llama.cpp-rocm/`): `GGML_HIP=ON`,
  `AMDGPU_TARGETS=gfx1201` (R9700/RDNA4 — set to *your* arch), rocWMMA
  flash-attn auto-enabled when the headers exist (`pacman -S rocwmma`), ROCm's
  clang as compiler, `-march` tuned to the host CPU. Needs ROCm ≥ 6.4.1 for
  RDNA4 and the user in `video` + `render` groups.
- **Vulkan tree** (`llama.cpp-vulkan/`): `GGML_VULKAN=ON`,
  vendor-neutral — needs `vulkan-headers`, `spirv-headers`, `shaderc` and the
  vendor's ICD (`vulkan-radeon`, NVIDIA driver, …).
- Both build **headless** (`LLAMA_BUILD_UI=OFF` + `LLAMA_BUILD_WEBUI=OFF`):
  the servers run behind LiteLLM, and skipping the embedded web UI also skips
  its fragile npm/asset build step.

Sanity check after building: `build/bin/llama-server --list-devices`.

**Multi-GPU builds.** One `llama-server` process uses exactly one backend, so
pick per what the cards are:

- **Same vendor, different generations** — one HIP build listing all archs,
  e.g. `-DAMDGPU_TARGETS="gfx1201;gfx1100"`. Fatter binary, but one server
  sees every AMD card.
- **NVIDIA** — `GGML_CUDA=ON` with `CMAKE_CUDA_ARCHITECTURES` for your cards.
- **Mixed vendors** — a HIP build can't touch an NVIDIA card and vice versa.
  To *split one model* across mixed cards, build **Vulkan**: it's the only
  backend that covers all vendors in a single process. Register both builds
  under **Admin → Models → Servers → Binaries** (e.g. `rocm` for the single-vendor
  presets, `vulkan` for the cross-vendor split) and pick per preset.
- **CPU-only** — no backend flags at all.

Whatever you build, the GPU ids you enter in **Admin → Models → Servers → GPUs** must
be the ids the binary actually exposes — for HIP/CUDA that's the
`ROCR`/`CUDA` device index; for Vulkan check `--list-devices`, the numbering
can differ. The `device_env` on the binary entry is what `start-model.sh`
exports to pin cards (`HIP_VISIBLE_DEVICES` / `CUDA_VISIBLE_DEVICES` /
`GGML_VK_VISIBLE_DEVICES`).

## Reverse proxy (optional, for remote access)

The console listens on `:8071` plain HTTP; put nginx in front for TLS and
remote access. A complete, annotated example lives at
[`example_configs/nginx.conf.example`](../example_configs/nginx.conf.example). The four things that
matter:

1. **SSE must not be buffered** (`proxy_buffering off` on `/api/stream/`),
   or live tokens arrive in clumps; long read timeouts for long runs.
2. **Forward the headers** (`Host`, `X-Forwarded-For/Proto`) — and set the
   trusted proxy IP via `JAYNET_FORWARDED_ALLOW_IPS` in the env file (the web
   unit passes it to uvicorn's `--proxy-headers --forwarded-allow-ips`).
   With TLS in place, also set `web.cookie_secure: true` in
   `config/runtime.yaml` so the session cookie is marked Secure (it defaults
   to false — a Secure cookie is never sent over the plain-HTTP direct
   console, so login would silently break).
3. **Block dotfiles at the edge** (`/.env`, `/.git`, … never reach the app).
4. Optional hardening in the example: LAN/VPN-only `allow/deny`, basic-auth
   in front of the app login, rate limiting, HSTS + security headers.

## Uninstall

Everything JayNet touches is four places: the systemd units, the env file,
the install root, the data dir. In order:

```bash
# 1. services (stopping jaynet-web also SIGKILLs its llama-server
#    children via KillMode=mixed — no stragglers)
systemctl --user disable --now jaynet-web litellm-proxy
rm ~/.config/systemd/user/{jaynet-web,litellm-proxy}.service
systemctl --user daemon-reload

# 2. env file (paths + secrets)
rm ~/.config/jaynet.env

# 3. install root (code, config, venvs) — wherever you cloned
#    (README default ~/jaynet-orchestrator)
rm -rf ~/jaynet-orchestrator

# 4. data — DESTRUCTIVE: chats, users, projects, wiki, memory, uploads,
#    Studio custom layer. Back up first if unsure (upgrading.md).
#    Default shown; use your JAYNET_DATA if you overrode it.
rm -rf ~/jaynet-data
```

Leftovers to remove by hand if you set them up: the nginx vhost + Let's
Encrypt certs (`example_configs/nginx.conf.example`), `loginctl disable-linger "$USER"`,
and the host-side pieces outside this repo — llama.cpp builds, GGUF models,
a SearXNG container.
