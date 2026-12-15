"""web.extract: builds an isolated extraction sub-agent with the right tools and
a prompt that carries url/describe/schema, and surfaces the saved file + report."""
import asyncio

from tools.web.extract import WebExtract


class _Ctx:
    def __init__(self, status="ok"):
        self.config = {}; self.calls = []; self._status = status
    async def spawn(self, task, *, tools=None, model=None, name=None, budget=None,
                    share_private=None, verify=None):
        self.calls.append({"name": name, "tools": tools, "task": task, "budget": budget})
        return {"status": self._status, "answer": "saved extracted.json — 12 records",
                "files_changed": ["extracted.json"], "run_id": "r1"}


def _run(ctx, args): return asyncio.run(WebExtract().execute(args, ctx))


def test_requires_url_and_describe():
    assert _run(_Ctx(), {"url": "", "describe": "x"}).status == "error"
    assert _run(_Ctx(), {"url": "http://x", "describe": ""}).status == "error"


def test_spawns_extractor_with_web_and_fs_tools():
    ctx = _Ctx()
    r = _run(ctx, {"url": "https://ex.com/pricing", "describe": "pricing tiers"})
    c = ctx.calls[0]
    assert c["name"] == "extractor"
    for t in ["web.fetch", "browser.screenshot", "code.run", "fs.write"]:
        assert t in c["tools"], t
    assert "https://ex.com/pricing" in c["task"] and "pricing tiers" in c["task"]
    assert r.status == "ok" and r.result["saved_to"] == "extracted.json"
    assert r.result["files_changed"] == ["extracted.json"]


def test_schema_and_output_flow_into_prompt():
    ctx = _Ctx()
    _run(ctx, {"url": "http://x", "describe": "jobs", "schema": "[{title, company}]", "output": "jobs.json"})
    task = ctx.calls[0]["task"]
    assert "[{title, company}]" in task and "jobs.json" in task


def test_render_flag_forces_headless():
    ctx = _Ctx()
    _run(ctx, {"url": "http://x", "describe": "d", "render": True})
    assert "headless browser" in ctx.calls[0]["task"]
    ctx2 = _Ctx()
    _run(ctx2, {"url": "http://x", "describe": "d"})
    assert "retry with js=true" in ctx2.calls[0]["task"]        # auto by default


def test_no_invent_guard_in_prompt():
    ctx = _Ctx()
    _run(ctx, {"url": "http://x", "describe": "d"})
    assert "do NOT invent" in ctx.calls[0]["task"]


def test_sub_agent_failure_surfaces_error():
    r = _run(_Ctx(status="budget_exceeded"), {"url": "http://x", "describe": "d"})
    assert r.status == "error"


def test_max_pages_delegates_to_the_crawl_lane():
    """max_pages>1 (or a page_url template) makes web.extract the crawl it
    absorbed — same spawn contract, crawler name, budget backstop."""
    ctx = _Ctx()
    r = _run(ctx, {"url": "https://ex.com/jobs", "describe": "jobs",
                   "max_pages": 3})
    c = ctx.calls[0]
    assert c["name"] == "crawler"
    assert "MAX PAGES: 3" in c["task"]
    assert r.status == "ok" and r.result["saved_to"] == "crawled.json"


def test_page_url_alone_also_crawls():
    ctx = _Ctx()
    _run(ctx, {"url": "https://ex.com/jobs", "describe": "jobs",
               "page_url": "https://ex.com/jobs?page={page}"})
    c = ctx.calls[0]
    assert c["name"] == "crawler"
    assert "https://ex.com/jobs?page={page}" in c["task"]


