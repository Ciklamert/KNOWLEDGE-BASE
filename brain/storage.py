"""AI-BRAIN's own SQLite files (data/vectors.db, data/docs/docs.db) and the size report of the data folder.

Every own database is opened through connect(): WAL journal and auto_vacuum=INCREMENTAL, so pages freed by deletes
(a removed overlay, a re-indexed document, collected vectors) go back to the file system when vacuum() runs: once a
day, after an overlay is removed and after a re-index. A file created before incremental vacuum is switched with one
full VACUUM when it is first opened. The code engine's data/cbm/*.db files belong to codebase-memory-mcp and are
only ever deleted whole.
"""
from __future__ import annotations

import sqlite3
import threading
import zlib
from pathlib import Path

from . import settings as cfg

_files: set[Path] = set()
_lock = threading.Lock()
ZMIN = 200   # texts longer than this many bytes are stored zlib-compressed


def connect(file: Path, **kw) -> sqlite3.Connection:
    file.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(file, check_same_thread=False, timeout=30, **kw)
    if c.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
        c.execute("PRAGMA auto_vacuum=INCREMENTAL")   # takes effect on an empty file at once, else after VACUUM
        c.execute("VACUUM")
    c.execute("PRAGMA journal_mode=WAL")
    with _lock:
        _files.add(file.resolve())
    return c


def vacuum() -> int:
    """Give the free pages of every own database back to the file system. Returns the bytes freed."""
    freed = 0
    with _lock:
        files = [f for f in _files if f.exists()]
    for f in files:
        before = _size(f)
        c = sqlite3.connect(f, timeout=30)
        try:
            c.execute("PRAGMA incremental_vacuum").fetchall()   # each step of the statement frees pages
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass   # busy: the next round frees it
        finally:
            c.close()
        freed += max(0, before - _size(f))
    return freed


def z(text: str | None):
    """A text column value: long texts are stored zlib-compressed (BLOB), short ones as they are."""
    if text is None or len(text) <= ZMIN:
        return text
    return zlib.compress(text.encode("utf-8"), 6)


def unz(value):
    return zlib.decompress(value).decode("utf-8") if isinstance(value, bytes) else value


def row_factory(columns: set[str]):
    """sqlite3.Row with the compressed `columns` decompressed: callers read text as before."""
    def make(cur, values):
        names = [d[0] for d in cur.description or ()]
        return sqlite3.Row(cur, tuple(unz(v) if n in columns else v for n, v in zip(names, values)))
    return make


# ---------------------------------------------------------------- size report
def _size(p: Path) -> int:
    if p.is_file():
        return sum(q.stat().st_size for q in (p, Path(f"{p}-wal"), Path(f"{p}-shm")) if q.exists())
    total = 0
    for q in p.rglob("*") if p.is_dir() else []:
        try:
            total += q.stat().st_size if q.is_file() else 0
        except OSError:
            pass
    return total


def report() -> dict:
    """Bytes per data/ folder and file, per repository and branch overlay (clone or worktree + code graph), and the
    vector store's vector and reference counts."""
    from . import repos, vectorstore
    root = cfg.data_dir()
    folders = {p.name: _size(p) for p in sorted(root.iterdir()) if not p.name.endswith(("-wal", "-shm"))}
    cbm = root / "cbm"
    st = repos.state()
    out_repos = []
    for r in repos.all_repos():
        row = {"name": r["name"], "checkout": _size(repos.checkout(r)) if repos.managed(r) else 0,
               "code_graph": _size(cbm / f"{r['name']}.db"), "overlays": []}
        for b in st["branches"].values():
            if b["repo"] == r["name"]:
                row["overlays"].append({"branch": b["branch"], "worktree": _size(Path(b["path"])),
                                        "code_graph": _size(cbm / f"{b['project']}.db")})
        out_repos.append(row)
    return {"data_dir": str(root), "total": sum(folders.values()), "folders": folders, "repos": out_repos,
            "vectors": vectorstore.store().stats()}


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)
