"""start-model.sh: one launcher, two modes.

Name mode (process_manager/systemd): the preset catalog (DB, seeded from
runtime.yaml) owns the slot — PORT / GPU / alias in the .conf must be IGNORED.
File mode (--preset, the serve.* dispatcher): the .conf owns the slot.
--dry-run prints the resolved command without launching, so all of this runs
hermetically in tmp dirs (JAYNET_PRESETS_DB points at a tmp DB).
"""
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "start-model.sh"


def _write(path: Path, text: str) -> str:
    path.write_text(text)
    return str(path)


def _run(args, env_extra, tmp_path):
    model = _write(tmp_path / "model.gguf", "x")          # must exist (-f check)
    env = dict(os.environ)
    env["LLAMA_BIN"] = "/bin/true"                        # passes the -x check
    env["JAYNET_HOME"] = str(ROOT)          # find runtime/preset_store.py
    env["JAYNET_PRESETS_DB"] = str(tmp_path / "presets.db")
    env.update(env_extra)
    return model, subprocess.run(
        ["bash", str(SCRIPT), *args], env=env, text=True,
        capture_output=True, timeout=30)


def _conf(tmp_path: Path, extra="") -> str:
    return _write(tmp_path / "preset.conf", f"""\
MODEL_PATH={tmp_path}/model.gguf
CTX_SIZE=262144
TEMP=0.7
{extra}""")


def _runtime_yaml(tmp_path: Path, conf: str) -> str:
    return _write(tmp_path / "runtime.yaml", f"""\
models:
  presets:
    brain:
      preset: {conf}
      alias: local-orchestrator
      port: 8090
      gpu: "0"
      served_id: brain-served-id
""")


def test_name_mode_runtime_yaml_owns_the_slot(tmp_path):
    conf = _conf(tmp_path, "PORT=9999\nVISIBLE_DEVICES=1\nALIAS=conf-alias\n")
    yaml_path = _runtime_yaml(tmp_path, conf)
    _, r = _run(["brain", "--dry-run"], {"JAYNET_CONFIG": yaml_path}, tmp_path)
    assert r.returncode == 0, r.stderr
    # runtime.yaml wins: port/alias from the preset block, not the .conf
    assert "--port 8090" in r.stdout and "--alias brain-served-id" in r.stdout
    assert "9999" not in r.stdout and "conf-alias" not in r.stdout
    # GPU pin from runtime.yaml; conf sampling honoured
    assert "HIP_VISIBLE_DEVICES=0" in r.stdout and "--ctx-size 262144" in r.stdout


