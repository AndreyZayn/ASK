import contextlib
import io
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from asklib import mcp_protocol  # noqa: E402
from asklib.mcp_protocol import McpServer, Tool, ToolError  # noqa: E402


def make_server(handler=None):
    def echo(arguments):
        return {"echo": arguments}

    tool = Tool(
        name="ask_echo",
        description="Echo the arguments.",
        input_schema={"type": "object", "properties": {}},
        handler=handler or echo,
    )
    return McpServer([tool], instructions="Use the ASK knowledge base.")


def request(method, params=None, msg_id=1):
    message = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


class McpProtocolTests(unittest.TestCase):
    def test_unexpected_exception_is_logged_to_stderr_and_hidden_from_the_client(self):
        def broken(arguments):
            raise RuntimeError("disk exploded")

        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            response = make_server(broken).handle(
                request("tools/call", {"name": "ask_echo", "arguments": {}}))
        self.assertEqual(response["error"], {"code": mcp_protocol.INTERNAL_ERROR, "message": "Internal error"})
        self.assertNotIn("disk exploded", json.dumps(response))
        self.assertIn("Traceback", log.getvalue())
        self.assertIn("RuntimeError: disk exploded", log.getvalue())

    def test_constants(self):
        self.assertEqual(mcp_protocol.SUPPORTED_VERSIONS, ("2025-06-18", "2025-03-26"))
        self.assertEqual(mcp_protocol.SERVER_VERSION, "0.1.0")

    def test_initialize_echoes_supported_version(self):
        response = make_server().handle(request("initialize", {"protocolVersion": "2025-03-26"}))
        result = response["result"]
        self.assertEqual(response["id"], 1)
        self.assertEqual(result["protocolVersion"], "2025-03-26")
        self.assertEqual(result["serverInfo"], {"name": "ask", "version": "0.1.0"})
        self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
        self.assertTrue(result["instructions"])

    def test_initialize_unknown_version_gets_latest(self):
        response = make_server().handle(request("initialize", {"protocolVersion": "1999-01-01"}))
        self.assertEqual(response["result"]["protocolVersion"], "2025-06-18")

    def test_notification_returns_none(self):
        message = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        self.assertIsNone(make_server().handle(message))

    def test_ping(self):
        self.assertEqual(
            make_server().handle(request("ping", msg_id=7)),
            {"jsonrpc": "2.0", "id": 7, "result": {}},
        )

    def test_tools_list_shape(self):
        tools = make_server().handle(request("tools/list"))["result"]["tools"]
        self.assertEqual(len(tools), 1)
        for entry in tools:
            self.assertEqual(set(entry), {"name", "description", "inputSchema"})
        self.assertEqual(tools[0]["name"], "ask_echo")

    def test_tools_call_success(self):
        structured = {"b": 2, "a": 1}
        server = make_server(lambda arguments: structured)
        result = server.handle(request("tools/call", {"name": "ask_echo", "arguments": {}}))["result"]
        self.assertEqual(result["content"], [{"type": "text", "text": json.dumps(structured, sort_keys=True)}])
        self.assertEqual(result["structuredContent"], structured)
        self.assertIs(result["isError"], False)

    def test_tools_call_passes_arguments_and_defaults_to_empty(self):
        server = make_server()
        result = server.handle(request("tools/call", {"name": "ask_echo", "arguments": {"x": 1}}))["result"]
        self.assertEqual(result["structuredContent"], {"echo": {"x": 1}})
        result = server.handle(request("tools/call", {"name": "ask_echo"}))["result"]
        self.assertEqual(result["structuredContent"], {"echo": {}})

    def test_tool_error_is_result_not_rpc_error(self):
        def boom(arguments):
            raise ToolError("conflict", {"path": "a.md"})

        response = make_server(boom).handle(request("tools/call", {"name": "ask_echo", "arguments": {}}))
        self.assertNotIn("error", response)
        result = response["result"]
        self.assertIs(result["isError"], True)
        self.assertEqual(result["structuredContent"], {"error": "conflict", "details": {"path": "a.md"}})
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])

    def test_tool_error_without_details(self):
        def boom(arguments):
            raise ToolError("nope")

        result = make_server(boom).handle(request("tools/call", {"name": "ask_echo"}))["result"]
        self.assertEqual(result["structuredContent"], {"error": "nope"})

    def test_unexpected_exception_is_generic_internal_error(self):
        def boom(arguments):
            raise RuntimeError("secret /private/path")

        with contextlib.redirect_stderr(io.StringIO()):
            response = make_server(boom).handle(request("tools/call", {"name": "ask_echo"}))
        self.assertEqual(response["error"]["code"], -32603)
        self.assertNotIn("secret", json.dumps(response))
        self.assertNotIn("Traceback", json.dumps(response))

    def test_unknown_method(self):
        response = make_server().handle(request("nope/nothing"))
        self.assertEqual(response["error"]["code"], -32601)
        self.assertEqual(response["id"], 1)

    def test_unknown_tool(self):
        response = make_server().handle(request("tools/call", {"name": "missing", "arguments": {}}))
        self.assertEqual(response["error"]["code"], -32602)

    def test_bad_params(self):
        server = make_server()
        for params in (
            {"name": "ask_echo", "arguments": []},
            {"name": "ask_echo", "arguments": "x"},
            {"arguments": {}},
            {"name": 5},
            ["ask_echo"],
        ):
            with self.subTest(params=params):
                response = server.handle(request("tools/call", params))
                self.assertEqual(response["error"]["code"], -32602)

    def test_batch_array_rejected(self):
        response = make_server().handle([request("ping")])
        self.assertEqual(response["error"]["code"], -32600)
        self.assertIsNone(response["id"])

    def test_non_dict_message(self):
        for message in ("ping", 3, None):
            with self.subTest(message=message):
                response = make_server().handle(message)
                self.assertEqual(response["error"]["code"], -32600)

    def test_missing_or_wrong_jsonrpc_or_method_is_invalid_request(self):
        server = make_server()
        for message in (
            {"id": 1, "method": "ping"},
            {"jsonrpc": "1.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "id": 1},
            {"jsonrpc": "2.0", "id": 1, "method": 5},
        ):
            with self.subTest(message=message):
                self.assertEqual(server.handle(message)["error"]["code"], -32600)


if __name__ == "__main__":
    unittest.main()