def test_crawl_lane_budget_clamping_pagination_and_status():
    # Budget caps pages and clamps max_pages to 100
    ctx = _Ctx()
    _run(ctx, {"url": "http://x", "describe": "d", "max_pages": 5})
    assert ctx.calls[0]["budget"] == {"max_iterations": 5 * 4 + 8}
    assert "next" in ctx.calls[0]["task"].lower() and "same site" in ctx.calls[0]["task"].lower()

    ctx_hi = _Ctx()
    _run(ctx_hi, {"url": "http://x", "describe": "d", "max_pages": 9999})
    assert ctx_hi.calls[0]["budget"]["max_iterations"] == 100 * 4 + 8

    ctx_tpl = _Ctx()
    _run(ctx_tpl, {"url": "http://x", "describe": "jobs",
                   "page_url": "http://x/jobs?page={page}",
                   "start_page": 2, "max_pages": 3, "output": "out.json"})
    task = ctx_tpl.calls[0]["task"]
    assert "http://x/jobs?page={page}" in task and "from 2 to 4" in task
    assert "APPEND to `out.json`" in task and "in the FILE" in task and "NEVER invent" in task

    # budget_exceeded returns ok+hit_budget in crawl lane; real error surfaces
    r_b = _run(_Ctx(status="budget_exceeded"),
               {"url": "http://x", "describe": "d", "max_pages": 3})
    assert r_b.status == "ok" and r_b.result["hit_budget"] is True
    r_e = _run(_Ctx(status="error"),
               {"url": "http://x", "describe": "d", "max_pages": 3})
    assert r_e.status == "error"


def test_legacy_web_crawl_alias_still_delegates():
    from tools.web.crawl import WebCrawl
    ctx = _Ctx()
    r = asyncio.run(WebCrawl().execute(
        {"url": "http://x", "describe": "d", "max_pages": 2}, ctx))
    assert r.status == "ok" and ctx.calls[0]["name"] == "crawler"


# ---- video-platform tarpit guard ------------------------------------------

def test_video_host_matching_and_extract_fast_refusal():
    from runtime.tool_base import ToolContext
    from tools.web.search_fetch import video_host

    for host, want in (
        ("youtube.com", "youtube.com"),
        ("www.youtube.com", "youtube.com"),
        ("m.youtube.com", "youtube.com"),
        ("youtu.be", "youtu.be"),
        ("music.youtube.com", "youtube.com"),
        ("wikipedia.org", None),
        ("", None),
        ("notyoutube.com", None),
    ):
        assert video_host(host) == want

    def _boom_spawn(*a, **k):
        raise AssertionError("spawn must not be called for video hosts")

    ctx = ToolContext(request_id="t", config={}, budget=None)
    ctx.spawn = _boom_spawn
    r = asyncio.run(WebExtract().execute(
        {"url": "https://www.youtube.com/watch?v=L1vXCYZAYYM",
         "describe": "the transcript"}, ctx))
    assert r.status == "error" and "video platform" in r.error and "web.fetch" in r.error


def test_render_video_host_wait_until_downgrade_and_override(monkeypatch):
    import tools.web.render as render_mod
    from runtime.tool_base import ToolContext
    from tools.web.render import WebRender

    async def _no_ssrf(*a, **k):
        return None

    seen = {}

    async def _fake_render(bcfg, url, wait_until=None, nav_timeout_ms=None,
                           wait_selector=None, wait_ms=None):
        seen["wait_until"] = wait_until
        return "<html><body>player</body></html>", "t"

    monkeypatch.setattr(render_mod, "ssrf_refusal", _no_ssrf)
    monkeypatch.setattr(render_mod.session, "render_html", _fake_render)
    ctx = ToolContext(request_id="t", config={"tools": {"web": {}}}, budget=None)

    r1 = asyncio.run(WebRender().execute(
        {"url": "https://youtu.be/L1vXCYZAYYM"}, ctx))
    assert r1.status == "ok" and seen["wait_until"] == "domcontentloaded"
    assert "video platform" in r1.result["note"]

    r2 = asyncio.run(WebRender().execute(
        {"url": "https://youtu.be/L1vXCYZAYYM", "wait_until": "load"}, ctx))
    assert r2.status == "ok" and seen["wait_until"] == "load"
