"""h5i plugin: browser.browse argv building, config, and error paths.

No real h5i binary runs — _run_h5i is the subprocess seam (monkeypatched),
missing-binary is simulated via shutil.which returning None.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from conftest import run

from runtime.tool_base import ToolContext

_REPO = Path(__file__).resolve().parent.parent


def _load(mod_name, path):
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


h5 = _load("h5i_browse_under_test",
           _REPO / "plugins" / "h5i" / "tools" / "h5i" / "browse.py")

CFG = {"plugins": {"h5i": {"binary": "/fake/h5i", "timeout_s": 42,
                           "allow": ["docs.rs"], "identity": "privacy"}}}


@pytest.fixture(autouse=True)
def _select_legacy(monkeypatch):
    monkeypatch.delenv("JAYNET_BROWSER_BIN", raising=False)


def _ctx(cfg=CFG):
    return ToolContext(request_id="req-abcdef012345", config=cfg, budget=None)


def _exe(args, cfg=CFG):
    return run(h5.BrowserBrowse().execute(args, _ctx(cfg)))


class _FakeH5i:
    """Records argv, replays a queued (stdout, error) outcome."""

    def __init__(self, monkeypatch, out="PAGE TEXT", err=None):
        self.calls = []
        async def fake(binary, argv, timeout):
            self.calls.append((binary, argv, timeout))
            return out, err
        monkeypatch.setattr(h5, "_run_h5i", fake)


# ---- binary resolution ------------------------------------------------------

def test_missing_binary_is_clean_error(monkeypatch):
    monkeypatch.setattr(h5.shutil, "which", lambda _name: None)
    monkeypatch.setattr(h5, "_user_local_bin", lambda: None)
    r = _exe({"action": "status"}, cfg={"plugins": {"h5i": {}}})
    assert r.status == "error"
    assert "h5i binary not found" in r.error
    assert "JAYNET_BROWSER_BIN" in r.error


def test_user_local_bin_fallback(monkeypatch):
    """PATH misses but the no-sudo ~/.local/bin install exists → used."""
    fake = _FakeH5i(monkeypatch)
    monkeypatch.setattr(h5.shutil, "which", lambda _name: None)
    monkeypatch.setattr(h5, "_user_local_bin", lambda: "/home/u/.local/bin/h5i")
    r = _exe({"action": "status"}, cfg={"plugins": {"h5i": {}}})
    assert r.status == "ok"
    assert fake.calls[0][0] == "/home/u/.local/bin/h5i"


def test_configured_binary_and_timeout_used(monkeypatch):
    fake = _FakeH5i(monkeypatch)
    r = _exe({"action": "status"})
    assert r.status == "ok"
    binary, _argv, timeout = fake.calls[0]
    assert binary == "/fake/h5i" and timeout == 42


# ---- argv building ----------------------------------------------------------

def test_open_merges_allow_dedups_and_blocks_loopback_by_default(monkeypatch):
    fake = _FakeH5i(monkeypatch)
    r = _exe({"action": "open", "url": "https://docs.rs/x",
              "allow": ["docs.rs"], "new": True})
    assert r.status == "ok"
    argv = fake.calls[0][1]
    assert argv[:2] == ["browser", "open"]
    assert argv[-2:] == ["--", "https://docs.rs/x"]  # positional behind --
    assert argv.count("--allow") == 1                    # config + call, deduped
    assert "docs.rs" in argv
    assert "--new" in argv and "--no-loopback" in argv
    assert "--identity" not in argv                     # removed in h5i 0.5.2
    assert r.result["session"] == "jaynet-req-abcd"      # per-run default


def test_open_loopback_requires_explicit_opt_in(monkeypatch):
    fake = _FakeH5i(monkeypatch)
    cfg = {"plugins": {"h5i": {"binary": "/fake/h5i", "allow_loopback": True}}}
    r = _exe({"action": "open", "url": "https://example.com"}, cfg=cfg)
    assert r.status == "ok"
    assert "--no-loopback" not in fake.calls[0][1]


def test_open_allow_widening_refused(monkeypatch):
    """Audit 2026-10-06 #11: the per-call allow may only NARROW the
    operator's plugins.h5i.allow — a widened session keeps its policy for
    every later verb. CFG allows docs.rs; crates.io must be refused
    BEFORE the binary runs."""
    fake = _FakeH5i(monkeypatch)
    r = _exe({"action": "open", "url": "https://docs.rs/x",
              "allow": ["crates.io"]})
    assert r.status == "error" and "widening refused" in r.error
    assert "plugins.h5i.allow" in r.error
    assert fake.calls == []


def test_open_allow_passthrough_without_operator_list(monkeypatch):
    """No operator policy → per-call allow passes (h5i's own default
    governs; there is nothing configured to widen against)."""
    fake = _FakeH5i(monkeypatch)
    cfg = {"plugins": {"h5i": {"binary": "/fake/h5i"}}}
    r = _exe({"action": "open", "url": "https://example.com",
              "allow": ["example.com"]}, cfg=cfg)
    assert r.status == "ok"
    assert "--allow" in fake.calls[0][1]


def test_browse_is_private():
    """requests/audit/screenshot expose captured Authorization/cookies —
    same rationale as the recon/websec tools (audit 2026-10-06 #11)."""
    assert h5.BrowserBrowse.private is True


def test_open_read_ssrf_guard(monkeypatch):
    """Same policy as the core web.* tools: loopback/link-local/metadata
    endpoints and non-http(s) schemes are refused BEFORE h5i runs."""
    fake = _FakeH5i(monkeypatch)
    for url in ("http://127.0.0.1/", "http://localhost/x",
                "http://169.254.169.254/latest", "file:///etc/passwd"):
        r = _exe({"action": "read", "url": url})
        assert r.status == "error" and "refus" in r.error, url
    r = _exe({"action": "open", "url": "http://127.0.0.1:8888/"})
    assert r.status == "error" and "refus" in r.error
    assert fake.calls == []                       # never spawned
    # A public URL (resolvable or not — unresolvable passes by design) runs.
    r = _exe({"action": "read", "url": "https://example.com"})
    assert r.status == "ok" and fake.calls


def test_default_session_is_per_run_and_overridable(monkeypatch):
    fake = _FakeH5i(monkeypatch)
    _exe({"action": "snapshot"})
    assert "jaynet-req-abcd" in fake.calls[0][1]
    _exe({"action": "snapshot", "session": "auth"})
    assert "auth" in fake.calls[1][1]


def test_snapshot_delta_and_read(monkeypatch):
    fake = _FakeH5i(monkeypatch)
    _exe({"action": "snapshot", "delta": True})
    assert "--delta" in fake.calls[0][1]
    _exe({"action": "read", "url": "https://example.com"})
    argv = fake.calls[1][1]
    assert argv[:4] == ["browser", "snapshot", "--session", "jaynet-req-abcd"]
    assert "--no-loopback" in argv and "--allow" in argv
    assert argv[-2:] == ["--url", "https://example.com"]
    assert fake.calls[2][1] == ["browser", "close", "--session", "jaynet-req-abcd"]


def test_interaction_actions(monkeypatch):
    fake = _FakeH5i(monkeypatch)
    _exe({"action": "click", "ref": "@e3"})
    assert fake.calls[0][1][-2:] == ["--", "@e3"]
    _exe({"action": "type", "ref": "@e5", "text": "serde"})
    assert fake.calls[1][1][-3:] == ["--", "@e5", "serde"]
    _exe({"action": "extract", "spec": '{"titles": ["h2"]}'})
    argv = fake.calls[2][1]
    assert argv[:2] == ["browser", "eval"]
    assert "JSON.parse" in argv[-1] and "h2" in argv[-1]


def test_extract_rejects_invalid_or_javascript_specs(monkeypatch):
    fake = _FakeH5i(monkeypatch)
    for spec in ("not-json", "[]", '{"x": "h2"}',
                 '{"x": ["h2;alert(1)"]}', '{"x": ["h2"]};alert(1)'):
        r = _exe({"action": "extract", "spec": spec})
        if spec == '{"x": ["h2;alert(1)"]}':
            assert r.status == "ok"  # inert selector text, never evaluated as JS
            assert "JSON.parse" in fake.calls[-1][1][-1]
        else:
            assert r.status == "error"
    assert len(fake.calls) == 1


def test_missing_args_are_clean_errors(monkeypatch):
    _FakeH5i(monkeypatch)
    for args in ({"action": "open"}, {"action": "read"}, {"action": "click"},
                 {"action": "type", "text": "x"}, {"action": "extract"}):
        r = _exe(args)
        assert r.status == "error", args
        assert "missing argument" in r.error


# ---- subprocess outcomes ----------------------------------------------------

def test_h5i_failure_propagates_as_error(monkeypatch):
    _FakeH5i(monkeypatch, out=None, err="session exploded")
    r = _exe({"action": "snapshot"})
    assert r.status == "error" and "session exploded" in r.error


def test_output_passthrough(monkeypatch):
    _FakeH5i(monkeypatch, out="# heading\nbody")
    r = _exe({"action": "markdown"})
    assert r.status == "ok"
    assert r.result["output"] == "# heading\nbody"
    assert r.result["action"] == "markdown"


async def _real_run(binary, argv, timeout):
    return await h5._run_h5i(binary, argv, timeout)


def test_run_h5i_timeout_and_nonzero(monkeypatch, tmp_path):
    """The REAL seam: timeout kills the process, non-zero returns stderr."""
    slow = tmp_path / "slow.sh"
    slow.write_text("#!/bin/sh\nsleep 30\n")
    slow.chmod(0o755)
    out, err = run(_real_run(str(slow), [], 1))
    assert out is None and "timed out" in err

    bad = tmp_path / "bad.sh"
    bad.write_text("#!/bin/sh\necho boom >&2\nexit 3\n")
    bad.chmod(0o755)
    out, err = run(_real_run(str(bad), [], 5))
    assert out is None and "boom" in err


def test_run_h5i_caps_output(tmp_path):
    big = tmp_path / "big.sh"
    big.write_text("#!/bin/sh\nhead -c 40000 /dev/zero | tr '\\0' 'x'\n")
    big.chmod(0o755)
    out, err = run(_real_run(str(big), [], 5))
    assert err is None
    assert len(out) < h5._OUT_CAP + 200
    assert "output capped" in out


# ---- h5i 0.5 actions (red-team browser) -------------------------------------

def test_open_capture_is_inherent_in_h5i_0_5(monkeypatch):
    fake = _FakeH5i(monkeypatch)
    r = _exe({"action": "open", "url": "https://docs.rs/x", "capture": True})
    assert r.status == "ok"
    assert "--capture" not in fake.calls[0][1]


def test_submit_scroll_waitfor(monkeypatch):
    fake = _FakeH5i(monkeypatch)
    _exe({"action": "submit", "ref": "@e7"})
    assert fake.calls[0][1][:2] == ["browser", "click"]
    assert fake.calls[0][1][-2:] == ["--", "@e7"]
    _exe({"action": "submit"})                       # ref optional
    assert fake.calls[1][1][:3] == ["browser", "press", "Enter"]
    _exe({"action": "scroll", "by": -2})
    assert fake.calls[2][1][:3] == ["browser", "scroll", "-2"]
    _exe({"action": "waitfor", "selector": "#results"})
    assert fake.calls[3][1][:3] == ["browser", "wait-for", "--selector"]
    _exe({"action": "waitfor", "wait_text": "Done"})
    assert fake.calls[4][1][:3] == ["browser", "wait-for", "--text"]
    r = _exe({"action": "waitfor"})                  # neither = clean error
    assert r.status == "error" and "missing argument" in r.error


def test_structured_transcript_audit(monkeypatch):
    fake = _FakeH5i(monkeypatch)
    for i, a in enumerate(("structured", "transcript", "audit")):
        r = _exe({"action": a})
        assert r.status == "ok"
        expected = "audit" if a == "audit" else "eval"
        assert fake.calls[i][1][:2] == ["browser", expected]
        assert "jaynet-req-abcd" in fake.calls[i][1]   # session carried


def _tiny_png(path):
    """Smallest valid PNG signature + IHDR (1×1) — enough for _png_size."""
    import struct
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    path.write_bytes(b"\x89PNG\r\n\x1a\n"
                     + struct.pack(">I", 13) + b"IHDR" + ihdr + b"xxxx")


def test_screenshot_delivers_png_and_image(monkeypatch, tmp_path):
    monkeypatch.setattr(h5.tempfile, "gettempdir", lambda: str(tmp_path))

    async def fake(binary, argv, timeout):
        _tiny_png(Path(argv[-1]))          # the --out path
        return "wrote png", None
    monkeypatch.setattr(h5, "_run_h5i", fake)
    ctx = _ctx()
    ctx.vision_enabled = True
    r = run(h5.BrowserBrowse().execute(
        {"action": "screenshot", "return_image": True}, ctx))
    assert r.status == "ok"
    assert r.result["shown_to_model"] is True
    assert r.images and r.images[0].startswith("data:image/png;base64,")
    assert r.result["path"].endswith("h5i-jaynet-req-abcd.png")


def test_screenshot_no_vision_no_image(monkeypatch, tmp_path):
    monkeypatch.setattr(h5.tempfile, "gettempdir", lambda: str(tmp_path))

    async def fake(binary, argv, timeout):
        _tiny_png(Path(argv[-1]))
        return "wrote png", None
    monkeypatch.setattr(h5, "_run_h5i", fake)
    r = _exe({"action": "screenshot", "return_image": True})  # vision off
    assert r.status == "ok"
    assert r.result["shown_to_model"] is False
    assert r.images == []
    assert "no vision projector" in r.result["note"]


def test_screenshot_missing_file_is_error(monkeypatch, tmp_path):
    monkeypatch.setattr(h5.tempfile, "gettempdir", lambda: str(tmp_path))
    _FakeH5i(monkeypatch, out="ok but wrote nothing")
    r = _exe({"action": "screenshot"})
    assert r.status == "error" and "no PNG" in r.error


def test_screenshot_session_name_is_clamped(monkeypatch, tmp_path):
    """Audit #26 D6: the model-supplied session name lands in the --out
    filesystem path — a traversal-shaped value must not escape the scratch
    dir."""
    monkeypatch.setattr(h5.tempfile, "gettempdir", lambda: str(tmp_path))
    fake = _FakeH5i(monkeypatch)
    _exe({"action": "screenshot", "session": "../../../../etc/evil"})
    out = fake.calls[0][1][-1]                    # argv's --out argument
    assert Path(out).parent == tmp_path
    assert ".." not in Path(out).name


# ---- hooks.py: per-run session cleanup (on_run_end) --------------------------

_hh = _load("h5i_hooks_under_test",
            _REPO / "plugins" / "h5i" / "hooks.py")


def test_hook_closes_only_browse_runs(monkeypatch):
    calls = []
    monkeypatch.setattr(_hh.shutil, "which", lambda _n: "/fake/h5i")
    monkeypatch.setattr(_hh.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd))
    _hh.on_run_end({"request_id": "req-abcdef012345",
                    "tools": ["web.fetch"]})
    assert calls == [], "no browser.browse → no subprocess"
    _hh.on_run_end({"request_id": "req-abcdef012345", "status": "ok",
                    "tools": ["web.fetch", "browser.browse"]})
    assert calls == [["/fake/h5i", "browser", "close",
                      "--session", "jaynet-req-abcd"]]


