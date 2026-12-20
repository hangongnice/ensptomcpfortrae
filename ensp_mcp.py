#!/usr/bin/env python3
"""通用 eNSP MCP 客户端 —— 通过 stdio JSON-RPC 调用 ensp MCP server 的任意工具。

用法:
    python ensp_mcp.py <工具名> [JSON参数]
示例:
    python ensp_mcp.py get_topology
    python ensp_mcp.py scan_devices '{"start":2000,"end":2050}'
    python ensp_mcp.py send_command '{"path":"127.0.0.1:2000","command":"display version"}'
"""
import json
import sys

from ensp_batch import McpClient


def call_tool(name: str, arguments: dict | None = None, timeout: float = 60):
    c = McpClient()
    try:
        return c.call(name, arguments or {}, timeout)
    finally:
        c.close()


if __name__ == "__main__":
    name = sys.argv[1] if len(sys.argv) > 1 else "get_connected_devices"
    args = {}
    if len(sys.argv) > 2:
        args = json.loads(sys.argv[2])
    resp = call_tool(name, args)
    print(json.dumps(resp, ensure_ascii=False, indent=2))
