#!/usr/bin/env python3
"""Claude Code SessionStart hook: point the agent at its ASK workspace, or at setup."""
import os
from pathlib import Path


def workspace():
    # Same resolution as the MCP launcher: ASK_WORKSPACE, else the pointer file's first line.
    value = os.environ.get('ASK_WORKSPACE', '')
    if not value:
        try:
            lines = (Path.home() / '.config/ask/workspace').read_text(encoding='utf-8').splitlines()
        except (OSError, UnicodeDecodeError):
            lines = []
        value = lines[0] if lines else ''
    return value


def main():
    value = workspace()
    try:
        ws = Path(value)
        configured = bool(value) and ((ws / 'ask.json').is_file() or (ws / 'system/install-manifest.json').is_file())
    except OSError:
        configured = False
    if configured:
        print('ASK knowledge base: %s. Before task work, call the ask_bootstrap tool (or read date.md, '
              'INDEX.md, agents.md, knowledge-map.md in that order) and follow agents.md.' % value)
    else:
        print('ASK is installed but no workspace is configured. Run the ask:setup skill.')


if __name__ == '__main__':
    try:
        main()
    except Exception:
        pass
    raise SystemExit(0)
