"""Per-agent bearer tokens for the MCP server.

Only sha256 digests are stored, in <workspace>/.ask/mcp-tokens.json (mode 0600).
The plain token is returned once by add() and cannot be recovered.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from pathlib import Path

from . import gitops

STORE_NAME = "mcp-tokens.json"
ACTOR_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}\Z")


ID_RE = re.compile(r"^t_[0-9a-f]{8}\Z")
SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")


def _store_path(ws):
    try:
        return gitops._ask_dir(Path(ws)) / STORE_NAME
    except (gitops.GitError, OSError) as exc:
        raise ValueError("token store unavailable: %s" % exc)


def _digest(token):
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()


def _valid_entry(t):
    return (isinstance(t, dict)
            and isinstance(t.get("id"), str) and ID_RE.match(t["id"])
            and isinstance(t.get("actor"), str) and ACTOR_RE.match(t["actor"])
            and isinstance(t.get("write"), bool)
            and isinstance(t.get("created"), str)
            and isinstance(t.get("sha256"), str) and SHA256_RE.match(t["sha256"]))


def _load(path):
    """Return the stored entries; a missing store means no tokens.

    Anything else wrong with the store raises ValueError, so callers never see
    OSError or TypeError and a damaged store can never authenticate.
    """
    if path.is_symlink():
        raise ValueError("refusing symlinked token store")
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise ValueError("token store is unreadable: %s: %s" % (path, exc))
    try:
        tokens = json.loads(raw)["tokens"]
        if not isinstance(tokens, list) or not all(_valid_entry(t) for t in tokens):
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError):
        raise ValueError("token store is corrupt: %s" % path)
    return tokens


def _save(path, tokens):
    tmp = path.with_name("%s.%d.tmp" % (path.name, os.getpid()))
    fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "tokens": tokens}, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp), str(path))
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def add(ws, actor, write):
    if not isinstance(actor, str) or not ACTOR_RE.match(actor):
        raise ValueError("actor must match [A-Za-z0-9_.-]{1,64}")
    path = _store_path(ws)
    tokens = _load(path)
    taken = {t["id"] for t in tokens}
    token_id = "t_" + secrets.token_hex(4)
    while token_id in taken:
        token_id = "t_" + secrets.token_hex(4)
    token = "ask_" + secrets.token_urlsafe(32)
    tokens.append({"id": token_id, "actor": actor, "write": bool(write),
                   "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                   "sha256": _digest(token)})
    _save(path, tokens)
    return {"id": token_id, "actor": actor, "write": bool(write), "token": token}


def list_tokens(ws):
    return [{k: t[k] for k in ("id", "actor", "write", "created")}
            for t in _load(_store_path(ws))]


def revoke(ws, token_id):
    path = _store_path(ws)
    tokens = _load(path)
    kept = [t for t in tokens if t["id"] != token_id]
    if len(kept) == len(tokens):
        raise ValueError("unknown token id")
    _save(path, kept)
    return {"revoked": True}


def verify(ws, presented):
    """Return {"actor", "write"} for a valid token, else None.

    Reads the store on every call so revocation applies without a restart, and
    compares against every entry so timing does not reveal which one matched.
    """
    tokens = _load(_store_path(ws))
    if not isinstance(presented, str) or not presented:
        return None
    digest = _digest(presented)
    match = None
    for t in tokens:
        if hmac.compare_digest(digest, t["sha256"]) and match is None:
            match = {"actor": t["actor"], "write": t["write"]}
    return match
