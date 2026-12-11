#!/usr/bin/env python3
"""ASK GitHub private-workspace versioning (Python 3.9+ standard library only).

No network except through the installed `gh` CLI (repo visibility checks and
creation) and Git remote operations. No force-push, no stash, no rebase.
"""
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

class GitError(Exception):
    pass


class CommittedError(GitError):
    """The local commit landed but the remote refused it; the commit must be kept."""

    def __init__(self, commit, message):
        super().__init__(message)
        self.commit = commit
        self.detail = message


ASK_DIR = ".ask"
LOCK_NAME = "gitops.lock"
WRITERS_DIR = "writers"

WORKSPACE_FILES = ("ask.json", "note.schema.json", "AGENTS.md", ".gitignore")
# Vault-root policy/schema/tag notes.
# Ordinary vault-root notes and nested indexes are NOT protected.
VAULT_ROOT_PROTECTED = frozenset({
    "agents.md", "knowledge-map.md", "knowledge-continuity-loop.md",
    "frontmatter-schema.md", "continuity.md", "schema.md",
    "tags.md", "taxonomy.md", "ontology.md",
})
SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
SECRET_BASENAMES = {
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "credentials", "credentials.json", "secrets.json", "tokens.json",
    "secret.yaml", "secrets.yaml", "secret.yml", "secrets.yml",
}
SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
GIT_TIMEOUT = 30
NETWORK_TIMEOUT = 60
TERMINATE_WAIT = 10


def _ws(workspace):
    ws = Path(workspace).expanduser().absolute()
    if not ws.is_dir():
        raise GitError("workspace is not a directory: %s" % ws)
    return ws


def _index_lock(ws):
    """Where git keeps the index lock for this workspace, found without running git."""
    git_dir = ws / ".git"
    try:
        if git_dir.is_file():
            line = git_dir.read_text(encoding="utf-8").strip()
            if line.startswith("gitdir:"):
                git_dir = ws / line[len("gitdir:"):].strip()
    except OSError:
        pass
    return git_dir / "index.lock"


def _stop_git(proc):
    """Ask git to exit and wait for it.

    SIGTERM lets git delete its own lock files; the SIGKILL that `subprocess.run` sends on an
    interrupt can leave `.git/index.lock` or a half-staged change behind. Kill only if git ignores it.
    """
    proc.terminate()
    try:
        proc.communicate(timeout=TERMINATE_WAIT)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()


def _lock_left_behind(lock, had_lock):
    if had_lock or not lock.exists():
        return ""
    return " (git left %s behind: make sure no git process is running, then remove it)" % lock


def _git(ws, *args, check=True, input=None):
    """Run git in `ws`. `input` (bytes) is piped to stdin and switches stdout and stderr to bytes too."""
    # Note names such as `a[1].md` or `*.md` are file names here, never patterns.
    argv = ["git", "--literal-pathspecs", *args]
    lock = _index_lock(ws)
    had_lock = lock.exists()
    binary = input is not None
    try:
        proc = subprocess.Popen(
            argv, cwd=str(ws), text=not binary, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=_git_env(), stdin=subprocess.PIPE if binary else subprocess.DEVNULL)
    except FileNotFoundError:
        raise GitError("git is not installed")
    try:
        out, err = proc.communicate(
            input=input, timeout=NETWORK_TIMEOUT if args and args[0] in ("push", "fetch") else GIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        _stop_git(proc)
        raise GitError("git %s timed out%s" % (args[0], _lock_left_behind(lock, had_lock)))
    except BaseException:
        _stop_git(proc)
        note = _lock_left_behind(lock, had_lock)
        if note:
            print("ask: git %s was interrupted%s" % (args[0] if args else "", note), file=sys.stderr, flush=True)
        raise
    result = subprocess.CompletedProcess(argv, proc.returncode, out, err)
    if check and result.returncode != 0:
        detail = err or out
        if binary:
            detail = detail.decode("utf-8", "replace")
        raise GitError("git %s failed: %s%s" % (
            " ".join(args), detail.strip(), _lock_left_behind(lock, had_lock)))
    return result


def _git_env():
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    env["GIT_SSH_COMMAND"] = "ssh -oBatchMode=yes -oConnectTimeout=15"
    return env


def _toplevel(ws):
    proc = _git(ws, "rev-parse", "--show-toplevel", check=False)
    if proc.returncode != 0:
        return None
    return Path(proc.stdout.strip()).resolve()


def _ensure_root(ws):
    ws = _ws(ws)
    top = _toplevel(ws)
    if top is None:
        raise GitError("not a git workspace (run initialize): %s" % ws)
    if top != ws.resolve():
        raise GitError("workspace root %s is inside containing repo %s"
                       % (ws, top))
    return ws


def _ask_dir(ws):
    d = ws / ASK_DIR
    if d.is_symlink():
        raise GitError("refusing symlinked ASK runtime directory")
    d.mkdir(exist_ok=True)
    if not d.is_dir():
        raise GitError("ASK runtime path is not a directory")
    return d


def _lock_path(ws):
    return ws / ASK_DIR / LOCK_NAME


def _lock_owner_is_gone(path):
    """True only when the lock records a pid that no longer exists on this machine."""
    try:
        pid = json.loads(path.read_text(encoding="utf-8")).get("pid")
    except (OSError, ValueError, AttributeError):
        return False
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return False
    if os.name == "nt":
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def _reclaim_stale_lock(path):
    # Rename first: of several processes that find the same stale lock only one wins the
    # rename, so none of them can delete a lock another process has just taken.
    claimed = path.with_name("%s.stale-%s" % (path.name, secrets.token_hex(4)))
    try:
        os.rename(str(path), str(claimed))
    except OSError:
        return
    if _lock_owner_is_gone(claimed):
        claimed.unlink()
        return
    try:
        os.link(str(claimed), str(path))
    except OSError:
        pass
    claimed.unlink()


def _acquire_lock(ws):
    _ask_dir(ws)
    path = _lock_path(ws)
    for _ in range(2):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            if not _lock_owner_is_gone(path):
                raise GitError("another ASK git/backup operation is in progress (lock file: %s)" % path)
            _reclaim_stale_lock(path)
    else:
        raise GitError("another ASK git/backup operation is in progress (lock file: %s)" % path)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"pid": os.getpid(), "time": time.time()}))
    return path


