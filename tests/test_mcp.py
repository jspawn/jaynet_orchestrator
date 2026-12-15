"""Tests for the MCP bridge tools (mcp.list / mcp.call).

No real MCP server and no `mcp` package needed: the client layer is
monkeypatched at the module boundary, exactly where the SDK would be called.
"""
from __future__ import annotations

import pytest
from conftest import run

from runtime.tool_base import ToolContext
from tools.mcp import client
from tools.mcp.call import McpCall
from tools.mcp.list import McpList


def _ctx(servers=None, **kw):
    cfg = {"tools": {"mcp": {"timeout_s": 5, "servers": servers or {}}}}
    return ToolContext(request_id="t", config=cfg, budget=None, **kw)


@pytest.fixture(autouse=True)
def _clear_cache():
    client.reset_cache()
    yield
    client.reset_cache()


# ---- mcp.list -------------------------------------------------------------

def test_list_no_servers():
    res = run(McpList().execute({}, _ctx()))
    assert res.status == "ok"
    assert res.result["servers"] == []
    assert "no MCP servers" in res.result["note"]


def test_list_servers_metadata_only():
    servers = {
        "fs": {"command": "npx", "args": ["-y", "srv"]},
        "api": {"url": "http://x/mcp", "confirm": False},
    }
    res = run(McpList().execute({}, _ctx(servers)))
    assert res.status == "ok"
    by_name = {s["name"]: s for s in res.result["servers"]}
    assert by_name["fs"]["transport"] == "stdio"
    assert by_name["fs"]["confirm"] is True          # default: gated
    assert by_name["api"]["transport"] == "http"
    assert by_name["api"]["confirm"] is False


def test_list_server_tools(monkeypatch):
    async def fake_list(config, name, timeout):
        return [{"name": "read_file", "description": "read a file"}]
    monkeypatch.setattr(client, "list_tools", fake_list)
    res = run(McpList().execute({"server": "fs"},
                                _ctx({"fs": {"command": "npx"}})))
    assert res.status == "ok"
    assert res.result["tools"][0]["name"] == "read_file"


def test_list_unknown_server():
    res = run(McpList().execute({"server": "nope"},
                                _ctx({"fs": {"command": "npx"}})))
    assert res.status == "error"
    assert "unknown MCP server 'nope'" in res.error
    assert "fs" in res.error                          # names what's configured


# ---- mcp.call -------------------------------------------------------------

def test_call_success(monkeypatch):
    seen = {}

    async def fake_call(config, name, tool, arguments, timeout):
        seen.update(name=name, tool=tool, arguments=arguments, timeout=timeout)
        return "file contents"
    monkeypatch.setattr(client, "call_tool", fake_call)
    res = run(McpCall().execute(
        {"server": "fs", "tool": "read_file", "arguments": {"path": "/a"}},
        _ctx({"fs": {"command": "npx", "timeout_s": 9}})))
    assert res.status == "ok"
    assert res.result == "file contents"
    assert seen == {"name": "fs", "tool": "read_file",
                    "arguments": {"path": "/a"}, "timeout": 9.0}


def test_call_private_flag():
    # MCP results must never flow to a cloud LLM without consent.
    assert McpCall().private is True


def test_call_missing_args():
    res = run(McpCall().execute({"server": "fs"}, _ctx({"fs": {"command": "x"}})))
    assert res.status == "error"
    assert "required" in res.error


def test_call_arguments_must_be_object():
    res = run(McpCall().execute(
        {"server": "fs", "tool": "t", "arguments": ["not", "a", "dict"]},
        _ctx({"fs": {"command": "x"}})))
    assert res.status == "error"
    assert "JSON object" in res.error


def test_call_unknown_server_gated_and_errors():
    tool = McpCall()
    ctx = _ctx({"fs": {"command": "x"}})
    assert tool.needs_confirmation({"server": "nope", "tool": "t"}, ctx) is True
    res = run(tool.execute({"server": "nope", "tool": "t"}, ctx))
    assert res.status == "error"
    assert "unknown MCP server" in res.error


def test_confirmation_policy_per_server():
    tool = McpCall()
    ctx = _ctx({
        "gated": {"command": "x"},                          # default: confirm
        "trusted": {"url": "http://x/mcp", "confirm": False},
    })
    assert tool.needs_confirmation({"server": "gated"}, ctx) is True
    assert tool.needs_confirmation({"server": "trusted"}, ctx) is False


def test_call_server_error_propagates(monkeypatch):
    async def boom(config, name, tool, arguments, timeout):
        raise client.McpError("MCP tool 'x' failed: boom")
    monkeypatch.setattr(client, "call_tool", boom)
    res = run(McpCall().execute({"server": "fs", "tool": "x"},
                                _ctx({"fs": {"command": "x"}})))
    assert res.status == "error"
    assert "boom" in res.error


