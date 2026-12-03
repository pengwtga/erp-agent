"""Minimal MCP stdio server (JSON-RPC 2.0) exposing the mock ERP tools."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from mcp_server.tools import FUNCS, TOOL_DEFS  # noqa: E402


def reply(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        rid = req.get("id")
        method = req.get("method")
        if rid is None:
            continue  # notification
        if method == "initialize":
            result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "mock-erp", "version": "0.1.0"}}
        elif method == "tools/list":
            result = {"tools": TOOL_DEFS}
        elif method == "tools/call":
            params = req.get("params") or {}
            name = params.get("name")
            args = params.get("arguments") or {}
            fn = FUNCS.get(name)
            if not fn:
                reply({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unknown tool"}})
                continue
            try:
                out = fn(**args)
                result = {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
                          "isError": False}
            except Exception as e:
                result = {"content": [{"type": "text", "text": str(e)}], "isError": True}
        else:
            reply({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unknown method"}})
            continue
        reply({"jsonrpc": "2.0", "id": rid, "result": result})


if __name__ == "__main__":
    main()