def _release_lock(ws):
    try:
        _lock_path(ws).unlink()
    except OSError:
        pass


def _writers_dir(ws):
    d = ws / ASK_DIR / WRITERS_DIR
    _ask_dir(ws)
    if d.is_symlink():
        raise GitError("refusing symlinked writer directory")
    d.mkdir(parents=True, exist_ok=True)
    return d


def begin_write(workspace, actor):
    """Record an active writer; returns an opaque token dict."""
    ws = _ws(workspace)
    if not actor or not isinstance(actor, str):
        raise GitError("actor must be a non-empty string")
    _acquire_lock(ws)
    try:
        token = secrets.token_urlsafe(16)
        marker = _writers_dir(ws) / token
        try:
            fd = os.open(str(marker), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise GitError("writer token collision; retry")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"actor": actor, "pid": os.getpid(),
                       "time": time.time()}, fh)
        return {"token": token, "actor": actor}
    finally:
        _release_lock(ws)


def end_write(workspace, token):
    """Remove only the matching writer marker; never clears others."""
    ws = _ws(workspace)
    if not token or not isinstance(token, str) or "/" in token:
        raise GitError("unknown write token")
    marker = ws / ASK_DIR / WRITERS_DIR / token
    if not marker.is_file():
        raise GitError("unknown write token")
    marker.unlink()
    return {"ended": True}


