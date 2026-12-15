"""Tool privacy flags (single-sourced on each tool) and empty-lookup non-tainting."""
from __future__ import annotations

from runtime.registry import ToolRegistry
from runtime.tool_base import ToolContext, ToolResult
from tools.fs.ops import FsFind, FsGrep, FsList
from tools.mcp.list import McpList
from tools.memory.store import MemoryList, MemorySearch
from tools.rag.store import RagSearch


def _priv(reg):
    return {t.name for t in reg.all() if getattr(t, "private", False)}


def test_known_sensitive_tools_are_private_by_flag_alone():
    r = ToolRegistry("tools")
    r.discover()
    priv = _priv(r)
    for name in ["fs.read", "fs.write", "rag.search", "test.run", "agent.spawn"]:
        assert name in priv, name
    for name in ["trace.query", "git.commit", "memory.append", "kg.upsert_entity"]:
        assert name in priv, name


def test_non_sensitive_meta_tools_are_not_private():
    r = ToolRegistry("tools")
    r.discover()
    priv = _priv(r)
    for name in ["note.set", "context.pin", "ask.user", "web.search"]:
        assert name not in priv, name


def _ctx(extra_priv: list[str] | None = None) -> ToolContext:
    cfg: dict = {}
    if extra_priv is not None:
        cfg["privacy"] = {"private_tool_namespaces": extra_priv}
    return ToolContext(request_id="t", config=cfg, budget=None)


def test_empty_read_only_lookups_do_not_taint():
    ctx = _ctx()
    cases = [
        (FsList(), {"base": "/tmp/x", "count": 0, "entries": []}, {"base": "/tmp/x", "count": 1, "entries": ["a.txt"]}),
        (FsFind(), {"query": "x", "count": 0, "matches": []}, {"query": "x", "count": 1, "matches": ["a.txt"]}),
        (FsGrep(), {"pattern": "x", "match_count": 0, "truncated": False, "matches": []},
         {"pattern": "x", "match_count": 1, "truncated": False, "matches": ["a.txt:1: x"]}),
        (MemorySearch(), {"matches": [], "count": 0}, {"matches": [{"id": 1, "content": "secret"}], "count": 1}),
        (MemoryList(), {"entries": [], "count": 0}, {"entries": [{"id": 1, "content": "secret"}], "count": 1}),
        (RagSearch(), {"matches": [], "count": 0, "note": "no collections have been indexed yet"},
         {"matches": [{"id": 1, "text": "secret"}], "count": 1}),
        (McpList(), {"servers": [], "note": "no MCP servers configured"},
         {"servers": [{"name": "corp-db"}]}),
    ]
    for tool, empty_payload, nonempty_payload in cases:
        empty_res = ToolResult(status="ok", result=empty_payload)
        nonempty_res = ToolResult(status="ok", result=nonempty_payload)
        assert tool.result_is_private(empty_res, {}, ctx) is False, tool.name
        assert tool.result_is_private(nonempty_res, {}, ctx) is True, tool.name


def test_empty_lookup_honors_namespace_override_and_side_channels():
    empty_fs = ToolResult(status="ok", result={"base": "/tmp/x", "count": 0, "entries": []})
    assert FsList().result_is_private(empty_fs, {}, _ctx(["fs"])) is True

    rag_names = ToolResult(status="ok", result={
        "matches": [], "count": 0,
        "note": "collection 'x' not found. Available collections: secret-hr.",
    })
    assert RagSearch().result_is_private(rag_names, {}, _ctx()) is True

    rag_graph = ToolResult(status="ok", result={
        "matches": [], "count": 0, "graph_excerpt": "internal node",
    })
    assert RagSearch().result_is_private(rag_graph, {}, _ctx()) is True

    flagged = ToolResult(status="ok", result={"matches": [], "count": 0}, private=True)
    assert MemorySearch().result_is_private(flagged, {}, _ctx()) is True
