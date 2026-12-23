"""llm.call images: multimodal content blocks, vision-model routing,
image-file validation (type/size/confinement), and the actionable error when
the local vision slot is down.

All LiteLLM HTTP is mocked (httpx.AsyncClient).
"""
import asyncio
import base64

import httpx
import pytest

import tools.llm.cloud_models as M
from runtime.tool_base import ToolContext
from tools.llm.cloud_models import CallCloudLLM, resolve_model_alias


class _Resp:
    def __init__(self, payload=None, status=200, text=""):
        self._payload, self.status_code, self.text = payload, status, text

    def raise_for_status(self):
        if self.status_code >= 400:
            req = httpx.Request("POST", "http://x/v1/chat/completions")
            raise httpx.HTTPStatusError(
                "err", request=req,
                response=httpx.Response(self.status_code, text=self.text, request=req))

    def json(self):
        return self._payload


class _FakeClient:
    posts = []
    response = None
    raise_exc = None

    def __init__(self, *a, **k): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False

    async def post(self, url, json=None, headers=None):
        if type(self).raise_exc is not None:
            raise type(self).raise_exc
        type(self).posts.append({"url": url, "json": json, "headers": headers})
        return type(self).response


@pytest.fixture
def fake_http(monkeypatch):
    _FakeClient.posts = []
    _FakeClient.raise_exc = None
    _FakeClient.response = _Resp({
        "choices": [{"message": {"content": "A red barn in a field."}}],
        "usage": {"prompt_tokens": 500, "completion_tokens": 12},
    })
    monkeypatch.setattr(M.httpx, "AsyncClient", _FakeClient)
    return _FakeClient


def _run(args, ctx):
    return asyncio.run(CallCloudLLM().execute(args, ctx))


def _ctx(tmp_path, config=None):
    return ToolContext(request_id="t", config=config or {}, budget=None,
                       work_root=tmp_path)


