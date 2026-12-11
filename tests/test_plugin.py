import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1]
PLUGIN = SOURCE / 'plugin'
sys.path.insert(0, str(SOURCE / 'scripts'))
import privacy_check  # noqa: E402

JSON_FILES = ['.claude-plugin/marketplace.json', '.agents/plugins/marketplace.json',
              'plugin/.claude-plugin/plugin.json', 'plugin/.codex-plugin/plugin.json',
              'plugin/.mcp.json', 'plugin/.codex-mcp.json', 'plugin/hooks/hooks.json']
STUB = 'import sys\nprint(" ".join(sys.argv[1:]))\n'
CONFIGURED = ('ASK knowledge base: %s. Before task work, call the ask_bootstrap tool (or read date.md, '
              'INDEX.md, agents.md, knowledge-map.md in that order) and follow agents.md.\n')
UNCONFIGURED = 'ASK is installed but no workspace is configured. Run the ask:setup skill.\n'


def load(rel):
    return json.loads((SOURCE / rel).read_text(encoding='utf-8'))


class PluginTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / 'home'
        (self.home / '.config/ask').mkdir(parents=True)

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if k != 'ASK_WORKSPACE'}
        env['HOME'] = str(self.home)
        env.update(extra)
        return env

    def workspace(self, name, marker='system/install-manifest.json'):
        ws = self.root / name
        (ws / 'system/scripts').mkdir(parents=True)
        (ws / 'system/scripts/ask.py').write_text(STUB, encoding='utf-8')
        (ws / marker).write_text('{}', encoding='utf-8')
        return ws

    def point_at(self, ws):
        (self.home / '.config/ask/workspace').write_text('%s\nignored second line\n' % ws, encoding='utf-8')

    def launch(self, config, env):
        server = load(config)['mcpServers']['ask']
        return subprocess.run([server['command']] + server['args'], text=True, capture_output=True, env=env, timeout=30)

    def hook(self, env):
        return subprocess.run([sys.executable, str(PLUGIN / 'hooks/session_start.py')],
                              text=True, capture_output=True, env=env, timeout=30)

    def test_manifests_parse_and_reference_existing_files(self):
        for rel in JSON_FILES:
            self.assertIsInstance(load(rel), dict, rel)
        claude_source = SOURCE / load('.claude-plugin/marketplace.json')['plugins'][0]['source']
        codex_source = SOURCE / load('.agents/plugins/marketplace.json')['plugins'][0]['source']['path']
        self.assertTrue((claude_source / '.claude-plugin/plugin.json').is_file())
        self.assertTrue((codex_source / '.codex-plugin/plugin.json').is_file())
        codex = load('plugin/.codex-plugin/plugin.json')
        for key in ('skills', 'mcpServers'):
            self.assertTrue((PLUGIN / codex[key]).exists(), codex[key])
        commands = [h['command'] for entry in load('plugin/hooks/hooks.json')['hooks']['SessionStart']
                    for h in entry['hooks']]
        self.assertTrue(commands)
        for command in commands:
            for rel in re.findall(r'\$\{CLAUDE_PLUGIN_ROOT\}/([^"\s]+)', command):
                self.assertTrue((PLUGIN / rel).is_file(), rel)

    def test_runtime_configs_differ_only_in_actor(self):
        claude = json.dumps(load('plugin/.mcp.json'))
        codex = json.dumps(load('plugin/.codex-mcp.json'))
        self.assertEqual(claude.replace('--actor claude-code', '--actor codex'), codex)

    def test_skills_have_frontmatter(self):
        for name in ('setup', 'connect-agent'):
            text = (PLUGIN / 'skills' / name / 'SKILL.md').read_text(encoding='utf-8')
            front = text.split('---\n')[1]
            self.assertTrue(text.startswith('---\n'))
            self.assertIn('name: %s\n' % name, front)
            self.assertRegex(front, r'(?m)^description: \S')

    def test_launcher_resolves_pointer_file(self):
        ws = self.workspace('pointed')
        self.point_at(ws)
        for config, actor in (('plugin/.mcp.json', 'claude-code'), ('plugin/.codex-mcp.json', 'codex')):
            result = self.launch(config, self.env())
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, 'mcp serve --config %s --stdio --actor %s\n' % (ws, actor))

    def test_launcher_env_overrides_pointer(self):
        self.point_at(self.workspace('pointed'))
        chosen = self.workspace('chosen with space')
        for config in ('plugin/.mcp.json', 'plugin/.codex-mcp.json'):
            result = self.launch(config, self.env(ASK_WORKSPACE=str(chosen)))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('--config %s --stdio' % chosen, result.stdout)

    def test_session_start_reports_configured_workspace(self):
        pointed = self.workspace('pointed', marker='ask.json')
        self.point_at(pointed)
        result = self.hook(self.env())
        self.assertEqual((result.returncode, result.stdout), (0, CONFIGURED % pointed))
        chosen = self.workspace('chosen')
        result = self.hook(self.env(ASK_WORKSPACE=str(chosen)))
        self.assertEqual((result.returncode, result.stdout), (0, CONFIGURED % chosen))

    def test_session_start_asks_for_setup_without_workspace(self):
        result = self.hook(self.env())
        self.assertEqual((result.returncode, result.stdout), (0, UNCONFIGURED))
        unmarked = self.root / 'unmarked'
        unmarked.mkdir()
        for target in (self.root / 'missing', unmarked):
            self.point_at(target)
            result = self.hook(self.env())
            self.assertEqual((result.returncode, result.stdout), (0, UNCONFIGURED))

    def test_plugin_files_pass_privacy_rules(self):
        files = [p for p in PLUGIN.rglob('*') if p.is_file()]
        files += [SOURCE / '.claude-plugin/marketplace.json', SOURCE / '.agents/plugins/marketplace.json']
        self.assertTrue(files)
        for path in files:
            content = path.read_bytes()
            for label, pattern in privacy_check.RULES.items():
                self.assertIsNone(pattern.search(content), '%s: %s' % (path, label))


if __name__ == '__main__':
    unittest.main()
