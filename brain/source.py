"""Source text of indexed code, with or without a checkout on disk.

A code-graph project remembers the folder it was indexed from (`root_path`). For a local repository, or a
server-managed one with BRAIN_KEEP_CHECKOUTS=true, that folder holds the files. Otherwise the folder was a temporary
worktree, removed after indexing, and the text comes from the clone's object store at the indexed commit
(`git cat-file --batch`, `git grep <commit>`): one copy of the source per repository instead of one per repository
and per branch overlay, shared by every branch through git's own deduplication.

Lookups never fetch: GIT_NO_LAZY_FETCH keeps a blobless clone from going to the server for a blob it lacks (the
worktree used for indexing brought every blob of the indexed commit into the object store).
"""
from __future__ import annotations

import os
import subprocess
import threading
from collections import OrderedDict
from pathlib import Path

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"}
_lock = threading.Lock()
_lines: OrderedDict = OrderedDict()   # (git dir, commit, path) -> list of lines; least recently used first
_LINES_MAX = 256
_where: dict = {"mtime": None, "map": {}}


def where(project: str) -> tuple[Path, str] | None:
    """(clone folder, indexed commit) of a server-managed project, from data/state.json; None when unknown."""
    from . import repos
    f = repos._state_file()
    try:
        mtime = f.stat().st_mtime_ns
    except OSError:
        return None
    with _lock:
        if _where["mtime"] != mtime:
            st, out = repos.state(), {}
            for name, info in st["repos"].items():
                if info.get("project") and info.get("commit"):
                    out[info["project"]] = (name, info["commit"])
            for b in st["branches"].values():
                if b.get("project") and b.get("commit"):
                    out[b["project"]] = (b["repo"], b["commit"])
            _where.update(mtime=mtime, map=out)
        hit = _where["map"].get(project)
    if not hit:
        return None
    try:
        r = repos.repo(hit[0])
    except KeyError:
        return None
    root = repos.checkout(r)
    return (root, hit[1]) if (root / ".git").exists() else None


def _on_disk(root: Path | None, rel: str) -> Path | None:
    if not root or not root.is_dir():
        return None
    fp = (root / rel).resolve()
    return fp if root.resolve() in fp.parents and fp.is_file() else None


def _cat(git_dir: Path, commit: str, paths: list[str]) -> dict[str, bytes]:
    """Blob contents of many paths at one commit in one git process. Missing paths are left out."""
    want = [p for p in paths if p and "\n" not in p]
    if not want:
        return {}
    try:
        r = subprocess.run(["git", "-C", str(git_dir), "cat-file", "--batch"], capture_output=True, timeout=120,
                           input="".join(f"{commit}:{p}\n" for p in want).encode("utf-8"),
                           creationflags=NO_WINDOW, env=_ENV)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    out, buf, i = {}, r.stdout, 0
    for p in want:
        nl = buf.find(b"\n", i)
        if nl < 0:
            break
        head = buf[i:nl].split()
        i = nl + 1
        if len(head) == 3 and head[1] == b"blob":
            n = int(head[2])
            out[p] = buf[i:i + n]
            i += n + 1
        elif len(head) == 3:          # a tree or another object: its content is skipped
            i += int(head[2]) + 1
    return out


def lines(project: str, root: Path | None, rel: str) -> list[str] | None:
    """Lines of one file of an indexed project: from disk when the indexed folder still has it, else from git."""
    many = files(project, root, [rel])
    return many.get(rel)


def files(project: str, root: Path | None, rels: list[str]) -> dict[str, list[str]]:
    """Lines of many files of one project (one git process for those not on disk or cached)."""
    out: dict[str, list[str]] = {}
    rels = [r.replace("\\", "/").removeprefix("./") for r in dict.fromkeys(rels) if r and not r.startswith("<")]
    missing = []
    for rel in rels:
        fp = _on_disk(root, rel)
        if fp:
            try:
                out[rel] = fp.read_text(encoding="utf-8", errors="replace").splitlines()
                continue
            except OSError:
                pass
        missing.append(rel)
    if not missing:
        return out
    loc = where(project)
    if not loc:
        return out
    git_dir, commit = loc
    todo = []
    with _lock:
        for rel in missing:
            key = (str(git_dir), commit, rel)
            if key in _lines:
                _lines.move_to_end(key)
                out[rel] = _lines[key]
            else:
                todo.append(rel)
    if todo:
        got = _cat(git_dir, commit, todo)
        with _lock:
            for rel, data in got.items():
                text = data.decode("utf-8", errors="replace").splitlines()
                out[rel] = text
                if len(todo) <= 32:   # bulk reads (embedding every symbol) are not worth caching
                    _lines[(str(git_dir), commit, rel)] = text
                    while len(_lines) > _LINES_MAX:
                        _lines.popitem(last=False)
    return out


def available(project: str, root: Path | None) -> bool:
    """True when the project's source can be read at all (on disk or from git)."""
    return bool(root and root.is_dir()) or where(project) is not None


def grep(project: str, pattern: str, regex: bool = False, path: str | None = None, limit: int = 200,
         timeout: float = 60) -> list[tuple[str, int, str]] | None:
    """(path, line, text) of lines matching `pattern` at the project's indexed commit (`git grep`, binary files
    skipped); None when the project has no clone to search."""
    loc = where(project)
    if not loc:
        return None
    git_dir, commit = loc
    cmd = ["git", "-C", str(git_dir), "-c", "core.quotepath=off", "grep", "-n", "-I", "--no-color",
           "-E" if regex else "-F", "-e", pattern, commit]
    if path:
        cmd += ["--", path.replace("\\", "/").strip("/")]
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW, env=_ENV)
    except OSError:
        return None
    out: list[tuple[str, int, str]] = []
    prefix = f"{commit}:".encode()
    try:
        for raw in p.stdout:
            if raw.startswith(prefix):
                raw = raw[len(prefix):]
            rel, _, rest = raw.partition(b":")
            num, _, text = rest.partition(b":")
            if not num.isdigit():
                continue
            out.append((rel.decode("utf-8", errors="replace"), int(num),
                        text.rstrip(b"\r\n").decode("utf-8", errors="replace")))
            if len(out) >= limit:
                break
    finally:
        p.kill()
        try:
            p.wait(timeout)
        except subprocess.TimeoutExpired:
            pass
    return out
