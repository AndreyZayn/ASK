import contextlib
import http.client
import io
import json
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import ask as askapi  # noqa: E402,F401
from asklib import knowledge_tools as kt  # noqa: E402
from asklib import mcp_server, mcp_tokens  # noqa: E402
from legacy_fixture import legacy_result  # noqa: E402
from test_mcp_write import git, index_text, note  # noqa: E402

CLI = ROOT / 'scripts' / 'ask.py'


class McpTransportCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name).resolve() / 'ws'
        setup = legacy_result(subprocess.run(
            [sys.executable, str(CLI), 'setup', '--workspace', str(self.ws)],
            capture_output=True, text=True), ('setup', '--workspace', str(self.ws)))
        self.assertEqual(setup.returncode, 2, setup.stderr)
        git(self.ws, 'config', 'user.name', 'Test Owner')
        git(self.ws, 'config', 'user.email', 'owner@example.invalid')
        self.config = self.ws / 'ask.json'
        self.vault = self.ws / 'Knowledge Base'
        (self.vault / 'Projects').mkdir(parents=True, exist_ok=True)
        (self.vault / 'Projects/a.md').write_text(note('Alpha', 'Alpha body.'), encoding='utf-8')
        (self.vault / 'Projects/INDEX.md').write_text(index_text(('Projects/a', 'Alpha')), encoding='utf-8')
        git(self.ws, 'add', '-A')
        git(self.ws, '-c', 'core.hooksPath=/dev/null', 'commit', '-q', '-m', 'Seed')
        self.stderr = io.StringIO()
        stderr = contextlib.redirect_stderr(self.stderr)
        stderr.__enter__()
        self.addCleanup(stderr.__exit__, None, None, None)

    def head(self):
        return git(self.ws, 'rev-parse', 'HEAD').strip()


