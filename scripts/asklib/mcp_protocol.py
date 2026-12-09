"""Minimal MCP (Model Context Protocol) JSON-RPC core: tool registry and dispatch.

Transport-agnostic and standard-library only. A transport hands this module one
decoded JSON-RPC message at a time and sends back whatever `handle` returns.
"""
import json
import sys
import traceback
from typing import Any, Callable, Dict, List, Optional

SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26")
SERVER_NAME = "ask"
SERVER_VERSION = "0.1.0"

INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class ToolError(Exception):
    """A user-facing tool failure, reported as an `isError` tool result."""

    def __init__(self, message: str, details: Optional[dict] = None):
        super().__init__(message)
        self.message = message
        self.details = details


class _InvalidParams(Exception):
    pass


class Tool:
    def __init__(self, name: str, description: str, input_schema: dict,
                 handler: Callable[[dict], dict]):
        self.name = name
        self.description = description
        self.input_schema = input_schema
        self.handler = handler


def _error(msg_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _tool_result(structured: dict, is_error: bool) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(structured, sort_keys=True)}],
        "structuredContent": structured,
        "isError": is_error,
    }


class McpServer:
    def __init__(self, tools: List[Tool], instructions: str):
        self._tools = {tool.name: tool for tool in tools}
        self._instructions = instructions

    def handle(self, message: Any) -> Optional[dict]:
        """Return the JSON-RPC response for `message`, or None for a notification."""
        if not isinstance(message, dict):
            return _error(None, INVALID_REQUEST, "Invalid Request")
        method = message.get("method")
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
            return _error(message.get("id"), INVALID_REQUEST, "Invalid Request")
        if "id" not in message:
            return None
        msg_id = message["id"]
        params = message.get("params")
        try:
            if method == "initialize":
                result = self._initialize(params)
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": [
                    {"name": t.name, "description": t.description, "inputSchema": t.input_schema}
                    for t in self._tools.values()
                ]}
            elif method == "tools/call":
                result = self._call_tool(params)
            else:
                return _error(msg_id, METHOD_NOT_FOUND, "Method not found: " + method)
        except _InvalidParams as exc:
            return _error(msg_id, INVALID_PARAMS, str(exc))
        except Exception:
            # The client gets a bare error; the operator needs the cause, and stdout is the protocol channel.
            print("ask mcp: internal error handling %s:\n%s" % (method, traceback.format_exc()),
                  file=sys.stderr, flush=True)
            return _error(msg_id, INTERNAL_ERROR, "Internal error")
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def _initialize(self, params: Any) -> dict:
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        version = requested if requested in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": self._instructions,
        }

    def _call_tool(self, params: Any) -> dict:
        if not isinstance(params, dict):
            raise _InvalidParams("params must be an object")
        name = params.get("name")
        if not isinstance(name, str):
            raise _InvalidParams("name must be a string")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            raise _InvalidParams("arguments must be an object")
        tool = self._tools.get(name)
        if tool is None:
            raise _InvalidParams("Unknown tool: " + name)
        try:
            structured = tool.handler(arguments)
        except ToolError as exc:
            failure: Dict[str, Any] = {"error": exc.message}
            if exc.details is not None:
                failure["details"] = exc.details
            return _tool_result(failure, True)
        if not isinstance(structured, dict):
            raise TypeError("tool handler must return a dict")
        return _tool_result(structured, False)

