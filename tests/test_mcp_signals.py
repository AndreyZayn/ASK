import contextlib
import http.client
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

from asklib import gitops, mcp_server, mcp_tokens  # noqa: E402
from legacy_fixture import legacy_result  # noqa: E402
from test_mcp_write import git, index_text, note  # noqa: E402

CLI = ROOT / 'scripts' / 'ask.py'
WAIT = 20

# Holds the validator so SIGTERM lands in the middle of a write.
SLOW_SERVER = """
import sys, time
sys.path.insert(0, sys.argv[1])
from asklib import mcp_server, v1

def slow_validator(api, cp, staged=False):
    open(sys.argv[3], 'w').close()
    time.sleep(60)

v1._assert_valid = slow_validator
sys.exit(mcp_server.serve_stdio(sys.argv[2], 'tester', False))
"""

# Like SLOW_SERVER, but the restore itself takes a while, so a second signal can land inside it.
SLOW_RESTORE_SERVER = """
import sys, time
sys.path.insert(0, sys.argv[1])
from asklib import gitops, mcp_server, v1

def slow_validator(api, cp, staged=False):
    open(sys.argv[3], 'w').close()
    time.sleep(60)

real_restore = gitops._restore

def slow_restore(*args):
    open(sys.argv[4], 'w').close()
    time.sleep(2)
    return real_restore(*args)

v1._assert_valid = slow_validator
gitops._restore = slow_restore
sys.exit(mcp_server.serve_stdio(sys.argv[2], 'tester', False))
"""

# A write that takes two seconds to validate, served over HTTP on a free port.
SLOW_HTTP_SERVER = """
import sys, time
sys.path.insert(0, sys.argv[1])
from asklib import mcp_server, v1

def slow_validator(api, cp, staged=False):
    open(sys.argv[3], 'w').close()
    time.sleep(2)

v1._assert_valid = slow_validator
sys.exit(mcp_server.serve_http(sys.argv[2], '127.0.0.1', 0, []))
"""