class HttpTests(McpTransportCase):
    def setUp(self):
        super().setUp()
        self.writer = mcp_tokens.add(self.ws, 'claude-code', True)
        self.reader = mcp_tokens.add(self.ws, 'codex', False)
        self.start()

    def start(self, origins=()):
        self.server = mcp_server.make_http_server(self.config, '127.0.0.1', 0, list(origins))
        self.port = self.server.server_address[1]
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method='POST', path='/mcp', body=None, token='writer', headers=None, raw=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        self.addCleanup(conn.close)
        sent = {} if headers is None else dict(headers)
        if token is not None:
            sent['Authorization'] = 'Bearer ' + (self.writer['token'] if token == 'writer'
                                                 else self.reader['token'] if token == 'reader' else token)
        if raw is None and body is not None:
            raw = json.dumps(body).encode('utf-8')
        if raw is not None:
            sent.setdefault('Content-Type', 'application/json')
        conn.request(method, path, body=raw, headers=sent)
        response = conn.getresponse()
        data = response.read()
        return response.status, response, data

    def rpc(self, method, params=None, msg_id=1, **kwargs):
        message = {'jsonrpc': '2.0', 'id': msg_id, 'method': method}
        if params is not None:
            message['params'] = params
        status, response, data = self.request(body=message, **kwargs)
        self.assertEqual(status, 200, data)
        self.assertEqual(response.getheader('Content-Type'), 'application/json')
        return json.loads(data)

    def test_initialize_and_tools_list_over_http(self):
        init = self.rpc('initialize', {'protocolVersion': '2025-06-18'})
        self.assertEqual(init['result']['serverInfo']['name'], 'ask')
        self.assertEqual(init['result']['protocolVersion'], '2025-06-18')
        status, response, _ = self.request(body={'jsonrpc': '2.0', 'id': 1, 'method': 'ping'})
        self.assertIsNone(response.getheader('Mcp-Session-Id'))
        names = [t['name'] for t in self.rpc('tools/list')['result']['tools']]
        self.assertEqual(names, ['ask_bootstrap', 'ask_search', 'ask_read', 'ask_write'])
        read = self.rpc('tools/call', {'name': 'ask_read', 'arguments': {'path': 'Projects/a.md'}})
        self.assertEqual(read['result']['structuredContent']['content'], note('Alpha', 'Alpha body.'))

    def test_write_over_http_commits_with_token_actor(self):
        index = (self.vault / 'Projects/INDEX.md').read_bytes()
        reply = self.rpc('tools/call', {'name': 'ask_write', 'arguments': {'message': 'Add Beta', 'changes': [
            {'path': 'Projects/b.md', 'content': note('Beta'), 'base_sha': None},
            {'path': 'Projects/INDEX.md', 'base_sha': kt.content_sha(index),
             'content': index_text(('Projects/a', 'Alpha'), ('Projects/b', 'Beta'))},
        ]}})
        self.assertFalse(reply['result']['isError'], reply)
        self.assertEqual(reply['result']['structuredContent']['commit'], self.head())
        message = git(self.ws, 'log', '-1', '--format=%B').strip()
        self.assertTrue(message.startswith('Add Beta\n\nASK-Actor: claude-code'), message)

    def test_read_only_token_cannot_write(self):
        names = [t['name'] for t in self.rpc('tools/list', token='reader')['result']['tools']]
        self.assertEqual(names, ['ask_bootstrap', 'ask_search', 'ask_read'])
        before = self.head()
        reply = self.rpc('tools/call', {'name': 'ask_write', 'arguments': {
            'message': 'x', 'changes': [{'path': 'Projects/b.md', 'content': note('Beta'), 'base_sha': None}]}},
            token='reader')
        self.assertEqual(reply['error']['code'], -32602)
        self.assertEqual(self.head(), before)
        self.assertFalse((self.vault / 'Projects/b.md').exists())

    def test_401_without_token(self):
        for headers in ({}, {'Authorization': 'Basic abc'}, {'Authorization': 'Bearer'}):
            status, response, _ = self.request(body={'jsonrpc': '2.0', 'id': 1, 'method': 'ping'},
                                               token=None, headers=headers)
            self.assertEqual(status, 401, headers)
            self.assertEqual(response.getheader('WWW-Authenticate'), 'Bearer')

    def test_401_wrong_token(self):
        status, response, data = self.request(body={'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}, token='ask_nope')
        self.assertEqual(status, 401)
        self.assertEqual(response.getheader('WWW-Authenticate'), 'Bearer')

    def test_401_revoked_token(self):
        self.assertEqual(self.rpc('ping')['result'], {})
        mcp_tokens.revoke(self.ws, self.writer['id'])
        status, response, _ = self.request(body={'jsonrpc': '2.0', 'id': 1, 'method': 'ping'})
        self.assertEqual(status, 401)
        self.assertEqual(response.getheader('WWW-Authenticate'), 'Bearer')

    def test_403_foreign_origin(self):
        ping = {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}
        status, _, _ = self.request(body=ping, headers={'Origin': 'https://evil.example'})
        self.assertEqual(status, 403)
        status, _, _ = self.request(body=ping, token=None, headers={'Origin': 'https://evil.example'})
        self.assertEqual(status, 403)
        status, _, _ = self.request(body=ping, headers={'Origin': 'null'})
        self.assertEqual(status, 403)
        status, _, _ = self.request(body=ping)
        self.assertEqual(status, 200)

    def test_allowed_origin_is_accepted(self):
        self.start(['https://app.example/'])
        status, _, _ = self.request(body={'jsonrpc': '2.0', 'id': 1, 'method': 'ping'},
                                    headers={'Origin': 'https://app.example'})
        self.assertEqual(status, 200)
        status, _, _ = self.request(body={'jsonrpc': '2.0', 'id': 1, 'method': 'ping'},
                                    headers={'Origin': 'https://other.example'})
        self.assertEqual(status, 403)

    def test_405_get(self):
        for method in ('GET', 'PUT', 'DELETE'):
            status, response, _ = self.request(method=method, token=None)
            self.assertEqual(status, 405, method)
            self.assertEqual(response.getheader('Allow'), 'POST')

    def test_404_other_path(self):
        for method in ('POST', 'GET'):
            status, _, _ = self.request(method=method, path='/other', body={'jsonrpc': '2.0', 'id': 1, 'method': 'ping'})
            self.assertEqual(status, 404)

    def test_413_oversize(self):
        raw = b'{"x": "' + b'a' * mcp_server.MAX_BODY_BYTES + b'"}'
        status, _, _ = self.request(raw=raw)
        self.assertEqual(status, 413)
        status, _, _ = self.request(headers={'Content-Length': '99999999999'}, raw=b'')
        self.assertEqual(status, 413)

    def test_401_wins_over_body_handling(self):
        status, _, _ = self.request(raw=b'x' * 10, token=None)
        self.assertEqual(status, 401)

    def test_400_invalid_json(self):
        for raw in (b'{not json', b'\xff\xfe', b''):
            status, _, data = self.request(raw=raw)
            self.assertEqual(status, 400, raw)
            self.assertEqual(json.loads(data)['error']['code'], -32700)

    def test_411_without_content_length_or_with_chunked_body(self):
        for extra in (b'', b'Transfer-Encoding: chunked\r\n'):
            with socket.create_connection(('127.0.0.1', self.port), timeout=10) as sock:
                sock.sendall(b'POST /mcp HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer '
                             + self.writer['token'].encode() + b'\r\n' + extra + b'\r\n')
                self.assertTrue(sock.recv(64).startswith(b'HTTP/1.0 411'), extra)

    def test_202_notification(self):
        status, response, data = self.request(body={'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        self.assertEqual(status, 202)
        self.assertEqual(data, b'')

    def test_damaged_token_store_is_a_generic_500(self):
        (self.ws / '.ask' / 'mcp-tokens.json').write_text('{broken', encoding='utf-8')
        status, response, data = self.request(body={'jsonrpc': '2.0', 'id': 1, 'method': 'ping'})
        self.assertEqual(status, 500)
        self.assertEqual(json.loads(data), {'error': 'internal server error'})
        self.assertNotIn(b'Traceback', data)
        self.assertNotIn(b'mcp-tokens', data)
        logged = self.stderr.getvalue()
        self.assertIn('internal error', logged)
        self.assertIn('ValueError', logged)
        self.assertNotIn('Traceback', logged)
        self.assertNotIn(self.writer['token'], logged)


class StdioTests(McpTransportCase):
    def run_stdio(self, lines, actor='tester', read_only=False):
        stdout = io.StringIO()
        code = mcp_server.serve_stdio(self.config, actor, read_only, io.StringIO(lines), stdout)
        return code, [json.loads(line) for line in stdout.getvalue().splitlines()], stdout.getvalue()

    def test_stdio_roundtrip(self):
        lines = '\n'.join([
            json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}}),
            json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}),
            '',
            json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                        'params': {'name': 'ask_bootstrap', 'arguments': {}}}),
        ]) + '\n'
        code, replies, raw = self.run_stdio(lines)
        self.assertEqual(code, 0)
        self.assertEqual(len(replies), 2)
        self.assertEqual(raw.count('\n'), 2)
        self.assertEqual(replies[0]['result']['serverInfo']['name'], 'ask')
        self.assertFalse(replies[1]['result']['isError'])
        self.assertEqual(self.stderr.getvalue(), '')

    def test_stdio_bad_json_line_gets_parse_error_and_server_continues(self):
        code, replies, _ = self.run_stdio('{nope\n' + json.dumps({'jsonrpc': '2.0', 'id': 7, 'method': 'ping'}) + '\n')
        self.assertEqual(code, 0)
        self.assertEqual(replies[0]['error']['code'], -32700)
        self.assertEqual(replies[1], {'jsonrpc': '2.0', 'id': 7, 'result': {}})

    def test_stdio_write_uses_actor_and_read_only_hides_write(self):
        _, replies, _ = self.run_stdio(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}) + '\n', read_only=True)
        self.assertNotIn('ask_write', [t['name'] for t in replies[0]['result']['tools']])
        index = (self.vault / 'Projects/INDEX.md').read_bytes()
        call = {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'ask_write', 'arguments': {
            'message': 'Add Beta', 'changes': [
                {'path': 'Projects/b.md', 'content': note('Beta'), 'base_sha': None},
                {'path': 'Projects/INDEX.md', 'base_sha': kt.content_sha(index),
                 'content': index_text(('Projects/a', 'Alpha'), ('Projects/b', 'Beta'))}]}}}
        _, replies, _ = self.run_stdio(json.dumps(call) + '\n', actor='stdio-agent')
        self.assertFalse(replies[0]['result']['isError'], replies)
        self.assertIn('ASK-Actor: stdio-agent', git(self.ws, 'log', '-1', '--format=%B'))

    def test_stdio_rejects_unsafe_actor(self):
        for actor in ('', 'a\nASK-Actor: boss', 'bad actor'):
            code, replies, raw = self.run_stdio('', actor=actor)
            self.assertEqual((code, raw), (2, ''), actor)

    def test_stdio_bad_config_returns_2_without_stdout(self):
        stdout = io.StringIO()
        code = mcp_server.serve_stdio(self.ws / 'missing', 'tester', False, io.StringIO(''), stdout)
        self.assertEqual((code, stdout.getvalue()), (2, ''))
        self.assertIn('cannot open the workspace', self.stderr.getvalue())


