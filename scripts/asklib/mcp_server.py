"""MCP transports for the ASK knowledge base: newline-delimited stdio and HTTP.

Both hand decoded JSON-RPC messages to `McpServer`. Logs go to stderr only:
on stdio, stdout must carry nothing but JSON-RPC lines.
"""
import ipaddress
import json
import socket
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, List, Optional, Tuple
from urllib.parse import urlsplit

from . import mcp_tokens
from .knowledge_tools import SERVER_INSTRUCTIONS, Workspace, build_tools
from .mcp_protocol import McpServer

ENDPOINT = "/mcp"
MAX_BODY_BYTES = 1_048_576
DRAIN_LIMIT = 4 * MAX_BODY_BYTES
REQUEST_TIMEOUT = 10
PARSE_ERROR = -32700

_PARSE_ERROR_REPLY = {"jsonrpc": "2.0", "id": None,
                      "error": {"code": PARSE_ERROR, "message": "Parse error"}}


def _log(message: str) -> None:
    print("ask mcp: " + message, file=sys.stderr, flush=True)


def _build_server(config: Any, actor: str, can_write: bool) -> McpServer:
    return McpServer(build_tools(Workspace(config, actor, can_write)), SERVER_INSTRUCTIONS)


def _decode(raw: bytes) -> Tuple[bool, Any]:
    try:
        return True, json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return False, None


def serve_stdio(config: Any, actor: str, read_only: bool, stdin=sys.stdin, stdout=sys.stdout) -> int:
    """Serve one local client over stdio. The process is trusted: no token is used."""
    if not mcp_tokens.ACTOR_RE.match(actor or ""):
        _log("--actor must match [A-Za-z0-9_.-]{1,64}")
        return 2
    try:
        server = _build_server(config, actor, not read_only)
    except Exception as exc:
        _log("cannot open the workspace: %s" % exc)
        return 2
    if hasattr(stdin, "reconfigure"):
        stdin.reconfigure(encoding="utf-8", errors="replace")
    try:
        for line in stdin:
            if not line.strip():
                continue
            ok, message = _decode(line.encode("utf-8", "replace"))
            reply = server.handle(message) if ok else _PARSE_ERROR_REPLY
            if reply is not None:
                stdout.write(json.dumps(reply, sort_keys=True) + "\n")
                stdout.flush()
    except BrokenPipeError:
        pass
    return 0


class _Handler(BaseHTTPRequestHandler):
    server_version = "ask-mcp"
    timeout = REQUEST_TIMEOUT

    def version_string(self) -> str:
        return self.server_version

    def log_request(self, *args: Any) -> None:
        pass

    def _origin_allowed(self) -> bool:
        return all(o.rstrip("/") in self.server.allowed_origins
                   for o in self.headers.get_all("Origin") or [])

    def _bearer(self) -> Optional[str]:
        scheme, _, credential = (self.headers.get("Authorization") or "").partition(" ")
        credential = credential.strip()
        return credential if scheme.lower() == "bearer" and credential else None

    def _drain(self, length: int) -> None:
        """Read a modestly oversize body so the client sees our 413 instead of a reset."""
        remaining = length
        try:
            while 0 < remaining <= DRAIN_LIMIT:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    return
                remaining -= len(chunk)
        except OSError:
            pass

    def _respond(self) -> Tuple[int, bytes, List[Tuple[str, str]]]:
        def error(status: int, message: str, headers: Optional[List[Tuple[str, str]]] = None):
            return status, json.dumps({"error": message}).encode("utf-8"), headers or []

        if urlsplit(self.path).path != ENDPOINT:
            return error(404, "not found")
        if self.command != "POST":
            return error(405, "method not allowed", [("Allow", "POST")])
        if not self._origin_allowed():
            return error(403, "origin not allowed")
        bearer = [("WWW-Authenticate", "Bearer")]
        presented = self._bearer()
        if presented is None:
            return error(401, "bearer token required", bearer)
        identity = mcp_tokens.verify(self.server.token_workspace, presented)
        if identity is None:
            return error(401, "invalid token", bearer)
        length_header = self.headers.get("Content-Length")
        if length_header is None or self.headers.get("Transfer-Encoding") is not None:
            return error(411, "Content-Length required")
        if not (length_header.isascii() and length_header.isdigit()):
            return error(400, "invalid Content-Length")
        length = int(length_header)
        if length > MAX_BODY_BYTES:
            self._drain(length)
            return error(413, "request body too large")
        ok, message = _decode(self.rfile.read(length))
        if not ok:
            return 400, json.dumps(_PARSE_ERROR_REPLY).encode("utf-8"), []
        reply = _build_server(self.server.config, identity["actor"], identity["write"]).handle(message)
        if reply is None:
            return 202, b"", []
        return 200, json.dumps(reply, sort_keys=True).encode("utf-8"), []

    def _handle(self) -> None:
        try:
            status, body, headers = self._respond()
        except Exception as exc:
            _log("internal error on %s %r: %s: %s" % (self.command, self.path[:100], type(exc).__name__, exc))
            status, body, headers = 500, b'{"error": "internal server error"}', []
        if status >= 400:
            self.log_message("%s %r -> %d", self.command, self.path[:100], status)
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        if body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _handle


class _Server(ThreadingHTTPServer):
    daemon_threads = True


class _Server6(_Server):
    address_family = socket.AF_INET6


def make_http_server(config: Any, host: str, port: int, allowed_origins: List[str]) -> ThreadingHTTPServer:
    """Bind the HTTP endpoint. Every request re-reads the tokens and builds its own Workspace."""
    token_workspace = Workspace(config, "token-check", False).ws
    try:
        ipv6 = ipaddress.ip_address(host.strip("[]")).version == 6
    except ValueError:
        ipv6 = False
    server = (_Server6 if ipv6 else _Server)((host.strip("[]"), port), _Handler)
    server.config = config
    server.token_workspace = token_workspace
    server.allowed_origins = frozenset(o.rstrip("/") for o in allowed_origins)
    return server


def _is_loopback(host: str) -> bool:
    host = host.strip("[]")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def serve_http(config: Any, host: str, port: int, allowed_origins: List[str]) -> int:
    try:
        token_count = len(mcp_tokens.list_tokens(Workspace(config, "token-check", False).ws))
    except Exception as exc:
        _log("cannot start: %s" % exc)
        return 2
    loopback = _is_loopback(host)
    if token_count == 0:
        if not loopback:
            _log("refusing to listen on %s without any token. Create one with "
                 "`ask.py mcp token add --config PATH --actor NAME`." % host)
            return 2
        _log("no tokens yet: every request is refused until you run "
             "`ask.py mcp token add --config PATH --actor NAME`.")
    if not loopback:
        _log("warning: %s is not a loopback address and this endpoint speaks plain HTTP; "
             "put an HTTPS proxy in front of it." % host)
    try:
        server = make_http_server(config, host, port, allowed_origins)
    except Exception as exc:
        _log("cannot start: %s" % exc)
        return 2
    _log("listening on http://%s:%d%s" % (host, server.server_address[1], ENDPOINT))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
