# 15 - Testing

## 1. Static checks (no server needed)
```bash
.venv/Scripts/python tests/test_static.py      # Linux: .venv/bin/python
```
The script exits with the number of failures. It checks:
- the interpreter is Python 3.13 and every module imports;
- both providers load through the plug-in registry;
- `.env.example` and `docs/03-CONFIGURATION.md` match the settings schema;
- every REST route is documented in `docs/06-API.md` and every MCP tool in `docs/07-MCP-AND-AGENTS.md`;
- prompt analysis: Turkish and identifier key terms, identifiers ranked first, stop-words, Turkish stems and
  identifier parts, language, quoted phrases, the extra stop-word setting;
- settings: invalid values rejected, changes written to the file with the right restart scope, `CBM__`
  pass-through variables accepted and other unknown names rejected;
- repositories: `gitlab:` and `tfs:` shorthands, credentials chosen by host, `{gitlab: …}` fields, webhook
  matching, per-repository secrets generated and kept, providers detected, sets stored, unknown set members
  rejected, the own webhook rejecting a wrong GitLab secret and accepting a TFS secret;
- branch overlays: a GitLab and a TFS branch deletion remove the overlay, reconcile removes overlays whose branch is
  gone from `git ls-remote`, an overlay unused for `BRAIN_BRANCH_TTL_DAYS` expires;
- the vector store: only texts not embedded before reach the API, separately per embedding model;
- storage (`tests/test_storage.py`, also runnable alone): every vector stored once across documents, concepts, code
  and a branch overlay (the overlay embeds only its changed symbol and adds references), a re-uploaded document costs
  no API call, unused vectors are kept `BRAIN_VECTOR_CACHE_DAYS`; long texts stored compressed, the keyword index
  without a text copy ranks exactly like one with it (BM25, also after deletes), the Markdown preview converted
  again from the original; int8 vectors against float32 (cosine error, top-10 overlap, concept-to-concept
  similarity); a data folder of the earlier format migrated without API calls; a database shrinking after deletes;
  a blobless clone with every commit, and a full clone when partial clone is refused; a repository without
  checked-out files (a clone with files converted, the index run on a temporary worktree that is removed, `read`,
  `symbols` and `grep` from git at the indexed commit, paths outside the tree refused, a branch overlay without a
  worktree reading its own commit, a new clone checking nothing out);
- pictures: a tiny picture is skipped, OCR reads a picture when the vision call fails, the vision description
  replaces the OCR text later, the same picture in another document costs no call, the hourly vision budget;
- document conversion: Word, HTML, CSV and code to Markdown, tables as Markdown tables; binary files rejected; a Word file without an
  extension or with a wrong one recognised by its content; notebook, e-mail with an attachment, zip archive and RSS
  feed converted; PDF page headers and footers removed;
- the 24-hour update: the right repositories are due (old, failed long ago, never updated);
- document understanding: Turkish word families stemmed alike and kept apart from other words, keyword search across
  word forms, document cards (version, effective date, document number, key sentences, newer version), the current
  version ranked above the older one, themes; a passage reached only through a shared concept (Personalized PageRank), Turkish word
  forms share one concept, rules typed obligation and prohibition with their
  limits, table rows with numbers as facts, a Turkish and an English concept joined as aliases by meaning;
- decision memory: replaced by topic with history, searchable as a document, unknown types rejected, stale when
  its code path is gone, forgotten with its document;
- search on a slow API: the question's embedding is waited for at most `BRAIN_EMBED_BUDGET` and kept when it
  arrives late;
- requirements formats: none is built in; a user format parses into its sections (the heading level used most),
  IDs are numbered per prefix, a format without sections is rejected;
- the document engine: folding of Turkish letters, passages split along headings and pages, tables split with
  their header repeated, concepts (title phrases, acronyms, identifiers, definitions from glossaries), upload,
  search (keywords and concepts), graph and delete;
