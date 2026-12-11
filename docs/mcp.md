# ASK MCP server

`ask.py mcp serve` exposes your ASK knowledge base to any agent that speaks the [Model Context Protocol](https://modelcontextprotocol.io). It is one shared layer for every agent you use: each reads the same notes, and each can add or change notes through the same validator. Nothing here replaces the bootstrap files or the other runtime connections in [runtime.md](runtime.md); an MCP client reaches the vault through tools instead of the file system.

The server uses only the Python standard library (3.9+). It ships in the installed `system/scripts/`, so use that copy. The examples assume the ASK folder is `~/ASK`. Replace it with your own path, and use absolute paths where a client does not expand `~`.

## Tools

| Tool | What it does |
| --- | --- |
| `ask_bootstrap` | Returns today's date and the bootstrap notes in order, each with its `sha`. Agents call it first. |
| `ask_search` | Searches titles, descriptions, paths and bodies. Every term must match, case-insensitively. Takes `query`, optional `limit` (1 to 50) and `path_prefix`. |
| `ask_read` | Reads one `.md` note by vault-relative path and returns its content and `sha`. |
| `ask_write` | Creates, updates or deletes notes. Offered only to write-enabled actors. |

`ask_write` takes `message` (the commit message) and 1 to 20 `changes`, each at most 512 KiB of UTF-8:

- Create or update: `{"path": "Projects/example.md", "content": "...", "base_sha": null}`. Use `base_sha: null` only when the note must not exist yet. To update, pass the `sha` you got from `ask_read`.
- Delete: `{"path": "Projects/old.md", "delete": true, "base_sha": "<sha from ask_read>"}`. A delete always needs `base_sha`.

All changes in one call are validated together, as one staged snapshot. They are either all committed or all restored byte for byte (a note you edited yourself meanwhile is never overwritten; see [Security model](#security-model)). A new note needs its `INDEX.md` update in the same call, or the validator rejects it. If another agent changed the note after you read it, the call fails with a `conflict` error that names the path and both SHAs. Read the note again and retry. A delete of a note Git does not track is refused, since Git history could not bring it back. The `message` may hold text, newlines and tabs, but no other control characters.

## Plugins

Claude Code and Codex users can install the ASK plugin instead of writing the configuration below. It starts this server over stdio with `--actor claude-code` or `--actor codex`, and finds the workspace through `ASK_WORKSPACE` or else the first line of `~/.config/ask/workspace`. Its `setup` skill creates or attaches a workspace and records that location; its `connect-agent` skill issues a token for a remote agent as described under [Remote use over HTTP](#remote-use-over-http). In Claude Code a session-start reminder points the agent at the bootstrap; Codex gets the same direction from the server's instructions and `ask_bootstrap`. See [Start with your agent](../README.md#start-with-your-agent) for the install commands.

## Local use over stdio

A local agent starts the server as a child process. The process is trusted, so stdio uses no token. Give each agent its own `--actor` name (letters, digits, `_`, `.`, `-`; up to 64 characters). Add `--read-only` to hide `ask_write`. It only hides the tool for this process. It does not change `access.write`, so it neither grants nor removes write scope (see Scope under [Security model](#security-model)).

**Claude Code**

```sh
claude mcp add ask -- python3 ~/ASK/system/scripts/ask.py mcp serve --config ~/ASK --stdio --actor claude-code
```

**Codex** (`~/.codex/config.toml`)

```toml
[mcp_servers.ask]
command = "python3"
args = ["/absolute/path/to/ASK/system/scripts/ask.py", "mcp", "serve", "--config", "/absolute/path/to/ASK", "--stdio", "--actor", "codex"]
```

**Any client that reads `mcpServers` JSON**

```json
{
  "mcpServers": {
    "ask": {
      "command": "python3",
      "args": ["/absolute/path/to/ASK/system/scripts/ask.py", "mcp", "serve", "--config", "/absolute/path/to/ASK", "--stdio", "--actor", "agent-name"]
    }
  }
}
```

The server writes logs to stderr only. Stdout carries nothing but JSON-RPC.

## Remote use over HTTP

Use HTTP when the agent runs on another machine, or when several agents share one always-on host (a VPS or a home server) that holds the ASK folder.

### 1. Issue a token per agent

```sh
python3 ~/ASK/system/scripts/ask.py mcp token add --config ~/ASK --actor agent-name
```

The command prints the token once. Copy it into the agent's secret store now: only its SHA-256 is kept, and it cannot be recovered. Add `--read-only` for an agent that may read but not write. A read-write token is not enough to write: it also needs a writable `access.write` (see Scope under [Security model](#security-model)). List tokens with `mcp token list --config ~/ASK`. Remove one with `mcp token revoke --config ~/ASK --id t_xxxxxxxx`. Revocation takes effect on the next request, with no restart. Run one token command at a time.

### 2. Start the server

```sh
python3 ~/ASK/system/scripts/ask.py mcp serve --config ~/ASK --http
```

The default is `127.0.0.1:8765`, endpoint `POST /mcp`. Use `--host` and `--port` to change it, and repeat `--allow-origin URL` to accept an `Origin` value. The server sends no CORS headers and answers `OPTIONS` with 405, so `--allow-origin` does not let a browser page call it; it only helps non-browser clients that send an `Origin` header. `--port` takes 0 to 65535 (0 picks a free port). The server refuses to start on a non-loopback address only while no token exists. Once a token exists, `--host 0.0.0.0` starts and serves plain HTTP with only a warning in the log, so put TLS in front of it (see [Expose it beyond localhost with TLS](#expose-it-beyond-localhost-with-tls)). On `SIGTERM` (for example `systemctl stop`) it stops accepting requests, lets requests already running finish (it waits at most 120 seconds), and exits 0. On stdio, `SIGTERM` or `SIGINT` during a write restores the files and releases the lock, unless the commit already landed, in which case the commit stays. Once shutdown has begun, further signals are ignored so they cannot cut the restore short.

### 3. Connect a client

```sh
claude mcp add --transport http ask https://your-host.example/mcp --header "Authorization: Bearer ask_..."
```

A token on the command line, as in `--header "Authorization: Bearer ask_..."` above, appears in your shell history and in the process list (`ps`) for other users on that machine. Prefer the client's own secret store or a config file with restricted permissions, and revoke the token if it was exposed.

Any client that supports streamable HTTP can send the same URL and `Authorization: Bearer` header. The server answers each POST with a JSON reply. It keeps no session state and does not stream.

### Keep it running

**systemd** (Linux). Save as `/etc/systemd/system/ask-mcp.service`, replace `ask-user` and the paths, then run `systemctl enable --now ask-mcp`.

```ini
[Unit]
Description=ASK MCP server
After=network-online.target

[Service]
User=ask-user
ExecStart=/usr/bin/python3 /srv/ASK/system/scripts/ask.py mcp serve --config /srv/ASK --http --host 127.0.0.1 --port 8765
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

The service user needs read and write access to the ASK folder, Git, and the credentials your backup remote uses.

**launchd** (macOS). Save as `~/Library/LaunchAgents/ask-mcp.plist` (replace the paths), then run `launchctl load ~/Library/LaunchAgents/ask-mcp.plist`.

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>ask-mcp</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>/absolute/path/to/ASK/system/scripts/ask.py</string>
    <string>mcp</string><string>serve</string>
    <string>--config</string><string>/absolute/path/to/ASK</string>
    <string>--http</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict>
</plist>
```

### Expose it beyond localhost with TLS

The server speaks plain HTTP, and the bearer token travels in every request. Never publish the port directly. Keep the server on `127.0.0.1` and put TLS in front of it. The server does not stop you from doing otherwise: the refusal to bind a public address applies only while no tokens exist. With a token, `--host 0.0.0.0` (or any non-loopback address) starts plain HTTP and only logs a warning.

- **Tailscale Serve** gives devices on your tailnet an HTTPS URL, with no public exposure: `tailscale serve --bg 8765`. Clients then use `https://your-machine.your-tailnet.ts.net/mcp`. Check your Tailscale version's `tailscale serve` help if the flags differ.
- **A reverse proxy** such as Caddy or nginx can terminate TLS for a public hostname and forward `/mcp` to `127.0.0.1:8765`. Forward the `Authorization` header unchanged.

## Security model

- **Tokens.** HTTP always requires a bearer token, even on loopback. Each token names one actor and is either read-write or read-only. Only SHA-256 digests are stored, in `.ask/mcp-tokens.json` (mode 0600, ignored by Git). A missing or wrong token gets 401. A damaged token store authenticates nobody.
- **Origin.** A request that carries an `Origin` header the server was not told to allow gets 403. Non-browser agents send no Origin and are unaffected. This blocks a web page in your browser from calling a local server.
- **Limits.** Only `POST /mcp` is served. Request bodies over 1 MiB get 413.
- **Scope.** Reads cover `.md` notes inside the workspace's `access.read` paths. Writes cover `.md` notes inside `access.write`. A workspace set up with `setup --read-only`, a restored clone (setup defaults it to read-only), or one created with `init` has an empty `access.write`. An actor or token that can write still gets the `ask_write` tool there, but every change fails with `path is outside the writable area`. A normal `setup` (without `--read-only`) allows writes in `Projects`, `People`, `Personal`, `Tasks`, `Memory`, `date.md`, `goals.md`, `INDEX.md` and `Agents/capabilities`. A standard workspace has no `ask.json`: it derives `access.write` from the `ask.readOnly` setting in the workspace's local Git config (`true` gives an empty list). An older installation that has an `ask.json` keeps `access.write` there. Changing either needs owner direction, as [architecture.md](architecture.md) describes. Unlike an agent that reads files directly, an MCP client cannot go beyond these declarations. Hidden files, symlinked path components and anything outside the vault are refused before any file is touched.
- **Protected paths.** Policy notes are never writable over MCP: `agents.md`, `knowledge-map.md`, the schema, tag, taxonomy, ontology and continuity notes at the vault root, `Agents/roster.md`, `Agents/ontology.md`, everything under `Agents/rules/`, and the workspace files. The match ignores case. Change these yourself.
- **Validator gate.** Every write is checked as a staged snapshot with the same validator as the Git pre-commit hook. If it reports any error, every touched file is restored to its exact previous bytes, new files are removed, deleted files come back, and the agent receives the findings. The one exception is a note you edited on disk (in Obsidian, say) while the write was running. ASK compares each file with the bytes it wrote before restoring it. A file that differs keeps your edit, is unstaged, and is listed in `details.not_restored` of the error as `{"path": "Projects/a.md", "reason": "changed on disk during the write"}`; the error message names it too. Check those files with `git diff`. A stdio server stopped by a signal lists them in its log.
- **Audit trail.** Each commit message ends with `ASK-Actor: <actor>`. `git log` shows which agent changed what, and Git history keeps deleted notes recoverable.
- **Backup.** After a commit the server pushes to the bound private repository. If the push fails (offline, rejected), the local commit stays, the write counts as successful, and the result reports `backup_pending: true`. Run `ask.py sync` later.

## What it does not do

- It cannot rename or move a note. Create the new note and delete the old one in one `ask_write` call.
- It never makes owner-approved or protected writes. Protected policy files stay under your control.
- It cannot read or write attachments or other binary files, only Markdown notes.
- It has no OAuth or user accounts. Access is by bearer token, and TLS is your job.
- It does not run agents, schedule work, or enforce what an agent does outside the server.
