# ADR-033 - No checked-out files: index a temporary worktree, read source from git

**Status:** accepted · **Requirements:** R46, R52

## Context
With microservices, one knowledge base covers tens of small repositories, often with several main branches each
([ADR-031](ADR-031-several-main-branches.md)). After [ADR-032](ADR-032-storage.md) every vector is stored once, so
most of the remaining disk use grew with each repository and branch: a server-managed clone kept all its files checked
out (one copy of the source) next to its git objects (a second copy of the same blobs, compressed), and every branch
overlay kept a full worktree of its own. The files were kept only because `read`, `read_lines`, `symbols()` and the
code engine's `search_code` read them from the folder the project was indexed from.

## Decision
1. **`BRAIN_KEEP_CHECKOUTS=false` (default).** A server-managed clone is `git clone --no-checkout` (blobless with
   `BRAIN_GIT_BLOBLESS`); an update is `fetch` + `update-ref` + `symbolic-ref HEAD`, never `reset --hard`. A clone made
   earlier with files loses them at its next update (`empty_checkout()`: everything but `.git` removed, the index
   emptied with `git read-tree --empty`).
2. **Index a temporary worktree.** `repos.materialize()` checks the commit out with `git worktree add --detach` into
   `data/worktrees/<project>` - a stable path, so the code engine sees the same `root_path` every time and its
   incremental index by content hash still applies - runs the index, the code vectors and the stale-memory check,
   then removes the worktree. Branch overlays do the same, so an overlay costs only its code graph. The worktree's
   checkout brings the blobs of the indexed commit into the clone's object store; in a blobless clone that fetch
   carries the repository's credentials.
3. **Read source from git** (`brain/source.py`). When the indexed folder still has the file (local repositories,
   `BRAIN_KEEP_CHECKOUTS=true`, during an index) it is read from disk; otherwise from the clone at the commit recorded
   in `data/state.json` (`git cat-file --batch`, many files in one process, a small LRU cache). `GIT_NO_LAZY_FETCH=1`
   keeps a read from ever going to the server. A path that leaves the tree is refused on disk and does not exist in
   git.
4. **grep without files.** For a project whose indexed folder is gone, `grep` runs `git grep` at the indexed commit
   (`-F`, or `-E` for regex; binary files skipped) and names the innermost symbol around each match from the graph,
   in the code engine's answer shape (`results: N`, `files: N`, `has_more: true`). `outline`, `trace` and the graph
   tools need only the graph database and are unchanged.
5. **Local-path repositories are never touched**: their checkout belongs to a developer.

## Alternatives
- **Keep the files, compress the folder** (NTFS/btrfs compression): depends on the file system, still one copy per
  branch.
- **Bare clones** (`git clone --bare`): no remote-tracking refs (`origin/<branch>`), which drift, `base_of` and the
  overlays use; a non-bare clone with nothing checked out keeps every git command as it was.
- **Fetch file text from the GitLab/TFS API on demand**: no local source at all, but every `read` would wait on the
  git server and the index still needs the files once; the object store is the local cache that needs no extra code.
- **Sparse checkout of the clone**: a blobless clone fetches no blobs outside the sparse set, so reads would go to the
  server.

## Consequences
A repository costs its git objects (every commit and tree, the blobs of the indexed commits) and its code graph; a
branch overlay costs its code graph. Blobs shared by branches are stored once by git. Every update checks the whole
tree out once into the temporary worktree (local disk work, seconds for a microservice) before the incremental index.
`grep` on a project without files is `git grep`: exact text or POSIX extended regex, without the code engine's graph
ranking. `BRAIN_KEEP_CHECKOUTS=true` restores the earlier behaviour; the next update checks the files out again.