- the decision records, the bundled wheels (Python 3.13 only), the OCR pack (a wheel for every pin), the required
  files, and every Markdown link in the documentation resolves;
- the documentation describes the system as it is (no change-history wording).

## 2. End-to-end test (real engines; mock or real corporate API)
1. **Mock gateway**, for machines without the corporate API: `python tests/mock_openai.py 9000`. It answers
   `GET /v1/models`, `/v1/embeddings` with deterministic vectors (size 256) and `/v1/chat/completions` with
   picture descriptions (vision), tool calls for the agents, expansion terms, requirements plans, new-feature
   prompts and short answers.
2. **A test configuration**, for example `test.env`:
   ```
   BRAIN_HOST=127.0.0.1
   BRAIN_PORT=8799
   BRAIN_UI_PASSWORD=test-pass
   BRAIN_API_TOKEN=test-token
   BRAIN_LLM_BASE_URL=http://127.0.0.1:9000/v1
   BRAIN_LLM_API_KEY=test
   BRAIN_LLM_MODEL=mock-chat
   BRAIN_EMBEDDING_MODEL=mock-embed
   BRAIN_EMBEDDING_DIM=256
   BRAIN_VLM_MODEL=mock-vision
   BRAIN_GITLAB_URL=/path/to/gl
   BRAIN_GITLAB_WEBHOOK_SECRET=gl-secret
   BRAIN_TFS_WEBHOOK_USER=tfs
   BRAIN_TFS_WEBHOOK_PASSWORD=tfs-pass
   BRAIN_WATCH_LOCAL_SECONDS=5
   ```
   and a `test-repos.json` with the repository `billing`, `"url": "gitlab:payments/billing"`. The "origin" is a
   local git repository at `/path/to/gl/payments/billing.git` (so the `gitlab:` shorthand is tested as well) with the
   sample files `src/billing/invoice.py`, `tax.py` and `gateway.py`. Add `BRAIN_DATA_DIR=<empty folder>` to start
   from an empty data folder.
3. **Start**: `BRAIN_CONFIG_FILE=test.env BRAIN_REPOS_FILE=test-repos.json python brain.py serve`.
4. **Run**:
   ```bash
   python tests/smoke_test.py --url http://127.0.0.1:8799 --password test-pass --token test-token \
          --origin /path/to/gl/payments/billing.git --repo billing --gitlab-secret gl-secret --tfs-user tfs --tfs-password tfs-pass
   ```
   The exit code is the number of failures.

What it covers:
- readiness and the first sync (clone, index, code vectors) finished;
- authentication: anonymous request refused, wrong password, cookie with and without the CSRF header, bearer token;
- readiness of both engines and the corporate API;
- documents: upload of a Turkish text, indexed at once, vectors completed, a picture described and found by its
  description, the converted Markdown, the document graph (documents and concepts), `/api/convert`, search finds
  it, delete;
- live updates: `/api/events` sends a version;
- search: code and documents, a Turkish question, an unknown set, the pipeline stages, source counts, graph
  expansion, semantic scope with the multilingual code vectors;
- models: the list and a chosen model named in the answer;
- documents: business rules with their limits in search, the rule count per document, a concept linked to the code
  that implements it by meaning;
- impact: the changed symbols and the code that depends on them (REST), dependants and tests (MCP), a request
  without files or symbols refused;
- decision memory: recorded, replaced by topic (MCP `remember`), recalled with the newest text, searchable as a
  document, listed and forgotten;
- ask (tools used, model-expanded terms), enhance for a new feature and for a bug fix (one enhancer), background jobs with progress;
- MCP: initialize, tools/list, search, symbol, read, grep, files;
- token economy and exact lookups: the tool list stays under 6,000 characters, `outline`, `read` without a
  repository, `grep mode=files`, `symbol` by qualified name, `search detail=brief` smaller than `full`, an
  identifier in the question ranked first;