def test_file_mode_conf_owns_the_slot(tmp_path):
    conf = _conf(tmp_path, "PORT=8080\nHOST=127.0.0.1\nVISIBLE_DEVICES=1\nALIAS=my-model\n")
    # No JAYNET_CONFIG at all — file mode must not touch runtime.yaml
    _, r = _run(["--preset", conf, "--dry-run"], {"JAYNET_CONFIG": "/nonexistent"}, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "--port 8080" in r.stdout and "--alias my-model" in r.stdout
    assert "HIP_VISIBLE_DEVICES=1" in r.stdout
    assert "(file mode)" in r.stdout


def test_file_mode_defaults_when_conf_omits_slot_keys(tmp_path):
    conf = _conf(tmp_path)
    _, r = _run(["--preset", conf, "-d"], {}, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "--port 8080" in r.stdout                    # built-in default
    assert "--alias model" in r.stdout                  # falls back to model basename
    assert "HIP_VISIBLE_DEVICES=" not in r.stdout      # no pin -> all GPUs/CPU


def test_file_mode_conf_picks_binary_and_device_env(tmp_path):
    _write(tmp_path / "model.gguf", "x")   # must exist (-f check)
    fake = _write(tmp_path / "llama-custom",
                  "#!/bin/sh\nif [ \"$1\" = \"--help\" ]; then\n"
                  "  echo '--split-mode {none,layer,row,tensor}'; fi\n")
    os.chmod(fake, 0o755)
    conf = _conf(tmp_path, f"LLAMA_BIN={fake}\nDEVICE_ENV=GGML_VK_VISIBLE_DEVICES\n"
                           "VISIBLE_DEVICES=0,1\n")
    env = dict(os.environ)
    env.pop("LLAMA_BIN", None)          # conf must win over the built-in default
    env["JAYNET_HOME"] = str(ROOT)
    env["JAYNET_PRESETS_DB"] = str(tmp_path / "presets.db")
    r = subprocess.run(["bash", str(SCRIPT), "--preset", conf, "-d"], env=env,
                       text=True, capture_output=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert "bin: llama-custom  pin: GGML_VK_VISIBLE_DEVICES" in r.stdout
    assert "GGML_VK_VISIBLE_DEVICES=0,1" in r.stdout
    # multi-card default is tensor, not layer: layer split idles all but one
    # card during autoregressive generation (dual-R9700 writeup finding)
    assert "--split-mode tensor" in r.stdout


def test_split_mode_layer_explicit_override(tmp_path):
    """SPLIT_MODE=layer in the conf still wins — mismatched cards that can't
    share tensor work evenly keep the old mode available."""
    conf = _conf(tmp_path, "VISIBLE_DEVICES=0,1\nSPLIT_MODE=layer\n")
    _, r = _run(["--preset", conf, "-d"], {}, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "--split-mode layer" in r.stdout


def test_file_mode_cpu_only_skips_split_mode(tmp_path):
    """CPU-only presets (GPU_LAYERS=0, no GPU pin) launched in file mode
    (ServeStart / model.use) must never pass --split-mode tensor: CPU-only
    llama.cpp rejects LLAMA_SPLIT_MODE_TENSOR with 'needs >= 1 devices'
    (live: vision-granite-5-0-4b)."""
    _write(tmp_path / "model.gguf", "x")
    fake = _write(tmp_path / "llama-cpu",
                  "#!/bin/sh\nif [ \"$1\" = \"--help\" ]; then\n"
                  "  echo '--split-mode {none,layer,row,tensor}'; fi\n")
    os.chmod(fake, 0o755)
    conf = _conf(tmp_path, f"LLAMA_BIN={fake}\nDEVICE_ENV=\nGPU_LAYERS=0\n")
    env = dict(os.environ)
    env.pop("LLAMA_BIN", None)
    env["JAYNET_HOME"] = str(ROOT)
    env["JAYNET_PRESETS_DB"] = str(tmp_path / "presets.db")
    r = subprocess.run(["bash", str(SCRIPT), "--preset", conf, "-d"], env=env,
                       text=True, capture_output=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert "--n-gpu-layers 0" in r.stdout
    assert "--split-mode" not in r.stdout
    assert "--tensor-split" not in r.stdout


def test_gpu_mmproj_enforces_min_ubatch(tmp_path):
    mmproj = _write(tmp_path / "mmproj.gguf", "x")
    conf = _conf(tmp_path, f"MMPROJ={mmproj}\nMMPROJ_OFFLOAD=on\nUBATCH_SIZE=128\n")
    _, r = _run(["--preset", conf, "-d"], {}, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "--ubatch-size 512" in r.stdout
    assert "--no-mmproj-offload" not in r.stdout


def test_cpu_mmproj_preserves_small_ubatch(tmp_path):
    mmproj = _write(tmp_path / "mmproj.gguf", "x")
    conf = _conf(tmp_path, f"MMPROJ={mmproj}\nMMPROJ_OFFLOAD=off\nUBATCH_SIZE=128\n")
    _, r = _run(["--preset", conf, "-d"], {}, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "--no-mmproj-offload" in r.stdout
    assert "--ubatch-size 128" in r.stdout


def test_mmap_off_emits_load_mode_none(tmp_path):
    """MMAP=off (ROCm slow/hanging mmap loads): current binaries take
    --load-mode none; older ones --no-mmap — the script probes --help."""
    _write(tmp_path / "model.gguf", "x")
    fake = _write(tmp_path / "llama-probe",
                  "#!/bin/sh\nif [ \"$1\" = \"--help\" ]; then echo '--load-mode MODE'; fi\n")
    os.chmod(fake, 0o755)
    conf = _conf(tmp_path, f"LLAMA_BIN={fake}\nMMAP=off\n")
    env = dict(os.environ)
    env.pop("LLAMA_BIN", None)          # conf must win over the env default
    env["JAYNET_HOME"] = str(ROOT)
    env["JAYNET_PRESETS_DB"] = str(tmp_path / "presets.db")
    r = subprocess.run(["bash", str(SCRIPT), "--preset", conf, "-d"], env=env,
                       text=True, capture_output=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert "--load-mode none" in r.stdout
    # default (MMAP unset) passes no loading-mode flag at all
    conf2 = _write(tmp_path / "preset2.conf",
                   f"MODEL_PATH={tmp_path}/model.gguf\nLLAMA_BIN={fake}\n")
    r2 = subprocess.run(["bash", str(SCRIPT), "--preset", conf2, "-d"], env=env,
                        text=True, capture_output=True, timeout=30)
    assert "--load-mode" not in r2.stdout and "--no-mmap" not in r2.stdout


def test_reasoning_flags_from_conf(tmp_path):
    """REASONING_FORMAT/REASONING_BUDGET/REASONING_EFFORT in the .conf reach
    llama-server — the budget caps thinking tokens so reasoning can't starve
    the answer; the effort picks the template's shorter think mode for
    templates whose custom think tags make --reasoning-budget a no-op."""
    conf = _conf(tmp_path, "REASONING_FORMAT=deepseek\nREASONING_BUDGET=4096\nREASONING_EFFORT=medium\n")
    _, r = _run(["--preset", conf, "-d"], {}, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "--reasoning-format deepseek" in r.stdout
    assert "--reasoning-budget 4096" in r.stdout
    assert "--reasoning-effort medium" in r.stdout


def test_reasoning_flags_absent_when_empty(tmp_path):
    conf = _conf(tmp_path)
    _, r = _run(["--preset", conf, "-d"], {}, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "--reasoning-format" not in r.stdout
    assert "--reasoning-budget" not in r.stdout
    assert "--reasoning-effort" not in r.stdout


def test_missing_model_fails_loud(tmp_path):
    conf = _write(tmp_path / "preset.conf", "MODEL_PATH=/nonexistent/x.gguf\n")
    _, r = _run(["--preset", conf, "--dry-run"], {}, tmp_path)
    assert r.returncode != 0 and "model not found" in r.stderr


def test_whisper_mode_skips_all_llama_flags(tmp_path):
    """WHISPER=on: the binary is whisper.cpp's whisper-server with its own
    argv (-m/--host/--port/-t) — no jinja, gpu, cache-type or sampling flags."""
    conf = _conf(tmp_path, "WHISPER=on\nPORT=8099\nHOST=127.0.0.1\nTHREADS=8\n"
                           "GPU_LAYERS=99\nJINJA=yes\nEMBEDDINGS=on\n")
    _, r = _run(["--preset", conf, "--dry-run"], {"JAYNET_CONFIG": "/nonexistent"},
                tmp_path)
    assert r.returncode == 0, r.stderr
    cmd = r.stdout.splitlines()[-1]
    assert cmd.startswith("/bin/true -m ")
    assert f"-m {tmp_path}/model.gguf" in cmd
    assert "--host 127.0.0.1" in cmd and "--port 8099" in cmd
    assert "-t 8" in cmd
    assert "mode: whisper (stt)" in r.stdout
    # none of the llama-server flags may leak through
    for flag in ("--ctx-size", "--n-gpu-layers", "--jinja", "--embeddings",
                 "--cache-type-k", "--temp", "--alias", "--metrics",
                 "--flash-attn", "--mmproj"):
        assert flag not in cmd
    # no GPU pin printed either (whisper forces no device env)
    assert "VISIBLE_DEVICES" not in r.stdout


def test_whisper_mode_threads_default(tmp_path):
    conf = _conf(tmp_path, "WHISPER=on\nPORT=8099\n")
    _, r = _run(["--preset", conf, "--dry-run"], {"JAYNET_CONFIG": "/nonexistent"},
                tmp_path)
    assert r.returncode == 0, r.stderr
    assert "-t 8" in r.stdout.splitlines()[-1]


def test_unknown_catalog_preset_fails_loud(tmp_path):
    yaml_path = _runtime_yaml(tmp_path, _conf(tmp_path))
    _, r = _run(["nosuch", "--dry-run"], {"JAYNET_CONFIG": yaml_path}, tmp_path)
    assert r.returncode != 0 and "not found in preset catalog" in r.stderr


def test_name_mode_hostile_served_id_cannot_inject(tmp_path):
    """served_id passes through the catalog raw (admin-editable); the resolver
    shlex-quotes every value, so at the eval site it must stay an inert string."""
    pwned = tmp_path / "pwned"
    conf = _conf(tmp_path)
    yaml_path = _write(tmp_path / "runtime.yaml", f"""\
models:
  presets:
    brain:
      preset: {conf}
      alias: local-orchestrator
      port: 8090
      gpu: "0"
      served_id: 'x"; touch {pwned}; #'
""")
    _, r = _run(["brain", "--dry-run"], {"JAYNET_CONFIG": yaml_path}, tmp_path)
    assert r.returncode == 0, r.stderr
    assert not pwned.exists()                       # payload stayed inert
    assert "touch" in r.stdout                      # …but shows up as the alias text


def test_file_mode_saber_hands_off_to_typed_launcher(tmp_path):
    target = tmp_path / "packs" / "target-tp1-fp8head"
    draft = tmp_path / "packs" / "draft-tp1-fp8head"
    for pack in (target, draft):
        pack.mkdir(parents=True)
        (pack / "rank0.pack").write_text("SBRPACK1")
    conf = _write(tmp_path / "saber.conf", f"""\
SERVER=saber
MODEL_PATH={target}
MTP_MODEL={draft}
CTX_SIZE=65536
MAX_NUM_SEQS=4
VISIBLE_DEVICES=1
ALIAS=qwen-saber
EXTRA_ARGS=--enable-prefix-caching on
""")
    _, r = _run(["--preset", conf, "--dry-run"], {}, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "backend: saber" in r.stdout
    assert "DEVICE=1" in r.stdout and "HIP_VISIBLE_DEVICES" not in r.stdout
    assert "MAX_CTX=65536" in r.stdout and "MAX_SEQS=4" in r.stdout
    assert r.stdout.splitlines()[-1] == "/bin/true --enable-prefix-caching on"
    assert "MODEL=qwen-saber" in r.stdout
    path = Path(conf)
    path.write_text(path.read_text().replace("ALIAS=qwen-saber", "ALIAS="))
    _, r = _run(["--preset", conf, "--dry-run"], {}, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "MODEL=saber" in r.stdout.splitlines()
