"""Personal remote HTTP MCP tools (`user_mcp.list` / `user_mcp.call`).

Gives signed-in non-admin users safe access to their own remote HTTPS/HTTP
MCP servers configured in Account → Library without weakening global stdio
`mcp.list`/`mcp.call`'s `admin_only` boundary (audit B4):
- strictly owner-scoped (never sees global or other users' servers);
- strictly HTTP/HTTPS only (never spawns local subprocesses / stdio);
- SSRF-checked on every connect for non-admins;
- every `user_mcp.call` requires human confirmation and is marked private.
"""

from __future__ import annotations

from urllib.parse import urlparse

from runtime import user_library as ulib
from runtime.tool_base import Tool, ToolContext, ToolResult
from tools.web.search_fetch import ssrf_refusal

from . import client


async def _validate_user_server(entry: dict, is_admin: bool) -> str | None:
    url = str(entry.get("url") or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "personal MCP server must use an http:// or https:// URL"
    if not is_admin:
        why = await ssrf_refusal(parsed.hostname)
        if why:
            return f"URL refused: {why}"
    return None


class UserMcpList(Tool):
    name = "user_mcp.list"
    private = True
    read_only = True
    description = (
        "List your personal remote HTTP MCP servers (configured in Account → "
        "Library), or pass `server` to fetch the tools offered by one of them."
    )
    parameters = {
        "type": "object",
        "properties": {
            "server": {"type": "string",
                       "description": "Optional. Fetch tool list for this personal MCP server."},
        },
        "required": [],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        owner = getattr(ctx, "owner", None) or ""
        servers = {s["name"]: s for s in ulib.list_user_mcp(owner)}
        if not servers:
            return ToolResult(
                status="ok",
                result={"servers": [],
                        "note": "no personal HTTP MCP servers configured — add one in Account → Library"})
        name = (args.get("server") or "").strip()
        if not name:
            return ToolResult(status="ok", result={
                "servers": [
                    {"name": n, "url": s["url"], "description": s.get("description", ""),
                     "transport": "http", "confirm": True}
                    for n, s in sorted(servers.items())
                ],
                "hint": "call user_mcp.list with server='<name>' to inspect its tools",
            })
        entry = servers.get(name)
        if entry is None:
            known = ", ".join(sorted(servers)) or "(none)"
            return ToolResult(status="error", result=None,
                              error=f"unknown personal MCP server '{name}' (configured: {known})")
        err = await _validate_user_server(entry, bool(getattr(ctx, "is_admin", False)))
        if err:
            return ToolResult(status="error", result=None, error=err)
        http_only = {"url": entry["url"], "confirm": True}
        try:
            tools = await client.list_tools(
                ctx.config, name, client.timeout_s(ctx.config, http_only),
                owner=owner, server_cfg=http_only)
        except client.McpError as e:
            return ToolResult(status="error", result=None, error=str(e))
        return ToolResult(status="ok", result={"server": name, "tools": tools})


class UserMcpCall(Tool):
    name = "user_mcp.call"
    private = True
    requires_confirmation = True
    description = (
        "Invoke a tool on one of your personal remote HTTP MCP servers "
        "(discover servers/tools with user_mcp.list first). Always requires "
        "human confirmation."
    )
    parameters = {
        "type": "object",
        "properties": {
            "server": {"type": "string", "description": "Personal MCP server name."},
            "tool": {"type": "string", "description": "Tool name on that server."},
            "arguments": {"type": "object", "description": "Tool arguments JSON object."},
        },
        "required": ["server", "tool"],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        owner = getattr(ctx, "owner", None) or ""
        server = (args.get("server") or "").strip()
        tool = (args.get("tool") or "").strip()
        if not server or not tool:
            return ToolResult(status="error", result=None,
                              error="server and tool are required")
        arguments = args.get("arguments") or {}
        if not isinstance(arguments, dict):
            return ToolResult(status="error", result=None,
                              error="arguments must be a JSON object")
        entry = ulib.get_user_mcp(owner, server)
        if entry is None:
            return ToolResult(status="error", result=None,
                              error=f"unknown personal MCP server '{server}'")
        err = await _validate_user_server(entry, bool(getattr(ctx, "is_admin", False)))
        if err:
            return ToolResult(status="error", result=None, error=err)
        http_only = {"url": entry["url"], "confirm": True}
        try:
            text = await client.call_tool(
                ctx.config, server, tool, arguments,
                client.timeout_s(ctx.config, http_only), server_cfg=http_only)
        except client.McpError as e:
            return ToolResult(status="error", result=None, error=str(e))
        return ToolResult(status="ok", result=text)
