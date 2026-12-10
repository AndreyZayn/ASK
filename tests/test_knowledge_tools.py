import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import ask as askapi  # noqa: E402
from asklib import knowledge_tools as kt  # noqa: E402
from asklib.mcp_protocol import ToolError  # noqa: E402
from test_runtime import init_workspace  # noqa: E402


def note(title, description, body=''):
    return '---\ntitle: %s\ndescription: %s\nkind: note\nscope: work\nlifecycle_status: active\nupdated: 2026-10-07\n---\n%s' % (
        title, description, body)


class KnowledgeToolsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.ws = init_workspace(self.base)
        self.config = self.ws / 'ask.json'
        self.vault = self.ws / 'Knowledge Base'
        (self.vault / 'Projects').mkdir(exist_ok=True)
        (self.vault / 'Notes').mkdir(exist_ok=True)

    def put(self, rel, text):
        path = self.vault / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        return path

    def workspace(self, read=None):
        if read is not None:
            data = json.loads(self.config.read_text())
            data['access']['read'] = read
            self.config.write_text(json.dumps(data))
        return kt.Workspace(self.config, 'tester', False, api=askapi)

    def test_bootstrap_order_and_sha(self):
        w = self.workspace()
        result = kt.bootstrap(w)
        self.assertEqual(result['today'], date.today().isoformat())
        self.assertEqual([f['path'] for f in result['files']], w.ctx['bootstrap_files'])
        for entry in result['files']:
            path = self.vault / entry['path']
            expected = subprocess.run(['git', 'hash-object', str(path)], capture_output=True,
                                      text=True, check=True).stdout.strip()
            self.assertEqual(entry['sha'], expected)
            self.assertEqual(entry['content'], path.read_text(encoding='utf-8'))

    def test_content_sha_matches_git_blob(self):
        self.assertEqual(kt.content_sha(b''), 'e69de29bb2d1d6434b8b29ae775ad8c2e48c5391')

    def test_search_ranks_title_over_body(self):
        self.put('Projects/a.md', note('Lantern plan', 'Alpha'))
        self.put('Projects/b.md', note('Beta', 'Other', 'lantern, lantern and a lantern.\n'))
        results = kt.search(self.workspace(), 'lantern')['results']
        self.assertEqual([r['path'] for r in results], ['Projects/a.md', 'Projects/b.md'])
        self.assertEqual(results[0]['title'], 'Lantern plan')
        self.assertEqual(results[0]['score'], 5)
        self.assertEqual(results[1]['score'], 3)

    def test_search_field_weights_and_body_cap(self):
        self.put('Projects/desc.md', note('Zed', 'about a lantern'))
        self.put('Projects/many.md', note('Zed', 'Zed', 'lantern ' * 40))
        self.put('Projects/lantern.md', note('Zed', 'Zed'))
        scores = {r['path']: r['score'] for r in kt.search(self.workspace(), 'LANTERN')['results']}
        self.assertEqual(scores, {'Projects/desc.md': 3, 'Projects/many.md': 10, 'Projects/lantern.md': 2})

    def test_search_terms_are_anded(self):
        self.put('Projects/both.md', note('Red lantern', 'Z', 'a copper kettle'))
        self.put('Projects/one.md', note('Red lantern', 'Z', 'nothing else'))
        results = kt.search(self.workspace(), 'lantern KETTLE')['results']
        self.assertEqual([r['path'] for r in results], ['Projects/both.md'])

    def test_search_title_falls_back_to_heading(self):
        self.put('Notes/plain.md', '# Heading title\n\nwords about lantern here\n')
        (result,) = kt.search(self.workspace(), 'lantern')['results']
        self.assertEqual((result['title'], result['description']), ('Heading title', ''))

    def test_search_heading_title_keeps_trailing_s_and_drops_trailing_spaces(self):
        self.put('Notes/plans.md', '# Lantern plans\n\nlantern body\n')
        self.put('Notes/spaced.md', '# Notes   \n\nlantern body\n')
        titles = {r['path']: r['title'] for r in kt.search(self.workspace(), 'lantern')['results']}
        self.assertEqual(titles, {'Notes/plans.md': 'Lantern plans', 'Notes/spaced.md': 'Notes'})

    def test_search_snippet_and_limit(self):
        for i in range(3):
            self.put('Notes/n%d.md' % i, note('T%d' % i, 'D', ('filler ' * 80) + 'the lantern glows ' + ('more ' * 80)))
        w = self.workspace()
        results = kt.search(w, 'lantern')['results']
        self.assertEqual(len(results), 3)
        for r in results:
            self.assertLessEqual(len(r['snippet']), 160)
            self.assertIn('lantern', r['snippet'].lower())
        self.assertEqual(len(kt.search(w, 'lantern', limit=1)['results']), 1)
        for bad in (0, 51, '5', True):
            with self.assertRaises(ToolError):
                kt.search(w, 'lantern', limit=bad)
        for bad in ('', '   ', None):
            with self.assertRaises(ToolError):
                kt.search(w, bad)

    def test_search_respects_access_read_and_prefix(self):
        self.put('Projects/a.md', note('Lantern a', 'D'))
        self.put('Notes/b.md', note('Lantern b', 'D'))
        self.put('Projects/Sub/c.md', note('Lantern c', 'D'))
        self.put('Projectsish/d.md', note('Lantern d', 'D'))
        self.put('.hidden/e.md', note('Lantern e', 'D'))
        w = self.workspace(read=['Projects', 'Projectsish', 'Notes', '.hidden', 'date.md', 'INDEX.md', 'agents.md', 'knowledge-map.md'])
        paths = lambda **kw: sorted(r['path'] for r in kt.search(w, 'lantern', **kw)['results'])
        self.assertEqual(paths(), ['Notes/b.md', 'Projects/Sub/c.md', 'Projects/a.md', 'Projectsish/d.md'])
        self.assertEqual(paths(path_prefix='Projects'), ['Projects/Sub/c.md', 'Projects/a.md'])
        self.assertEqual(paths(path_prefix='Projects/'), ['Projects/Sub/c.md', 'Projects/a.md'])
        with self.assertRaises(ToolError):
            kt.search(w, 'lantern', path_prefix='../Projects')

        narrow = self.workspace(read=['Projects/Sub', 'date.md', 'INDEX.md', 'agents.md', 'knowledge-map.md'])
        self.assertEqual([r['path'] for r in kt.search(narrow, 'lantern')['results']], ['Projects/Sub/c.md'])

    def test_search_skips_symlinks(self):
        real = self.base / 'outside'
        real.mkdir()
        (real / 'x.md').write_text(note('Lantern x', 'D'), encoding='utf-8')
        (self.vault / 'link').symlink_to(real, target_is_directory=True)
        (self.vault / 'Notes' / 'file-link.md').symlink_to(real / 'x.md')
        self.assertEqual(kt.search(self.workspace(), 'lantern')['results'], [])

    def test_read_rejects(self):
        outside = self.base / 'outside'
        outside.mkdir()
        (outside / 'x.md').write_text('secret', encoding='utf-8')
        (self.vault / 'link').symlink_to(outside, target_is_directory=True)
        self.put('Notes/note.txt', 'text')
        self.put('Notes/ok.md', 'fine')
        self.put('Private/p.md', 'private')
        self.put('.hidden/h.md', 'hidden')
        w = self.workspace()
        for bad in ('../x.md', str(outside / 'x.md'), '/etc/passwd.md', 'Notes/note.txt', 'link/x.md',
                    '.hidden/h.md', 'Notes/missing.md', 'Notes', '', 'Notes\\ok.md', None, 3):
            with self.subTest(path=bad):
                with self.assertRaises(ToolError):
                    kt.read(w, bad)
        self.assertEqual(kt.read(w, 'Private/p.md')['content'], 'private')
        narrow = self.workspace(read=['Notes', 'date.md', 'INDEX.md', 'agents.md', 'knowledge-map.md'])
        with self.assertRaises(ToolError):
            kt.read(narrow, 'Private/p.md')
        self.assertEqual(kt.read(narrow, 'Notes/ok.md')['content'], 'fine')

    def test_read_rejects_symlinked_file(self):
        target = self.put('Notes/real.md', 'real')
        (self.vault / 'Notes' / 'alias.md').symlink_to(target)
        with self.assertRaises(ToolError):
            kt.read(self.workspace(), 'Notes/alias.md')

    def test_read_returns_sha(self):
        path = self.put('Notes/ok.md', 'caf\u00e9\n')
        result = kt.read(self.workspace(), 'Notes/ok.md')
        expected = subprocess.run(['git', 'hash-object', str(path)], capture_output=True, text=True,
                                  check=True).stdout.strip()
        self.assertEqual(result, {'path': 'Notes/ok.md', 'content': 'caf\u00e9\n', 'sha': expected})

    def test_tools_registered_by_write_access(self):
        read_only = kt.build_tools(self.workspace())
        self.assertEqual([t.name for t in read_only], ['ask_bootstrap', 'ask_search', 'ask_read'])
        self.put('Notes/ok.md', note('Lantern', 'D'))
        by_name = {t.name: t for t in read_only}
        self.assertEqual(by_name['ask_read'].handler({'path': 'Notes/ok.md'})['path'], 'Notes/ok.md')
        self.assertEqual(len(by_name['ask_search'].handler({'query': 'lantern'})['results']), 1)
        self.assertEqual(len(by_name['ask_bootstrap'].handler({})['files']), 4)
        with self.assertRaises(ToolError):
            by_name['ask_search'].handler({})

    def test_instructions_cover_the_protocol(self):
        for phrase in ('ask_bootstrap', 'agents.md', 'base_sha', 'INDEX', 'ask_write'):
            self.assertIn(phrase, kt.SERVER_INSTRUCTIONS)


if __name__ == '__main__':
    unittest.main()