def test_images_build_multimodal_content_blocks(fake_http, tmp_path):
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 32)
    r = _run({"task": "What is in this image?", "images": ["shot.png"]},
             _ctx(tmp_path))
    assert r.status == "ok" and r.result == "A red barn in a field."
    body = fake_http.posts[0]["json"]
    # no explicit model + images → the local vision slot
    assert body["model"] == "local-vision"
    content = body["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "What is in this image?"}
    assert content[1]["type"] == "image_url"
    url = content[1]["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == img.read_bytes()


def test_data_url_entries_pass_through(fake_http, tmp_path):
    du = "data:image/webp;base64," + base64.b64encode(b"RIFF....").decode()
    r = _run({"task": "describe", "images": [du]}, _ctx(tmp_path))
    assert r.status == "ok"
    content = fake_http.posts[0]["json"]["messages"][0]["content"]
    assert content[1]["image_url"]["url"] == du


def test_explicit_model_with_images_is_allowed(fake_http, tmp_path):
    (tmp_path / "a.jpg").write_bytes(b"\xff\xd8\xff" + b"y" * 16)
    r = _run({"model": "gemini", "task": "describe", "images": ["a.jpg"]},
             _ctx(tmp_path))
    assert r.status == "ok"
    body = fake_http.posts[0]["json"]
    assert body["model"] == "gemini-pro"          # explicit model wins
    assert body["messages"][0]["content"][1]["image_url"]["url"] \
        .startswith("data:image/jpeg;base64,")


def test_vision_model_config_override(fake_http, tmp_path):
    (tmp_path / "a.png").write_bytes(b"\x89PNG" + b"z" * 8)
    cfg = {"tools": {"llm": {"vision_model": "local-specialist"}}}
    r = _run({"task": "describe", "images": ["a.png"]}, _ctx(tmp_path, cfg))
    assert r.status == "ok"
    assert fake_http.posts[0]["json"]["model"] == "local-specialist"


def test_text_call_still_requires_model(fake_http, tmp_path):
    r = _run({"task": "hello"}, _ctx(tmp_path))
    assert r.status == "error" and "model is required" in r.error
    assert fake_http.posts == []


def test_oversized_image_refused(fake_http, tmp_path):
    big = tmp_path / "big.png"
    big.write_bytes(b"\x89PNG" + b"0" * (10 * 1024 * 1024 + 1))
    r = _run({"task": "describe", "images": ["big.png"]}, _ctx(tmp_path))
    assert r.status == "error"
    assert "too large" in r.error and "10MB" in r.error
    assert fake_http.posts == []


def test_missing_and_unsupported_and_outside_images(fake_http, tmp_path):
    (tmp_path / "notes.txt").write_text("not an image")
    r = _run({"task": "x", "images": ["ghost.png"]}, _ctx(tmp_path))
    assert r.status == "error" and "no such file" in r.error
    r = _run({"task": "x", "images": ["notes.txt"]}, _ctx(tmp_path))
    assert r.status == "error" and "unsupported image type" in r.error
    r = _run({"task": "x", "images": ["/etc/hostname"]}, _ctx(tmp_path))
    assert r.status == "error" and "outside your workspace" in r.error
    assert fake_http.posts == []


def test_vision_endpoint_down_gives_actionable_error(fake_http, tmp_path):
    (tmp_path / "a.png").write_bytes(b"\x89PNG" + b"z" * 8)
    _FakeClient.raise_exc = httpx.ConnectError("Connection refused")
    r = _run({"task": "describe", "images": ["a.png"]}, _ctx(tmp_path))
    assert r.status == "error"
    assert "vision slot" in r.error and "Admin" in r.error
    assert "ConnectError" in r.error                # underlying error kept
    # the same failure on a non-vision target keeps the plain error
    r = _run({"model": "gemini", "task": "describe", "images": ["a.png"]},
             _ctx(tmp_path))
    assert r.status == "error" and "vision slot" not in r.error


def test_vision_endpoint_404_gives_actionable_error(fake_http, tmp_path):
    (tmp_path / "a.png").write_bytes(b"\x89PNG" + b"z" * 8)
    _FakeClient.response = _Resp(status=404, text="model not found")
    r = _run({"task": "describe", "images": ["a.png"]}, _ctx(tmp_path))
    assert r.status == "error"
    assert "vision slot" in r.error and "HTTP 404" in r.error


def test_local_vision_alias_resolution():
    assert resolve_model_alias("local-vision") == "local-vision"
    assert resolve_model_alias("LOCAL_VISION") == "local-vision"
    enum = CallCloudLLM().parameters["properties"]["model"]["enum"]
    assert "local-vision" in enum


def test_vision_timeout_says_slow_not_down(fake_http, tmp_path):
    # A ReadTimeout means the slot is RUNNING but slow (reasoning vision
    # model on a dense image) — telling the agent "slot not running" sends
    # it into serve.status probing and a wrong refusal (gaia-9318445f).
    (tmp_path / "a.png").write_bytes(b"\x89PNG" + b"z" * 8)
    _FakeClient.raise_exc = httpx.ReadTimeout("timed out")
    r = _run({"task": "describe", "images": ["a.png"]}, _ctx(tmp_path))
    assert r.status == "error"
    assert "timed out" in r.error and "IS running" in r.error
    assert "not running" not in r.error


def test_timeout_budgets_and_config_override(fake_http, tmp_path):
    (tmp_path / "a.png").write_bytes(b"\x89PNG" + b"z" * 8)
    seen = []

    class _Cap(_FakeClient):
        def __init__(self, *a, **k):
            seen.append(k.get("timeout"))

    M.httpx.AsyncClient = _Cap
    try:
        _run({"model": "gemini", "task": "hi"}, _ctx(tmp_path))
        _run({"task": "describe", "images": ["a.png"]}, _ctx(tmp_path))
        assert seen == [120, 600]
        seen.clear()
        cfg = {"tools": {"llm": {"timeout_s": 30, "vision_timeout_s": 900}}}
        _run({"model": "gemini", "task": "hi"}, _ctx(tmp_path, cfg))
        _run({"task": "describe", "images": ["a.png"]}, _ctx(tmp_path, cfg))
        assert seen == [30, 900]
    finally:
        M.httpx.AsyncClient = _FakeClient


def _empty_vision_slot_cfg(**extra_models):
    return {
        "models": {
            "slots": {"brain": "brain-qwen4", "vision": "", "specialist": ""},
            "presets": {
                "brain-qwen4": {
                    "alias": "local-orchestrator", "port": 8090,
                    "caps": {"vision": False}, "strengths": ["reasoning"],
                },
                "vision-ocr": {
                    "alias": "local-vision", "port": 8098,
                    "caps": {"vision": True}, "strengths": ["ocr"],
                },
                "vision-venus": {
                    "alias": "local-vision", "port": 8098,
                    "caps": {"vision": True}, "strengths": ["vision"],
                },
                "vision-pixtral": {
                    "alias": "local-vision", "port": 8098,
                    "caps": {"vision": True}, "strengths": ["vision"],
                },
            },
            **extra_models,
        },
        "tools": {"llm": {"vision_swap_wait_s": 0.1}},
    }


def test_vision_on_demand_reuses_live_preset_when_slot_empty(
        fake_http, monkeypatch, tmp_path):
    from tools.model import catalog as cat
    (tmp_path / "board.png").write_bytes(b"\x89PNG" + b"x" * 16)
    swap_calls = []

    async def fake_live(cfg, name):
        if name == "vision-venus":
            return {"preset": name, "serving": "venus", "alias": "local-vision"}
        return None

    async def fail_use(self, args, ctx):
        swap_calls.append(args)
        raise AssertionError("should not swap when a vision preset is live")

    monkeypatch.setattr(cat, "live_preset", fake_live)
    monkeypatch.setattr(cat.ModelUse, "execute", fail_use)
    r = _run({"task": "read board", "images": ["board.png"]},
             _ctx(tmp_path, _empty_vision_slot_cfg()))
    assert r.status == "ok"
    assert swap_calls == []
    assert fake_http.posts[0]["json"]["model"] == "local-preset-vision-venus"


def test_vision_on_demand_swaps_in_and_restores_evicted_brain(
        fake_http, monkeypatch, tmp_path):
    from runtime.tool_base import ToolResult
    from tools.model import catalog as cat
    (tmp_path / "sheet.png").write_bytes(b"\x89PNG" + b"x" * 16)
    live: set[str] = set()
    use_calls: list[tuple[dict, bool]] = []
    restored: list[list[dict]] = []

    async def fake_live(cfg, name):
        if name in live:
            return {"preset": name, "serving": name, "alias": "local-vision"}
        return None

    async def fake_use(self, args, ctx):
        use_calls.append((dict(args), bool(getattr(ctx, "_allow_brain_evict", False))))
        live.add(args["preset"])
        return ToolResult(
            status="ok",
            result={"status": "started",
                    "evicted": [{"kind": "slot", "slot": "brain",
                                 "preset": "brain-qwen4"}]},
        )

    async def fake_restore(ctx, records):
        restored.append(list(records))
        return ["restored brain-qwen4 on slot 'brain'"]

    monkeypatch.setattr(cat, "live_preset", fake_live)
    monkeypatch.setattr(cat.ModelUse, "execute", fake_use)
    monkeypatch.setattr(cat, "restore_evicted", fake_restore)

    # First call succeeds and restores the evicted brain.
    r = _run({"task": "read fractions", "images": ["sheet.png"]},
             _ctx(tmp_path, _empty_vision_slot_cfg()))
    assert r.status == "ok"
    assert use_calls == [({"preset": "vision-venus", "swap": True,
                           "include_brain": True}, True)]
    assert fake_http.posts[0]["json"]["model"] == "local-preset-vision-venus"
    assert len(restored) == 1 and restored[0][0]["preset"] == "brain-qwen4"

    # Even if the HTTP call errors, the evicted brain is still restored.
    live.clear()
    _FakeClient.raise_exc = httpx.ReadTimeout("slow")
    r2 = _run({"model": "local-vision", "task": "read", "images": ["sheet.png"]},
              _ctx(tmp_path, _empty_vision_slot_cfg()))
    assert r2.status == "error" and "timed out" in r2.error
    assert len(restored) == 2


def test_vision_on_demand_falls_through_failed_swap_to_next_candidate(
        fake_http, monkeypatch, tmp_path):
    from runtime.tool_base import ToolResult
    from tools.model import catalog as cat
    (tmp_path / "img.png").write_bytes(b"\x89PNG" + b"x" * 16)
    live: set[str] = set()
    attempted: list[str] = []
    restored: list[list[dict]] = []

    async def fake_live(cfg, name):
        return {"preset": name} if name in live else None

    async def fake_use(self, args, ctx):
        name = args["preset"]
        attempted.append(name)
        if name == "vision-venus":
            return ToolResult(
                status="error", error="OOM",
                result={"evicted": [{"kind": "slot", "slot": "brain",
                                     "preset": "brain-qwen4"}]},
            )
        live.add(name)
        return ToolResult(status="ok", result={"status": "started", "evicted": []})

    async def fake_restore(ctx, records):
        restored.append(list(records))
        return ["restored brain-qwen4"]

    monkeypatch.setattr(cat, "live_preset", fake_live)
    monkeypatch.setattr(cat.ModelUse, "execute", fake_use)
    monkeypatch.setattr(cat, "restore_evicted", fake_restore)

    r = _run({"task": "describe", "images": ["img.png"]},
             _ctx(tmp_path, _empty_vision_slot_cfg()))
    assert r.status == "ok"
    assert attempted == ["vision-venus", "vision-pixtral"]
    assert fake_http.posts[0]["json"]["model"] == "local-preset-vision-pixtral"
    assert len(restored) == 1


def test_vision_on_demand_respects_allowed_presets_and_non_admin_guard(
        fake_http, monkeypatch, tmp_path):
    from tools.model import catalog as cat
    (tmp_path / "img.png").write_bytes(b"\x89PNG" + b"x" * 16)

    async def fake_live(cfg, name):
        return None

    monkeypatch.setattr(cat, "live_preset", fake_live)

    # allowed_presets restricted to text-only brain -> clear refusal, no HTTP.
    cfg_restricted = _empty_vision_slot_cfg(allowed_presets=["brain-qwen4"])
    r = _run({"task": "describe", "images": ["img.png"]},
             _ctx(tmp_path, cfg_restricted))
    assert r.status == "error" and "allowed_presets" in r.error
    assert fake_http.posts == []

    # Non-admin user cannot trigger a GPU swap on a shared host.
    ctx_non_admin = ToolContext(
        request_id="t", config=_empty_vision_slot_cfg(), budget=None,
        work_root=tmp_path, owner="alice", is_admin=False,
    )
    r2 = _run({"task": "describe", "images": ["img.png"]}, ctx_non_admin)
    assert r2.status == "error" and "admin-only" in r2.error
    assert fake_http.posts == []


def test_vision_model_falls_back_from_text_only_slot_to_catalog_vision():
    cfg = _empty_vision_slot_cfg()
    cfg["tools"]["llm"]["vision_model"] = "local-specialist"
    assert M._vision_model(cfg) == "local-vision"


def test_vision_strength_routes_to_matching_specialist_and_uses_temp_zero(
        fake_http, monkeypatch, tmp_path):
    """Cleaned vision strengths route to exact specialists:
    general 'vision' -> Flash-Next, 'screenshot-vision' -> UI-Venus,
    'ocr-vision' -> Granite, 'photo-vision' -> Pixtral, and multimodal
    calls use temperature=0.0 (deterministic reads)."""
    from runtime.tool_base import ToolResult
    from tools.model import catalog as cat
    (tmp_path / "img.png").write_bytes(b"\x89PNG" + b"x" * 16)

    cfg = {
        "models": {
            "slots": {"brain": "brain-qwen4", "vision": "", "specialist": ""},
            "presets": {
                "vision-venus": {
                    "alias": "local-vision", "port": 8098,
                    "caps": {"vision": True},
                    "strengths": ["screenshot-vision", "visual-web"],
                },
                "flashnext": {
                    "alias": "local-specialist", "port": 8080,
                    "caps": {"vision": True},
                    "strengths": ["allround", "coding", "vision"],
                },
                "vision-pixtral": {
                    "alias": "local-vision", "port": 8098,
                    "caps": {"vision": True},
                    "strengths": ["photo-vision"],
                },
                "vision-granite": {
                    "alias": "local-vision", "port": 8098,
                    "caps": {"vision": True},
                    "strengths": ["ocr-vision", "ocr"],
                },
            },
        },
        "tools": {"llm": {"vision_swap_wait_s": 0.1}},
    }

    assert M._vision_candidates(cfg)[0] == "flashnext"
    assert M._vision_candidates(cfg, strength="screenshot-vision")[0] == "vision-venus"
    assert M._vision_candidates(cfg, strength="ocr-vision")[0] == "vision-granite"
    assert M._vision_candidates(cfg, strength="photo-vision")[0] == "vision-pixtral"
    # Unknown/missing specialist tag falls back to general 'vision' first.
    assert M._vision_candidates(cfg, strength="medical-vision")[0] == "flashnext"

    # Even if flashnext is already live, explicit strength='ocr-vision' swaps
    # in vision-granite instead of hijacking the call with the lower-priority
    # live general model.
    live: set[str] = {"flashnext"}
    swapped: list[str] = []

    async def fake_live(c, name):
        return {"preset": name} if name in live else None

    async def fake_use(self, args, ctx):
        swapped.append(args["preset"])
        live.add(args["preset"])
        return ToolResult(status="ok", result={"status": "started", "evicted": []})

    monkeypatch.setattr(cat, "live_preset", fake_live)
    monkeypatch.setattr(cat.ModelUse, "execute", fake_use)

    # 1. Default (general vision): flashnext is already live -> zero swap!
    r_gen = _run({"task": "describe", "images": ["img.png"]}, _ctx(tmp_path, cfg))
    assert r_gen.status == "ok"
    assert swapped == []
    assert fake_http.posts[-1]["json"]["model"] == "local-preset-flashnext"
    assert fake_http.posts[-1]["json"]["temperature"] == 0.0

    # 2. Explicit strength='ocr-vision': swaps in vision-granite!
    r_ocr = _run({"task": "ocr", "images": ["img.png"], "strength": "ocr-vision"},
                 _ctx(tmp_path, cfg))
    assert r_ocr.status == "ok"
    assert swapped == ["vision-granite"]
    assert fake_http.posts[-1]["json"]["model"] == "local-preset-vision-granite"

    # 3. Text-only call keeps temperature=0.3.
    r_txt = _run({"model": "gemini", "task": "hello"}, _ctx(tmp_path, cfg))
    assert r_txt.status == "ok"
    assert fake_http.posts[-1]["json"]["temperature"] == 0.3


def test_local_image_worker_uses_visual_module_and_honors_overrides(fake_http, monkeypatch, tmp_path):
    from runtime import paths, worker_prompt

    monkeypatch.setattr(paths, "CUSTOM_DIR", tmp_path / "custom")
    (tmp_path / "shot.png").write_bytes(b"\x89PNG" + b"x" * 16)
    cfg = {"agent": {"worker_prompt": True}}

    def first(**kwargs):
        result = _run({"task": "Read", "images": ["shot.png"], **kwargs}, _ctx(tmp_path, cfg))
        assert result.status == "ok"
        return fake_http.posts[-1]["json"]["messages"][0]

    assert first()["content"].startswith("# Vision specialist")
    assert first(strength="coding") == first()
    for tag in ("ocr", "ocr-vision", "screenshot-vision", "visual-web", "photo-vision"):
        assert first(strength=tag) == {"role": "system", "content": worker_prompt.shipped_path(tag).read_text()}
    worker_prompt.save_overlay("ocr", "Preserve columns.")
    assert first(strength="ocr")["content"] == "Preserve columns."
    pin = tmp_path / "pin.md"
    pin.write_text("Pin.")
    cfg["agent"]["worker_prompts"] = {"ocr": str(pin)}
    assert first(strength="ocr")["content"] == "Pin."
    assert first(strength="ocr", system="Specific.")["content"] == "Specific."
    cfg["agent"]["worker_prompt"] = False
    assert first(strength="ocr")["role"] == "user"