def active_writes(workspace):
    """List active writer markers; never clears stale entries."""
    ws = _ws(workspace)
    out = []
    d = ws / ASK_DIR / WRITERS_DIR
    if d.is_symlink():
        raise GitError("refusing symlinked writer directory")
    if not d.is_dir():
        return out
    for child in sorted(d.iterdir()):
        if not child.is_file():
            continue
        try:
            info = json.loads(child.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            info = {}
        if not isinstance(info, dict):
            info = {}
        info = dict(info)
        info["token"] = child.name
        out.append(info)
    return out


LAYOUT_VAULT = "Knowledge Base"
LAYOUT_SCHEMA = "system/scripts/note_schema.py"
DEFAULT_WRITE = ["Projects", "People", "Personal", "Tasks", "Memory", "date.md",
                 "goals.md", "INDEX.md", "Agents/capabilities"]


def config_file(path):
    """Accept a workspace directory or its (possibly absent) ask.json path."""
    p = Path(path).expanduser().absolute()
    return p / "ask.json" if p.is_dir() else p


def read_config(path):
    """Return workspace settings as a dict.

    An existing ask.json (older installations) is used unchanged. A standard
    installation has no root settings file: the installed manifest identifies
    the vault, machine
    rules are the schema shipped with the tools, and the backup repository is
    the private `origin` remote that setup verified.
    """
    cp = config_file(path)
    ws = cp.parent
    if cp.is_symlink() or (ws / 'system').is_symlink() or (ws / 'system/install-manifest.json').is_symlink():
        raise GitError('workspace settings or system path is a symlink')
    if cp.exists() or not (ws / "system" / "install-manifest.json").is_file():
        return json.loads(cp.read_text(encoding="utf-8"))
    if cp.name != 'ask.json':
        raise GitError('configuration file does not exist')
    try:
        manifest = json.loads((ws / 'system/install-manifest.json').read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise GitError('cannot read installed manifest: %s' % error)
    if not isinstance(manifest, dict) or manifest.get('version') != 1:
        raise GitError('invalid installed manifest')
    vault = manifest.get('vault_root')
    if 'vault_root' not in manifest:
        # V1.1.0 installations used this generated file to remember a custom
        # vault. Read it only for compatibility; new installs never need it.
        old = ws / 'AGENTS.md'
        if old.is_symlink():
            raise GitError('legacy workspace bootstrap is a symlink')
        declarations = (re.findall(r'^The knowledge base is `([^`\r\n]+)/` beside `system/`\.$',
                                   old.read_text(encoding='utf-8'), re.MULTILINE)
                        if old.is_file() else [])
        if len(declarations) > 1:
            raise GitError('legacy workspace has multiple vault declarations')
        if not declarations:
            raise GitError('older installation needs its vault_root in system/install-manifest.json')
        vault = declarations[0]
    if not isinstance(vault, str) or not vault or '\\' in vault:
        raise GitError('installed manifest vault path is invalid')
    path = Path(vault)
    if (path.is_absolute() or not path.parts or str(path) == '.' or path.parts[0].startswith('~')
            or any(part == '..' or part.startswith('.') for part in path.parts)
            or path.parts[0].casefold() in ('system', 'artifacts')):
        raise GitError('installed manifest vault path is invalid')
    target = ws
    for part in path.parts:
        target = target / part
        if target.is_symlink():
            raise GitError('knowledge base path is a symlink')
    cfg = {"version": 1, "ask_version": "1.0.0", "template_version": "1.0.0",
           "vault_root": vault, "schema_path": LAYOUT_SCHEMA,
           "bootstrap_files": ["date.md", "INDEX.md", "agents.md", "knowledge-map.md"],
           "access": {"read": ["."], "write": []},
           "validation": {"topology": True}, "backup": {"mode": "session"}}
    if (ws / ".git").exists():
        readonly = _git(ws, 'config', '--local', '--get', 'ask.readOnly', check=False)
        if readonly.returncode == 0:
            value = readonly.stdout.strip().lower()
            if value == 'false':
                cfg['access']['write'] = list(DEFAULT_WRITE)
            elif value != 'true':
                raise GitError('invalid local ASK read-only setting')
        elif readonly.returncode != 1:
            raise GitError('cannot read local ASK read-only setting')
        url = _git(ws, "config", "--local", "--get", "remote.origin.url", check=False).stdout.strip()
        slug = _origin_slug(url) if url else None
        if slug:
            cfg["backup"]["repository"] = slug
    return cfg


def _load_vault(ws):
    """Return (vault Path, bootstrap list) from the workspace settings.

    Tolerant only when no settings exist. An unreadable or corrupt ask.json
    fails closed so protected-path detection never silently degrades.
    """
    cfg_path = ws / "ask.json"
    if not cfg_path.exists() and not (ws / "system" / "install-manifest.json").is_file():
        return ws, []
    try:
        cfg = read_config(cfg_path)
    except (OSError, ValueError) as e:
        raise GitError("cannot read workspace ask.json: %s" % e)
    if not isinstance(cfg, dict):
        raise GitError("invalid workspace ask.json object")
    raw = cfg.get("vault_root", "")
    if not isinstance(raw, str):
        raise GitError("invalid vault_root in workspace ask.json")
    vault = (ws / raw).absolute() if raw and not os.path.isabs(raw) \
        else Path(raw).absolute() if raw else ws
    boot = cfg.get("bootstrap_files", [])
    if not isinstance(boot, list):
        boot = []
    if not vault.resolve().is_relative_to(ws.resolve()):
        raise GitError("vault_root escapes workspace")
    return vault, [b for b in boot if isinstance(b, str)]


def _policy_refusal(message):
    text = str(message)
    return any(k in text for k in (
        "refusing", "never accepted", "not accepted", "not a verifiable",
        "credential-bearing", "is not a directory", "not a git workspace",
        "containing repo"))


def is_secret_or_state(rel):
    """Public classifier for obvious secret/state paths."""
    return _is_secret_or_state(Path(rel).as_posix())


def is_protected(workspace, rel):
    """Public protected-path check; fails closed on unreadable config."""
    ws = _ws(workspace)
    norm = Path(rel).as_posix()
    if norm in WORKSPACE_FILES:
        return True
    return _is_protected(ws, norm)


def _is_secret_or_state(rel):
    if rel == ".gitignore":
        return False
    parts = Path(rel).parts
    if not parts or any(part.startswith(".") for part in parts) or parts[0] in (".git", ASK_DIR):
        return True
    base = parts[-1]
    if base.startswith(".env") and (base == ".env" or base.startswith(".env.")):
        return True
    if base.lower() in SECRET_BASENAMES or base.lower().endswith(SECRET_SUFFIXES):
        return True
    return False


def _check_rel(ws, value, must_exist=True):
    if not isinstance(value, str) or not value or "\0" in value:
        raise GitError("path must be a non-empty relative path")
    if "\\" in value:
        raise GitError("unsafe path: %s" % value)
    p = Path(value)
    if not p.parts or value.endswith("/") or value == ".":
        raise GitError("checkpoint paths must name individual files")
    if p.is_absolute() or any(x == ".." for x in p.parts):
        raise GitError("unsafe path escapes workspace: %s" % value)
    full = (ws / p).absolute()
    try:
        full.relative_to(ws.resolve())
    except ValueError:
        raise GitError("unsafe path escapes workspace: %s" % value)
    # Reject symlink traversal through existing components.
    cur = ws.resolve()
    for part in p.parts:
        cur = cur / part
        if cur.is_symlink():
            raise GitError("symlink path is not allowed: %s" % value)
    if p.parts[0] in (".git", ASK_DIR):
        raise GitError("refused runtime path: %s" % value)
    if _is_secret_or_state(p.as_posix()):
        raise GitError("refused secret/state path: %s" % value)
    if full.is_dir():
        raise GitError("checkpoint paths must name individual files: %s" % value)
    if must_exist and not full.exists() and _git(
            ws, "ls-files", "--error-unmatch", "--", p.as_posix(),
            check=False).returncode != 0:
        raise GitError("checkpoint path does not exist or track a deletion: %s" % value)
    return p.as_posix()


def _is_protected(ws, rel):
    normalized = rel.casefold()
    if normalized in {name.casefold() for name in WORKSPACE_FILES} or normalized == 'system' or normalized.startswith('system/'):
        return True
    vault, boot = _load_vault(ws)
    target = [part.casefold() for part in (ws / rel).resolve().parts]
    root = [part.casefold() for part in vault.resolve().parts]
    if target[:len(root)] != root:
        return False
    parts = target[len(root):]
    if not parts:
        return False
    if len(parts) == 1 and (parts[0] in VAULT_ROOT_PROTECTED or
                            any(term in parts[0] for term in
                                ("taxonomy", "ontology", "continuity", "schema", "tags"))):
        return True  # vault-root policy/schema/tag notes
    if parts[0] == "agents":
        if len(parts) == 2 and parts[1] in ("roster.md", "ontology.md"):
            return True
        if len(parts) >= 2 and parts[1] == "rules":
            return True
    return False


def _nfc(names):
    """Git on macOS reports decomposed file names composed, so compare names after NFC."""
    return {unicodedata.normalize("NFC", name) for name in names}


def _porcelain(ws):
    proc = _git(ws, "status", "--porcelain=v1", "-z", "-uall", check=False)
    if proc.returncode != 0:
        raise GitError("git status failed: %s" % proc.stderr.strip())
    staged, unstaged, untracked, conflicts = [], [], [], []
    entries = iter(proc.stdout.split("\0"))
    for line in entries:
        if not line:
            continue
        x, y, path = line[0], line[1], line[3:]
        if x in "RC" or y in "RC":
            next(entries, None)  # -z rename/copy's second path is the source
        if x == "?" and (path == ASK_DIR or path.startswith(ASK_DIR + "/")):
            continue
        if x == "U" or y == "U" or (x == "A" and y == "A") or (x == "D" and y == "D"):
            conflicts.append(path)
        if x == "?" and y == "?":
            untracked.append(path)
            continue
        if x != " ":
            staged.append(path)
        if y != " ":
            unstaged.append(path)
    return {"staged": sorted(staged), "unstaged": sorted(unstaged),
            "untracked": sorted(untracked), "conflicts": sorted(conflicts)}


def _branch(ws):
    proc = _git(ws, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return "main"


def _upstream(ws):
    proc = _git(ws, "rev-parse", "--abbrev-ref", "@{u}", check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _ahead_behind(ws):
    up = _upstream(ws)
    if up is None:
        return {"ahead": 0, "behind": 0, "upstream": None}
    ahead = _git(ws, "rev-list", "--count", "%s..HEAD" % "@{u}",
                 check=False)
    behind = _git(ws, "rev-list", "--count", "HEAD..%s" % "@{u}",
                  check=False)
    try:
        return {"ahead": int(ahead.stdout.strip()),
                "behind": int(behind.stdout.strip()), "upstream": up}
    except ValueError:
        return {"ahead": 0, "behind": 0, "upstream": up}


def initialize(workspace):
    """Init git main if absent; refuse containing repos. No network."""
    ws = _ws(workspace)
    top = _toplevel(ws)
    if top is not None:
        if top != ws.resolve():
            raise GitError(
                "workspace %s is inside containing repo %s" % (ws, top))
        return {"initialized": False, "branch": _branch(ws),
                "path": str(ws)}
    proc = _git(ws, "init", "-b", "main", check=False)
    if proc.returncode != 0:  # git < 2.28 fallback
        _git(ws, "init")
        _git(ws, "symbolic-ref", "HEAD", "refs/heads/main")
    return {"initialized": True, "branch": "main", "path": str(ws)}


def status(workspace):
    ws = _ensure_root(workspace)
    porc = _porcelain(ws)
    ab = _ahead_behind(ws)
    clean = not any(porc.values())
    try:
        origin = _git(ws, "remote", "get-url", "origin",
                      check=False).stdout.strip() or None
    except GitError:
        origin = None
    return {"path": str(ws), "branch": _branch(ws), "clean": clean,
            "staged": porc["staged"], "unstaged": porc["unstaged"],
            "untracked": porc["untracked"], "conflicts": porc["conflicts"],
            "ahead": ab["ahead"],
            "behind": ab["behind"], "upstream": ab["upstream"],
            "origin": origin}


def _parse_slug(repository):
    if not isinstance(repository, str) or not repository.strip():
        raise GitError("repository must be 'owner/name' or a GitHub URL")
    repo = repository.strip()
    if "://" in repo:
        parts = urlsplit(repo)
        if parts.scheme not in ("https",):
            raise GitError("only https GitHub remote URLs are accepted")
        if parts.username or parts.password or "@" in parts.netloc:
            raise GitError("credential-bearing remote URLs are never accepted")
        if parts.hostname != "github.com":
            raise GitError("only github.com remotes are accepted")
        slug = parts.path.strip("/").removesuffix(".git")
        if not SLUG_RE.match(slug):
            raise GitError("cannot parse owner/name from URL")
        return slug
    slug = repo.removesuffix(".git").strip("/")
    if not SLUG_RE.match(slug):
        raise GitError("repository must look like 'owner/name'")
    return slug


def _gh(*args):
    try:
        proc = subprocess.run(
            ["gh", *args], text=True, capture_output=True,
            env=_git_env(), stdin=subprocess.DEVNULL, timeout=NETWORK_TIMEOUT)
    except FileNotFoundError:
        raise GitError("gh CLI is not installed; cannot verify remote privacy")
    except subprocess.TimeoutExpired:
        raise GitError("gh privacy verification timed out")
    return proc


def _gh_visibility(slug):
    proc = _gh("repo", "view", slug, "--json", "visibility")
    if proc.returncode != 0:
        raise GitError("gh cannot see repo %s: %s"
                       % (slug, (proc.stderr or proc.stdout).strip()))
    try:
        return json.loads(proc.stdout)["visibility"].upper()
    except (ValueError, KeyError, AttributeError):
        raise GitError("gh returned unreadable visibility for %s" % slug)


def _origin_slug(url):
    if url.startswith("git@github.com:"):
        slug = url.split(":", 1)[1].removesuffix(".git")
        return slug if SLUG_RE.match(slug) else None
    if "://" in url:
        parts = urlsplit(url)
        if (parts.hostname == "github.com" and parts.scheme == "https"
                and not parts.username and not parts.password
                and "@" not in parts.netloc and not parts.port
                and not parts.query and not parts.fragment):
            slug = parts.path.strip("/").removesuffix(".git")
            return slug if SLUG_RE.match(slug) else None
    return None


def _ensure_private_remote(ws):
    """Verify origin privacy via gh. Returns origin URL.

    Verify both fetch and effective push URLs before network access.
    """
    fetch = _git(ws, "remote", "get-url", "--all", "origin", check=False)
    if fetch.returncode != 0:
        return None
    push = _git(ws, "remote", "get-url", "--push", "--all", "origin")
    fetch_urls = fetch.stdout.splitlines()
    push_urls = push.stdout.splitlines()
    if len(fetch_urls) != 1 or len(push_urls) != 1:
        raise GitError("multiple remote URLs are not accepted")
    url = fetch_urls[0]
    slug = _origin_slug(url)
    if slug is None or _origin_slug(push_urls[0]) != slug:
        raise GitError("remote is not a verifiable matching github.com URL")
    visibility = _gh_visibility(slug)
    if visibility != "PRIVATE":
        raise GitError("refusing to push: remote %s is %s" % (slug, visibility))
    return url


def configure_remote(workspace, repository, create=False):
    """Verify/create a PRIVATE GitHub repo via gh and set origin."""
    ws = _ensure_root(workspace)
    slug = _parse_slug(repository)
    proc = _gh("repo", "view", slug, "--json", "visibility")
    if proc.returncode != 0:
        if not create:
            raise GitError("repo %s not visible to gh (use create=True): %s"
                           % (slug, (proc.stderr or proc.stdout).strip()))
        made = _gh("repo", "create", slug, "--private")
        if made.returncode != 0:
            raise GitError("gh could not create private repo %s: %s"
                           % (slug, (made.stderr or made.stdout).strip()))
        proc = _gh("repo", "view", slug, "--json", "visibility")
        if proc.returncode != 0:
            raise GitError("gh cannot verify created repo %s" % slug)
    try:
        visibility = json.loads(proc.stdout)["visibility"].upper()
    except (ValueError, KeyError, AttributeError):
        raise GitError("gh returned unreadable visibility for %s" % slug)
    if visibility != "PRIVATE":
        raise GitError("refusing remote: repo %s is %s (private only)"
                       % (slug, visibility))
    url = "https://github.com/%s.git" % slug
    exists = _git(ws, "remote", "get-url", "origin", check=False)
    if exists.returncode == 0:
        _git(ws, "remote", "set-url", "origin", url)
    else:
        _git(ws, "remote", "add", "origin", url)
    return {"repository": slug, "visibility": visibility, "origin": url}


def _push(ws):
    if _git(ws, "rev-parse", "--verify", "HEAD", check=False).returncode != 0:
        return {"pushed": False, "backup_pending": False, "reason": "no-commits"}
    url = _ensure_private_remote(ws)
    if url is None:
        return {"pushed": False, "backup_pending": True,
                "reason": "no-remote"}
    proc = _git(ws, "push", "-u", "origin", "HEAD", check=False)
    if proc.returncode != 0:
        out = (proc.stderr or proc.stdout).strip()
        if any(term in out.lower() for term in
               ("non-fast-forward", "fetch first", "rejected", "stale info")):
            return {"pushed": False, "backup_pending": True,
                    "reason": "diverged"}
        return {"pushed": False, "backup_pending": True,
                "reason": "offline", "detail": out[:500]}
    return {"pushed": True, "backup_pending": False}


def push_pending(workspace):
    """Push ahead commits after a privacy check; offline -> backup-pending."""
    ws = _ensure_root(workspace)
    _acquire_lock(ws)
    try:
        if _ahead_behind(ws)["ahead"] <= 0 and _upstream(ws) is None:
            pass
        return _push(ws)
    finally:
        _release_lock(ws)


def sync(workspace):
    """Fetch, ff-only merge when clean, push ahead. No force/stash/rebase."""
    ws = _ensure_root(workspace)
    _acquire_lock(ws)
    try:
        st = status(ws)
        out = {"clean": st["clean"], "fetched": False, "pulled": False,
               "pushed": False, "backup_pending": False, "offline": False,
               "ahead": st["ahead"], "behind": st["behind"]}
        if active_writes(ws) or st["conflicts"] or st["staged"]:
            out["pull_reason"] = "active-writers" if active_writes(ws) else "conflicts" if st["conflicts"] else "staged-work"
            out["backup_pending"] = True
            out["push_reason"] = "sync-deferred"
            return out
        url = _ensure_private_remote(ws)
        has_origin = url is not None
        if not has_origin:
            out["backup_pending"] = True
            out["push_reason"] = "no-remote"
            return out
        if has_origin:
            fetch = _git(ws, "fetch", "origin", check=False)
            if fetch.returncode != 0:
                out["offline"] = True
                out["backup_pending"] = True
                out["push_reason"] = "fetch-failed"
                return out
            else:
                out["fetched"] = True
        if out["fetched"] and st["clean"] and _upstream(ws):
            merge = _git(ws, "merge", "--ff-only", "@{u}", check=False)
            if merge.returncode == 0:
                out["pulled"] = True
            else:
                out["pull_reason"] = "non-fast-forward"
        elif not st["clean"]:
            out["pull_reason"] = "dirty"
        ab = _ahead_behind(ws)
        out["ahead"], out["behind"] = ab["ahead"], ab["behind"]
        if ab["ahead"] > 0 or (_upstream(ws) is None and has_origin):
            if ab["behind"] > 0:
                out["backup_pending"] = True
                out["push_reason"] = "behind"
                return out
            res = _push(ws)
            out["pushed"] = res["pushed"]
            out["backup_pending"] = res["backup_pending"]
            if res.get("reason"):
                out["push_reason"] = res["reason"]
        return out
    finally:
        _release_lock(ws)


def _identity(ws):
    # Repo-scoped only: global/system identity must not leak into ASK commits.
    name = _git(ws, "config", "--local", "user.name",
                check=False).stdout.strip()
    email = _git(ws, "config", "--local", "user.email",
                 check=False).stdout.strip()
    return name, email


def checkpoint(workspace, paths, message, validator, owner_approved=False,
               actor="agent"):
    """Stage exactly `paths`, validate the staged snapshot, commit, push."""
    ws = _ensure_root(workspace)
    if not isinstance(paths, (list, tuple)) or not paths:
        raise GitError("paths must be a non-empty list of workspace-relative paths")
    if not isinstance(message, str) or not message.strip():
        raise GitError("message must be a non-empty string")
    if not callable(validator):
        raise GitError("validator must be callable")
    if not isinstance(actor, str) or not actor:
        raise GitError("actor must be a non-empty string")
    rels = [_check_rel(ws, p) for p in paths]
    if len(set(rels)) != len(rels):
        raise GitError("duplicate paths in checkpoint")
    for rel in rels:
        if _is_protected(ws, rel) and not owner_approved:
            raise GitError("protected path needs owner approval: %s" % rel)
    _acquire_lock(ws)
    try:
        return _checkpoint_locked(ws, rels, message, validator)
    finally:
        _release_lock(ws)


def blob_sha(data):
    """Git blob SHA-1, identical to `git hash-object`."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _write_atomic(path, data, mode):
    tmp = path.with_name(".%s.%s.tmp" % (path.name, secrets.token_hex(4)))
    fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(str(tmp), mode)
        os.replace(str(tmp), str(path))
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _head(ws):
    proc = _git(ws, "rev-parse", "--verify", "HEAD", check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def _unstage(ws, rels, has_head):
    if has_head:
        _git(ws, "reset", "-q", "--", *rels, check=False)
    else:
        _git(ws, "rm", "--cached", "-q", "--ignore-unmatch", "--", *rels, check=False)


CHANGED_DURING_WRITE = "changed on disk during the write"
_UNREADABLE = object()


def _bytes_on_disk(path):
    """The file's bytes, None when absent, or a sentinel that equals nothing when it is not a plain file."""
    try:
        if path.is_symlink() or path.is_dir():
            return _UNREADABLE
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        return _UNREADABLE


def _restore(ws, rels, snapshots, created_dirs, expected):
    """Put each file back to its snapshot unless someone else changed it since ASK last wrote it.

    A file whose bytes differ from `expected` holds an edit made outside ASK (an editor open on the
    vault, say); restoring over it would destroy that edit, so it stays and is reported.
    """
    failed, skipped = [], []
    for rel in rels:
        data, mode = snapshots[rel]
        path = ws / rel
        if _bytes_on_disk(path) != expected[rel]:
            skipped.append({"path": rel, "reason": CHANGED_DURING_WRITE})
            continue
        try:
            if data is None:
                if path.exists() or path.is_symlink():
                    path.unlink()
            else:
                _write_atomic(path, data, mode)
        except OSError:
            failed.append(rel)
    for directory in sorted(created_dirs, key=lambda p: len(p.parts), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass
    return failed, skipped


def apply_and_checkpoint(workspace, changes, message, validator, actor):
    """Write or delete files, validate the staged snapshot, commit and push.

    Each change is {"rel", "content" (bytes, or None to delete), "base_sha"}.
    Everything happens under one lock. If anything fails before the commit,
    every touched file returns to its exact prior bytes and nothing stays staged.
    The one exception is a file someone else edited after ASK wrote it: it keeps those bytes, is
    unstaged, and the raised error carries `not_restored` ([{"path", "reason"}]).
    """
    ws = _ensure_root(workspace)
    if not isinstance(changes, (list, tuple)) or not changes:
        raise GitError("changes must be a non-empty list")
    if not isinstance(message, str) or not message.strip():
        raise GitError("message must be a non-empty string")
    if not callable(validator):
        raise GitError("validator must be callable")
    if (not isinstance(actor, str) or not actor.strip()
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in actor)):
        raise GitError("actor must be a non-empty single-line string")
    plan = []
    for change in changes:
        content, base = change.get("content"), change.get("base_sha")
        if content is not None and not isinstance(content, bytes):
            raise GitError("content must be bytes or None")
        if base is not None and not isinstance(base, str):
            raise GitError("base_sha must be a string or None")
        rel = _check_rel(ws, change.get("rel"), must_exist=False)
        if content is None and base is None:
            raise GitError("delete requires base_sha: %s" % rel)
        if _is_protected(ws, rel):
            raise GitError("protected path needs owner approval: %s" % rel)
        plan.append((rel, content, base))
    rels = [rel for rel, _, _ in plan]
    if len(set(rels)) != len(rels):
        raise GitError("duplicate paths in changes")
    _acquire_lock(ws)
    try:
        porc = _porcelain(ws)
        if porc["conflicts"]:
            raise GitError("unresolved conflict present")
        if porc["staged"]:
            raise GitError("preexisting staged file present, refusing: %s" % porc["staged"][0])
        snapshots = {}
        for rel, _, base in plan:
            path = ws / rel
            data = path.read_bytes() if path.is_file() else None
            current = blob_sha(data) if data is not None else None
            if current != base:
                raise GitError("conflict: %s expected %s found %s"
                               % (rel, base or "absent", current or "absent"))
            snapshots[rel] = (data, path.stat().st_mode & 0o777 if data is not None else None)
        indexed = _index_blobs(ws)
        for rel, content, _ in plan:
            if content is None and unicodedata.normalize("NFC", rel) not in indexed:
                # Nothing in git would hold the note afterwards, so the delete could not be undone.
                raise GitError("%s is not tracked by git; nothing to delete over MCP" % rel)
        head_before = _head(ws)
        created_dirs = []
        expected = {rel: snapshots[rel][0] for rel in rels}
        try:
            for rel, content, _ in plan:
                path = ws / rel
                if content is None:
                    path.unlink()
                    expected[rel] = None
                    continue
                missing = []
                parent = path.parent
                while not parent.exists():
                    missing.append(parent)
                    parent = parent.parent
                path.parent.mkdir(parents=True, exist_ok=True)
                created_dirs.extend(missing)
                _write_atomic(path, content, snapshots[rel][1])
                expected[rel] = content
            return _checkpoint_locked(
                ws, rels, message.strip() + "\n\nASK-Actor: " + actor.strip(), validator,
                _must_stage(ws, plan))
        except CommittedError as exc:
            return {"committed": True, "commit": exc.commit, "pushed": False,
                    "backup_pending": True, "reason": "remote-refused",
                    "detail": exc.detail[:500]}
        except BaseException as exc:
            if getattr(exc, "ask_committed", False):
                raise
            failed, skipped = [], []
            try:
                failed, skipped = _restore(ws, rels, snapshots, created_dirs, expected)
            finally:
                try:
                    _unstage(ws, rels, head_before is not None)
                except GitError:
                    pass
            if failed:
                error = GitError("could not restore %s after: %s" % (", ".join(failed), exc))
                error.not_restored = skipped
                raise error
            if skipped:
                exc.not_restored = skipped
            raise
    finally:
        _release_lock(ws)


def _landed_commit(ws, tree, head_before):
    """Return HEAD when it is the commit of `tree` made directly on `head_before`, else None."""
    try:
        head = _head(ws)
        if head is None or head == head_before:
            return None
        if _git(ws, "rev-parse", "HEAD^{tree}").stdout.strip() != tree:
            return None
        parent = _git(ws, "rev-parse", "--verify", "-q", "HEAD^", check=False)
        if (parent.stdout.strip() if parent.returncode == 0 else None) != head_before:
            return None
        return head
    except GitError:
        return None


def _index_blobs(ws):
    """Blob sha of every path in the index, keyed by NFC-normalised name."""
    indexed = {}
    for entry in _git(ws, "ls-files", "-s", "-z").stdout.split("\0"):
        meta, _, path = entry.partition("\t")
        if path:
            indexed[unicodedata.normalize("NFC", path)] = meta.split()[1]
    return indexed


def _must_stage(ws, plan):
    """Paths whose new bytes differ from what the index holds, so `git add` has to stage them.

    The index is the reference, not the working-tree snapshot: a note with local edits that is
    written back to its committed bytes changes nothing to stage. A path spelled with the wrong
    case has no index entry, so it always counts as needing staging.
    """
    indexed = _index_blobs(ws)
    must = set()
    for rel, content, _ in plan:
        current = indexed.get(unicodedata.normalize("NFC", rel))
        if content is None:
            if current is not None:
                must.add(rel)
        elif current is None or current != _stored_blob_sha(ws, rel, content):
            must.add(rel)
    return must


def _stored_blob_sha(ws, rel, content):
    """The blob sha git would store for `content` at `rel`, after line-ending and clean filters.

    `git add` stores the filtered bytes, so comparing the raw bytes with the index would call an
    unchanged note changed under core.autocrlf or a clean filter.
    """
    proc = _git(ws, "hash-object", "--path", rel, "--stdin", input=content, check=False)
    sha = proc.stdout.decode("ascii", "replace").strip()
    return sha if proc.returncode == 0 and re.fullmatch(r"[0-9a-f]{40,64}", sha) else blob_sha(content)


def _checkpoint_locked(ws, rels, message, validator, must_stage=()):
        porc = _porcelain(ws)
        if porc["conflicts"]:
            raise GitError("unresolved conflict present")
        if porc["staged"]:
            raise GitError("preexisting staged file present, refusing: %s" % porc["staged"][0])
        name, email = _identity(ws)
        if not name or not email:
            raise GitError(
                "missing repo-scoped identity; run: git -C %s config "
                "user.name 'Your Name' && git -C %s config "
                "user.email 'you@example.com'" % (ws, ws))
        _git(ws, "add", "-A", "--", *rels)
        if must_stage:
            staged = _nfc(_git(ws, "diff", "--cached", "--name-only", "--no-renames", "-z").stdout.split("\0"))
            missing = sorted(name for name in must_stage if unicodedata.normalize("NFC", name) not in staged)
            if missing:
                raise GitError("changed file was not staged: %s" % ", ".join(missing[:5]))
        if _git(ws, "diff", "--cached", "--quiet", check=False).returncode == 0:
            res = _push(ws) if (_ahead_behind(ws)["ahead"] > 0 or
                                _upstream(ws) is None) else \
                {"pushed": False, "backup_pending": False}
            return {"committed": False, "reason": "no-changes",
                    "pushed": res["pushed"],
                    "backup_pending": res["backup_pending"]}
        try:
            validator()
            extras = _nfc(_porcelain(ws)["staged"]) - _nfc(rels)
            if extras:
                raise GitError("validator staged undeclared files: %s" %
                               ", ".join(sorted(extras)[:5]))
        except Exception as e:
            if _git(ws, "rev-parse", "--verify", "HEAD", check=False).returncode == 0:
                _git(ws, "reset", "-q")
            else:
                indexed = _git(ws, "ls-files", "-z").stdout.split("\0")
                indexed = [p for p in indexed if p]
                if indexed:
                    _git(ws, "rm", "--cached", "-q", "--ignore-unmatch",
                         "--", *indexed)
            raise GitError("validator rejected staged snapshot: %s" % e)
        tree = _git(ws, "write-tree").stdout.strip()
        head_before = _head(ws)
        try:
            _git(ws, "commit", "-m", message.strip())
            sha = _git(ws, "rev-parse", "HEAD").stdout.strip()
        except BaseException as e:
            # An interrupt can arrive after git finished the commit; callers must not roll that back.
            sha = _landed_commit(ws, tree, head_before)
            if sha is None:
                raise
            if not isinstance(e, Exception):
                e.ask_committed = True
                raise
            return {"committed": True, "commit": sha, "pushed": False,
                    "backup_pending": True, "reason": "commit-interrupted"}
        try:
            res = _push(ws)
        except GitError as e:
            if _policy_refusal(e):
                raise CommittedError(sha, 'Local commit %s saved; remote refused: %s' % (sha, e))
            return {"committed": True, "commit": sha, "pushed": False,
                    "backup_pending": True, "reason": "privacy-unverified"}
        except BaseException as e:
            # Interrupted after the commit landed: callers must not roll the files back.
            e.ask_committed = True
            raise
        return {"committed": True, "commit": sha, "pushed": res["pushed"],
                "backup_pending": res["backup_pending"]}
