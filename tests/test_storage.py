"""Storage checks (no server, no network): the vector store, int8 precision, migration of the earlier format, the
keyword index without a text copy, incremental vacuum and blobless clones.
    python tests/test_storage.py          (also run by tests/test_static.py; exit code = failures)"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
DOC = """# Ödeme Kuralları

## İade

İade talebi 5.000 TL üzeri ise finans onayı gerekir. Müşteri iade talebini 14 gün içinde yapmalıdır. İade onayı
olmadan ödeme yapılamaz. The Payment Gateway must retry three times when the bank answers 503.

## Glossary

- KDV: katma değer vergisi, her faturaya uygulanır ve iade tutarından düşülür.
"""


def settle(eng) -> None:
    """Wait for the document engine's background completion, then complete what is left."""
    time.sleep(0.1)
    while eng._completing.locked():
        time.sleep(0.05)
    eng.complete()


def run(check, tmp: Path) -> None:
    from brain import codevec, llm, repos, storage, vectorstore
    from brain import settings as cfg
    from brain.providers import docgraph as dg
    data = tmp / "storage-data"
    keep = {k: cfg.get(k) for k in ("BRAIN_DATA_DIR", "BRAIN_EMBEDDING_MODEL", "BRAIN_LLM_BASE_URL", "BRAIN_EMBEDDING_DIM")}
    cfg.update({"BRAIN_DATA_DIR": str(data), "BRAIN_EMBEDDING_MODEL": "m1", "BRAIN_LLM_BASE_URL": "http://gateway/v1",
                "BRAIN_EMBEDDING_DIM": "64"})
    sent = []
    real_post = llm._post

    def fake_post(url, key, body, timeout):
        sent.extend(body["input"])
        rows = []
        for t in body["input"]:
            v = np.zeros(64)
            for w in t.lower().split():
                v[hash(w) % 64] += 1.0
            rows.append((v + 1e-3).tolist())
        return {"data": [{"index": i, "embedding": r} for i, r in enumerate(rows)]}
    llm._post = fake_post
    emb = lambda t: np.asarray(fake_post("", "", {"input": [t]}, 0)["data"][0]["embedding"])
    store = vectorstore.store()

    class Code:   # the code engine, as far as codevec needs it
        syms = {}

        def symbols(self, project, limit):
            return self.syms[project]

        def hits_for(self, project, scored):
            return [{"project": project, "qn": q} for q in scored]

        def with_code(self, hits):
            return hits
    real_code = codevec.providers.code
    codevec.providers.code = lambda: Code()
    try:
        # ------------------------------------------------ one vector per text across documents, code and overlays
        eng = dg.Provider()
        eng.start()
        eng.upload("odeme.md", DOC.encode())
        settle(eng)
        common = [{"qn": f"billing.f{i}", "text": f"def f{i}(): refund payment {i}"} for i in range(20)]
        Code.syms = {"billing": common, "billing--feature-x": common[:19] + [{"qn": "billing.f19", "text": "def f19(): changed"}]}
        repos._save_state(lambda d: d["branches"].__setitem__("billing@feature/x", {
            "repo": "billing", "branch": "feature/x", "project": "billing--feature-x"}))
        codevec.update("billing")
        before = len(sent)
        codevec.update("billing--feature-x")
        st = store.stats()
        check("vector store: an overlay embeds only its changed symbol and adds references, not vectors",
              len(sent) - before == 1 and st["refs"]["code"] == 40 and len(store.items("code", repo="billing", branch="feature/x")) == 20 and not (data / "codevec").exists(), (sent[before:], st))
        cols = [r[1] for r in eng.db.execute("PRAGMA table_info(chunks)")] + [r[1] for r in eng.db.execute("PRAGMA table_info(concepts)")]
        unique = len(set(sent))
        check("vector store: every vector stored once (documents, concepts, code); indexes keep references only",
              st["vectors"] == unique and "vec" not in cols and st["refs"]["passage"] > 0 and st["refs"]["concept"] > 0,
              (st, unique, cols))
        hits = codevec.search(emb("def f3(): refund payment 3").tolist(), ["billing--feature-x"], 3)
        check("vector store: search of an overlay finds its symbols", hits and hits[0]["qn"] == "billing.f3", hits)
        n_sent = len(sent)
        eng.upload("odeme.md", DOC.encode())   # the same document again: every vector comes from the store
        settle(eng)
        check("vector store: a re-uploaded document costs no API call", len(sent) == n_sent, len(sent) - n_sent)
        codevec.remove("billing--feature-x")
        check("vector store: removing an overlay removes its references; shared vectors stay",
              store.stats()["refs"]["code"] == 20 and store.stats()["vectors"] == st["vectors"], store.stats())
        check("vector store: unreferenced vectors are kept BRAIN_VECTOR_CACHE_DAYS, then collected",
              store.gc(180) == 0 and store.stats()["unreferenced"] >= 1, store.stats())

        # ------------------------------------------------ text: compressed, keyword index without a copy
        raw = eng.db.execute("SELECT typeof(text) FROM chunks").fetchall()
        fts_sql = eng.db.execute("SELECT sql FROM sqlite_master WHERE name = 'fts'").fetchone()[0]
        res = eng.search("iade onayı", ["iade", "onay"], 4, 4)
        check("documents: long texts stored compressed and read back as text, keyword index stores no text",
              any(r[0] == "blob" for r in raw) and "content=''" in fts_sql
              and res["chunks"] and "İade" in res["chunks"][0]["content"], (raw, fts_sql))
        check("documents: the Markdown preview is converted again from the original (no converted/ folder)",
              "Ödeme" in eng.markdown("odeme.md") and not (data / "converted").exists())
        eng.stop()

        # ------------------------------------------------ BM25 identical without the text copy
        rows = [(i, *dg.fts_row("odeme.md", "", t, True)) for i, t in enumerate(DOC.split("\n\n") * 3, 1)]
        out = []
        for contentless in (False, True):
            c = sqlite3.connect(":memory:")
            c.execute(f"CREATE VIRTUAL TABLE fts USING fts5(body, stem{', content=' + repr('') if contentless else ''}, "
                      "tokenize='unicode61 remove_diacritics 2')")
            c.executemany("INSERT INTO fts(rowid, body, stem) VALUES (?,?,?)", rows)
            if contentless:   # as the document engine deletes: the values given are made again
                c.executemany("INSERT INTO fts(fts, rowid, body, stem) VALUES ('delete', ?, ?, ?)", [rows[1], rows[4]])
            else:
                c.execute("DELETE FROM fts WHERE rowid IN (2, 5)")
            out.append([c.execute("SELECT rowid, round(rank, 9) FROM fts WHERE fts MATCH ? ORDER BY rank", (q,)).fetchall()
                        for q in ('"iade" OR "onay"', '"odeme"', '"payment gateway"', '"kdv" OR "vergi"')])
        check("keyword index: the same BM25 ranking with and without its own text copy", out[0] == out[1] and out[0][0], out)

        # ------------------------------------------------ int8 precision
        rng = np.random.default_rng(1)
        topics = rng.normal(size=(100, 1024))
        docs = topics[rng.integers(0, 100, 3000)] + 0.8 * rng.normal(size=(3000, 1024))
        qs = topics[rng.integers(0, 100, 100)] + 0.8 * rng.normal(size=(100, 1024))
        docs /= np.linalg.norm(docs, axis=1, keepdims=True)
        qs /= np.linalg.norm(qs, axis=1, keepdims=True)
        exact = qs @ docs.T
        q8, step = vectorstore.quantise(docs)
        approx = np.stack([vectorstore.scores(q8, step, q.astype(np.float32)) for q in qs])
        diff = np.abs(approx - exact)
        top = lambda m: np.argsort(-m, axis=1)[:, :10]
        overlap = np.mean([len(set(a) & set(b)) / 10 for a, b in zip(top(approx), top(exact))])
        a8 = q8[:300].astype(np.float32) * step[:300, None]
        pair = np.abs(a8 @ a8.T - docs[:300] @ docs[:300].T)
        check("int8 vectors: cosine within 0.005 of float32, top-10 ranking equal (99% overlap), concept thresholds unchanged",
              diff.max() < 0.005 and overlap >= 0.99 and pair.max() < 0.005,
              f"max {diff.max():.4f}, mean {diff.mean():.5f}, top-10 overlap {overlap:.3f}, pairs max {pair.max():.4f}")

        # ------------------------------------------------ migration of the earlier format, without API calls
        old = tmp / "storage-old"
        cfg.update({"BRAIN_DATA_DIR": str(old)})
        eng = dg.Provider()
        eng.start()
        eng.upload("odeme.md", DOC.encode())
        db = eng.db
        texts = {r["id"]: dg._etext("odeme.md", r["path"], r["text"]) for r in db.execute("SELECT id, path, text FROM chunks")}
        names = {r["id"]: r["name"] for r in db.execute("SELECT id, name FROM concepts")}
        syms = Code.syms["billing"]
        want = {t: emb(t) for t in [*texts.values(), *names.values(), *(s["text"] for s in syms)]}
        old8 = lambda t: np.clip(np.round(want[t] / np.linalg.norm(want[t]) * 127), -127, 127).astype(np.int8).tobytes()
        db.execute("ALTER TABLE chunks ADD COLUMN vec BLOB")
        db.execute("ALTER TABLE concepts ADD COLUMN vec BLOB")
        for cid, t in texts.items():
            db.execute("UPDATE chunks SET vec = ?, text = ? WHERE id = ?",   # the earlier format: plain text
                       (old8(t), db.execute("SELECT text FROM chunks WHERE id = ?", (cid,)).fetchone()[0], cid))
        for cid, n in names.items():
            db.execute("UPDATE concepts SET vec = ? WHERE id = ?", (old8(n), cid))
        db.execute("DROP TABLE fts")
        db.execute("CREATE VIRTUAL TABLE fts USING fts5(body, stem, tokenize='unicode61 remove_diacritics 2')")
        eng._fill_fts(db)
        db.execute("DELETE FROM meta WHERE key = 'storage'")
        db.execute("UPDATE docs SET turkish = NULL")
        db.commit()
        eng.stop()
        store.delete("passage")
        store.delete("concept")
        c = sqlite3.connect(old / "docs" / "docs.db")
        c.execute("PRAGMA auto_vacuum=NONE")
        c.execute("VACUUM")
        c.close()
        (old / "converted").mkdir()
        (old / "converted" / "odeme.md.md").write_text(DOC, encoding="utf-8")
        (old / "codevec").mkdir()
        import hashlib
        np.savez(old / "codevec" / "billing.npz", qn=np.asarray([s["qn"] for s in syms]),
                 hash=np.asarray([hashlib.sha1(s["text"].encode()).hexdigest()[:16] for s in syms]),
                 vec=np.stack([np.frombuffer(old8(s["text"]), dtype=np.int8) for s in syms]), model=np.asarray("m1"))
        n_sent = len(sent)
        eng = dg.Provider()
        eng.start()
        codevec.migrate()
        cols = [r[1] for r in eng.db.execute("PRAGMA table_info(chunks)")]
        got = store.vectors("passage", list(map(str, texts)))
        cos = min(float(got[str(i)] @ (want[t] / np.linalg.norm(want[t]))) for i, t in texts.items())
        res = eng.search("iade onayı", ["iade", "onay"], 4, 4)
        check("migration: vectors move to the store (no API call), texts compressed, keyword index rebuilt, converted/ "
              "and codevec/ removed, incremental vacuum on",
              len(sent) == n_sent and "vec" not in cols and len(got) == len(texts) and cos > 0.99
              and store.stats()["refs"].get("code") == 20 and not (old / "codevec").exists() and not (old / "converted").exists()
              and eng.db.execute("PRAGMA auto_vacuum").fetchone()[0] == 2 and res["chunks"]
              and "content=''" in eng.db.execute("SELECT sql FROM sqlite_master WHERE name = 'fts'").fetchone()[0],
              (len(sent) - n_sent, cols, len(got), cos, store.stats()))
        eng.stop()
    finally:
        llm._post = real_post
        codevec.providers.code = real_code
        cfg.update(keep)

    # ------------------------------------------------ incremental vacuum gives space back
    f = tmp / "vac.db"
    c = storage.connect(f)
    c.execute("CREATE TABLE t(x BLOB)")
    c.executemany("INSERT INTO t VALUES (?)", [(os.urandom(4000),) for _ in range(1500)])
    c.commit()
    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    full = f.stat().st_size
    c.execute("DELETE FROM t")
    c.commit()
    c.close()
    storage.vacuum()
    check("vacuum: a database shrinks after deletes", f.stat().st_size < full / 4, (full, f.stat().st_size))

    # ------------------------------------------------ blobless clones, and the fallback when the server refuses
    g = lambda cwd, *a: subprocess.run(["git", "-C", str(cwd), *a], capture_output=True, text=True, check=True).stdout.strip()
    origin, work = tmp / "blob-origin.git", tmp / "blob-work"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    for i in range(3):
        (work / "a.txt").write_text(f"version {i}\n" * 200)
        for args in (["-c", "user.email=t@t", "-c", "user.name=t", "add", "a.txt"],
                     ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", f"v{i}"]):
            g(work, *args)
    g(work, "push", "-q", "origin", "HEAD:main")
    g(origin, "config", "uploadpack.allowFilter", "true")
    url = origin.resolve().as_uri()
    r = {"name": "blob", "url": url, "branch": "main"}
    real_remote, repos.remote = repos.remote, lambda _r: _r["url"]
    msgs = []
    try:
        cfg.update({"BRAIN_GIT_BLOBLESS": "true", "BRAIN_KEEP_CHECKOUTS": "true"})
        root = tmp / "blob-clone"
        repos.clone(r, root, "main", lambda m, p=None: msgs.append(m))
        check("blobless clone: partial clone with every commit (drift counts work)",
              g(root, "config", "--get", "remote.origin.promisor") == "true" and g(root, "rev-list", "--count", "HEAD") == "3"
              and (root / "a.txt").read_text().startswith("version 2"), msgs)
        real_git = repos.git
        repos.git = lambda root_, *a, **k: (_ for _ in ()).throw(RuntimeError("filter not allowed")) if "--filter=blob:none" in a \
            else real_git(root_, *a, **k)
        repos._rmtree(root)
        repos.clone(r, root, "main", lambda m, p=None: msgs.append(m))
        repos.git = real_git
        check("blobless clone: a server that refuses it gets a full clone, logged",
              any("partial clone refused" in m for m in msgs) and g(root, "rev-list", "--count", "HEAD") == "3", msgs)
    finally:
        repos.remote = real_remote
        cfg.update({"BRAIN_GIT_BLOBLESS": "true", "BRAIN_KEEP_CHECKOUTS": "false"})

    checkout_free(check, tmp, g)


def checkout_free(check, tmp: Path, g) -> None:
    """Server-managed repositories without checked-out files: index a temporary worktree, remove it, read source
    and grep from git at the indexed commit; a clone with files is converted; branch overlays keep no files."""
    from brain import repos, source
    from brain import settings as cfg
    from brain import providers
    from brain.providers import codebase_memory as cbm
    origin, work = tmp / "svc-origin.git", tmp / "svc-work"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    commit = lambda msg: [g(work, "-c", "user.email=t@t", "-c", "user.name=t", *a) for a in (["add", "-A"], ["commit", "-qm", msg])]
    (work / "pkg").mkdir()
    (work / "pkg" / "billing.py").write_text("def compute_invoice(total):\n    tax = total * 0.2  # KDV_RATE\n"
                                              "    return total + tax\n", encoding="utf-8")
    (work / "README.md").write_text("billing service\n", encoding="utf-8")
    commit("main")
    g(work, "push", "-q", "origin", "HEAD:main")
    g(work, "checkout", "-q", "-b", "feature")
    (work / "pkg" / "billing.py").write_text("def compute_invoice(total):\n    tax = total * 0.18  # KDV_RATE\n"
                                              "    return total + tax\n", encoding="utf-8")
    commit("feature")
    g(work, "push", "-q", "origin", "feature")
    g(origin, "config", "uploadpack.allowFilter", "true")
    r = cfg.normalize_repo({"name": "svc", "url": origin.resolve().as_uri(), "branch": "main"})
    seen = {}

    class Fake(cbm.Provider):
        """The code engine without its binary: records what it was given and writes a minimal graph."""
        def index(self, project, path, log=lambda m, p=None: None):
            p = Path(path)
            seen[project] = (p, (p / "pkg" / "billing.py").is_file())
            db = self.cache_dir / f"{project}.db"
            db.unlink(missing_ok=True)
            c = sqlite3.connect(db)
            c.execute("CREATE TABLE projects(name, root_path, indexed_at)")
            c.execute("CREATE TABLE nodes(id INTEGER PRIMARY KEY, project, label, name, qualified_name, file_path, "
                      "start_line, end_line, properties)")
            c.execute("INSERT INTO projects VALUES (?, ?, 0)", (project, str(p)))
            c.execute("INSERT INTO nodes VALUES (1, ?, 'Function', 'compute_invoice', 'pkg.billing.compute_invoice', "
                      "'pkg/billing.py', 1, 3, '{}')", (project,))
            c.commit()
            c.close()
            return {"project": project, "nodes": 1, "edges": 0}

        def remove(self, project):
            (self.cache_dir / f"{project}.db").unlink(missing_ok=True)

    fake = Fake()
    saved = (repos.remote, repos.repo, repos.all_repos, providers.code, cfg.get("BRAIN_CODE_VECTORS"))
    repos.remote, repos.repo = (lambda _r: _r["url"]), (lambda n: r if n == "svc" else (_ for _ in ()).throw(KeyError(n)))
    repos.all_repos, providers.code = (lambda: [r]), (lambda: fake)
    try:
        cfg.update({"BRAIN_CODE_VECTORS": "local", "BRAIN_KEEP_CHECKOUTS": "true"})
        root = repos.checkout(r)
        repos.update_checkout(r, lambda m, p=None: None)
        had_files = (root / "pkg" / "billing.py").is_file()
        cfg.update({"BRAIN_KEEP_CHECKOUTS": "false"})
        info = repos.sync_repo("svc")
        tree, present = seen["svc"]
        check("no checkout: a clone with files is converted, only .git stays",
              had_files and [p.name for p in root.iterdir()] == [".git"], list(root.iterdir()))
        check("no checkout: indexed from a temporary worktree that is removed afterwards",
              present and tree != root and not tree.exists() and info["commit"] == g(root, "rev-parse", "HEAD"),
              (tree, present))
        full = fake.read("svc", "pkg/billing.py")
        check("no checkout: read, read_lines and symbols come from git at the indexed commit",
              "0.2" in full["text"] and full["total_lines"] == 3
              and "KDV_RATE" in fake.read_lines("svc", "pkg/billing.py", 2, 2)
              and "return total + tax" in fake.symbols("svc")[0]["text"], full)
        hits = fake.grep("svc", "KDV_RATE")
        check("no checkout: grep runs git grep at the commit and names the enclosing symbol",
              hits.startswith("results: 1") and "compute_invoice Function 1-3" in hits and "2: tax" in hits
              and fake.grep("svc", "README", mode="files") == "" and "README.md" in fake.grep("svc", "billing", mode="files")
              and fake.grep("svc", "nothing-like-this") == "", hits)
        try:
            fake.read("svc", "../svc-origin.git/config")
            escaped = True
        except KeyError:
            escaped = False
        check("no checkout: paths outside the indexed tree are refused", not escaped)
        b = repos.index_branch("svc", "feature", lambda m, p=None: None)
        check("no checkout: a branch overlay keeps no worktree and reads its own commit",
              not Path(b["path"]).exists() and "0.18" in fake.read_lines(b["project"], "pkg/billing.py", 2, 2)
              and "0.2 " in fake.read_lines("svc", "pkg/billing.py", 2, 2) + " "
              and "0.18" in fake.grep(b["project"], "KDV_RATE"), b)
        repos.remove_branch("svc", "feature")
        check("no checkout: removing an overlay without a worktree works",
              "svc@feature" not in repos.state()["branches"] and source.where(b["project"]) is None)
        repos._rmtree(root)
        repos.sync_repo("svc")
        check("no checkout: a new clone checks nothing out (blobless) and its source is read from git",
              [p.name for p in root.iterdir()] == [".git"] and g(root, "config", "--get", "remote.origin.promisor") == "true"
              and "0.2" in fake.read_lines("svc", "pkg/billing.py", 2, 2), list(root.iterdir()))
    finally:
        repos.remote, repos.repo, repos.all_repos, providers.code = saved[:4]
        cfg.update({"BRAIN_CODE_VECTORS": saved[4], "BRAIN_KEEP_CHECKOUTS": "false"})


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    tmp = Path(tempfile.mkdtemp())
    os.environ["BRAIN_CONFIG_FILE"] = str(tmp / "test.env")
    os.environ["BRAIN_DATA_DIR"] = str(tmp / "data")
    os.environ["BRAIN_REPOS_FILE"] = str(tmp / "repos.json")
    fails = []

    def check(name, cond, info=""):
        print(f"{'PASS' if cond else 'FAIL'}  {name}  {info if not cond else ''}")
        if not cond:
            fails.append(name)
    run(check, tmp)
    print(f"\n{len(fails)} failure(s)")
    sys.exit(len(fails))