- learning: the structure overview and a project guide with its token usage;
- settings: round trip and validation;
- repositories and sets: saving, set scope, single-repository scope, repository balance in a set;
- webhooks: GitLab group hook (wrong secret, merge accepted, merged code searchable, other branch ignored), TFS
  group hook (accepted, unauthenticated rejected), the repository's own hook (URL, secret, wrong secret rejected,
  push accepted);
- a repository added with a branch is indexed at once on that branch;
- branch drift: commits behind, conflict-risk file, recommendations, unpushed branch;
- branch overlay: index, search with `branch`, remove;
- a local checkout: a new commit on its tracked branch (as after a pull) is noticed and indexed automatically, and the
  new code is searchable;
- requirements writer: no format at first (writing is refused), a user format saved, requirements written in that
  format (its IDs, the "Where it comes from" appendix), and software requirements derived from pasted system
  requirements by the same writer (no mode).

## 3. Test record
Windows 11, Python 3.13.6 (python.org installer), codebase-memory-mcp 0.11.0, mock gateway, empty data folder:
- `setup.ps1 -NonInteractive` built `.venv` and installed every package from `wheels/` (42 wheels) with `--no-index`;
- all 226 static and 101 end-to-end checks pass (Python 3.13.6); `brain hook` was installed in a checkout, and a `git pull` of `main`
  started an update on the server; cold start to `ready` takes about 12 seconds.

The Linux installer is syntax-checked; it has not been run on a Linux machine. GitLab and TFS were simulated with
their webhook payloads; no real GitLab or TFS server was used.

## 4. With the real corporate API
Point the test configuration at the real `BRAIN_LLM_*` and `BRAIN_EMBEDDING_*` values instead of the mock. The
structural checks (search, webhooks, drift, overlays, authentication, MCP) do not depend on the model; the ask,
enhance and requirements checks then depend on the model following instructions. Answer quality has to be judged
with real questions (see [19-REVIEW.md](19-REVIEW.md) §5).

## 5. Evaluation of the document engine (tests/eval)
A repeatable, honest test of indexing and search: `python tests/eval/make_corpus.py` builds twelve official documents
of a fictional technology company (a regulation as PDF, a change procedure in two versions as Word, an access policy
as Word, a retention schedule as Excel, an SRS, a runbook, standards, an incident plan, meeting notes and a glossary as
Markdown; Turkish and English). `python tests/eval/run_eval.py` indexes them, asks 36 questions with expected answers
(`questions.json`), checks 17 doc-tool answers and compares the grammar with hand annotations (`gold.json`), then
writes `report.json`. `--with-api` adds the corporate embedding model.

Result without any model (keywords, concepts and PageRank only), October 2026:

| Measure | Result |
|---|---|
| Retrieval, all 36 questions | hit@1 0.67, hit@5 0.89, MRR 0.75 |
| lexical (16) / Turkish word forms (5) | hit@5 1.0 / 1.0 |
| paraphrase (6) | hit@1 0.33, hit@5 1.0 |
| cross-language (4) | hit@5 0.0 (needs vectors) |
| references (4), current version first (1) | hit@1 1.0; yes |
| doc tool answers | 17 / 17 |
| units / references / definitions | 77/77 / 7/7 / 12/12 |
| statement slots: modality / actor / action | 22/22 / 21/22 / 21/22 |
| unseen styles: bold numbers in Word without heading styles / "ARTICLE 1, Section 1.01" contract / lettered headings | 11/11 / 8/8 / 2/2 (first probe before these conventions were added: 0/11 / 3/8 / 0/2) |
| indexing speed (372 documents) | about 75 passages/s, 14 documents/s (one CPU thread, no model) |
| search latency | p50 about 16 ms, max about 130 ms |

Limits of this test: the corpus, questions and gold were written by the same author as the grammar, so the
structural scores are an upper bound for well-formed documents; no real corporate embeddings were available, so
paraphrase and cross-language results are the keyword-only floor; the corpus is small.