def test_env_scrubbed_for_stdio(monkeypatch):
    """A stdio MCP subprocess must not inherit orchestrator secrets."""
    import tools.mcp.client as c

    captured = {}

    class FakeSession:
        def __init__(self, *a): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def initialize(self): pass
        async def list_tools(self):
            class R: tools = []
            return R()

    class FakeStdio:
        def __init__(self, params): captured["env"] = params.env
        async def __aenter__(self): return (None, None)
        async def __aexit__(self, *a): pass

    class FakeParams:
        def __init__(self, command, args, env):
            self.command, self.args, self.env = command, args, env

    monkeypatch.setattr(c, "_sdk",
                        lambda: (FakeSession, FakeParams, FakeStdio, None))
    monkeypatch.setenv("MY_SECRET_TOKEN", "leakme")
    cfg = {"tools": {"mcp": {"servers": {"fs": {"command": "npx",
                                                "env": {"EXPLICIT": "1"}}}}}}
    run(c.list_tools(cfg, "fs", 5))
    assert "MY_SECRET_TOKEN" not in captured["env"]      # suffix-scrubbed
    assert captured["env"]["EXPLICIT"] == "1"            # explicit env wins


# ---- _sdk() import robustness (audit #16 C1) ------------------------------

def test_sdk_missing_package_is_actionable(monkeypatch):
    import builtins
    real_import = builtins.__import__

    def no_mcp(name, *a, **kw):
        if name == "mcp" or name.startswith("mcp."):
            raise ImportError("No module named 'mcp'")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", no_mcp)
    with pytest.raises(client.McpError, match="not installed"):
        client._sdk()


def test_sdk_broken_install_does_not_leak_raw_error(monkeypatch):
    """mcp 2.0.0 was present-but-broken on py3.11 (TypeError at import time)
    and the raw error leaked as an HTTP 500. Any import-time breakage must
    surface as the actionable McpError."""
    import builtins
    real_import = builtins.__import__

    def broken_mcp(name, *a, **kw):
        if name == "mcp" or name.startswith("mcp."):
            raise TypeError("'function' object is not subscriptable")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", broken_mcp)
    with pytest.raises(client.McpError, match="failed to import"):
        client._sdk()


@pytest.mark.asyncio
async def test_personal_mcp_tool_and_cache_isolation(tmp_path, monkeypatch):
    import types

    from runtime import paths
    from runtime import user_library as ulib
    from runtime.tool_base import ToolContext
    from tools.mcp import client as mcp_client
    from tools.mcp.user_mcp import UserMcpCall, UserMcpList

    monkeypatch.setattr(paths, "USER_CUSTOM_DIR", tmp_path / "user-custom")
    mcp_client.reset_cache()

    ulib.save_user_mcp("alice", "docs", url="https://alice.example.com/mcp")
    ulib.save_user_mcp("bob", "docs", url="https://bob.example.com/mcp")

    ctx_alice = ToolContext(request_id="a1", config={}, budget=None, owner="alice")
    ctx_bob = ToolContext(request_id="b1", config={}, budget=None, owner="bob")

    # Non-admin tool lists only owner's servers; call requires confirmation
    assert UserMcpCall.requires_confirmation is True
    listed = await UserMcpList().execute({}, ctx_alice)
    assert listed.status == "ok"
    assert [s["name"] for s in listed.result["servers"]] == ["docs"]
    assert listed.result["servers"][0]["url"] == "https://alice.example.com/mcp"

    # SSRF guard blocks private/loopback URLs if tampered on disk
    ulib.save_user_mcp("alice", "local-bad", url="http://127.0.0.1:9999/mcp")
    blocked = await UserMcpCall().execute(
        {"server": "local-bad", "tool": "ping"}, ctx_alice)
    assert blocked.status == "error"

    # Cache keys include owner + URL so Alice & Bob never share cached tools
    fetches = []

    class _FakeSession:
        def __init__(self, url: str):
            self.url = url

        async def list_tools(self):
            fetches.append(self.url)
            t = types.SimpleNamespace(
                name=f"tool_from_{self.url}", description="", inputSchema={})
            return types.SimpleNamespace(tools=[t])

    async def fake_with_session(server_cfg, timeout, fn):
        return await fn(_FakeSession(server_cfg["url"]))

    async def allow_ssrf(_host):
        return None

    monkeypatch.setattr(mcp_client, "_with_session", fake_with_session)
    monkeypatch.setattr("tools.mcp.user_mcp.ssrf_refusal", allow_ssrf)

    la = await UserMcpList().execute({"server": "docs"}, ctx_alice)
    lb = await UserMcpList().execute({"server": "docs"}, ctx_bob)
    assert la.status == "ok" and lb.status == "ok"
    assert la.result["tools"][0]["name"] == "tool_from_https://alice.example.com/mcp"
    assert lb.result["tools"][0]["name"] == "tool_from_https://bob.example.com/mcp"
    assert len(fetches) == 2

    # Updating Alice's URL bypasses stale cache immediately
    ulib.save_user_mcp("alice", "docs", url="https://alice-v2.example.com/mcp")
    la2 = await UserMcpList().execute({"server": "docs"}, ctx_alice)
    assert la2.result["tools"][0]["name"] == "tool_from_https://alice-v2.example.com/mcp"
