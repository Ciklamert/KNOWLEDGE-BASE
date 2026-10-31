# ADR-032 - Every vector once, int8 with its own scale, one copy of every text, space given back

**Status:** accepted · **Requirements:** R46, R52

## Context
The data folder grows with every repository, branch overlay and document. The same embedding was kept up to four
times: in the embedding cache, in `docs.db` (passages, concepts), in a per-project code vector file and again in the
file of every branch overlay, although an overlay's symbols are mostly its main branch's. Text was kept three times:
the passage, the keyword index's own copy (folded and stemmed, about twice the passage) and the converted Markdown.
SQLite files never shrank after deletes, and every clone carried the whole history of every file.

## Decision
1. **One vector store** (`brain/vectorstore.py`, `data/vectors.db`, `BRAIN_VECTOR_BACKEND=sqlite`). A vector's id is
   the SHA-256 of embedding model and text, so one text has one vector whoever uses it. Indexes keep only references:
   (kind, repository, branch, document, item) → id - passages and concepts of the document engine, the code symbols of
   each repository and branch overlay. An overlay adds references, and embeds only the symbols whose text changed.
   Search is a NumPy dot product over the vectors a filter selects (cached in memory). The interface (`put`, `get`,
   `has`, `link`, `delete`, `items`, `search`, `matrix`, `vectors`, `gc`, `stats`) is small enough for a pgvector,
   Qdrant or cloud adapter (`BRAIN_VECTOR_BACKEND=package.module:Class`). Vectors live in a rowid table: a 1 KB row in
   a WITHOUT ROWID table spills to an overflow page of its own (4 KB per vector).
2. **int8 with a per-vector scale.** A vector is L2-normalised, divided by its largest component and multiplied by
   127; one float32 step is stored with it (1 byte per dimension + 4). The question stays float32 and scores the int8
   vectors directly. Measured on 3,000 clustered 1024-dimension vectors (`tests/test_storage.py`): cosine error at
   most 0.0013 (mean 0.0002), top-10 overlap with float32 above 99 %, concept-to-concept similarities within 0.002, so
   `BRAIN_CONCEPT_SIM` and `BRAIN_CONCEPT_CODE_SIM` mean the same. A fixed ×127 scale uses only about ±14 of the 127
   levels at 1024 dimensions (error up to 0.011, 0.0191 between concepts); vectors moved from the earlier format keep
   that precision until their text changes.
3. **Space is given back.** AI-BRAIN's own SQLite files use `auto_vacuum=INCREMENTAL` (an older file is switched
   with one `VACUUM`); the daily clean-up, the removal of an overlay and **Re-index all** run `incremental_vacuum`.
   A vector no reference uses is deleted `BRAIN_VECTOR_CACHE_DAYS` after its last use (counted from the moment its
   last reference went), so a branch recreated or a document uploaded again within that time costs no API call.
   The code engine's `data/cbm/*.db` files are only ever deleted whole.
4. **Blobless clones** (`BRAIN_GIT_BLOBLESS=true`): `git clone --filter=blob:none` has every commit and tree but file
   contents only for what is checked out; fetches keep the filter; overlay worktrees share the clone's objects. Drift
   (`git rev-list --count`) needs only commits. A server that refuses partial clone gets a full clone, logged.
   Local-path repositories are untouched.
5. **One copy of text.** The keyword index is a contentless FTS5 table (`content=''`): it keeps the index, not the
   folded and stemmed text. Deleting a passage gives FTS5 the same values again, made from the passage, so BM25
   statistics stay exact (an FTS5 `contentless_delete` table keeps the deleted rows in its statistics, which changes
   BM25; external content needs the folded and stemmed text as columns of a table, the copy this removes). Texts over
   200 bytes in `docs.db` are zlib-compressed by the write helpers and decompressed by the row factory. The converted
   Markdown is not kept: the preview and re-analysis convert the original in `data/originals/` again.

The size report (`brain doctor`, the **Overview** page, `GET /api/storage`) shows bytes per data folder, per
repository and overlay, and the vector store's vector and reference counts.

An existing data folder is converted on the first start, without API calls: passage and concept vectors move from
`docs.db`, code vectors from `data/codevec/*.npz` (matched by symbol and text hash), texts are compressed, the keyword
index is rebuilt, `data/converted/` is deleted. The earlier embedding cache was keyed by SHA-1 without the text, so its
other entries (questions) are dropped; each such question costs one embedding call again.

## Alternatives
- **Keep a vector copy per index, compress files**: int8 vectors hardly compress; duplicates stay duplicates.
- **Overlay as a delta of its main branch** (only changed symbols referenced, the rest read through the main's
  references): smaller still, but every search and re-rank must merge two reference sets and follow main-branch
  updates; a reference is about 100 bytes against 1 KB for a vector, so references per symbol are kept.
- **Product quantisation or fewer dimensions**: much smaller, measurably worse ranking; not done.
- **A vector database server**: a second process to install and run offline; the interface allows it later.

## Consequences
Measured on one repository (its real 7-commit history), one branch overlay and 120 documents (`tests/eval/corpus` ×10)
at 1024 dimensions: AI-BRAIN's own files (vectors, documents, code vectors, converted Markdown) 11.0 MB → 3.6 MB;
the whole data folder 31.2 MB → 23.7 MB, the rest being the code engine's graphs, the uploaded originals and the
checkouts. Search results are unchanged (`tests/eval`: identical report). Deleting `data/vectors.db` now means every
vector is embedded again (the indexes notice the missing references and fill them in).
