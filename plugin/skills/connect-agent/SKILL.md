---
name: connect-agent
description: Connect another agent, such as one on a different machine or a chat client, to the user's ASK workspace over HTTP. Issues a per-agent bearer token, starts or describes the ASK MCP HTTP server, and prints the URL and client configuration. Use when the user asks to give another agent access to ASK.
---

# Connect another agent to ASK

Local agents with this plugin already reach ASK over stdio. This skill gives any other MCP client access over HTTP with its own token.

Find the workspace: `ASK_WORKSPACE` if set, otherwise the first line of `~/.config/ask/workspace`. If neither names a folder containing `system/scripts/ask.py`, run the `setup` skill first. Below, `WS` stands for that absolute path.

## 1. Ask the user

- A name for the agent (letters, digits, `_`, `.`, `-`; up to 64 characters). It is recorded on every commit the agent makes.
- Should it be read-only?
- Where does it run: on this machine, or elsewhere? An agent elsewhere needs an HTTPS URL in front of the server (see step 3).

## 2. Issue the token

```sh
python3 WS/system/scripts/ask.py mcp token add --config WS --actor <agent-name> [--read-only]
```

The command prints JSON with `id` and `token`. Show the token to the user exactly once and tell them to store it in the other agent's secret store now: ASK keeps only its SHA-256 and cannot show it again. Never write the token to the knowledge base, to a note, to a log, or to any file. Run one token command at a time.

## 3. Start the server

Ask whether to start it now or keep it running as a service.

- Now, in the foreground: `python3 WS/system/scripts/ask.py mcp serve --config WS --http`. It listens on `http://127.0.0.1:8765/mcp`. Use `--host` and `--port` to change that.
- As a service: print the systemd unit or launchd plist from the "Keep it running" section of `WS/system/docs/mcp.md`, with the paths filled in, and let the user install it.

The server speaks plain HTTP. For an agent on another machine, keep it on `127.0.0.1` and put TLS in front of it, for example `tailscale serve --bg 8765` or a reverse proxy, as `WS/system/docs/mcp.md` describes. Never publish the port directly.

## 4. Print the client configuration

Give the user the URL (`http://127.0.0.1:8765/mcp` locally, or their HTTPS URL ending in `/mcp`) and this entry for any client that reads `mcpServers` JSON:

```json
{
  "mcpServers": {
    "ask": {
      "type": "http",
      "url": "https://your-host.example/mcp",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```

Tell them to replace `<token>` with the token from step 2 inside their client, not in a shared file. Revoke access later with `mcp token revoke --config WS --id <id>`; list tokens with `mcp token list --config WS`.
