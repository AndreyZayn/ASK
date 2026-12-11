"""Read tools for the ASK MCP server: bootstrap, search and read notes.

Every path is checked against the workspace's read access before a file is opened.
"""
import importlib
import os
import re
import threading
import unicodedata
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import gitops, v1
from .mcp_protocol import Tool, ToolError

SERVER_INSTRUCTIONS = (
    "This server gives you the ASK knowledge base: the owner's shared, validated notes.\n"
    "1. Call ask_bootstrap first. It returns today's date and the bootstrap notes; follow agents.md.\n"
    "2. Use ask_search to find notes and ask_read to open one. Read a note before you change it.\n"
    "3. Each read returns a sha. Pass it back as base_sha when you update or delete that note.\n"
    "4. When you add or change a note through ask_write, include the matching INDEX update in the "
    "same ask_write call so the knowledge base stays valid.\n"
)

MAX_CHANGES = 20
MAX_CONTENT_BYTES = 524_288
MAX_LIMIT = 50
SNIPPET_LENGTH = 160
BODY_HIT_CAP = 10


def content_sha(data: bytes) -> str:
    """Git blob SHA-1, identical to `git hash-object`."""
    return gitops.blob_sha(data)


class Workspace:
    def __init__(self, config: Any, actor: str, can_write: bool, api: Any = None):
        self.api = api if api is not None else importlib.import_module("ask")
        self.cp, self.ctx = v1._context(self.api, config)
        self.ws = self.cp.parent
        self.actor = actor
        self.can_write = can_write


def _covers(roots: List[str], rel: str) -> bool:
    return any(root == "." or rel == root or rel.startswith(root + "/") for root in roots)


def _note_rel(w: Workspace, path: Any, access: str = "read") -> str:
    """Validate a vault-relative note path against ``access`` ("read" or "write"); return it in POSIX form."""
    if not isinstance(path, str) or not path or "\0" in path:
        raise ToolError("path must be a non-empty relative path")
    try:
        rel = w.api.safe_rel(path, "path").as_posix()
    except w.api.AskError as exc:
        raise ToolError(str(exc))
    parts = rel.split("/")
    if not rel.endswith(".md") or any(part.startswith(".") for part in parts):
        raise ToolError("path must be a visible .md note: " + path)
    if not _covers(w.ctx["access"][access], rel):
        raise ToolError("path is outside the %s area: %s" % ("readable" if access == "read" else "writable", path))
    on_disk = _case_mismatch(w.ctx["vault"], parts)
    if on_disk is not None:
        ws_rel = (w.ctx["vault"] / rel).relative_to(w.ws).as_posix()
        if access == "write" and gitops.is_protected(w.ws, ws_rel):
            raise ToolError("protected path needs owner approval: " + rel)
        raise ToolError("path case does not match existing note: " + on_disk)
    return rel


def _case_mismatch(vault: Path, parts: List[str]) -> Optional[str]:
    """Return the on-disk spelling when an existing component only matches the path by case.

    A case-insensitive filesystem opens the wrong-case name, but git and the validator work
    on the real one, so such a path must never reach a read or a write.
    """
    current = vault
    spelled = []
    for index, part in enumerate(parts):
        if not os.path.lexists(str(current / part)):
            spelled.extend(parts[index:])
            break
        names = os.listdir(str(current))
        real = part
        if part not in names:
            folded = unicodedata.normalize("NFC", part).casefold()
            real = next((n for n in sorted(names)
                         if unicodedata.normalize("NFC", n).casefold() == folded), part)
        spelled.append(real)
        current = current / real
    # Names equal after NFC are the same note: macOS stores decomposed names that git reports composed.
    nfc = unicodedata.normalize
    if [nfc("NFC", p) for p in spelled] == [nfc("NFC", p) for p in parts]:
        return None
    return "/".join(spelled)


def read(w: Workspace, path: str) -> Dict[str, str]:
    rel = _note_rel(w, path)
    target = w.ctx["vault"] / rel
    try:
        w.api.check_inside_symlinks(w.ctx["vault"], target)
    except w.api.AskError as exc:
        raise ToolError(str(exc))
    if not target.is_file():
        raise ToolError("note not found: " + rel)
    data = target.read_bytes()
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ToolError("note is not valid UTF-8: " + rel)
    return {"path": rel, "content": content, "sha": content_sha(data)}


def bootstrap(w: Workspace) -> Dict[str, Any]:
    return {
        "today": date.today().isoformat(),
        "files": [read(w, rel) for rel in w.ctx["bootstrap_files"]],
    }


def _scalar(meta: dict, key: str) -> str:
    value = meta.get(key)
    return value.strip() if isinstance(value, str) else ""


def _title_and_description(w: Workspace, rel: str, text: str):
    try:
        meta, body = w.api.parse_frontmatter(text)
    except (ValueError, UnicodeError):
        meta, body = {}, text
    title = _scalar(meta, "title")
    if not title:
        heading = re.search(r"^# +(.+?)\s*$", body, re.MULTILINE)
        title = heading.group(1) if heading else Path(rel).stem
    return title, _scalar(meta, "description"), body


