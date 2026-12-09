import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

from asklib import mcp_tokens  # noqa: E402
from legacy_fixture import legacy_result  # noqa: E402

CLI = ROOT / 'scripts' / 'ask.py'


class McpTokenStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name).resolve()
        self.store = self.ws / '.ask' / 'mcp-tokens.json'

    def test_add_verify_revoke(self):
        added = mcp_tokens.add(self.ws, 'claude-code', True)
        self.assertEqual(set(added), {'id', 'actor', 'write', 'token'})
        self.assertRegex(added['id'], r'^t_[0-9a-f]{8}$')
        self.assertRegex(added['token'], r'^ask_[A-Za-z0-9_-]{43}$')
        self.assertEqual(mcp_tokens.verify(self.ws, added['token']),
                         {'actor': 'claude-code', 'write': True})
        reader = mcp_tokens.add(self.ws, 'codex', False)
        self.assertNotEqual(reader['id'], added['id'])
        self.assertNotEqual(reader['token'], added['token'])
        self.assertEqual(mcp_tokens.verify(self.ws, reader['token']),
                         {'actor': 'codex', 'write': False})
        self.assertIsNone(mcp_tokens.verify(self.ws, 'ask_wrong'))
        self.assertIsNone(mcp_tokens.verify(self.ws, ''))
        self.assertIsNone(mcp_tokens.verify(self.ws, None))

        listed = mcp_tokens.list_tokens(self.ws)
        self.assertEqual([t['id'] for t in listed], [added['id'], reader['id']])
        for item in listed:
            self.assertEqual(set(item), {'id', 'actor', 'write', 'created'})

        self.assertEqual(mcp_tokens.revoke(self.ws, added['id']), {'revoked': True})
        self.assertIsNone(mcp_tokens.verify(self.ws, added['token']))
        self.assertEqual(mcp_tokens.verify(self.ws, reader['token'])['actor'], 'codex')
        self.assertEqual([t['id'] for t in mcp_tokens.list_tokens(self.ws)], [reader['id']])
        with self.assertRaisesRegex(ValueError, 'unknown token id'):
            mcp_tokens.revoke(self.ws, added['id'])

    def test_verify_with_no_store_is_none(self):
        self.assertIsNone(mcp_tokens.verify(self.ws, 'ask_anything'))
        self.assertEqual(mcp_tokens.list_tokens(self.ws), [])

    def test_store_has_no_plaintext(self):
        added = mcp_tokens.add(self.ws, 'claude-code', True)
        raw = self.store.read_bytes()
        self.assertNotIn(added['token'].encode('utf-8'), raw)
        self.assertNotIn(added['token'][len('ask_'):].encode('utf-8'), raw)
        entry = json.loads(raw)['tokens'][0]
        self.assertRegex(entry['sha256'], r'^[0-9a-f]{64}$')

    def test_store_mode_0600(self):
        mcp_tokens.add(self.ws, 'claude-code', True)
        mcp_tokens.add(self.ws, 'codex', False)
        self.assertEqual(stat.S_IMODE(self.store.stat().st_mode), 0o600)
        self.assertEqual([p.name for p in (self.ws / '.ask').iterdir()], ['mcp-tokens.json'])

    def test_actor_validation(self):
        for good in ('a', 'claude-code', 'Codex_1.2', 'x' * 64):
            mcp_tokens.add(self.ws, good, False)
        for bad in ('', 'x' * 65, 'has space', 'new\nline', 'a/b', '../x', 'caf\u00e9', None, 7):
            with self.subTest(actor=bad):
                with self.assertRaisesRegex(ValueError, 'actor'):
                    mcp_tokens.add(self.ws, bad, False)
        self.assertEqual(len(mcp_tokens.list_tokens(self.ws)), 4)

    def test_actor_validation_rejects_trailing_newline(self):
        with self.assertRaisesRegex(ValueError, 'actor'):
            mcp_tokens.add(self.ws, 'ok\n', False)

    def test_corrupt_store_fails_closed(self):
        (self.ws / '.ask').mkdir()
        self.store.write_text('{not json', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'token store'):
            mcp_tokens.verify(self.ws, 'ask_x')
        with self.assertRaisesRegex(ValueError, 'token store'):
            mcp_tokens.add(self.ws, 'codex', False)

    def assert_store_error(self, pattern='token store'):
        """Every public entry point must fail closed with ValueError."""
        calls = {
            'verify': lambda: mcp_tokens.verify(self.ws, 'ask_x'),
            'list': lambda: mcp_tokens.list_tokens(self.ws),
            'revoke': lambda: mcp_tokens.revoke(self.ws, 't_00000000'),
            'add': lambda: mcp_tokens.add(self.ws, 'codex', False),
        }
        for name, call in calls.items():
            with self.subTest(call=name):
                with self.assertRaisesRegex(ValueError, pattern):
                    call()

    def write_entries(self, *entries):
        (self.ws / '.ask').mkdir(exist_ok=True)
        self.store.write_text(json.dumps({'version': 1, 'tokens': list(entries)}),
                              encoding='utf-8')

    @staticmethod
    def entry(**overrides):
        base = {'id': 't_0123abcd', 'actor': 'codex', 'write': False,
                'created': '2026-01-01T00:00:00Z', 'sha256': 'a' * 64}
        base.update(overrides)
        return base

    @unittest.skipUnless(hasattr(os, 'symlink'), 'needs symlinks')
    def test_symlinked_ask_dir_refused(self):
        elsewhere = self.ws / 'elsewhere'
        elsewhere.mkdir()
        (self.ws / '.ask').symlink_to(elsewhere)
        self.assert_store_error('token store')
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_ask_path_not_a_directory_refused(self):
        (self.ws / '.ask').write_text('x', encoding='utf-8')
        self.assert_store_error('token store')

    def test_store_path_is_directory_refused(self):
        self.store.mkdir(parents=True)
        self.assert_store_error('token store')

    @unittest.skipUnless(hasattr(os, 'symlink'), 'needs symlinks')
    def test_symlinked_store_file_refused(self):
        (self.ws / '.ask').mkdir()
        target = self.ws / 'target.json'
        target.write_text('{"tokens": []}', encoding='utf-8')
        self.store.symlink_to(target)
        self.assert_store_error('token store')

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root ignores modes')
    def test_unreadable_store_refused(self):
        mcp_tokens.add(self.ws, 'claude-code', True)
        self.store.chmod(0)
        self.addCleanup(self.store.chmod, 0o600)
        self.assert_store_error('token store')

    def test_non_utf8_store_refused(self):
        (self.ws / '.ask').mkdir()
        self.store.write_bytes(b'\xff\xfe\x00')
        self.assert_store_error('token store')

    def test_non_object_store_refused(self):
        (self.ws / '.ask').mkdir()
        for raw in ('[]', 'null', '{"tokens": {}}', '{"tokens": [1]}'):
            with self.subTest(raw=raw):
                self.store.write_text(raw, encoding='utf-8')
                self.assert_store_error('token store')

    def test_non_str_sha256_refused(self):
        for bad in (7, None, ['a' * 64], {'x': 1}, True):
            with self.subTest(sha256=bad):
                self.write_entries(self.entry(sha256=bad))
                self.assert_store_error('token store')

    def test_malformed_sha256_refused(self):
        for bad in ('z' * 64, 'A' * 64, 'a' * 63, 'a' * 65, '', 'a' * 63 + '\u00e9',
                    'a' * 64 + '\n'):
            with self.subTest(sha256=bad):
                self.write_entries(self.entry(sha256=bad))
                self.assert_store_error('token store')

    def test_malformed_entry_fields_refused(self):
        bad_fields = {
            'id': (7, None, 't_xyz', 't_0123ABCD', 't_0123abcd\n', 'x_0123abcd'),
            'actor': (7, None, '', 'has space', 'x' * 65, 'a\n'),
            'write': ('yes', 1, 0, None),
            'created': (7, None, ['x']),
        }
        for field, values in bad_fields.items():
            for bad in values:
                with self.subTest(field=field, value=bad):
                    self.write_entries(self.entry(**{field: bad}))
                    self.assert_store_error('token store')

    def test_verify_checks_store_before_rejecting_empty_token(self):
        self.write_entries(self.entry(write=1))
        for presented in ('', None):
            with self.subTest(presented=presented):
                with self.assertRaisesRegex(ValueError, 'token store'):
                    mcp_tokens.verify(self.ws, presented)

    def test_verify_empty_token_is_none_on_missing_or_healthy_store(self):
        for presented in ('', None):
            self.assertIsNone(mcp_tokens.verify(self.ws, presented))
        self.write_entries(self.entry())
        for presented in ('', None):
            self.assertIsNone(mcp_tokens.verify(self.ws, presented))

    def test_valid_store_with_good_entry_still_loads(self):
        self.write_entries(self.entry())
        self.assertEqual(mcp_tokens.list_tokens(self.ws),
                         [{'id': 't_0123abcd', 'actor': 'codex', 'write': False,
                           'created': '2026-01-01T00:00:00Z'}])
        self.assertIsNone(mcp_tokens.verify(self.ws, 'ask_x'))


class McpTokenCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name).resolve() / 'ws'
        args = ('setup', '--workspace', str(self.ws))
        setup = legacy_result(subprocess.run([sys.executable, str(CLI), *args],
                                             capture_output=True, text=True), args)
        self.assertEqual(setup.returncode, 2, setup.stderr)

    def cli(self, *args):
        return subprocess.run([sys.executable, str(CLI), 'mcp', 'token', *map(str, args)],
                              capture_output=True, text=True)

    def test_cli_add_prints_token_once(self):
        added = self.cli('add', '--config', self.ws, '--actor', 'claude-code')
        self.assertEqual(added.returncode, 0, added.stdout + added.stderr)
        data = json.loads(added.stdout)
        self.assertEqual(data['actor'], 'claude-code')
        self.assertTrue(data['write'])
        self.assertTrue(data['token'].startswith('ask_'))

        ro = json.loads(self.cli('add', '--config', self.ws, '--actor', 'codex', '--read-only').stdout)
        self.assertFalse(ro['write'])

        listed = self.cli('list', '--config', self.ws)
        self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
        self.assertNotIn(data['token'], listed.stdout)
        self.assertNotIn(ro['token'], listed.stdout)
        items = json.loads(listed.stdout)['tokens']
        self.assertEqual([i['id'] for i in items], [data['id'], ro['id']])
        for item in items:
            self.assertNotIn('token', item)
            self.assertNotIn('sha256', item)

        revoked = self.cli('revoke', '--config', self.ws, '--id', data['id'])
        self.assertEqual(revoked.returncode, 0, revoked.stdout + revoked.stderr)
        self.assertEqual(json.loads(revoked.stdout), {'revoked': True})
        self.assertIsNone(mcp_tokens.verify(self.ws, data['token']))
        self.assertEqual(mcp_tokens.verify(self.ws, ro['token']),
                         {'actor': 'codex', 'write': False})

    def test_cli_errors_are_json(self):
        bad = self.cli('add', '--config', self.ws, '--actor', 'bad actor')
        self.assertEqual(bad.returncode, 2)
        self.assertEqual(json.loads(bad.stdout)['state'], 'error')
        unknown = self.cli('revoke', '--config', self.ws, '--id', 't_00000000')
        self.assertEqual(unknown.returncode, 2)
        self.assertIn('unknown token id', json.loads(unknown.stdout)['error'])


if __name__ == '__main__':
    unittest.main()
