"""Code vector index built with the corporate MULTILINGUAL embedding model (BRAIN_CODE_VECTORS=both).

Why a second code vector index: the code engine already keeps one (bundled code-embedding model, local, free),
but that model is English/code oriented, so "müşteriye iade nasıl yapılır" does not find `refund_payment`. The
corporate embedding model (e.g. bge-m3) is multilingual, so this index lets a Turkish question find English code
by meaning. Both are fused in search (reciprocal rank).

Storage: the vector store (vectorstore.py). A project's index is its references there: kind "code", repo and branch
(a branch overlay's repository and branch; the main project has branch ""), item = the qualified name, id = the vector
of the symbol's text. A symbol whose text is the same on main and on a branch, or before and after a sync, has one
vector; after every sync only symbols whose text changed are embedded. Search is a NumPy dot product (milliseconds
for 100k symbols).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import numpy as np

from . import llm, providers, vectorstore
from . import settings as cfg


def enabled() -> bool:
    return cfg.get("BRAIN_CODE_VECTORS") == "both" and bool(cfg.get("BRAIN_EMBEDDING_MODEL"))


def scope(project: str) -> dict:
    """The store filter of a code-graph project: a branch overlay's repository and branch, else the project itself."""
    from . import repos
    for b in repos.state()["branches"].values():
        if b.get("project") == project:
            return {"repo": b["repo"], "branch": b["branch"]}
    return {"repo": project, "branch": ""}


def update(project: str, log=lambda msg, progress=None: None) -> dict:
    """Embed new/changed symbols of a project; reuse the rest. Returns {symbols, embedded}."""
    if not enabled():
        return {"skipped": "BRAIN_CODE_VECTORS=local"}
    syms = providers.code().symbols(project, cfg.get("BRAIN_CODE_VECTORS_MAX"))
    store, model = vectorstore.store(), cfg.get("BRAIN_EMBEDDING_MODEL")
    ids = [vectorstore.key(model, s["text"]) for s in syms]
    have = store.has(ids)
    todo = list({k: i for i, k in enumerate(ids) if k not in have}.values())
    batch = max(1, cfg.get("BRAIN_EMBED_BATCH"))
    chunks = [todo[i:i + batch] for i in range(0, len(todo), batch)]
    done = [0]

    def work(chunk):
        llm.embed_ids([syms[i]["text"] for i in chunk])
        done[0] += len(chunk)
        log(f"{project}: code vectors {done[0]}/{len(todo)}", done[0] / max(1, len(todo)))
    if chunks:
        log(f"{project}: embedding {len(todo)} new or changed symbols ({len(syms) - len(todo)} kept; texts embedded "
            "before, on any branch, come from the vector store)")
        with ThreadPoolExecutor(max(1, cfg.get("BRAIN_EMBED_PARALLEL"))) as pool:
            list(pool.map(work, chunks))
    store.link("code", [(s["qn"], k) for s, k in zip(syms, ids)], replace=True, **scope(project))
    return {"symbols": len(syms), "embedded": len(todo)}


def search(query_vector: list[float], projects: list[str], k: int) -> list[dict]:
    """Nearest symbols to an (already embedded) query, as hit dicts with a `similarity`."""
    hits = []
    for proj in projects:
        scored = dict(vectorstore.store().search(query_vector, k, "code", **scope(proj)))
        for h in providers.code().hits_for(proj, scored) if scored else []:
            h["similarity"] = round(scored[h["qn"]], 4)
            hits.append(h)
    hits.sort(key=lambda h: -h["similarity"])
    return providers.code().with_code(hits[:k])


def vectors(hits: list[dict]) -> dict[tuple[str, str], np.ndarray]:
    """The stored vectors of these hits, {(project, qn): unit vector}; hits without one are left out."""
    out = {}
    for proj in dict.fromkeys(h["project"] for h in hits):
        found = vectorstore.store().vectors("code", [h["qn"] for h in hits if h["project"] == proj], **scope(proj))
        out.update({(proj, qn): v for qn, v in found.items()})
    return out


def remove(project: str) -> None:
    vectorstore.store().delete("code", **scope(project))


def migrate(log=lambda msg, progress=None: None) -> None:
    """Move the vectors of data/codevec/<project>.npz files (the earlier format: one int8 copy per project) into the
    vector store as references, without any API call, then delete the files. Needs the code engine (symbol texts)."""
    folder = cfg.data_dir() / "codevec"
    if not folder.is_dir():
        return
    import hashlib
    store, model = vectorstore.store(), cfg.get("BRAIN_EMBEDDING_MODEL")
    for f in sorted(folder.glob("*.npz")):
        project = f.stem
        try:
            with np.load(f, allow_pickle=False) as z:
                old = {(q, h): i for i, (q, h) in enumerate(zip(z["qn"].tolist(), z["hash"].tolist()))}
                vec = z["vec"]
            syms = providers.code().symbols(project, cfg.get("BRAIN_CODE_VECTORS_MAX"))
            refs, put = [], {}
            for s in syms:
                i = old.get((s["qn"], hashlib.sha1(s["text"].encode("utf-8", "replace")).hexdigest()[:16]))
                if i is not None:
                    k = vectorstore.key(model, s["text"])
                    put[k] = vec[i].astype(np.float32) / 127.0
                    refs.append((s["qn"], k))
            store.put(put)
            store.link("code", refs, replace=True, **scope(project))
            log(f"{project}: {len(refs)} code vectors moved to the vector store")
        except KeyError:
            pass   # the project is gone: nothing to move
        except Exception as exc:
            log(f"{project}: code vectors not moved ({exc}); the next sync embeds what is missing")
        f.unlink(missing_ok=True)
    if not any(folder.iterdir()):
        folder.rmdir()