def test_hook_prefers_configured_binary(monkeypatch):
    """plugins.h5i.binary in the payload config wins over PATH, matching the
    tools — on a non-PATH install the reaper must not silently never run."""
    calls = []
    monkeypatch.setattr(_hh.shutil, "which", lambda _n: None)
    monkeypatch.setattr(_hh.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd))
    _hh.on_run_end({"request_id": "req-abcdef012345",
                    "tools": ["browser.browse"],
                    "config": {"plugins": {"h5i": {"binary": "/opt/h5i"}}}})
    assert calls == [["/opt/h5i", "browser", "close",
                      "--session", "jaynet-req-abcd"]]


def test_hook_swallows_everything(monkeypatch):
    monkeypatch.setattr(_hh.shutil, "which", lambda _n: "/fake/h5i")

    def boom(cmd, **kw):
        raise OSError("gone")
    monkeypatch.setattr(_hh.subprocess, "run", boom)
    _hh.on_run_end({"request_id": "req-abcdef012345",
                    "tools": ["browser.browse"]})          # no raise
    monkeypatch.setattr(_hh.shutil, "which", lambda _n: None)
    monkeypatch.setattr(_hh, "_user_local_bin", lambda: "")
    _hh.on_run_end({"request_id": "req-abcdef012345",
                    "tools": ["browser.browse"]})          # no binary: silent
    _hh.on_run_end(None)                                   # malformed: silent