class ServeStartupTests(McpTransportCase):
    def test_refuses_public_bind_without_tokens(self):
        with mock.patch.object(mcp_server, 'make_http_server') as make, \
                mock.patch('socket.socket.bind') as bind:
            for host in ('0.0.0.0', '::', '', '192.0.2.1', 'example.test'):
                self.assertEqual(mcp_server.serve_http(self.config, host, 0, []), 2, host)
        make.assert_not_called()
        bind.assert_not_called()
        self.assertIn('ask.py mcp token add', self.stderr.getvalue())

    def test_damaged_store_refuses_to_start_even_on_loopback(self):
        mcp_tokens.add(self.ws, 'a', True)
        (self.ws / '.ask' / 'mcp-tokens.json').write_text('{broken', encoding='utf-8')
        with mock.patch.object(mcp_server, 'make_http_server') as make:
            self.assertEqual(mcp_server.serve_http(self.config, '0.0.0.0', 0, []), 2)
            self.assertEqual(mcp_server.serve_http(self.config, '127.0.0.1', 0, []), 2)
        make.assert_not_called()
        self.assertNotIn('Traceback', self.stderr.getvalue())

    def test_public_bind_with_a_token_and_loopback_without_one_start(self):
        fake = mock.Mock()
        fake.server_address = ('x', 1234)
        with mock.patch.object(mcp_server, 'make_http_server', return_value=fake) as make:
            self.assertEqual(mcp_server.serve_http(self.config, '127.0.0.1', 0, []), 0)
            self.assertIn('no tokens yet', self.stderr.getvalue())
            mcp_tokens.add(self.ws, 'a', True)
            self.assertEqual(mcp_server.serve_http(self.config, '0.0.0.0', 0, ['https://a.example']), 0)
        make.assert_called_with(self.config, '0.0.0.0', 0, ['https://a.example'])
        self.assertEqual(fake.server_close.call_count, 2)
        self.assertIn('plain HTTP', self.stderr.getvalue())


