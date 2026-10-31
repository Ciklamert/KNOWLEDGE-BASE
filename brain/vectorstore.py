"""The vector store: every embedding AI-BRAIN keeps, stored once.

Vectors are content-addressed: id = SHA-256 of (embedding model, text). Document passages, concept names, code
symbols of every repository and branch overlay, and questions all embed through llm.embed, which asks the store
first, so a text embedded once (re-index, re-upload, a new document version, an overlay whose symbols equal its
main branch's) never costs another API call and never takes space twice. The indexes keep only REFERENCES:
(kind, repo, branch, doc_id, item) -> id, for example ("code", "billing", "feature-x", "", <qualified name>) or
("passage", "", "", <document id>, <passage id>).

A vector is stored as int8 with its own scale: L2-normalised, divided by its largest component and multiplied by 127,
plus one float32 step (largest component / 127), so 1 byte per dimension + 4. Queries stay float32 and score the
int8 vectors directly (asymmetric): score = cosine similarity, higher = better.

Search is a NumPy dot product over the references a filter selects (milliseconds for 100k vectors); the matrices
are cached in memory until a reference of that kind changes. Vectors no reference uses any more are kept for
BRAIN_VECTOR_CACHE_DAYS days after their last use (gc(), daily), so a branch re-created or a document uploaded again
within that time still costs no API call.

BRAIN_VECTOR_BACKEND chooses the implementation: sqlite (data/vectors.db, the default) or package.module:Class, any
class with the VectorStore methods (for example a pgvector or Qdrant adapter).
"""
from __future__ import annotations

import hashlib
import importlib
import struct
import threading
import time
from typing import Iterable, Protocol, Sequence

import numpy as np

from . import settings as cfg
from . import storage

FILTERS = ("repo", "branch", "doc_id")


def key(model: str, text: str) -> bytes:
    """The id of a text's vector."""
    return hashlib.sha256(f"{model}\0{text}".encode("utf-8", "replace")).digest()


def quantise(vectors) -> tuple[np.ndarray, np.ndarray]:
    """(int8 matrix, float32 steps) of float vectors: each vector L2-normalised and scaled by its own largest value."""
    m = np.asarray(vectors, dtype=np.float32)
    m = m / np.maximum(np.linalg.norm(m, axis=1, keepdims=True), 1e-9)
    step = np.maximum(np.abs(m).max(axis=1), 1e-9) / 127.0
    return np.clip(np.round(m / step[:, None]), -127, 127).astype(np.int8), step.astype(np.float32)


def pack(q: np.ndarray, step: float) -> bytes:
    return struct.pack("<f", step) + q.tobytes()


def unpack(blob: bytes) -> tuple[np.ndarray, float]:
    return np.frombuffer(blob, dtype=np.int8, offset=4), struct.unpack_from("<f", blob)[0]


def scores(q8: np.ndarray, step: np.ndarray, query: np.ndarray) -> np.ndarray:
    """Cosine similarities of an int8 matrix to a float32 unit query, in blocks (bounded memory)."""
    out = np.empty(len(q8), dtype=np.float32)
    for i in range(0, len(q8), 16384):
        out[i:i + 16384] = q8[i:i + 16384].astype(np.float32) @ query
    return out * step


class VectorStore(Protocol):
    def put(self, vectors: dict[bytes, Sequence[float]]) -> None:
        """Store vectors by id."""

    def get(self, ids: list[bytes]) -> dict[bytes, np.ndarray]:
        """The stored vectors among these ids (unit float32); marks them used today."""

    def has(self, ids: list[bytes]) -> set[bytes]:
        """The ids among these that are stored."""

    def link(self, kind: str, refs: Iterable[tuple[str, bytes]], repo: str = "", branch: str = "", doc_id: str = "",
             replace: bool = False) -> None:
        """Record references item -> vector id; replace=True first deletes the references of this kind+filter."""

    def delete(self, kind: str, items: list[str] | None = None, **filters) -> int:
        """Delete references (of these items, or all matching the filter); the vectors stay until gc()."""

    def items(self, kind: str, **filters) -> dict[str, str]:
        """{item: doc_id} of the references matching the filter."""

    def search(self, query: Sequence[float], k: int, kind: str, **filters) -> list[tuple[str, float]]:
        """The k items nearest to the query, (item, cosine similarity) best first."""

    def matrix(self, kind: str, **filters) -> tuple[list[str], np.ndarray, np.ndarray]:
        """(items, int8 matrix, float32 steps) of the references matching the filter."""

    def vectors(self, kind: str, items: list[str], **filters) -> dict[str, np.ndarray]:
        """{item: unit float32 vector} for these items."""

    def gc(self, days: int) -> int:
        """Delete vectors no reference uses that were last used more than `days` days ago (0 = never)."""

    def stats(self) -> dict:
        """{vectors, bytes, refs: {kind: count}}."""


