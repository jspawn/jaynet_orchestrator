"""mcp.list — discover configured MCP servers and their tools."""

from __future__ import annotations

from runtime.tool_base import Tool, ToolContext, ToolResult, empty_lookup_is_private

from . import client


class McpList(Tool):
    name = "mcp.list"
    admin_only = True
    private = True
    read_only = True

    def result_is_private(self, result: ToolResult, args: dict,
                          context: ToolContext) -> bool:
        return empty_lookup_is_private(
            self, result, args, context, list_key="servers")
    description = (
        "List configured MCP (Model Context Protocol) servers — external tool "
        "providers bridged into this runtime. Without arguments returns the "
        "server names; pass `server` to also fetch the tools that server "
        "offers (cached for a few minutes). Use mcp.call to invoke one."
    )
    parameters = {
        "type": "object",
        "properties": {
            "server": {
                "type": "string",
                "description": "Optional. Fetch and show this server's tool list.",
            },
        },
        "required": [],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        owner = getattr(ctx, "owner", None) or ""
        cfg = client.effective_servers(ctx.config, owner=owner, include_global=True)
        if not cfg:
            return ToolResult(
                status="ok",
                result={"servers": [],
                        "note": "no MCP servers configured — add them in "
                                "runtime.yaml under tools.mcp.servers"})
        name = (args.get("server") or "").strip()
        if not name:
            return ToolResult(status="ok", result={
                "servers": [
                    {"name": n,
                     "transport": "http" if c.get("url") else "stdio",
                     "confirm": bool(c.get("confirm", True))}
                    for n, c in sorted(cfg.items())
                ],
                "hint": "call mcp.list with server='<name>' to see its tools",
            })
        try:
            server_cfg = cfg.get(name) or client.get_server(ctx.config, name)
            timeout = client.timeout_s(ctx.config, server_cfg)
            if server_cfg.get("_personal"):
                tools = await client.list_tools(
                    ctx.config, name, timeout,
                    owner=owner, server_cfg=server_cfg)
            else:
                tools = await client.list_tools(ctx.config, name, timeout)
        except client.McpError as e:
            return ToolResult(status="error", result=None, error=str(e))
        return ToolResult(status="ok", result={"server": name, "tools": tools})