class CliTests(McpTransportCase):
    def cli(self, *args, stdin=''):
        return subprocess.run([sys.executable, str(CLI), 'mcp', 'serve', *map(str, args)],
                              input=stdin, capture_output=True, text=True, timeout=60)

    def test_stdio_stdout_carries_only_json_rpc(self):
        index = (self.vault / 'Projects/INDEX.md').read_bytes()
        write = {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'ask_write', 'arguments': {
            'message': 'Add Beta', 'changes': [
                {'path': 'Projects/b.md', 'content': note('Beta'), 'base_sha': None},
                {'path': 'Projects/INDEX.md', 'base_sha': kt.content_sha(index),
                 'content': index_text(('Projects/a', 'Alpha'), ('Projects/b', 'Beta'))}]}}}
        stdin = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'}) + '\n' + json.dumps(write) + '\n'
        proc = self.cli('--config', self.config, '--stdio', '--actor', 'cli-agent', stdin=stdin)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        replies = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual([r['id'] for r in replies], [1, 2])
        self.assertFalse(replies[1]['result']['isError'], replies[1])
        self.assertIn('ASK-Actor: cli-agent', git(self.ws, 'log', '-1', '--format=%B'))

    def test_stdio_requires_actor_and_rejects_http_options(self):
        for args in (('--stdio',), ('--stdio', '--actor', 'a', '--port', '1'), ('--http', '--actor', 'a'),
                     ('--http', '--read-only'), ('--stdio', '--http', '--actor', 'a'), ()):
            proc = self.cli('--config', self.config, *args)
            self.assertEqual(proc.returncode, 2, args)
            self.assertEqual(proc.stdout, '', args)

    def test_public_http_without_tokens_refuses_with_empty_stdout(self):
        proc = self.cli('--config', self.config, '--http', '--host', '0.0.0.0', '--port', '0')
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout, '')
        self.assertIn('ask.py mcp token add', proc.stderr)

    def test_out_of_range_port_gets_a_one_line_error(self):
        for port in ('65536', '-1', '99999999', 'http', '8.5'):
            with self.subTest(port):
                proc = self.cli('--config', self.config, '--http', '--port', port)
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(proc.stdout, '')
                errors = [line for line in proc.stderr.splitlines() if 'error:' in line]
                self.assertEqual(len(errors), 1, proc.stderr)
                self.assertIn('--port', errors[0])
                self.assertIn('port must be', errors[0])
                self.assertIn('0 and 65535', errors[0])
                self.assertLess(len(proc.stderr), 600, proc.stderr)

    def test_edge_ports_are_accepted_by_the_parser(self):
        for port in ('0', '1', '65535'):
            with self.subTest(port):
                proc = self.cli('--config', self.config, '--http', '--host', '0.0.0.0', '--port', port)
                self.assertNotIn('port must be', proc.stderr)

    def test_token_group_still_dispatches(self):
        proc = subprocess.run([sys.executable, str(CLI), 'mcp', 'token', 'list', '--config', str(self.config)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), {'tokens': []})


if __name__ == '__main__':
    unittest.main()