@unittest.skipIf(os.name == 'nt', 'POSIX signals')
class SigtermTests(unittest.TestCase):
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
        self.vault = self.ws / 'Knowledge Base'
        (self.vault / 'Projects').mkdir(parents=True, exist_ok=True)
        (self.vault / 'Projects/a.md').write_text(note('Alpha', 'Alpha body.'), encoding='utf-8')
        (self.vault / 'Projects/INDEX.md').write_text(index_text(('Projects/a', 'Alpha')), encoding='utf-8')
        git(self.ws, 'add', '-A')
        git(self.ws, '-c', 'core.hooksPath=/dev/null', 'commit', '-q', '-m', 'Seed')

    def spawn(self, args, **kwargs):
        proc = subprocess.Popen([sys.executable] + args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, **kwargs)
        self.addCleanup(proc.stderr.close)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.stdin.close)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def finish(self, proc):
        """Wait for exit, then read stderr once: a second read returns nothing, so an assertion on it would never fire."""
        code = proc.wait(timeout=WAIT)
        return code, proc.stderr.read()

    def wait_for(self, predicate, what):
        deadline = time.time() + WAIT
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail('timed out waiting for ' + what)

    def test_stdio_sigterm_mid_write_restores_files_and_releases_the_lock(self):
        marker = self.ws.parent / 'validating'
        original = (self.vault / 'Projects/a.md').read_bytes()
        proc = self.spawn(['-c', SLOW_SERVER, str(ROOT / 'scripts'), str(self.ws), str(marker)])
        sha = subprocess.run(['git', 'hash-object', 'Projects/a.md'], cwd=str(self.vault),
                             capture_output=True, text=True).stdout.strip()
        request = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
            'name': 'ask_write', 'arguments': {'message': 'm', 'changes': [
                {'path': 'Projects/a.md', 'content': note('Alpha', 'Edited.'), 'base_sha': sha},
                {'path': 'Projects/n.md', 'content': note('N'), 'base_sha': None}]}}}
        proc.stdin.write(json.dumps(request) + '\n')
        proc.stdin.flush()
        self.wait_for(marker.exists, 'the write to reach validation')
        self.assertTrue((self.ws / '.ask/gitops.lock').exists())
        proc.send_signal(signal.SIGTERM)
        code, stderr = self.finish(proc)
        self.assertEqual(code, 0, stderr)
        self.assertIn('interrupted, shutting down', stderr)
        self.assertNotIn('Traceback', stderr)
        self.assertFalse((self.ws / '.ask/gitops.lock').exists())
        self.assertEqual(git(self.ws, 'status', '--porcelain', '-uall'), '')
        self.assertEqual(git(self.ws, 'diff', '--cached', '--name-only'), '')
        self.assertEqual((self.vault / 'Projects/a.md').read_bytes(), original)
        self.assertFalse((self.vault / 'Projects/n.md').exists())

    def test_stdio_second_signal_during_restore_does_not_interrupt_it(self):
        validating = self.ws.parent / 'validating'
        restoring = self.ws.parent / 'restoring'
        original = (self.vault / 'Projects/a.md').read_bytes()
        proc = self.spawn(['-c', SLOW_RESTORE_SERVER, str(ROOT / 'scripts'), str(self.ws),
                           str(validating), str(restoring)])
        sha = gitops.blob_sha(original)
        request = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
            'name': 'ask_write', 'arguments': {'message': 'm', 'changes': [
                {'path': 'Projects/a.md', 'content': note('Alpha', 'Edited.'), 'base_sha': sha},
                {'path': 'Projects/n.md', 'content': note('N'), 'base_sha': None}]}}}
        proc.stdin.write(json.dumps(request) + '\n')
        proc.stdin.flush()
        self.wait_for(validating.exists, 'the write to reach validation')
        proc.send_signal(signal.SIGTERM)
        self.wait_for(restoring.exists, 'the restore to start')
        proc.send_signal(signal.SIGTERM)
        proc.send_signal(signal.SIGINT)
        code, stderr = self.finish(proc)
        self.assertEqual(code, 0, stderr)
        self.assertNotIn('Traceback', stderr)
        self.assertEqual((self.vault / 'Projects/a.md').read_bytes(), original)
        self.assertFalse((self.vault / 'Projects/n.md').exists())
        self.assertEqual(git(self.ws, 'status', '--porcelain', '-uall'), '')
        self.assertFalse((self.ws / '.ask/gitops.lock').exists())

    def test_stdio_interrupt_exits_cleanly_and_restores_the_sigterm_handler(self):
        def interrupted():
            raise KeyboardInterrupt
            yield

        before = signal.getsignal(signal.SIGTERM)
        with contextlib.redirect_stderr(io.StringIO()) as log:
            self.assertEqual(mcp_server.serve_stdio(str(self.ws), 'tester', True, stdin=interrupted()), 0)
        self.assertIn('interrupted', log.getvalue())
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_http_sigterm_exits_zero(self):
        proc = self.spawn([str(CLI), 'mcp', 'serve', '--config', str(self.ws), '--http', '--port', '0'])
        lines = []
        while not lines or 'listening on' not in lines[-1]:
            line = proc.stderr.readline()
            self.assertTrue(line, 'server exited before listening: %r' % lines)
            lines.append(line)
        proc.send_signal(signal.SIGTERM)
        code, stderr = self.finish(proc)
        self.assertEqual(code, 0, stderr)
        self.assertIn('interrupted, shutting down', stderr)
        self.assertNotIn('Traceback', stderr)

    def test_http_sigterm_lets_a_running_write_finish(self):
        marker = self.ws.parent / 'validating'
        token = mcp_tokens.add(self.ws, 'tester', True)['token']
        proc = self.spawn(['-c', SLOW_HTTP_SERVER, str(ROOT / 'scripts'), str(self.ws), str(marker)])
        line = proc.stderr.readline()
        self.assertIn('listening on', line)
        port = int(line.rsplit(':', 1)[1].split('/')[0])
        index = gitops.blob_sha((self.vault / 'Projects/INDEX.md').read_bytes())
        body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
            'name': 'ask_write', 'arguments': {'message': 'Add n', 'changes': [
                {'path': 'Projects/n.md', 'content': note('N'), 'base_sha': None},
                {'path': 'Projects/INDEX.md', 'base_sha': index,
                 'content': index_text(('Projects/a', 'Alpha'), ('Projects/n', 'N'))}]}}})
        replies = []

        def post():
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=WAIT)
            conn.request('POST', '/mcp', body, {'Authorization': 'Bearer ' + token,
                                                'Content-Type': 'application/json'})
            replies.append(json.loads(conn.getresponse().read()))

        sender = threading.Thread(target=post)
        sender.start()
        self.wait_for(marker.exists, 'the write to reach validation')
        proc.send_signal(signal.SIGTERM)
        code, stderr = self.finish(proc)
        self.assertEqual(code, 0, stderr)
        self.assertNotIn('Traceback', stderr)
        sender.join(WAIT)
        self.assertTrue(replies and replies[0]['result']['structuredContent']['committed'], replies)
        self.assertEqual(git(self.ws, 'log', '-1', '--format=%s').splitlines()[0], 'Add n')
        self.assertTrue((self.vault / 'Projects/n.md').exists())
        self.assertFalse((self.ws / '.ask/gitops.lock').exists())
        self.assertEqual(git(self.ws, 'status', '--porcelain', '-uall'), '')


@unittest.skipIf(os.name == 'nt', 'POSIX signals')
class OneShotHandlerTests(unittest.TestCase):
    def test_only_the_first_signal_raises_and_handlers_are_restored(self):
        before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal.Signals(signum).name):
                with mcp_server._interrupt_once_on_signal():
                    with self.assertRaises(KeyboardInterrupt):
                        os.kill(os.getpid(), signum)
                    try:
                        os.kill(os.getpid(), signal.SIGTERM)
                        os.kill(os.getpid(), signal.SIGINT)
                        time.sleep(0.05)
                    except KeyboardInterrupt:
                        self.fail('a later signal interrupted the shutdown')
                self.assertEqual({s: signal.getsignal(s) for s in before}, before)


if __name__ == '__main__':
    unittest.main()