def _snippet(text: str, term: "re.Pattern[str]") -> Optional[str]:
    flat = " ".join(text.split())
    hit = term.search(flat)
    if hit is None:
        return None
    start = max(0, min(hit.start() - SNIPPET_LENGTH // 3, len(flat) - SNIPPET_LENGTH))
    return flat[start:start + SNIPPET_LENGTH].strip()


def _iter_note_paths(vault: Path):
    for root, dirs, files in os.walk(str(vault), followlinks=False):
        base = Path(root)
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not (base / d).is_symlink())
        for name in sorted(files):
            full = base / name
            if name.startswith(".") or not name.endswith(".md") or full.is_symlink():
                continue
            yield full.relative_to(vault).as_posix(), full


def search(w: Workspace, query: str, limit: int = 20, path_prefix: Optional[str] = None) -> Dict[str, Any]:
    if not isinstance(query, str) or not query.split():
        raise ToolError("query must contain at least one search term")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise ToolError("limit must be an integer from 1 to %d" % MAX_LIMIT)
    prefix = None
    if path_prefix is not None:
        if not isinstance(path_prefix, str):
            raise ToolError("path_prefix must be a string")
        try:
            prefix = w.api.safe_rel(path_prefix, "path_prefix").as_posix()
        except w.api.AskError as exc:
            raise ToolError(str(exc))
    terms = [re.compile(re.escape(t), re.IGNORECASE) for t in query.split()]
    read_roots = w.ctx["access"]["read"]
    results = []
    for rel, full in _iter_note_paths(w.ctx["vault"]):
        if not _covers(read_roots, rel) or (prefix is not None and not _covers([prefix], rel)):
            continue
        try:
            text = full.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        title, description, body = _title_and_description(w, rel, text)
        score = 0
        for term in terms:
            in_title, in_description = term.search(title), term.search(description)
            in_path, body_hits = term.search(rel), len(term.findall(body))
            if not (in_title or in_description or in_path or body_hits):
                break
            score += 5 * bool(in_title) + 3 * bool(in_description) + 2 * bool(in_path)
            score += min(body_hits, BODY_HIT_CAP)
        else:
            snippet = ""
            for source in (body, description, title, rel):
                snippet = _snippet(source, terms[0]) or ""
                if snippet:
                    break
            results.append({"path": rel, "title": title, "description": description,
                            "snippet": snippet, "score": score})
    results.sort(key=lambda r: (-r["score"], r["path"]))
    return {"results": results[:limit]}


_write_lock = threading.Lock()


def _parse_change(w: Workspace, index: int, change: Any) -> Dict[str, Any]:
    label = "changes[%d]" % index
    if not isinstance(change, dict):
        raise ToolError("%s must be an object" % label)
    unknown = set(change) - {"path", "content", "delete", "base_sha"}
    if unknown:
        raise ToolError("%s has unknown fields: %s" % (label, ", ".join(sorted(unknown))))
    rel = _note_rel(w, change.get("path"), "write")
    target = w.ctx["vault"] / rel
    try:
        w.api.check_inside_symlinks(w.ctx["vault"], target)
    except w.api.AskError as exc:
        raise ToolError(str(exc))
    base = change.get("base_sha")
    if base is not None and (not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{40}", base)):
        raise ToolError("%s base_sha must be a 40-character hex sha or null" % label)
    delete = change.get("delete", False)
    if not isinstance(delete, bool):
        raise ToolError("%s delete must be true or false" % label)
    if delete:
        if "content" in change:
            raise ToolError("%s cannot carry content when deleting" % label)
        if base is None:
            raise ToolError("%s needs the base_sha you read before deleting %s" % (label, rel))
        data = None
    else:
        content = change.get("content")
        if not isinstance(content, str):
            raise ToolError("%s content must be a string" % label)
        if "\0" in content:
            raise ToolError("%s content must not contain a NUL byte" % label)
        try:
            data = content.encode("utf-8")
        except UnicodeEncodeError:
            raise ToolError("%s content is not valid UTF-8 text" % label)
        if len(data) > MAX_CONTENT_BYTES:
            raise ToolError("%s content is larger than %d bytes" % (label, MAX_CONTENT_BYTES))
    return {"path": rel, "ws_rel": (target.relative_to(w.ws)).as_posix(), "content": data, "base_sha": base}


def _not_restored(exc: BaseException, prefix: str) -> List[Dict[str, str]]:
    """Files a rejected write left alone because they changed on disk while it ran, as vault-relative paths."""
    return [{"path": item["path"].replace(prefix, "", 1), "reason": item["reason"]}
            for item in getattr(exc, "not_restored", None) or []]


def _kept_note(kept: List[Dict[str, str]]) -> str:
    if not kept:
        return ""
    return " Left as they are on disk (%s): %s" % (kept[0]["reason"], ", ".join(item["path"] for item in kept))


def _check_message(message: str) -> None:
    """The message becomes a git argument and a commit body: only text, line breaks and tabs belong in it."""
    try:
        message.encode("utf-8")
    except UnicodeEncodeError:
        raise ToolError("message is not valid UTF-8 text")
    for ch in message:
        if ch == "\0":
            raise ToolError("message must not contain a NUL byte")
        if ch not in "\n\t" and unicodedata.category(ch) == "Cc":
            raise ToolError("message must not contain the control character U+%04X" % ord(ch))


def write(w: Workspace, changes: Any, message: Any) -> Dict[str, Any]:
    if not w.can_write:
        raise ToolError("this actor has no write access")
    if not isinstance(changes, list) or not 1 <= len(changes) <= MAX_CHANGES:
        raise ToolError("changes must be a list of 1 to %d items" % MAX_CHANGES)
    if not isinstance(message, str) or not message.strip():
        raise ToolError("message must be a non-empty string")
    _check_message(message)
    parsed = [_parse_change(w, i, change) for i, change in enumerate(changes)]
    paths = [p["path"] for p in parsed]
    if len({unicodedata.normalize("NFC", p).casefold() for p in paths}) != len(paths):
        raise ToolError("changes must not repeat a path (paths are compared ignoring case)")
    try:
        v1._check_write_scope(w.api, w.cp, w.ctx, [p["ws_rel"] for p in parsed], False)
    except w.api.AskError as exc:
        raise ToolError(str(exc))
    prefix = w.ctx["vault"].relative_to(w.ws).as_posix() + "/"
    gitops_changes = [{"rel": p["ws_rel"], "content": p["content"], "base_sha": p["base_sha"]} for p in parsed]
    try:
        with _write_lock:
            result = gitops.apply_and_checkpoint(
                w.ws, gitops_changes, message, lambda: v1._assert_valid(w.api, w.cp, staged=True), w.actor)
    except (gitops.GitError, w.api.AskError) as exc:
        text = str(exc).replace(prefix, "")
        kept = _not_restored(exc, prefix)
        if text.startswith("conflict: "):
            raise ToolError(text)
        marker = "validator rejected staged snapshot: "
        if marker in text:
            findings = text.split(marker, 1)[1]
            details = {"findings": findings}
            if kept:
                details["not_restored"] = kept
            raise ToolError(("validation failed, the change was rejected: " if kept
                             else "validation failed, nothing was written: ") + findings + _kept_note(kept), details)
        raise ToolError(text + _kept_note(kept), {"not_restored": kept} if kept else None)
    except OSError as exc:
        if getattr(exc, "ask_committed", False):
            raise ToolError("the change was committed, then this failed: %s" % exc)
        kept = _not_restored(exc, prefix)
        raise ToolError(("write failed, the change was rejected: " if kept else "write failed, nothing was written: ")
                        + str(exc.strerror or exc) + _kept_note(kept), {"not_restored": kept} if kept else None)
    out = {"committed": result["committed"], "commit": result.get("commit"),
           "pushed": result["pushed"], "backup_pending": result["backup_pending"], "paths": paths}
    if result.get("reason"):
        out["reason"] = result["reason"]
    return out


def build_tools(w: Workspace) -> List[Tool]:
    def call_search(arguments: dict) -> dict:
        return search(w, arguments.get("query"), arguments.get("limit", 20), arguments.get("path_prefix"))

    tool_list = [
        Tool(
            "ask_bootstrap",
            "Return today's date and the bootstrap notes (with their sha). Call this first.",
            {"type": "object", "properties": {}, "additionalProperties": False},
            lambda arguments: bootstrap(w),
        ),
        Tool(
            "ask_search",
            "Search note titles, descriptions, paths and bodies. All terms must match; "
            "case-insensitive. Returns ranked results with a snippet.",
            {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Space-separated terms, all required."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "default": 20},
                    "path_prefix": {"type": "string", "description": "Only notes under this folder."},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            call_search,
        ),
        Tool(
            "ask_read",
            "Read one note by its vault-relative .md path. Returns content and sha.",
            {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Vault-relative path to a .md note."}},
                "required": ["path"],
                "additionalProperties": False,
            },
            lambda arguments: read(w, arguments.get("path")),
        ),
    ]
    if w.can_write:
        tool_list.append(Tool(
            "ask_write",
            "Create, update or delete notes in one validated, committed change. Include the matching "
            "INDEX update in the same call. Each item is {path, content, base_sha} to create or update "
            "(base_sha is the sha you read, or null to create a new note) or {path, delete: true, base_sha} "
            "to delete. If validation fails or a note changed since you read it, nothing is written.",
            {
                "type": "object",
                "properties": {
                    "changes": {
                        "type": "array", "minItems": 1, "maxItems": MAX_CHANGES,
                        "items": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string", "description": "Vault-relative .md path."},
                                "content": {"type": "string", "description": "Full note text. Omit when deleting."},
                                "delete": {"type": "boolean", "description": "Delete the note (needs base_sha)."},
                                "base_sha": {"type": ["string", "null"],
                                             "description": "sha from ask_read; null when creating a new note."},
                            },
                            "required": ["path"],
                            "additionalProperties": False,
                        },
                    },
                    "message": {"type": "string", "description": "Commit message describing the change."},
                },
                "required": ["changes", "message"],
                "additionalProperties": False,
            },
            lambda arguments: write(w, arguments.get("changes"), arguments.get("message")),
        ))
    return tool_list
