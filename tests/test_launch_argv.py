"""launch_argv: canonical conf -> vllm/radiance/saber translation.

The conf is the single store for every backend; build_argv renders the
backend's own flags from it. Switching a preset's binary type is the
translation — shared keys map, llama-only keys drop WITH a warning (the
admin must see what a switch suspends), unknown-to-us keys pass through
EXTRA_ARGS only.
"""
import pytest

from runtime.launch_argv import build_argv, main, parse_conf


@pytest.fixture()
def conf_file(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_MODELS", "/models")
    def _write(text):
        p = tmp_path / "t.conf"
        p.write_text(text)
        return str(p)
    return _write


def test_parse_conf_strips_comments_and_expands_models(conf_file):
    f = conf_file("# head\nMODEL_PATH=$ORCH_MODELS/x.gguf  # trailing\n"
                  "CTX_SIZE=8192\n\n  \nBADLINE\n")
    d = parse_conf(f)
    assert d == {"MODEL_PATH": "/models/x.gguf", "CTX_SIZE": "8192"}
    assert "BADLINE" not in d  # no '=' → skipped, not a key


def _kwargs(**over):
    kw = dict(binary="/bin/x", device_env="HIP_VISIBLE_DEVICES",
              host="127.0.0.1", port="8090", gpu="1", alias="m")
    kw.update(over)
    return kw


def test_vllm_shared_keys_map(tmp_path):
    model = tmp_path / "m.gguf"
    model.write_text("x")
    argv, env, warns = build_argv(
        "vllm", {"MODEL_PATH": str(model), "CTX_SIZE": "32768",
                 "KV_CACHE_DTYPE": "fp8", "GPU_MEM_UTIL": "0.92",
                 "MAX_NUM_SEQS": "32", "TOOLS_TEMPLATE": "/t.jinja"},
        **_kwargs(gpu="0,1"))
    assert argv[:3] == ["/bin/x", "serve", str(model)]
    assert "--tensor-parallel-size" in argv
    assert argv[argv.index("--tensor-parallel-size") + 1] == "2"
    for flag, val in (("--max-model-len", "32768"), ("--kv-cache-dtype", "fp8"),
                      ("--gpu-memory-utilization", "0.92"),
                      ("--max-num-seqs", "32"), ("--chat-template", "/t.jinja"),
                      ("--served-model-name", "m")):
        assert argv[argv.index(flag) + 1] == val
    assert env == {"HIP_VISIBLE_DEVICES": "0,1"}
    assert warns == []


def test_radiance_shared_keys_map(tmp_path):
    model = tmp_path / "m.rad"
    model.write_text("x")
    argv, env, warns = build_argv(
        "radiance", {"MODEL_PATH": str(model), "CTX_SIZE": "32768",
                     "KV_CACHE_DTYPE": "fp8", "MAX_NUM_SEQS": "8",
                     "EXTRA_ARGS": "--gpu-headroom-mib 96"},
        **_kwargs(alias=""))
    assert argv[:2] == ["/bin/x", "--model"]
    assert argv[argv.index("--tp") + 1] == "1"          # single card
    assert argv[argv.index("--max-model-len") + 1] == "32768"
    assert argv[argv.index("--kv-cache-dtype") + 1] == "fp8"
    assert argv[argv.index("--max-num-seqs") + 1] == "8"
    assert argv[-2:] == ["--gpu-headroom-mib", "96"]   # EXTRA_ARGS verbatim
    assert env == {"HIP_VISIBLE_DEVICES": "1"}
    assert warns == []


def test_llama_only_keys_drop_with_named_warnings(tmp_path):
    model = tmp_path / "m.gguf"
    model.write_text("x")
    conf = {"MODEL_PATH": str(model), "GPU_LAYERS": "99", "TEMP": "0.6",
            "MTP": "on", "CACHE_TYPE_K": "q8_0"}
    _, _, w_vllm = build_argv("vllm", conf, **_kwargs())
    _, _, w_rad = build_argv("radiance", conf, **_kwargs())
    for warns in (w_vllm, w_rad):
        dropped = {w.split(" ")[0] for w in warns}
        assert {"GPU_LAYERS", "TEMP", "MTP", "CACHE_TYPE_K"} <= dropped


def test_radiance_drops_vllm_only_and_alias_and_template(tmp_path):
    model = tmp_path / "m.rad"
    model.write_text("x")
    argv, _, warns = build_argv(
        "radiance", {"MODEL_PATH": str(model), "GPU_MEM_UTIL": "0.9",
                     "TOOLS_TEMPLATE": "/t.jinja"}, **_kwargs())
    assert "--gpu-memory-utilization" not in argv
    assert "--chat-template" not in argv
    joined = " ".join(warns)
    assert "GPU_MEM_UTIL" in joined and "TOOLS_TEMPLATE" in joined
    assert "ALIAS" in joined          # radiance ids itself


def test_hf_repo_id_accepted_without_file():
    argv, _, _ = build_argv("vllm", {"MODEL_PATH": "Qwen/Qwen3.8-27B-FP8"},
                            **_kwargs())
    assert argv[2] == "Qwen/Qwen3.8-27B-FP8"
    with pytest.raises(ValueError, match="model not found"):
        build_argv("vllm", {"MODEL_PATH": "/no/such/file.gguf"}, **_kwargs())


def test_vllm_accepts_local_model_directory(tmp_path):
    model = tmp_path / "Qwen3-32B"
    model.mkdir()
    (model / "config.json").write_text("{}")
    argv, _, _ = build_argv("vllm", {"MODEL_PATH": str(model)}, **_kwargs())
    assert argv[2] == str(model)


def test_gpu_cards_are_stripped_before_device_env_render(tmp_path):
    model = tmp_path / "m.gguf"
    model.write_text("x")
    _, env, _ = build_argv("vllm", {"MODEL_PATH": str(model)},
                           **_kwargs(gpu="0, 1"))
    assert env["HIP_VISIBLE_DEVICES"] == "0,1"


def test_cpu_refused_and_backend_validated(tmp_path):
    model = tmp_path / "m.gguf"
    model.write_text("x")
    with pytest.raises(ValueError, match="GPU engine"):
        build_argv("radiance", {"MODEL_PATH": str(model)}, **_kwargs(gpu=""))
    with pytest.raises(ValueError, match="unknown backend"):
        build_argv("llama", {"MODEL_PATH": str(model)}, **_kwargs())
    with pytest.raises(ValueError, match="MODEL_PATH"):
        build_argv("vllm", {}, **_kwargs())


def test_cli_dry_run(conf_file, capsys):
    model = conf_file("MODEL_PATH=$ORCH_MODELS/x.gguf\nCTX_SIZE=8192\n")
    # MODEL_PATH must exist or look like a repo id — point it at a repo id
    with open(model, "w") as f:
        f.write("MODEL_PATH=org/name\nCTX_SIZE=8192\n")
    rc = main(["--conf", model, "--type", "vllm", "--binary", "/bin/x",
               "--gpu", "0", "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "/bin/x serve org/name" in out
    assert "--tensor-parallel-size 1" in out


def test_cli_missing_model_errors(conf_file, capsys):
    model = conf_file("CTX_SIZE=8192\n")
    rc = main(["--conf", model, "--type", "vllm", "--binary", "/bin/x",
               "--gpu", "0", "--dry-run"])
    assert rc == 1
    assert "MODEL_PATH" in capsys.readouterr().err


def _saber_conf(tmp_path, *, tp=1):
    suffix = "-tp1-fp8head" if tp == 1 else "-fp8head"
    model = tmp_path / "packs" / f"qwen38-27b-nvfp4-devfinal{suffix}"
    draft = tmp_path / "packs" / f"qwen38-dflash2-drafter{suffix}"
    ranks = ("rank0.pack",) if tp == 1 else ("rank0.pack", "rank1.pack")
    for pack in (model, draft):
        pack.mkdir(parents=True)
        for rank in ranks:
            (pack / rank).write_text("SBRPACK1")
    repo = tmp_path / "repo"
    repo.mkdir()
    binary = repo / "saber"
    binary.write_text("")
    return {"MODEL_PATH": str(model), "MTP_MODEL": str(draft),
            "SABER_REPO": str(repo), "SABER_BIN": str(binary),
            "CTX_SIZE": "65536", "MAX_NUM_SEQS": "4",
            "EXTRA_ARGS": "--enable-prefix-caching on --vision lazy"}


def test_saber_tp1_maps_packs_devices_and_shared_keys(tmp_path):
    argv, env, warns = build_argv(
        "saber", _saber_conf(tmp_path), **_kwargs(gpu="1", alias="qwen-saber"))
    assert argv == ["/bin/x", "--enable-prefix-caching", "on",
                    "--vision", "lazy"]
    assert env["DEVICE"] == "1" and "HIP_DEVICES" not in env
    assert "HIP_VISIBLE_DEVICES" not in env
    assert env["PORT"] == "8090" and env["HOST"] == "127.0.0.1"
    assert env["MAX_CTX"] == "65536" and env["MAX_SEQS"] == "4"
    assert env["MODEL"] == "qwen-saber"
    assert env["CNAME"] == "saber-jaynet-8090"
    assert env["TIER"].endswith("-tp1-fp8head")
    assert env["DRAFT"].endswith("-tp1-fp8head")
    assert env["SABER_PACKS"] == str(tmp_path / "packs")
    assert env["SABER_REPO"] == str(tmp_path / "repo")
    assert env["SABER_BIN"] == str(tmp_path / "repo" / "saber")
    assert warns == []


def test_saber_tp2_uses_two_rank_packs_and_warns_about_llama_keys(tmp_path):
    conf = _saber_conf(tmp_path, tp=2) | {"TEMP": "0.6", "MTP": "off"}
    _, env, warns = build_argv("saber", conf, **_kwargs(gpu="0,1"))
    assert env["HIP_DEVICES"] == "0,1" and "DEVICE" not in env
    dropped = {w.split(" ")[0] for w in warns}
    assert dropped == {"TEMP", "MTP"}


def test_saber_rejects_wrong_tp_or_missing_draft(tmp_path):
    with pytest.raises(ValueError, match="DFlash2"):
        build_argv("saber", {"MODEL_PATH": str(tmp_path)}, **_kwargs())
    conf = _saber_conf(tmp_path)
    with pytest.raises(ValueError, match="TP=1"):
        build_argv("saber", conf, **_kwargs(gpu="0,1"))
    with pytest.raises(ValueError, match="one GPU"):
        build_argv("saber", conf, **_kwargs(gpu="0,1,2"))


def test_saber_27b_fitq_target_only_maps_tp2_and_tp1(tmp_path):
    model = tmp_path / "Hemmingway-1.5-FITQ-5bpw"
    model.mkdir()
    for rel in ("model.fitq", "tokenizer.json", "chat_template.jinja"):
        (model / rel).write_text("{}")
    repo = tmp_path / "repo"
    repo.mkdir()
    binary = repo / "saber"
    binary.write_text("")
    conf = {
        "MODEL_PATH": str(model),
        "SABER_REPO": str(repo),
        "SABER_BIN": str(binary),
        "CTX_SIZE": "262144",
        "MAX_NUM_SEQS": "8",
    }
    argv, env, warns = build_argv(
        "saber", conf, **_kwargs(gpu="0,1", alias="hemmingway-1.5-fitq-saber-tp2"))
    assert argv == ["/bin/x"]
    assert env["PACK"] == str(model)
    assert env["DRAFT"] == ""
    assert env["HIP_DEVICES"] == "0,1" and "DEVICE" not in env
    assert env["MODEL"] == "hemmingway-1.5-fitq-saber-tp2"
    assert env["SABER_DENSE_FITQ"] == "0"
    native = {**conf, "SABER_DENSE_FITQ": "1"}
    _, active, _ = build_argv("saber", native, **_kwargs(gpu="0,1"))
    assert active["SABER_DENSE_FITQ"] == "1"
    with pytest.raises(ValueError, match="target-only"):
        build_argv("saber", {**native, "MTP_MODEL": str(model)}, **_kwargs(gpu="0,1"))
    with pytest.raises(ValueError, match="must be 0 or 1"):
        build_argv("saber", {**conf, "SABER_DENSE_FITQ": "yes"}, **_kwargs(gpu="0,1"))
    assert env["MAX_CTX"] == "262144" and env["MAX_SEQS"] == "8"
    assert warns == []
    _, env_tp1, _ = build_argv(
        "saber", conf, **_kwargs(gpu="0", alias="hemmingway-1.5-fitq-saber-tp1"))
    assert env_tp1["DEVICE"] == "0" and "HIP_DEVICES" not in env_tp1
    (model / "chat_template.jinja").unlink()
    with pytest.raises(ValueError, match="chat_template.jinja"):
        build_argv("saber", conf, **_kwargs(gpu="0,1"))


def _flashnext_conf(tmp_path):
    pack = tmp_path / "nvme" / "saber-packs" / "qwen38-flashnext-quark-trunk8"
    for rank in ("rank0", "rank1"):
        (pack / rank).mkdir(parents=True, exist_ok=True)
        (pack / rank / "trunk8.pack").write_text("SBRPACK1")
    (pack / "manifest.json").write_text("{}")
    repo = tmp_path / "repo"
    repo.mkdir()
    binary = repo / "saber"
    binary.write_text("")
    return {"SABER_MODEL": "flashnext", "MODEL_PATH": str(pack),
            "SABER_REPO": str(repo), "SABER_BIN": str(binary),
            "CTX_SIZE": "262144", "EXTRA_ARGS": "--fn-vision lazy"}


def test_saber_flashnext_maps_tp2_pack_without_dflash2(tmp_path):
    conf = _flashnext_conf(tmp_path)
    argv, env, warns = build_argv(
        "saber", conf, **_kwargs(gpu="0,1", alias="qwen-flashnext"))
    assert argv == ["/bin/x", "--fn-vision", "lazy"]
    assert env["SABER_MODEL"] == "flashnext"
    assert env["PACK"] == conf["MODEL_PATH"]
    assert env["SABER_NVME"] == str(tmp_path / "nvme")
    assert env["HIP_DEVICES"] == "0,1" and "DEVICE" not in env
    assert env["MODEL"] == "qwen-flashnext"
    assert env["SABER_REPO"] == str(tmp_path / "repo")
    assert env["SABER_BIN"] == str(tmp_path / "repo" / "saber")
    assert env["MAX_CTX"] == "262144"
    assert warns == []


def test_saber_flashnext_requires_tp2_and_complete_pack(tmp_path):
    conf = _flashnext_conf(tmp_path)
    with pytest.raises(ValueError, match="two GPUs"):
        build_argv("saber", conf, **_kwargs(gpu="1"))
    (tmp_path / "nvme" / "saber-packs" /
     "qwen38-flashnext-quark-trunk8" / "rank1" / "trunk8.pack").unlink()
    with pytest.raises(ValueError, match="rank1/trunk8.pack"):
        build_argv("saber", conf, **_kwargs(gpu="0,1"))


def _ripple_conf(tmp_path):
    target = tmp_path / "packs" / "target"
    draft = tmp_path / "packs" / "draft"
    checkpoint = tmp_path / "checkpoint"
    for pack in (target, draft):
        pack.mkdir(parents=True)
        for relative in ("manifest.json", "rank0.pack", "rank1.pack"):
            (pack / relative).write_text("SBRPACK1")
    checkpoint.mkdir()
    for relative in ("config.json", "tokenizer.json", "chat_template.jinja"):
        (checkpoint / relative).write_text("{}")
    return {"SABER_MODEL": "ripple", "MODEL_PATH": str(target),
            "MTP_MODEL": str(draft), "RIPPLE_CHECKPOINT": str(checkpoint),
            "CTX_SIZE": "131072", "MAX_NUM_SEQS": "1"}


def test_saber_ripple_maps_tp2_packs_checkpoint_and_loopback(tmp_path):
    conf = _ripple_conf(tmp_path)
    repo = tmp_path / "ripple-repo"
    repo.mkdir()
    conf["SABER_REPO"] = str(repo)
    argv, env, warns = build_argv(
        "saber", conf, **_kwargs(gpu="0,1", alias="ripple-65b-saber-tp2"))
    assert argv == ["/bin/x"]
    assert env["SABER_MODEL"] == "ripple"
    assert env["SABER_REPO"] == str(repo)
    assert env["RIPPLE_PACK"] == conf["MODEL_PATH"]
    assert env["RIPPLE_DRAFT"] == conf["MTP_MODEL"]
    assert env["RIPPLE_CHECKPOINT"] == conf["RIPPLE_CHECKPOINT"]
    assert env["SERVED_NAME"] == "ripple-65b-saber-tp2"
    assert env["HIP_DEVICES"] == "0,1" and "DEVICE" not in env
    assert env["HOST"] == "127.0.0.1" and env["PORT"] == "8090"
    assert env["MAX_CTX"] == "131072"
    assert warns == []


def test_saber_ripple_requires_tp2_complete_packs_and_one_request(tmp_path):
    conf = _ripple_conf(tmp_path)
    with pytest.raises(ValueError, match="two GPUs"):
        build_argv("saber", conf, **_kwargs(gpu="1"))
    conf["MAX_NUM_SEQS"] = "2"
    with pytest.raises(ValueError, match="one request"):
        build_argv("saber", conf, **_kwargs(gpu="0,1"))
    conf["MAX_NUM_SEQS"] = "1"
    (tmp_path / "packs" / "draft" / "rank1.pack").unlink()
    with pytest.raises(ValueError, match="draft/rank1.pack"):
        build_argv("saber", conf, **_kwargs(gpu="0,1"))


def _inkling_conf(tmp_path):
    pack = tmp_path / "pack"
    for relative in ("manifest.json", "base/model.safetensors.index.json",
                     "base/config.json", "base/generation_config.json",
                     "base/tokenizer.json", "base/chat_template.jinja",
                     "rank0/dense.json", "rank1/dense.json", "shared/dense.json",
                     "draft/manifest.json", "trunk8/manifest.json"):
        path = pack / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
    repo = tmp_path / "inkling-repo"
    repo.mkdir()
    binary = repo / "saber"
    binary.write_text("")
    return {"SABER_MODEL": "inkling", "MODEL_PATH": str(pack),
            "SABER_REPO": str(repo), "SABER_BIN": str(binary),
            "CTX_SIZE": "32768", "MAX_NUM_SEQS": "1"}


def test_saber_inkling_maps_self_contained_tp2_pack_and_loopback(tmp_path):
    conf = _inkling_conf(tmp_path)
    argv, env, warns = build_argv(
        "saber", conf, **_kwargs(gpu="0,1", alias="inkling-2-mini-saber-tp2"))
    assert argv == ["/bin/x"]
    assert env["SABER_MODEL"] == "inkling"
    assert env["SABER_REPO"] == conf["SABER_REPO"]
    assert env["SABER_BIN"] == conf["SABER_BIN"]
    assert env["INK_PACK"] == conf["MODEL_PATH"]
    assert env["MODEL"] == "inkling-2-mini-saber-tp2"
    assert env["HIP_DEVICES"] == "0,1" and "DEVICE" not in env
    assert env["HOST"] == "127.0.0.1" and env["PORT"] == "8090"
    assert env["MAX_CTX"] == "32768" and env["MAX_SEQS"] == "1"
    assert warns == []


def test_saber_inkling_requires_tp2_and_complete_pack(tmp_path):
    conf = _inkling_conf(tmp_path)
    with pytest.raises(ValueError, match="two GPUs"):
        build_argv("saber", conf, **_kwargs(gpu="1"))
    (tmp_path / "pack" / "base" / "generation_config.json").unlink()
    with pytest.raises(ValueError, match="base/generation_config.json"):
        build_argv("saber", conf, **_kwargs(gpu="0,1"))


def _kolibri_conf(tmp_path):
    pack = tmp_path / "pack"
    checkpoint = tmp_path / "checkpoint"
    pack.mkdir()
    for relative in ("manifest.json", "rank0.pack", "rank1.pack"):
        (pack / relative).write_text("SBRPACK1")
    checkpoint.mkdir()
    for relative in ("config.json", "tokenizer.json", "chat_template.jinja"):
        (checkpoint / relative).write_text("{}")
    return {"SABER_MODEL": "kolibri", "MODEL_PATH": str(pack),
            "KOLIBRI_CHECKPOINT": str(checkpoint), "CTX_SIZE": "262144",
            "MAX_ROWS": "256", "MAX_NUM_SEQS": "1"}


def test_saber_kolibri_maps_tp2_pack_checkpoint_and_loopback(tmp_path):
    conf = _kolibri_conf(tmp_path)
    repo = tmp_path / "kolibri-repo"
    repo.mkdir()
    conf["SABER_REPO"] = str(repo)
    argv, env, warns = build_argv(
        "saber", conf, **_kwargs(gpu="0,1", alias="kolibri-1-saber-tp2"))
    assert argv == ["/bin/x"]
    assert env["SABER_MODEL"] == "kolibri"
    assert env["SABER_REPO"] == str(repo)
    assert env["KOLIBRI_PACK"] == conf["MODEL_PATH"]
    assert env["KOLIBRI_CHECKPOINT"] == conf["KOLIBRI_CHECKPOINT"]
    assert env["SERVED_NAME"] == "kolibri-1-saber-tp2"
    assert env["HIP_DEVICES"] == "0,1" and "DEVICE" not in env
    assert env["HOST"] == "127.0.0.1" and env["PORT"] == "8090"
    assert env["MAX_CTX"] == "262144" and env["MAX_ROWS"] == "256"
    assert warns == []
    del conf["MAX_ROWS"]
    _, env, _ = build_argv("saber", conf, **_kwargs(gpu="0,1"))
    assert env["MAX_ROWS"] == "256"


def test_saber_kolibri_requires_tp2_complete_pack_and_one_request(tmp_path):
    conf = _kolibri_conf(tmp_path)
    with pytest.raises(ValueError, match="two GPUs"):
        build_argv("saber", conf, **_kwargs(gpu="1"))
    conf["MAX_NUM_SEQS"] = "2"
    with pytest.raises(ValueError, match="one request"):
        build_argv("saber", conf, **_kwargs(gpu="0,1"))
    conf["MAX_NUM_SEQS"] = "1"
    (tmp_path / "pack" / "rank1.pack").unlink()
    with pytest.raises(ValueError, match="rank1.pack"):
        build_argv("saber", conf, **_kwargs(gpu="0,1"))


def _daisyrose_conf(tmp_path):
    pack = tmp_path / "pack"
    checkpoint = tmp_path / "checkpoint"
    pack.mkdir()
    for relative in ("manifest.json", "rank0.pack", "rank1.pack"):
        (pack / relative).write_text("SBRPACK1")
    checkpoint.mkdir()
    for relative in ("config.json", "tokenizer.json", "chat_template.jinja"):
        (checkpoint / relative).write_text("{}")
    return {"SABER_MODEL": "daisyrose", "MODEL_PATH": str(pack),
            "DAISY_CHECKPOINT": str(checkpoint), "CTX_SIZE": "262144",
            "MAX_NUM_SEQS": "1"}


def test_saber_daisyrose_maps_tp2_pack_checkpoint_and_loopback(tmp_path):
    conf = _daisyrose_conf(tmp_path)
    repo = tmp_path / "daisyrose-repo"
    repo.mkdir()
    binary = repo / "saber"
    binary.write_text("")
    conf["SABER_REPO"] = str(repo)
    conf["SABER_BIN"] = str(binary)
    argv, env, warns = build_argv(
        "saber", conf, **_kwargs(gpu="0,1", alias="daisyrose-27b-saber-tp2"))
    assert argv == ["/bin/x"]
    assert env["SABER_MODEL"] == "daisyrose"
    assert env["SABER_REPO"] == str(repo)
    assert env["SABER_BIN"] == str(binary)
    assert env["DAISY_PACK"] == conf["MODEL_PATH"]
    assert env["DAISY_CHECKPOINT"] == conf["DAISY_CHECKPOINT"]
    assert env["SERVED_NAME"] == "daisyrose-27b-saber-tp2"
    assert env["HIP_DEVICES"] == "0,1" and "DEVICE" not in env
    assert env["HOST"] == "127.0.0.1" and env["PORT"] == "8090"
    assert env["MAX_CTX"] == "262144" and env["MAX_SEQS"] == "1"
    assert warns == []


def test_saber_daisyrose_requires_tp2_complete_pack_and_one_request(tmp_path):
    conf = _daisyrose_conf(tmp_path)
    with pytest.raises(ValueError, match="two GPUs"):
        build_argv("saber", conf, **_kwargs(gpu="1"))
    conf["MAX_NUM_SEQS"] = "2"
    with pytest.raises(ValueError, match="one request"):
        build_argv("saber", conf, **_kwargs(gpu="0,1"))
    conf["MAX_NUM_SEQS"] = "1"
    (tmp_path / "pack" / "rank1.pack").unlink()
    with pytest.raises(ValueError, match="rank1.pack"):
        build_argv("saber", conf, **_kwargs(gpu="0,1"))


def _occamy_conf(tmp_path):
    packs = tmp_path / "packs"
    paths = {key: packs / key.lower() for key in
             ("OCCAMY_FP8", "OCCAMY_LAYERS", "OCCAMY_GLOBALS")}
    checkpoint = tmp_path / "checkpoint"
    for directory in (*paths.values(), checkpoint):
        directory.mkdir(parents=True)
    (checkpoint / "config.json").write_text("{}")
    mtp = tmp_path / "mtp.safetensors"
    mtp.write_text("MTP")
    repo = tmp_path / "repo"
    repo.mkdir()
    binary = repo / "saber"
    binary.write_text("")
    return {"SABER_MODEL": "occamy", "MODEL_PATH": str(paths["OCCAMY_FP8"]),
            "OCCAMY_LAYERS": str(paths["OCCAMY_LAYERS"]),
            "OCCAMY_GLOBALS": str(paths["OCCAMY_GLOBALS"]),
            "OCCAMY_CHECKPOINT": str(checkpoint), "MTP_MODEL": str(mtp),
            "SABER_REPO": str(repo), "SABER_BIN": str(binary),
            "SPEC_DRAFT_N_MAX": "1", "CTX_SIZE": "262144",
            "MAX_NUM_SEQS": "1", "EXTRA_ARGS": "--verbose"}


def test_saber_occamy_maps_fp8_packs_mtp_and_loopback(tmp_path):
    conf = _occamy_conf(tmp_path)
    argv, env, warns = build_argv(
        "saber", conf, **_kwargs(gpu="0,1", alias="occamy-fp8"))
    assert argv == ["/bin/x", "--verbose"]
    assert env["SABER_MODEL"] == "occamy"
    assert env["OCCAMY_FP8"] == conf["MODEL_PATH"]
    assert env["OCCAMY_MTP"] == conf["MTP_MODEL"]
    assert env["SPEC_DEPTH"] == "1" and env["MAX_REQUESTS"] == "1"
    assert env["HIP_DEVICES"] == "0,1" and env["DEVICE"] == "0"
    assert env["HOST"] == "127.0.0.1" and env["MODEL"] == "occamy-fp8"
    assert env["SABER_BIN"] == conf["SABER_BIN"]
    assert env["MAX_CTX"] == "262144"
    assert warns == []


def test_saber_occamy_requires_consecutive_cards_and_single_mtp_request(tmp_path):
    conf = _occamy_conf(tmp_path)
    with pytest.raises(ValueError, match="consecutive GPUs"):
        build_argv("saber", conf, **_kwargs(gpu="1,0"))
    conf["MAX_NUM_SEQS"] = "2"
    with pytest.raises(ValueError, match="MAX_NUM_SEQS=1"):
        build_argv("saber", conf, **_kwargs(gpu="0,1"))


def test_saber_occamy_maps_self_contained_w4a8_pack(tmp_path):
    pack = tmp_path / "occamy-1.0-mxfp4-w4a8"
    for rel in ("manifest.json", "config.json", "tokenizer.json",
                "chat_template.jinja", "rank0/dense.pack",
                "rank1/dense.pack", "shared/dense.pack"):
        p = pack / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("ok")
    repo = tmp_path / "repo"
    repo.mkdir()
    binary = repo / "saber"
    binary.write_text("")
    conf = {
        "SABER_MODEL": "occamy",
        "MODEL_PATH": str(pack),
        "SABER_REPO": str(repo),
        "SABER_BIN": str(binary),
        "CTX_SIZE": "262144",
        "MAX_NUM_SEQS": "1",
    }
    argv, env, warns = build_argv(
        "saber", conf, **_kwargs(gpu="0,1", alias="occamy-w4a8-saber-tp2"))
    assert argv == ["/bin/x"]
    assert env["SABER_MODEL"] == "occamy"
    assert env["OCCAMY_W4A8_PACK"] == str(pack)
    assert env["OCCAMY_CHECKPOINT"] == str(pack)
    assert "OCCAMY_FP8" not in env
    assert env["OCCAMY_MTP"] == ""
    assert env["MODEL"] == "occamy-w4a8-saber-tp2"
    assert env["HIP_DEVICES"] == "0,1" and env["DEVICE"] == "0"
    assert env["MAX_CTX"] == "262144"
    assert warns == []

    mtp_pack = tmp_path / "occamy-1.0-mtp-mxfp4-w4a8"
    for rel in ("manifest.json", "rank0/dense.pack",
                "rank1/dense.pack", "shared/dense.pack"):
        p = mtp_pack / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("ok")
    conf["MTP_MODEL"] = str(mtp_pack)
    conf["SPEC_DRAFT_N_MAX"] = "2"
    _, env_mtp, warns_mtp = build_argv(
        "saber", conf, **_kwargs(gpu="0,1", alias="occamy-w4a8-saber-tp2"))
    assert env_mtp["OCCAMY_MTP"] == str(mtp_pack)
    assert env_mtp["SPEC_DEPTH"] == "2"
    assert warns_mtp == []

    (mtp_pack / "shared/dense.pack").unlink()
    with pytest.raises(ValueError, match="shared/dense.pack"):
        build_argv("saber", conf, **_kwargs(gpu="0,1"))

    conf.pop("MTP_MODEL")
    (pack / "rank1/dense.pack").unlink()
    with pytest.raises(ValueError, match="rank1/dense.pack"):
        build_argv("saber", conf, **_kwargs(gpu="0,1"))


def test_saber_qwen4_maps_self_contained_w4a8_ple_and_dflash2(tmp_path):
    pack = tmp_path / "qwen4-35b-a3b-mxfp4-w4a8"
    for rel in ("manifest.json", "config.json", "tokenizer.json",
                "chat_template.jinja", "rank0/dense.pack",
                "rank1/dense.pack", "shared/dense.pack",
                "ple/ple_table.bin", "ple/ple_index.json"):
        p = pack / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("ok")
    draft = tmp_path / "qwen4-35b-a3b-dflash2"
    for rel in ("manifest.json", "dflash2.pack", "config.json"):
        p = draft / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("ok")
    repo = tmp_path / "repo"
    repo.mkdir()
    binary = repo / "saber"
    binary.write_text("")
    conf = {
        "SABER_MODEL": "qwen4",
        "MODEL_PATH": str(pack),
        "MTP_MODEL": str(draft),
        "SABER_REPO": str(repo),
        "SABER_BIN": str(binary),
        "CTX_SIZE": "262144",
        "MAX_NUM_SEQS": "1",
    }
    argv, env, warns = build_argv(
        "saber", conf, **_kwargs(gpu="0,1", alias="qwen4-35b-a3b-w4a8-saber-tp2"))
    assert argv == ["/bin/x"]
    assert env["SABER_MODEL"] == "qwen4"
    assert env["QWEN4_PACK"] == str(pack)
    assert env["QWEN4_DFLASH2_PACK"] == str(draft)
    assert env["USE_DFLASH2"] == "1"
    assert env["SERVED_NAME"] == "qwen4-35b-a3b-w4a8-saber-tp2"
    assert env["HIP_DEVICES"] == "0,1" and "DEVICE" not in env
    assert env["MAX_CTX"] == "262144" and env["MAX_REQUESTS"] == "1"
    assert warns == []

    with pytest.raises(ValueError, match="two GPUs"):
        build_argv("saber", conf, **_kwargs(gpu="0"))

    (draft / "dflash2.pack").unlink()
    with pytest.raises(ValueError, match="dflash2.pack"):
        build_argv("saber", conf, **_kwargs(gpu="0,1"))

    conf.pop("MTP_MODEL")
    _, env_nodraft, _ = build_argv("saber", conf, **_kwargs(gpu="0,1"))
    assert env_nodraft["QWEN4_DFLASH2_PACK"] == ""
    assert env_nodraft["USE_DFLASH2"] == "0"

    (pack / "ple/ple_table.bin").unlink()
    with pytest.raises(ValueError, match="ple/ple_table.bin"):
        build_argv("saber", conf, **_kwargs(gpu="0,1"))


def test_saber_qwen4_fitq_supports_tp2_and_tp1(tmp_path):
    nvme = tmp_path / "models" / "saber-models"
    pack = nvme / "models" / "fitq-qwen4" / "Qwen4-35B-A3B-FITQ"
    pack.mkdir(parents=True)
    (pack / "model.fitq").write_text("fitq")
    (pack / "config.json").write_text('{"model_type": "qwen4_moe"}')
    (pack / "tiktoken.model").write_text("tok")
    draft = nvme / "models" / "fitq-qwen4" / "Qwen4-35B-A3B-DFlash2-FITQ-t6"
    draft.mkdir(parents=True)
    (draft / "drafter.fitq").write_text("fitq")
    repo = tmp_path / "repo"
    repo.mkdir()
    binary = repo / "saber"
    binary.write_text("")
    conf = {
        "SABER_MODEL": "qwen4",
        "MODEL_PATH": str(pack),
        "MTP_MODEL": str(draft),
        "SABER_REPO": str(repo),
        "SABER_BIN": str(binary),
        "CTX_SIZE": "262144",
    }
    argv2, env2, warns2 = build_argv(
        "saber", conf, **_kwargs(gpu="0,1", alias="qwen4-35b-a3b-fitq-saber-tp2"))
    assert argv2 == ["/bin/x"]
    assert env2["SABER_MODEL"] == "qwen4"
    assert env2["PACK"] == str(pack) and env2["QWEN4_PACK"] == str(pack)
    assert env2["FN_DRAFT_PACK"] == str(draft) and env2["USE_DFLASH2"] == "1"
    assert env2["SABER_NVME"] == str(nvme)
    assert env2["TP"] == "2" and env2["HIP_DEVICES"] == "0,1" and "DEVICE" not in env2
    assert env2["SABER_ONE_PROC"] == "1"
    assert env2["MAX_CTX"] == "262144"
    assert warns2 == []

    _, env1, warns1 = build_argv(
        "saber", conf, **_kwargs(gpu="0", alias="qwen4-35b-a3b-fitq-saber-tp1"))
    assert env1["TP"] == "1" and env1["DEVICE"] == "0" and "HIP_DEVICES" not in env1
    assert "SABER_ONE_PROC" not in env1
    assert warns1 == []

    with pytest.raises(ValueError, match="one GPU.*two GPUs"):
        build_argv("saber", conf, **_kwargs(gpu="0,1,2"))


def test_saber_daisyrose_and_kolibri_accept_self_contained_packs(tmp_path):
    for model, ckpt_key, pack_key in (
        ("daisyrose", "DAISY_CHECKPOINT", "DAISY_PACK"),
        ("kolibri", "KOLIBRI_CHECKPOINT", "KOLIBRI_PACK"),
    ):
        pack = tmp_path / f"{model}-self"
        pack.mkdir()
        for rel in ("manifest.json", "rank0.pack", "rank1.pack",
                    "config.json", "tokenizer.json", "chat_template.jinja"):
            (pack / rel).write_text("ok")
        conf = {"SABER_MODEL": model, "MODEL_PATH": str(pack),
                "CTX_SIZE": "262144", "MAX_NUM_SEQS": "1"}
        _, env, warns = build_argv("saber", conf, **_kwargs(gpu="0,1"))
        assert env[pack_key] == str(pack)
        assert env[ckpt_key] == str(pack)
        assert warns == []


def test_saber_nemochonk_maps_fitq_tp2_and_validates(tmp_path):
    model = tmp_path / "nemochonk-nano-95b-fitq"
    model.mkdir()
    for rel in ("model.fitq", "tekken.json", "params.json"):
        (model / rel).write_text("{}")
    repo = tmp_path / "saber-repo"
    repo.mkdir()
    binary = repo / "nemochonk-serve"
    binary.write_text("")
    conf = {
        "SABER_MODEL": "nemochonk",
        "MODEL_PATH": str(model),
        "SABER_REPO": str(repo),
        "SABER_BIN": str(binary),
        "CTX_SIZE": "131072",
        "MAX_NUM_SEQS": "1",
    }
    argv, env, warns = build_argv(
        "saber", conf, **_kwargs(gpu="0,1", alias="nemochonk-nano-95b-fitq-saber-tp2"))
    assert argv == ["/bin/x"]
    assert env["SABER_MODEL"] == "nemochonk"
    assert env["NEMOCHONK_MODEL"] == str(model)
    assert env["SABER_REPO"] == str(repo)
    assert env["NEMOCHONK_BIN"] == str(binary)
    assert env["HIP_DEVICES"] == "0,1" and "DEVICE" not in env
    assert env["MAX_CTX"] == "131072"
    assert env["MODEL"] == "nemochonk-nano-95b-fitq-saber-tp2"
    assert warns == []

    with pytest.raises(ValueError, match="two GPUs"):
        build_argv("saber", conf, **_kwargs(gpu="0"))
    conf["MAX_NUM_SEQS"] = "2"
    with pytest.raises(ValueError, match="one request"):
        build_argv("saber", conf, **_kwargs(gpu="0,1"))
    conf["MAX_NUM_SEQS"] = "1"
    (model / "model.fitq").unlink()
    with pytest.raises(ValueError, match="model.fitq/fitq_manifest.json"):
        build_argv("saber", conf, **_kwargs(gpu="0,1"))

    # FITQ 2.0 folder + DFlash2 drafter
    (model / "fitq_manifest.json").write_text("{}")
    draft = tmp_path / "nemochonk-dflash2"
    draft.mkdir()
    (draft / "config.json").write_text("{}")
    conf["MTP_MODEL"] = str(draft)
    _, env2, warns2 = build_argv(
        "saber", conf, **_kwargs(gpu="0,1", alias="nemochonk-nano-95b-fitq2-saber-tp2"))
    assert env2["NEMOCHONK_MODEL"] == str(model)
    assert env2["NEMOCHONK_DFLASH2"] == str(draft)
    assert warns2 == []

    (draft / "config.json").unlink()
    with pytest.raises(ValueError, match="DFlash2 missing"):
        build_argv("saber", conf, **_kwargs(gpu="0,1"))
    (draft / "fitq_manifest.json").write_text("{}")
    _, env3, _ = build_argv("saber", conf, **_kwargs(gpu="0,1"))
    assert env3["NEMOCHONK_DFLASH2"] == str(draft)
