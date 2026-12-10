import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import ask as askapi  # noqa: E402
from asklib import gitops  # noqa: E402
from asklib import knowledge_tools as kt  # noqa: E402
from asklib.mcp_protocol import McpServer, ToolError  # noqa: E402
from legacy_fixture import legacy_result  # noqa: E402


def note(title, body='', description='Described.'):
    head = '---\ntitle: %s\n' % title
    if description is not None:
        head += 'description: %s\n' % description
    return head + 'kind: note\nscope: work\nlifecycle_status: active\nupdated: 2026-10-07\n---\n# %s\n\n%s\n' % (title, body)


def index_text(*entries):
    lines = ''.join('- [[%s]] - %s\n' % entry for entry in entries)
    return ('---\ntitle: Projects Index\ndescription: Catalog of project notes.\nkind: index\nscope: shared\n'
            'lifecycle_status: active\nupdated: 2026-10-07\n---\n# Projects Index\n\n' + lines +
            '- [[Projects/Archive/INDEX]] - explicit historical lookup only\n\nRouting: [[knowledge-map]]\n')


def _case_insensitive_fs():
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / 'probe.txt').write_text('x')
        return (Path(tmp) / 'PROBE.TXT').exists()


CASE_INSENSITIVE = _case_insensitive_fs()

def _nfd_filesystem():
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / 'Cafe\u0301.txt').write_text('x')
        return (Path(tmp) / 'Caf\u00e9.txt').exists() and 'Cafe\u0301.txt' in os.listdir(tmp)


NFD_FS = _nfd_filesystem()


def git(ws, *args):
    proc = subprocess.run(['git', *args], cwd=str(ws), capture_output=True, text=True)
    if proc.returncode:
        raise AssertionError('git %s failed: %s%s' % (' '.join(args), proc.stdout, proc.stderr))
    return proc.stdout


class McpWriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.ws = self.base / 'ws'
        setup = legacy_result(subprocess.run(
            [sys.executable, str(ROOT / 'scripts' / 'ask.py'), 'setup', '--workspace', str(self.ws)],
            capture_output=True, text=True), ('setup', '--workspace', str(self.ws)))
        self.assertEqual(setup.returncode, 2, setup.stderr)
        git(self.ws, 'config', 'user.name', 'Test Owner')
        git(self.ws, 'config', 'user.email', 'owner@example.invalid')
        self.config = self.ws / 'ask.json'
        self.vault = self.ws / 'Knowledge Base'
        self.put('Projects/a.md', note('Alpha', 'Alpha body.'))
        self.put('Projects/INDEX.md', index_text(('Projects/a', 'Alpha')))
        git(self.ws, 'add', '-A')
        git(self.ws, '-c', 'core.hooksPath=/dev/null', 'commit', '-q', '-m', 'Seed')
        self.w = self.workspace()

    def workspace(self, can_write=True):
        return kt.Workspace(self.config, 'tester', can_write, api=askapi)

    def put(self, rel, text):
        path = self.vault / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        return path

    def sha_of(self, rel):
        return kt.content_sha((self.vault / rel).read_bytes())

    def head(self):
        return git(self.ws, 'rev-parse', 'HEAD').strip()

    def status(self):
        return git(self.ws, 'status', '--porcelain', '-uall')

    def staged(self):
        return git(self.ws, 'diff', '--cached', '--name-only')

    def snapshot(self):
        return {str(p): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in self.vault.rglob('*') if p.is_file()}

    def assert_untouched(self, before_head, before_files, before_status):
        self.assertEqual(self.head(), before_head)
        self.assertEqual(self.snapshot(), before_files)
        self.assertEqual(self.status(), before_status)
        self.assertEqual(self.staged(), '')

    def add_solo(self, content=None):
        index = (self.vault / 'Projects/INDEX.md').read_bytes()
        return [
            {'path': 'Projects/solo.md', 'content': content or note('Solo'), 'base_sha': None},
            {'path': 'Projects/INDEX.md', 'base_sha': kt.content_sha(index),
             'content': index_text(('Projects/a', 'Alpha'), ('Projects/solo', 'Solo'))},
        ]

    def test_create_note_with_index_update_commits(self):
        index = self.put('Projects/INDEX.md', index_text(('Projects/a', 'Alpha'))).read_bytes()
        result = kt.write(self.w, [
            {'path': 'Projects/b.md', 'content': note('Beta'), 'base_sha': None},
            {'path': 'Projects/INDEX.md', 'base_sha': kt.content_sha(index),
             'content': index_text(('Projects/a', 'Alpha'), ('Projects/b', 'Beta'))},
        ], 'Add Beta')
        self.assertIs(result['committed'], True)
        self.assertEqual(result['commit'], self.head())
        self.assertEqual(result['paths'], ['Projects/b.md', 'Projects/INDEX.md'])
        self.assertTrue(git(self.ws, 'log', '-1', '--format=%B').strip().endswith('ASK-Actor: tester'))
        self.assertTrue(git(self.ws, 'log', '-1', '--format=%B').startswith('Add Beta\n\nASK-Actor'))
        self.assertEqual(self.status(), '')
        self.assertEqual(kt.read(self.w, 'Projects/b.md')['content'], note('Beta'))

    def test_invalid_frontmatter_rejected_and_restored(self):
        before = (self.head(), self.snapshot(), self.status())
        with self.assertRaises(ToolError) as caught:
            kt.write(self.w, [{'path': 'Projects/New/b.md', 'content': note('Beta', description=None),
                               'base_sha': None}], 'Add Beta')
        self.assertIn('description', caught.exception.message)
        self.assertIn('description', caught.exception.details['findings'])
        self.assertFalse((self.vault / 'Projects/New').exists())
        self.assert_untouched(*before)

    def test_partial_failure_restores_all(self):
        original = (self.vault / 'Projects/a.md').read_bytes()
        before = (self.head(), self.status())
        with self.assertRaises(ToolError):
            kt.write(self.w, [
                {'path': 'Projects/a.md', 'content': note('Alpha', 'Edited.'), 'base_sha': self.sha_of('Projects/a.md')},
                {'path': 'Projects/b.md', 'content': note('Beta', description=None), 'base_sha': None},
            ], 'Edit and add')
        self.assertEqual((self.vault / 'Projects/a.md').read_bytes(), original)
        self.assertFalse((self.vault / 'Projects/b.md').exists())
        self.assertEqual((self.head(), self.status()), before)
        self.assertEqual(self.staged(), '')

    def test_stale_base_sha_conflict(self):
        old = self.sha_of('Projects/a.md')
        self.put('Projects/a.md', note('Alpha', 'Edited elsewhere.'))
        current = self.sha_of('Projects/a.md')
        edited = (self.vault / 'Projects/a.md').read_bytes()
        with self.assertRaises(ToolError) as caught:
            kt.write(self.w, [{'path': 'Projects/a.md', 'content': note('Alpha', 'Mine.'), 'base_sha': old}], 'Edit')
        message = caught.exception.message
        self.assertTrue(message.startswith('conflict: '), message)
        self.assertIn('Projects/a.md', message)
        self.assertIn(old, message)
        self.assertIn(current, message)
        self.assertEqual((self.vault / 'Projects/a.md').read_bytes(), edited)
        self.assertEqual(self.staged(), '')

    def test_concurrent_writers_conflict_instead_of_overwriting(self):
        base = self.sha_of('Projects/a.md')
        barrier = threading.Barrier(2)
        outcomes = []

        def attempt(label):
            barrier.wait()
            try:
                kt.write(self.w, [{'path': 'Projects/a.md', 'content': note('Alpha', label), 'base_sha': base}], label)
                outcomes.append(('ok', label))
            except ToolError as exc:
                outcomes.append(('error', exc.message))

        threads = [threading.Thread(target=attempt, args=(name,)) for name in ('one', 'two')]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(kind for kind, _ in outcomes), ['error', 'ok'])
        winner = [label for kind, label in outcomes if kind == 'ok'][0]
        loser = [label for kind, label in outcomes if kind == 'error'][0]
        self.assertTrue(loser.startswith('conflict: '), loser)
        self.assertIn(winner, (self.vault / 'Projects/a.md').read_text(encoding='utf-8'))
        self.assertEqual(self.status(), '')

    def test_create_when_exists_conflicts(self):
        before = (self.head(), self.snapshot(), self.status())
        with self.assertRaises(ToolError) as caught:
            kt.write(self.w, [{'path': 'Projects/a.md', 'content': note('Alpha', 'New.'), 'base_sha': None}], 'Create')
        self.assertTrue(caught.exception.message.startswith('conflict: '))
        self.assert_untouched(*before)

    def test_refusals_before_touching_disk(self):
        outside = self.base / 'outside'
        outside.mkdir()
        (self.vault / 'Projects/link').symlink_to(outside, target_is_directory=True)
        data = json.loads(self.config.read_text())
        data['access']['write'] = ['Projects']
        self.config.write_text(json.dumps(data))
        w = self.workspace()
        ok = {'content': note('X'), 'base_sha': None}
        cases = {
            'protected': [dict(ok, path='agents.md')],
            'outside write area': [dict(ok, path='Memory/x.md')],
            'runtime file': [dict(ok, path='.ask/mcp-tokens.json')],
            'not markdown': [dict(ok, path='Projects/x.txt')],
            'parent escape': [dict(ok, path='../x.md')],
            'absolute': [dict(ok, path='/etc/x.md')],
            'symlinked folder': [dict(ok, path='Projects/link/x.md')],
            'too many': [dict(ok, path='Projects/n%d.md' % i) for i in range(21)],
            'none': [],
            'oversize': [dict(ok, path='Projects/big.md', content='a' * 524289)],
            'nul byte': [dict(ok, path='Projects/nul.md', content='a\0b')],
            'repeated path': [dict(ok, path='Projects/r.md'), dict(ok, path='Projects/r.md')],
            'valid change beside a refused one': [dict(ok, path='Projects/fine.md'), dict(ok, path='agents.md')],
        }
        before = (self.head(), self.snapshot(), self.status())
        for name, changes in cases.items():
            with self.subTest(name):
                with self.assertRaises(ToolError):
                    kt.write(w, changes, 'Refused')
                self.assert_untouched(*before)
        self.assertEqual(list(outside.iterdir()), [])

    def test_content_at_the_size_limit_is_accepted(self):
        filler = kt.MAX_CONTENT_BYTES - len(note('Solo', '').encode())
        content = note('Solo', '\u00E9' * (filler // 2))
        content += 'x' * (kt.MAX_CONTENT_BYTES - len(content.encode()))
        self.assertEqual(len(content.encode()), kt.MAX_CONTENT_BYTES)
        result = kt.write(self.w, self.add_solo(content), 'Large')
        self.assertIs(result['committed'], True)

    def test_protected_notes_cannot_be_written_even_with_global_write_access(self):
        data = json.loads(self.config.read_text())
        data['access']['write'] = ['.']
        self.config.write_text(json.dumps(data))
        self.w = self.workspace()
        before = (self.head(), self.snapshot(), self.status())
        for rel in ('agents.md', 'Agents/rules/x.md', 'Agents/roster.md', 'tags.md'):
            with self.subTest(rel):
                with self.assertRaises(ToolError) as caught:
                    kt.write(self.w, [{'path': rel, 'content': note('X'), 'base_sha': None}], 'Refused')
                self.assertIn('protected', caught.exception.message)
                self.assert_untouched(*before)

    def test_case_variants_of_protected_notes_are_refused(self):
        data = json.loads(self.config.read_text())
        data['access']['write'] = ['.']
        self.config.write_text(json.dumps(data))
        self.w = self.workspace()
        before = (self.head(), self.snapshot(), self.status())
        for rel in ('Agents/Rules/x.md', 'agents/rules/x.md', 'AGENTS/RULES/x.md',
                    'Agents/Roster.md', 'Agents/Ontology.md', 'agents/ROSTER.md', 'AGENTS.md'):
            with self.subTest(rel):
                with self.assertRaises(ToolError) as caught:
                    kt.write(self.w, [{'path': rel, 'content': note('X'), 'base_sha': None}], 'Refused')
                self.assertIn('protected', caught.exception.message)
                self.assert_untouched(*before)

    @unittest.skipUnless(CASE_INSENSITIVE, 'needs a case-insensitive filesystem')
    def test_wrong_case_path_is_refused_on_read(self):
        for rel in ('Projects/A.md', 'projects/a.md', 'PROJECTS/A.md'):
            with self.subTest(rel):
                with self.assertRaises(ToolError) as caught:
                    kt.read(self.w, rel)
                self.assertIn('path case does not match existing note', caught.exception.message)
                self.assertIn('Projects/a.md', caught.exception.message)

    @unittest.skipUnless(CASE_INSENSITIVE, 'needs a case-insensitive filesystem')
    def test_wrong_case_path_is_refused_on_write_and_delete(self):
        sha = self.sha_of('Projects/a.md')
        before = (self.head(), self.snapshot(), self.status())
        for change in ({'path': 'Projects/A.md', 'content': 'no frontmatter\n', 'base_sha': sha},
                       {'path': 'Projects/A.md', 'delete': True, 'base_sha': sha}):
            with self.subTest(change):
                with self.assertRaises(ToolError) as caught:
                    kt.write(self.w, [change], 'Wrong case')
                self.assertIn('path case does not match existing note', caught.exception.message)
                self.assert_untouched(*before)

    def test_paths_equal_under_casefold_are_refused(self):
        before = (self.head(), self.snapshot(), self.status())
        with self.assertRaises(ToolError) as caught:
            kt.write(self.w, [{'path': 'Projects/n.md', 'content': note('N'), 'base_sha': None},
                              {'path': 'Projects/N.md', 'content': note('N2'), 'base_sha': None}], 'Twice')
        self.assertIn('repeat a path', caught.exception.message)
        self.assert_untouched(*before)

    @unittest.skipUnless(CASE_INSENSITIVE, 'needs a case-insensitive filesystem')
    def test_checkpoint_that_stages_nothing_for_a_changed_file_fails_and_restores(self):
        original = (self.vault / 'Projects/a.md').read_bytes()
        before = (self.head(), self.status(), self.staged())
        with self.assertRaises(gitops.GitError) as caught:
            gitops.apply_and_checkpoint(
                self.ws, [{'rel': 'Knowledge Base/Projects/A.md', 'content': b'bad\n',
                           'base_sha': kt.content_sha(original)}], 'Wrong case', lambda: None, 'tester')
        self.assertIn('not staged', str(caught.exception))
        self.assertEqual((self.vault / 'Projects/a.md').read_bytes(), original)
        self.assertEqual((self.head(), self.status(), self.staged()), before)

    @unittest.skipUnless(NFD_FS, 'needs a filesystem that stores decomposed names but opens composed ones')
    def test_nfd_stored_note_is_readable_and_writable_by_its_nfc_name(self):
        nfd, nfc = 'Projects/Cafe\u0301.md', 'Projects/Caf\u00e9.md'
        git(self.ws, 'config', 'core.precomposeunicode', 'true')
        self.put(nfd, note('Cafe', 'Coffee.'))
        self.put('Projects/INDEX.md', index_text(('Projects/a', 'Alpha'), ('Projects/Caf\u00e9', 'Cafe')))
        git(self.ws, 'add', '-A')
        git(self.ws, '-c', 'core.hooksPath=/dev/null', 'commit', '-q', '-m', 'Add cafe')
        self.assertIn('Caf\u00e9.md', git(self.ws, '-c', 'core.quotePath=false', 'ls-files'))
        self.assertEqual(kt.read(self.w, nfc)['content'], note('Cafe', 'Coffee.'))
        self.assertEqual(kt.read(self.w, nfd)['content'], note('Cafe', 'Coffee.'))
        result = kt.write(self.w, [{'path': nfc, 'content': note('Cafe', 'Tea.'),
                                    'base_sha': self.sha_of(nfc)}], 'Edit cafe')
        self.assertIs(result['committed'], True)
        self.assertEqual(result['commit'], self.head())
        self.assertEqual(self.status(), '')
        self.assertEqual(kt.read(self.w, nfc)['content'], note('Cafe', 'Tea.'))

    @unittest.skipUnless(NFD_FS, 'needs a filesystem that stores decomposed names but opens composed ones')
    def test_nfd_spelled_write_to_an_nfd_stored_note_commits(self):
        nfd = 'Projects/Cafe\u0301.md'
        git(self.ws, 'config', 'core.precomposeunicode', 'true')
        self.put(nfd, note('Cafe', 'Coffee.'))
        self.put('Projects/INDEX.md', index_text(('Projects/a', 'Alpha'), ('Projects/Caf\u00e9', 'Cafe')))
        git(self.ws, 'add', '-A')
        git(self.ws, '-c', 'core.hooksPath=/dev/null', 'commit', '-q', '-m', 'Add cafe')
        result = kt.write(self.w, [{'path': nfd, 'content': note('Cafe', 'Tea.'),
                                    'base_sha': self.sha_of(nfd)}], 'Edit cafe')
        self.assertIs(result['committed'], True)
        self.assertEqual(self.status(), '')

    def test_interrupt_while_git_commit_finishes_keeps_the_landed_commit(self):
        real_git = gitops._git
        head = self.head()

        def commit_then_interrupt(ws, *args, **kwargs):
            proc = real_git(ws, *args, **kwargs)
            if args and args[0] == 'commit':
                raise KeyboardInterrupt
            return proc

        with mock.patch.object(gitops, '_git', commit_then_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                kt.write(self.w, self.add_solo(), 'Add solo')
        self.assertNotEqual(self.head(), head)
        self.assertTrue(git(self.ws, 'log', '-1', '--format=%B').startswith('Add solo\n\nASK-Actor'))
        self.assertEqual(self.sha_of('Projects/solo.md'), kt.content_sha(note('Solo').encode('utf-8')))
        self.assertIn('Projects/solo', (self.vault / 'Projects/INDEX.md').read_text(encoding='utf-8'))
        self.assertEqual(self.status(), '')
        self.assertFalse((self.ws / '.ask' / 'gitops.lock').exists())

    def test_commit_error_after_the_commit_landed_reports_it_committed(self):
        real_git = gitops._git

        def commit_then_time_out(ws, *args, **kwargs):
            proc = real_git(ws, *args, **kwargs)
            if args and args[0] == 'commit':
                raise gitops.GitError('git commit timed out')
            return proc

        with mock.patch.object(gitops, '_git', commit_then_time_out):
            result = kt.write(self.w, self.add_solo(), 'Add solo')
        self.assertIs(result['committed'], True)
        self.assertEqual(result['commit'], self.head())
        self.assertIs(result['backup_pending'], True)
        self.assertEqual(result['reason'], 'commit-interrupted')
        self.assertEqual(self.status(), '')

    def test_interrupt_before_git_commit_finishes_still_restores(self):
        real_git = gitops._git
        head = self.head()
        contents = {name: data for name, (data, _) in self.snapshot().items()}

        def interrupt_instead_of_commit(ws, *args, **kwargs):
            if args and args[0] == 'commit':
                raise KeyboardInterrupt
            return real_git(ws, *args, **kwargs)

        with mock.patch.object(gitops, '_git', interrupt_instead_of_commit):
            with self.assertRaises(KeyboardInterrupt):
                kt.write(self.w, self.add_solo(), 'Add solo')
        self.assertEqual(self.head(), head)
        self.assertEqual({name: data for name, (data, _) in self.snapshot().items()}, contents)
        self.assertEqual((self.status(), self.staged()), ('', ''))
        self.assertFalse((self.ws / '.ask' / 'gitops.lock').exists())

    def test_disk_error_reports_nothing_written_and_leaves_no_trace(self):
        before = (self.head(), self.snapshot(), self.status())
        with mock.patch.object(gitops, '_write_atomic', side_effect=OSError(28, 'No space left on device')):
            with self.assertRaises(ToolError) as caught:
                kt.write(self.w, [{'path': 'Projects/n.md', 'content': note('N'), 'base_sha': None}], 'Add')
        self.assertTrue(caught.exception.message.startswith('write failed, nothing was written: '))
        self.assertIn('No space left on device', caught.exception.message)
        self.assert_untouched(*before)

    def test_disk_error_after_the_commit_does_not_claim_nothing_was_written(self):
        with mock.patch.object(gitops, '_push', side_effect=OSError(5, 'Input/output error')):
            with self.assertRaises(ToolError) as caught:
                kt.write(self.w, self.add_solo(), 'Add solo')
        self.assertIn('was committed', caught.exception.message)
        self.assertNotIn('nothing was written', caught.exception.message)
        self.assertTrue((self.vault / 'Projects/solo.md').exists())

    def test_failed_restore_stays_a_distinct_error(self):
        original = (self.vault / 'Projects/a.md').read_bytes()
        with mock.patch.object(gitops, '_write_atomic', side_effect=OSError(28, 'No space left on device')):
            with self.assertRaises(ToolError) as caught:
                kt.write(self.w, [{'path': 'Projects/a.md', 'content': note('Alpha', 'Edited.'),
                                   'base_sha': kt.content_sha(original)}], 'Edit')
        self.assertIn('could not restore', caught.exception.message)
        self.assertNotIn('nothing was written', caught.exception.message)

    def test_read_only_actor_has_no_write_tool(self):
        names = [t.name for t in kt.build_tools(self.workspace(can_write=False))]
        self.assertNotIn('ask_write', names)
        self.assertIn('ask_write', [t.name for t in kt.build_tools(self.w)])
        with self.assertRaises(ToolError):
            kt.write(self.workspace(can_write=False), [{'path': 'Projects/b.md', 'content': note('B'), 'base_sha': None}], 'x')

    def test_delete_with_index_update_commits(self):
        index = (self.vault / 'Projects/INDEX.md').read_bytes()
        result = kt.write(self.w, [
            {'path': 'Projects/a.md', 'delete': True, 'base_sha': self.sha_of('Projects/a.md')},
            {'path': 'Projects/INDEX.md', 'base_sha': kt.content_sha(index), 'content': index_text()},
        ], 'Remove Alpha')
        self.assertIs(result['committed'], True)
        self.assertFalse((self.vault / 'Projects/a.md').exists())
        self.assertIn('delete mode', git(self.ws, 'show', '--stat', '--summary', 'HEAD'))
        self.assertIn('Knowledge Base/Projects/a.md', git(self.ws, 'show', '--stat', 'HEAD'))
        self.assertEqual(self.status(), '')

    def test_delete_linked_note_rejected_and_restored(self):
        self.put('Projects/b.md', note('Beta', 'See [[Projects/a]].'))
        self.put('Projects/INDEX.md', index_text(('Projects/a', 'Alpha'), ('Projects/b', 'Beta')))
        git(self.ws, 'add', '-A')
        git(self.ws, 'commit', '-q', '-m', 'Add Beta')
        original = (self.vault / 'Projects/a.md').read_bytes()
        index = (self.vault / 'Projects/INDEX.md').read_bytes()
        head = self.head()
        with self.assertRaises(ToolError) as caught:
            kt.write(self.w, [
                {'path': 'Projects/a.md', 'delete': True, 'base_sha': kt.content_sha(original)},
                {'path': 'Projects/INDEX.md', 'base_sha': kt.content_sha(index),
                 'content': index_text(('Projects/b', 'Beta'))},
            ], 'Remove Alpha')
        self.assertIn('Projects/b.md', caught.exception.details['findings'])
        self.assertIn('Projects/a', caught.exception.details['findings'])
        self.assertEqual((self.vault / 'Projects/a.md').read_bytes(), original)
        self.assertEqual((self.vault / 'Projects/INDEX.md').read_bytes(), index)
        self.assertEqual(self.head(), head)
        self.assertEqual(self.staged(), '')
        self.assertEqual(self.status(), '')

    def test_delete_requires_base_sha(self):
        before = (self.head(), self.snapshot(), self.status())
        for change in ({'path': 'Projects/a.md', 'delete': True},
                       {'path': 'Projects/a.md', 'delete': True, 'base_sha': None}):
            with self.assertRaises(ToolError):
                kt.write(self.w, [change], 'Delete')
            self.assert_untouched(*before)
        with self.assertRaises(ToolError) as caught:
            kt.write(self.w, [{'path': 'Projects/a.md', 'delete': True, 'base_sha': '0' * 40}], 'Delete')
        self.assertTrue(caught.exception.message.startswith('conflict: '))
        self.assert_untouched(*before)

    def test_message_with_control_characters_is_refused_up_front(self):
        before = (self.head(), self.snapshot(), self.status())
        cases = {'a\0b': 'NUL byte', 'a\x01b': 'control character U+0001', 'a\x7fb': 'control character U+007F',
                 'a\rb': 'control character U+000D', 'a\x1bb': 'control character U+001B',
                 'a\x85b': 'control character U+0085', 'a\ud800b': 'valid UTF-8 text'}
        for bad, expected in cases.items():
            with self.subTest(repr(bad)):
                with self.assertRaises(ToolError) as caught:
                    kt.write(self.w, self.add_solo(), bad)
                self.assertTrue(caught.exception.message.startswith('message '), caught.exception.message)
                self.assertIn(expected, caught.exception.message)
                self.assert_untouched(*before)

    def test_message_with_a_nul_byte_is_a_tool_error_not_an_internal_error(self):
        server = McpServer(kt.build_tools(self.w), 'instructions')
        reply = server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
            'name': 'ask_write', 'arguments': {'message': 'a\0b', 'changes': self.add_solo()}}})
        self.assertNotIn('error', reply)
        self.assertIs(reply['result']['isError'], True)
        self.assertIn('NUL', reply['result']['structuredContent']['error'])

    def test_multiline_message_with_tabs_is_accepted(self):
        result = kt.write(self.w, self.add_solo(), 'Add solo\n\n\tbecause it is needed')
        self.assertIs(result['committed'], True)
        self.assertTrue(git(self.ws, 'log', '-1', '--format=%B').startswith('Add solo\n\n\tbecause it is needed\n'))

    def test_deleting_an_untracked_note_is_refused_and_the_file_kept(self):
        loose = self.put('Projects/loose.md', note('Loose', 'Never committed.'))
        content = loose.read_bytes()
        before = (self.head(), self.snapshot(), self.status())
        with self.assertRaises(ToolError) as caught:
            kt.write(self.w, [{'path': 'Projects/loose.md', 'delete': True, 'base_sha': kt.content_sha(content)}], 'Drop')
        self.assertEqual(caught.exception.message,
                         'Projects/loose.md is not tracked by git; nothing to delete over MCP')
        self.assertEqual(loose.read_bytes(), content)
        self.assert_untouched(*before)

    def test_delete_missing_note_conflicts(self):
        with self.assertRaises(ToolError) as caught:
            kt.write(self.w, [{'path': 'Projects/none.md', 'delete': True, 'base_sha': '0' * 40}], 'Delete')
        self.assertTrue(caught.exception.message.startswith('conflict: '))
        self.assertIn('absent', caught.exception.message)

    def test_push_failure_keeps_commit(self):
        git(self.ws, 'remote', 'add', 'origin', str(self.base / 'unreachable.git'))
        result = kt.write(self.w, self.add_solo(), 'Add solo')
        self.assertIs(result['committed'], True)
        self.assertIs(result['backup_pending'], True)
        self.assertIs(result['pushed'], False)
        self.assertEqual(result['commit'], self.head())
        self.assertEqual(result['reason'], 'remote-refused')
        self.assertEqual(self.status(), '')

    def test_no_remote_commit_reports_backup_pending(self):
        result = kt.write(self.w, self.add_solo(), 'Add solo')
        self.assertIs(result['committed'], True)
        self.assertIs(result['backup_pending'], True)

    def test_unchanged_content_commits_nothing(self):
        before = self.head()
        result = kt.write(self.w, [{'path': 'Projects/a.md', 'content': note('Alpha', 'Alpha body.'),
                                    'base_sha': self.sha_of('Projects/a.md')}], 'Same')
        self.assertIs(result['committed'], False)
        self.assertEqual(self.head(), before)
        self.assertEqual(self.status(), '')

    def test_autocrlf_rewrite_of_identical_content_commits_nothing(self):
        git(self.ws, 'config', 'core.autocrlf', 'true')
        crlf = note('Alpha', 'Alpha body.\nSecond line.').replace('\n', '\r\n')
        (self.vault / 'Projects/a.md').write_bytes(crlf.encode('utf-8'))
        git(self.ws, 'add', '-A')
        git(self.ws, '-c', 'core.hooksPath=/dev/null', 'commit', '-q', '-m', 'CRLF note')
        self.assertEqual(self.status(), '')
        head = self.head()
        result = kt.write(self.w, [{'path': 'Projects/a.md', 'content': crlf, 'base_sha': self.sha_of('Projects/a.md')}], 'Same')
        self.assertIs(result['committed'], False)
        self.assertEqual(result['reason'], 'no-changes')
        self.assertEqual(self.head(), head)
        self.assertEqual((self.status(), self.staged()), ('', ''))

    def test_autocrlf_still_commits_a_real_change(self):
        git(self.ws, 'config', 'core.autocrlf', 'true')
        crlf = note('Alpha', 'Alpha with CRLF.').replace('\n', '\r\n')
        (self.vault / 'Projects/a.md').write_bytes(crlf.encode('utf-8'))
        git(self.ws, 'add', '-A')
        git(self.ws, '-c', 'core.hooksPath=/dev/null', 'commit', '-q', '-m', 'CRLF note')
        edited = note('Alpha', 'Edited.').replace('\n', '\r\n')
        result = kt.write(self.w, [{'path': 'Projects/a.md', 'content': edited, 'base_sha': self.sha_of('Projects/a.md')}], 'Edit')
        self.assertIs(result['committed'], True)
        self.assertEqual(self.status(), '')

    @unittest.skipIf(os.name == 'nt', 'needs a POSIX shell filter')
    def test_clean_filter_that_normalises_content_makes_a_rewrite_a_no_op(self):
        git(self.ws, 'config', 'filter.trim.clean', "sed 's/[ ]*$//'")
        (self.ws / '.gitattributes').write_text('*.md filter=trim\n')
        git(self.ws, 'add', '-A')
        git(self.ws, '-c', 'core.hooksPath=/dev/null', 'commit', '-q', '-m', 'Filter')
        head = self.head()
        padded = note('Alpha', 'Alpha body.   ')
        result = kt.write(self.w, [{'path': 'Projects/a.md', 'content': padded, 'base_sha': self.sha_of('Projects/a.md')}], 'Pad')
        self.assertIs(result['committed'], False)
        self.assertEqual(result['reason'], 'no-changes')
        self.assertEqual(self.head(), head)
        self.assertEqual(self.staged(), '')

    def test_writing_head_bytes_over_a_locally_edited_note_commits_nothing(self):
        head_bytes = (self.vault / 'Projects/a.md').read_bytes()
        self.put('Projects/a.md', note('Alpha', 'Local edit.'))
        head = self.head()
        result = kt.write(self.w, [{'path': 'Projects/a.md', 'content': head_bytes.decode('utf-8'),
                                    'base_sha': self.sha_of('Projects/a.md')}], 'Revert')
        self.assertIs(result['committed'], False)
        self.assertEqual(result['reason'], 'no-changes')
        self.assertEqual((self.vault / 'Projects/a.md').read_bytes(), head_bytes)
        self.assertEqual(self.head(), head)
        self.assertEqual(self.status(), '')
        self.assertEqual(self.staged(), '')

    def test_failed_commit_unstages_and_restores(self):
        hook = self.ws / '.ask' / 'hooks' / 'pre-commit'
        hook.write_text('#!/bin/sh\necho blocked >&2\nexit 1\n')
        hook.chmod(0o755)
        original = (self.vault / 'Projects/a.md').read_bytes()
        head = self.head()
        with self.assertRaises(ToolError):
            kt.write(self.w, [{'path': 'Projects/a.md', 'content': note('Alpha', 'Edited.'),
                               'base_sha': kt.content_sha(original)}], 'Edit')
        self.assertEqual((self.vault / 'Projects/a.md').read_bytes(), original)
        self.assertEqual(self.head(), head)
        self.assertEqual(self.staged(), '')

    def test_restore_runs_even_when_unstaging_fails(self):
        original = (self.vault / 'Projects/a.md').read_bytes()
        broken = note('Alpha', 'Edited.').replace('kind: note\n', '')
        with mock.patch.object(gitops, '_unstage', side_effect=gitops.GitError('git timed out')):
            with self.assertRaises(ToolError):
                kt.write(self.w, [
                    {'path': 'Projects/a.md', 'content': broken, 'base_sha': kt.content_sha(original)},
                    {'path': 'Projects/new.md', 'content': note('New'), 'base_sha': None},
                ], 'Edit')
        self.assertEqual((self.vault / 'Projects/a.md').read_bytes(), original)
        self.assertFalse((self.vault / 'Projects/new.md').exists())

    def test_outside_commit_during_failed_validation_is_not_reported_as_committed(self):
        original = (self.vault / 'Projects/a.md').read_bytes()

        def validator_with_outside_commit(api, cp, staged=True):
            (self.ws / 'outside.txt').write_text('x')
            git(self.ws, '-c', 'core.hooksPath=/dev/null', 'commit', '-q', '--allow-empty', '-m', 'Outside')
            raise askapi.AskError('boom')

        with mock.patch.object(kt.v1, '_assert_valid', validator_with_outside_commit):
            with self.assertRaises(ToolError) as caught:
                kt.write(self.w, [{'path': 'Projects/a.md', 'content': 'garbage\n',
                                   'base_sha': kt.content_sha(original)}], 'Edit')
        self.assertIn('boom', caught.exception.message)
        self.assertEqual((self.vault / 'Projects/a.md').read_bytes(), original)
        self.assertEqual(self.staged(), '')

    def test_restore_keeps_a_note_the_owner_edited_during_the_write(self):
        original = (self.vault / 'Projects/a.md').read_bytes()
        human = note('Alpha', 'Typed in Obsidian meanwhile.').encode('utf-8')
        head = self.head()

        def validator_while_owner_edits(api, cp, staged=True):
            (self.vault / 'Projects/a.md').write_bytes(human)
            raise askapi.AskError('boom')

        with mock.patch.object(kt.v1, '_assert_valid', validator_while_owner_edits):
            with self.assertRaises(ToolError) as caught:
                kt.write(self.w, [
                    {'path': 'Projects/a.md', 'content': note('Alpha', 'Edited.'), 'base_sha': kt.content_sha(original)},
                    {'path': 'Projects/new.md', 'content': note('New'), 'base_sha': None},
                ], 'Edit')
        self.assertEqual((self.vault / 'Projects/a.md').read_bytes(), human)
        self.assertFalse((self.vault / 'Projects/new.md').exists())
        self.assertEqual(caught.exception.details['not_restored'],
                         [{'path': 'Projects/a.md', 'reason': 'changed on disk during the write'}])
        self.assertEqual(caught.exception.details['findings'], 'boom')
        self.assertIn('Projects/a.md', caught.exception.message)
        self.assertNotIn('nothing was written', caught.exception.message)
        self.assertEqual(self.staged(), '')
        self.assertEqual(self.head(), head)
        self.assertEqual(git(self.ws, 'diff', '--name-only').strip(), 'Knowledge Base/Projects/a.md')

    def test_restore_keeps_a_note_the_owner_recreated_after_a_delete(self):
        original = (self.vault / 'Projects/a.md').read_bytes()
        human = note('Alpha', 'Back from the owner.').encode('utf-8')

        def validator_while_owner_edits(api, cp, staged=True):
            (self.vault / 'Projects/a.md').write_bytes(human)
            raise askapi.AskError('boom')

        with mock.patch.object(kt.v1, '_assert_valid', validator_while_owner_edits):
            with self.assertRaises(ToolError) as caught:
                kt.write(self.w, [{'path': 'Projects/a.md', 'delete': True, 'base_sha': kt.content_sha(original)}], 'Drop')
        self.assertEqual((self.vault / 'Projects/a.md').read_bytes(), human)
        self.assertEqual([item['path'] for item in caught.exception.details['not_restored']], ['Projects/a.md'])
        self.assertEqual(self.staged(), '')

    def test_restore_keeps_an_owner_edit_after_an_interrupt_and_names_it(self):
        original = (self.vault / 'Projects/a.md').read_bytes()
        human = b'owner text\n'

        def interrupted_while_owner_edits(ws, *args, **kwargs):
            raise_after = args and args[0] == 'diff'
            if raise_after:
                (self.vault / 'Projects/a.md').write_bytes(human)
                raise KeyboardInterrupt
            return real_git(ws, *args, **kwargs)

        real_git = gitops._git
        with mock.patch.object(gitops, '_git', interrupted_while_owner_edits):
            with self.assertRaises(KeyboardInterrupt) as caught:
                gitops.apply_and_checkpoint(
                    self.ws, [{'rel': 'Knowledge Base/Projects/a.md', 'content': b'ASK text\n',
                               'base_sha': kt.content_sha(original)}], 'Edit', lambda: None, 'tester')
        self.assertEqual((self.vault / 'Projects/a.md').read_bytes(), human)
        self.assertEqual(caught.exception.not_restored,
                         [{'path': 'Knowledge Base/Projects/a.md', 'reason': 'changed on disk during the write'}])
        self.assertEqual(self.staged(), '')
        self.assertFalse((self.ws / '.ask' / 'gitops.lock').exists())

    def test_untouched_files_are_still_restored_beside_an_owner_edit(self):
        original = (self.vault / 'Projects/a.md').read_bytes()
        index = (self.vault / 'Projects/INDEX.md').read_bytes()
        human = note('Index', 'owner').encode('utf-8')

        def validator_while_owner_edits(api, cp, staged=True):
            (self.vault / 'Projects/INDEX.md').write_bytes(human)
            raise askapi.AskError('boom')

        with mock.patch.object(kt.v1, '_assert_valid', validator_while_owner_edits):
            with self.assertRaises(ToolError):
                kt.write(self.w, [
                    {'path': 'Projects/a.md', 'content': note('Alpha', 'Edited.'), 'base_sha': kt.content_sha(original)},
                    {'path': 'Projects/INDEX.md', 'content': index_text(), 'base_sha': kt.content_sha(index)},
                ], 'Edit')
        self.assertEqual((self.vault / 'Projects/a.md').read_bytes(), original)
        self.assertEqual((self.vault / 'Projects/INDEX.md').read_bytes(), human)

    def test_interrupt_after_the_commit_keeps_the_committed_files(self):
        with mock.patch.object(gitops, '_push', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                kt.write(self.w, self.add_solo(), 'Add solo')
        self.assertTrue((self.vault / 'Projects/solo.md').exists())
        self.assertEqual(self.status(), '')


if __name__ == '__main__':
    unittest.main()
