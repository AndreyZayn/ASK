---
name: setup
description: Create a new ASK workspace or attach an existing one, then record its location so the ASK MCP server and session reminder can find it. Use when ASK reports that no workspace is configured, or when the user asks to set up, install, or switch their ASK knowledge base.
---

# Set up ASK

ASK keeps the user's knowledge in a private workspace folder that holds `Knowledge Base/`, `system/` and `artifacts/`. This plugin finds that folder through `ASK_WORKSPACE`, or else the first line of `~/.config/ask/workspace`. This skill creates or chooses the folder and records it. It never reimplements setup: the public ASK installer does the work.

Requirements: Python 3.9+ and Git. GitHub CLI (`gh`), authenticated, is needed only for the private backup repository.

## 1. Ask the user

- Do they already have an ASK workspace? If yes, get its absolute path and go to step 3.
- Otherwise: where should the new workspace go? It must be a new or empty folder outside every Git repository, for example `~/ASK`.
- Which private GitHub repository should back it up (`OWNER/NAME`), and should setup create it? They may skip this for now.
- Should this agent be read-only?

## 2. Create the workspace

Clone the public installer to a temporary directory and run its setup. Use `--runtime claude` in Claude Code and `--runtime codex` in Codex.

```sh
INSTALLER="$(mktemp -d)/ask-public"
git clone --depth 1 https://github.com/AndreyZayn/ASK.git "$INSTALLER"
python3 "$INSTALLER/scripts/ask.py" setup --workspace /absolute/path/to/workspace --runtime <claude|codex> [--repository OWNER/NAME [--create-repository]] [--read-only]
```

Setup prints JSON. Exit status 2 with `"state": "setup-pending"` still means the workspace was created; show the user every item under `pending`. Any other failure: show the error and stop. Never delete or overwrite existing files to make setup pass. After setup the installer checkout is no longer needed; you may remove the temporary directory.

## 3. Check the workspace

The folder is an ASK workspace when it contains `system/install-manifest.json` (or `ask.json` for an older installation) and `system/scripts/ask.py`. If either is missing, tell the user and stop. Then run:

```sh
python3 /absolute/path/to/workspace/system/scripts/ask.py doctor --config /absolute/path/to/workspace
```

Report its state and anything it lists as pending.

## 4. Record the location

Ask the user before writing the pointer file. With their approval, write the absolute workspace path as the only line of `~/.config/ask/workspace`, creating `~/.config/ask/` if needed. If the file already names another workspace, show both paths and replace it only if the user agrees. Users who prefer an environment variable can set `ASK_WORKSPACE` instead; it overrides the file.

## 5. Finish

Ask the user to restart the agent. The ASK MCP server and session reminder read the workspace location only at start. After the restart the `ask` tools, starting with `ask_bootstrap`, are available. To connect an agent on another machine, use the `connect-agent` skill.