def _today() -> int:
    return int(time.time() // 86400)


class SQLiteStore:
    """data/vectors.db: vec(id, q = step + int8 bytes, day of last use), ref(kind, repo, branch, item, doc_id, id)."""

    def __init__(self):
        self.lock = threading.RLock()
        self.file = None
        self.db = None
        self.gen: dict[str, int] = {}
        self.cache: dict[tuple, tuple] = {}

    def _c(self):
        f = cfg.data_dir() / "vectors.db"
        if self.db is None or self.file != f:
            self.db = storage.connect(f)
            self.db.executescript("""
                DROP TABLE IF EXISTS v;
                -- a rowid table: a 1 KB vector row fits in its page (in a WITHOUT ROWID table it would spill to an
                -- overflow page of its own, 4 KB per vector)
                CREATE TABLE IF NOT EXISTS vec(id BLOB PRIMARY KEY, q BLOB NOT NULL, day INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS ref(kind TEXT, repo TEXT, branch TEXT, item TEXT, doc_id TEXT, id BLOB NOT NULL,
                  PRIMARY KEY(kind, repo, branch, item)) WITHOUT ROWID;""")
            self.file, self.gen, self.cache = f, {}, {}
        return self.db

    @staticmethod
    def _where(kind: str, filters: dict, items: list[str] | None = None) -> tuple[str, list]:
        sql, args = ["kind = ?"], [kind]
        for f in FILTERS:
            if filters.get(f) is not None:
                sql.append(f"{f} = ?")
                args.append(filters[f])
        if items is not None:
            sql.append(f"item IN ({','.join('?' * len(items)) or 'NULL'})")
            args += items
        return " AND ".join(sql), args

    def put(self, vectors: dict[bytes, Sequence[float]]) -> None:
        if not vectors:
            return
        ids = list(vectors)
        q, step = quantise([vectors[i] for i in ids])
        with self.lock:
            c = self._c()
            c.executemany("INSERT OR REPLACE INTO vec VALUES (?, ?, ?)",
                          [(i, pack(v, s), _today()) for i, v, s in zip(ids, q, step)])
            c.commit()

    def get(self, ids: list[bytes]) -> dict[bytes, np.ndarray]:
        out, today = {}, _today()
        with self.lock:
            c = self._c()
            for i in range(0, len(ids), 500):
                part = ids[i:i + 500]
                for vid, blob in c.execute(f"SELECT id, q FROM vec WHERE id IN ({','.join('?' * len(part))})", part):
                    q, step = unpack(blob)
                    out[vid] = q.astype(np.float32) * step
            if out:
                c.executemany("UPDATE vec SET day = ? WHERE id = ? AND day < ?", [(today, i, today) for i in out])
                c.commit()
        return out

    def has(self, ids: list[bytes]) -> set[bytes]:
        out = set()
        with self.lock:
            c = self._c()
            for i in range(0, len(ids), 500):
                part = ids[i:i + 500]
                out |= {r[0] for r in c.execute(f"SELECT id FROM vec WHERE id IN ({','.join('?' * len(part))})", part)}
        return out

    def link(self, kind, refs, repo="", branch="", doc_id="", replace=False) -> None:
        rows = [(kind, repo, branch, str(item), doc_id, vid) for item, vid in refs]
        with self.lock:
            c = self._c()
            if replace:
                self._delete(c, kind, None, {"repo": repo, "branch": branch, "doc_id": doc_id})
            c.executemany("INSERT OR REPLACE INTO ref VALUES (?,?,?,?,?,?)", rows)
            c.commit()
            self.gen[kind] = self.gen.get(kind, 0) + 1

    def _delete(self, c, kind, items, filters) -> int:
        where, args = self._where(kind, filters, items)
        # the vectors were used until now: gc() counts their days from here
        c.execute(f"UPDATE vec SET day = ? WHERE id IN (SELECT id FROM ref WHERE {where})", [_today(), *args])
        return c.execute(f"DELETE FROM ref WHERE {where}", args).rowcount

    def delete(self, kind, items=None, **filters) -> int:
        items = None if items is None else [str(i) for i in items]
        with self.lock:
            c = self._c()
            n = sum(self._delete(c, kind, items[i:i + 500], filters) for i in range(0, len(items), 500)) \
                if items is not None else self._delete(c, kind, None, filters)
            c.commit()
            self.gen[kind] = self.gen.get(kind, 0) + 1
        return n

    def items(self, kind, **filters) -> dict[str, str]:
        where, args = self._where(kind, filters)
        with self.lock:
            return dict(self._c().execute(f"SELECT item, doc_id FROM ref WHERE {where}", args).fetchall())

    def matrix(self, kind, **filters):
        ck = (kind, *(filters.get(f) for f in FILTERS))
        with self.lock:
            hit = self.cache.get(ck)
            if hit and hit[0] == self.gen.get(kind, 0):
                return hit[1:]
            where, args = self._where(kind, filters)
            rows = self._c().execute(f"SELECT r.item, v.q FROM ref r JOIN vec v ON v.id = r.id WHERE {where}",
                                     args).fetchall()
            dims = {len(r[1]) for r in rows}
            if len(dims) > 1:   # vectors of another dimension (an older model) are left out
                top = max(dims, key=lambda d: sum(len(r[1]) == d for r in rows))
                rows = [r for r in rows if len(r[1]) == top]
            items = [r[0] for r in rows]
            q8 = np.stack([np.frombuffer(r[1], dtype=np.int8, offset=4) for r in rows]) if rows else np.zeros((0, 1), np.int8)
            step = np.asarray([struct.unpack_from("<f", r[1])[0] for r in rows], dtype=np.float32)
            self.cache[ck] = (self.gen.get(kind, 0), items, q8, step)
            return items, q8, step

    def search(self, query, k, kind, **filters) -> list[tuple[str, float]]:
        items, q8, step = self.matrix(kind, **filters)
        q = np.asarray(query, dtype=np.float32)
        if not items or q.shape[0] != q8.shape[1]:
            return []
        s = scores(q8, step, q / max(float(np.linalg.norm(q)), 1e-9))
        top = np.argsort(-s)[:k]
        return [(items[i], float(s[i])) for i in top]

    def vectors(self, kind, items, **filters) -> dict[str, np.ndarray]:
        where, args = self._where(kind, filters, [str(i) for i in items])
        with self.lock:
            rows = self._c().execute(f"SELECT r.item, v.q FROM ref r JOIN vec v ON v.id = r.id WHERE {where}",
                                     args).fetchall()
        out = {}
        for item, blob in rows:
            q, step = unpack(blob)
            out[item] = q.astype(np.float32) * step
        return out

    def gc(self, days: int) -> int:
        if days <= 0:
            return 0
        with self.lock:
            c = self._c()
            n = c.execute("DELETE FROM vec WHERE day < ? AND id NOT IN (SELECT id FROM ref)", (_today() - days,)).rowcount
            c.commit()
        return n

    def stats(self) -> dict:
        with self.lock:
            c = self._c()
            n, size = c.execute("SELECT count(*), coalesce(sum(length(q)), 0) FROM vec").fetchone()
            refs = dict(c.execute("SELECT kind, count(*) FROM ref GROUP BY kind").fetchall())
            unused = c.execute("SELECT count(*) FROM vec WHERE id NOT IN (SELECT id FROM ref)").fetchone()[0]
        return {"backend": "sqlite", "vectors": n, "bytes": size, "unreferenced": unused, "refs": refs}


_inst: dict = {}


def store() -> VectorStore:
    """The configured vector store (BRAIN_VECTOR_BACKEND), created on first use."""
    spec = cfg.get("BRAIN_VECTOR_BACKEND") or "sqlite"
    if _inst.get("spec") != spec:
        if spec == "sqlite":
            cls = SQLiteStore
        else:
            mod, _, name = spec.partition(":")
            cls = getattr(importlib.import_module(mod), name)
        _inst.update(spec=spec, obj=cls())
    return _inst["obj"]