def test_hook_user_local_bin_fallback(monkeypatch):
    """PATH misses but ~/.local/bin/h5i exists → the reaper still fires."""
    calls = []
    monkeypatch.setattr(_hh.shutil, "which", lambda _n: None)
    monkeypatch.setattr(_hh, "_user_local_bin",
                        lambda: "/home/u/.local/bin/h5i")
    monkeypatch.setattr(_hh.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd))
    _hh.on_run_end({"request_id": "req-abcdef012345",
                    "tools": ["browser.browse"]})
    assert calls == [["/home/u/.local/bin/h5i", "browser", "close",
                      "--session", "jaynet-req-abcd"]]


def test_owned_browser_cleanup_uses_same_session(monkeypatch):
    calls = []
    monkeypatch.setattr(_hh.shutil, "which", lambda _: "/fake/h5i")
    monkeypatch.setattr(_hh.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
    ctx = _ctx()
    ctx.owner = "team-a"
    _hh.on_run_end({"request_id": ctx.request_id, "owner": ctx.owner,
                    "tools": ["browser.browse"]})
    assert calls[0][-1] == h5._session({}, ctx)
    ctx.owner = "team"
    assert h5._session({"session": "a-" + ctx.request_id[:8]}, ctx) != calls[0][-1]


_NATIVE = "/opt/bin/jaynet-browser"


def test_jaynet_browser_discovery(monkeypatch):
    from runtime import plugins
    from runtime.registry import ToolRegistry
    monkeypatch.setenv("JAYNET_BROWSER_BIN", _NATIVE)
    monkeypatch.setattr(plugins, "_bin_found", lambda b: b == "agent-browser")
    info = next(i for i in plugins.scan(CFG) if i.name == "h5i")
    assert info.missing_bins == [_NATIVE]
    registry = ToolRegistry(_REPO / "tools")
    handle = plugins.PluginHandle(info)
    plugins._register_tools(info, handle, registry)
    assert handle.tool_names == ["browser.browse"]
    tool = registry.get("browser.browse")
    props = tool.to_openai_schema()["function"]["parameters"]["properties"]
    assert tool.private and "navigate" in props["action"]["enum"]
    assert "spec" not in props and "capture" not in props
    assert not {"requests", "extract", "audit", "markdown"} & set(props["action"]["enum"])
    monkeypatch.delenv("JAYNET_BROWSER_BIN")
    assert "extract" in h5.BrowserBrowse().parameters["properties"]["action"]["enum"]


def test_jaynet_read_gets_own_session_and_closes(monkeypatch):
    monkeypatch.setenv("JAYNET_BROWSER_BIN", _NATIVE)
    fake = _FakeH5i(monkeypatch)
    result = _exe({"action": "read", "session": "ongoing", "url": "https://example.org"})
    assert result.status == "ok" and result.result["output"] == "PAGE TEXT"
    assert [argv[1] for _, argv, _ in fake.calls] == ["open", "snapshot", "close"]
    _, start, _ = fake.calls[0]
    assert "--new" in start and "--no-loopback" in start
    assert start[-2:] == ["--", "https://example.org"]
    assert all(binary == _NATIVE for binary, _, _ in fake.calls)
    names = {argv[argv.index("--session") + 1] for _, argv, _ in fake.calls}
    assert len(names) == 1 and "ongoing" not in names
    failed = _FakeH5i(monkeypatch, out=None, err="offline")
    assert _exe({"action": "read", "url": "https://example.org"}).status == "error"
    assert [argv[1] for _, argv, _ in failed.calls] == ["open", "close"]


def test_jaynet_navigation_scoped_and_legacy_verbs_refused(monkeypatch):
    monkeypatch.setenv("JAYNET_BROWSER_BIN", _NATIVE)
    fake = _FakeH5i(monkeypatch)
    ctx = _ctx()
    ctx.owner = "alice"
    result = run(h5.BrowserBrowse().execute({"action": "navigate", "url": "https://docs.rs/"}, ctx))
    assert result.status == "ok"
    assert fake.calls[0][1] == ["browser", "navigate", "--session", h5._session({}, ctx),
                                "--", "https://docs.rs/"]
    assert _exe({"action": "navigate", "url": "http://localhost/"}).status == "error"
    assert _exe({"action": "open", "url": "https://docs.rs", "allow": ["other.org"]}).status == "error"
    for action in ("audit", "extract", "requests", "structured", "markdown"):
        assert _exe({"action": action}).status == "error"
    assert len(fake.calls) == 1


def test_jaynet_cleanup_uses_same_binary_and_scoped_session(monkeypatch):
    monkeypatch.setenv("JAYNET_BROWSER_BIN", _NATIVE)
    monkeypatch.setenv("JAYNET_BROWSER_ALLOW_LOOPBACK", "1")
    monkeypatch.setenv("TAVILY_API_KEY", "not-real")
    calls = []
    monkeypatch.setattr(_hh.subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)))
    ctx = _ctx()
    ctx.owner = "alice"
    _hh.on_run_end({"request_id": ctx.request_id, "config": CFG, "owner": ctx.owner,
                    "tools": ["browser.browse"]})
    command, kwargs = calls[0]
    assert command == [_NATIVE, "browser", "close", "--session", h5._session({}, ctx)]
    assert "TAVILY_API_KEY" not in kwargs["env"]
    assert "JAYNET_BROWSER_ALLOW_LOOPBACK" not in kwargs["env"]


def test_native_auto_markdown_and_continuation(monkeypatch):
    monkeypatch.setenv("JAYNET_BROWSER_BIN", _NATIVE)
    monkeypatch.setenv("JAYNET_RENDERER_BIN", "/opt/bin/reader")
    fake = _FakeH5i(monkeypatch, out='{"engine":"rust","markdown":"# Answer","next_offset":8}')
    args = {"action": "read", "url": "https://example.org"}
    result = _exe(args, {})
    assert result.result["output"] == "# Answer" and result.result["untrusted"]
    assert len(fake.calls) == 1
    cmd = fake.calls[0][1]
    assert cmd[:2] == ["browser", "read"] and "--no-loopback" in cmd
    assert cmd[-2:] == ["--", args["url"]]
    assert _exe({**args, "offset": 8}, {}).status == "error"
    assert _exe({**args, "offset": 8, "expect_digest": "a"*64}, {}).status == "ok"
    assert "--expect-digest=" + "a"*64 in fake.calls[-1][1]
    failed = _FakeH5i(monkeypatch, err="HTTP 403")
    assert _exe(args, {}).status == "error"
    assert len(failed.calls) == 1


def test_native_auto_shell_and_eval_routing(monkeypatch):
    monkeypatch.setenv("JAYNET_BROWSER_BIN", _NATIVE)
    monkeypatch.setenv("JAYNET_RENDERER_BIN", "/opt/bin/reader")
    fake = _FakeH5i(monkeypatch, out='{"engine":"chromium","deferred":true,"reason":"script_shell"}')
    args = {"action": "read", "url": "https://example.org"}
    assert _exe(args, {}).result["reason"] == "script_shell"
    assert [cmd[1] for _, cmd, _ in fake.calls] == ["read", "open", "snapshot", "close"]
    fake.calls.clear()
    token = h5.eval_integrity.ACTIVE.set(h5.eval_integrity.Integrity("case"))
    try:
        assert _exe(args, {}).result["reason"] == "evaluation"
    finally:
        h5.eval_integrity.ACTIVE.reset(token)
    assert [cmd[1] for _, cmd, _ in fake.calls] == ["open", "snapshot", "close"]


def test_native_visual_read_closes(monkeypatch, tmp_path):
    monkeypatch.setenv("JAYNET_BROWSER_BIN", _NATIVE)
    monkeypatch.setenv("JAYNET_RENDERER_BIN", "/opt/bin/reader")
    monkeypatch.setattr(h5.tempfile, "gettempdir", lambda: str(tmp_path))
    calls = []

    async def fake(binary, argv, timeout):
        calls.append(argv[1])
        if argv[1] == "screenshot":
            _tiny_png(Path(argv[-1]))
        return "PAGE", None

    monkeypatch.setattr(h5, "_run_h5i", fake)
    ctx = _ctx({})
    ctx.vision_enabled = True
    result = run(h5.BrowserBrowse().execute(
        {"action": "read", "url": "https://example.org", "return_image": True}, ctx))
    assert result.images and result.result["output"] == "PAGE"
    assert result.result["reason"] == "visual"
    assert calls == ["open", "snapshot", "screenshot", "close"]
