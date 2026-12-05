"""Repositories, repository sets, git operations and code-graph synchronisation.

A repository (repos.json) is either
  * server-managed: it has a git `url`; the server clones it into data/repos/<name>, follows its tracked
    branch (default `main`) with `fetch`, and nobody edits that clone. Unless BRAIN_KEEP_CHECKOUTS is set, the
    clone has no checked-out files: each update indexes a temporary worktree (data/worktrees/<project>) and removes
    it, and source text is read from the object store at the indexed commit (source.py); or
  * local: it has a `path` to an existing checkout; the server only fast-forwards it when it is clean and on
    the tracked branch, and otherwise indexes it as it is.
Repositories belong to any number of named sets; every search/ask/enhance can be limited to one set.
The code-graph project of a repository is named after the repository. Branch overlays (see drift.py) are
extra projects named <repo>--<branch> built from a git worktree of that branch. A repository can have several
main branches: `branch` (the main one, the repository's own project) and `mains` (for example develop or
release/2.0), each kept as a permanent overlay and updated like the main one. A feature branch's overlay records
the main it derives from (`base`).
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path

from . import codevec, jobs, providers, storage, vectorstore
from . import settings as cfg

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_state_lock = threading.Lock()
_sync_lock = threading.Lock()
_flags = threading.Lock()
_active: set[str] = set()              # repositories with an update job queued or running
_again: set[str] = set()               # repositories that got a new request while their update was running


# ---------------------------------------------------------------- state (what is indexed at which commit)
def _state_file() -> Path:
    return cfg.data_dir() / "state.json"


def state() -> dict:
    with _state_lock:
        f = _state_file()
        data = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
        data.setdefault("repos", {})
        data.setdefault("branches", {})
        return data


def _save_state(mutate) -> None:
    with _state_lock:
        f = _state_file()
        data = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
        data.setdefault("repos", {})
        data.setdefault("branches", {})
        mutate(data)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(f)


# ---------------------------------------------------------------- registry
def all_repos() -> list[dict]:
    return cfg.load_repos()


def repo(name: str) -> dict:
    for r in all_repos():
        if r["name"] == name or name in r["aliases"]:
            return r
    raise KeyError(f"unknown repository: {name}")


def managed(r: dict) -> bool:
    return bool(r["url"]) and not r["path"]


def remote(r: dict) -> str:
    """The repository's clone URL with gitlab:/tfs: shorthands expanded (see settings.resolve_url)."""
    return cfg.resolve_url(r["url"])


def checkout(r: dict) -> Path:
    return Path(r["path"]).expanduser().resolve() if r["path"] else cfg.path("repos") / r["name"]


def sets() -> dict[str, list[str]]:
    """Repository sets (repos.json "sets") plus the implicit set "all"."""
    return {"all": [r["name"] for r in all_repos()], **cfg.load_sets()}


def resolve_scope(set_name: str | None = None, repo_names: list[str] | None = None,
                  branch: str | None = None) -> list[str]:
    """Code-graph projects to search for a request. A branch overlay replaces its repository when present."""
    names = list(repo_names or []) or sets().get(set_name or "all")
    if names is None:
        raise KeyError(f"unknown repository set: {set_name} (known: {', '.join(sets())})")
    indexed = {p["name"] for p in providers.code().projects()}
    st = state()["branches"]
    out = []
    for n in names:
        overlay = st.get(f"{n}@{branch}") if branch else None
        if overlay and overlay.get("project") in indexed:
            out.append(overlay["project"])
            if time.time() - (overlay.get("used_at") or 0) > 3600:
                _save_state(lambda d, k=f"{n}@{branch}": d["branches"].get(k, {}).update(used_at=time.time()))
        elif n in indexed:
            out.append(n)
    return out


# ---------------------------------------------------------------- git
def _auth_args(url: str, repo: dict | None = None) -> list[str]:
    args = []
    if not cfg.get("BRAIN_GIT_SSL_VERIFY"):
        args += ["-c", "http.sslVerify=false"]
    if cfg.get("BRAIN_GIT_CA_BUNDLE"):
        args += ["-c", f"http.sslCAInfo={cfg.get('BRAIN_GIT_CA_BUNDLE')}"]
    user, token = cfg.git_credentials(url, repo)
    if token and url.startswith("http"):
        cred = base64.b64encode(f"{user}:{token}".encode()).decode()
        args += ["-c", f"http.extraHeader=Authorization: Basic {cred}"]
    return args


def git(root: Path | None, *args: str, url: str = "", timeout: float | None = None, repo: dict | None = None) -> str:
    cmd = ["git", *_auth_args(url, repo)] + (["-C", str(root)] if root else []) + list(args)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout or cfg.get("BRAIN_GIT_TIMEOUT"), creationflags=NO_WINDOW,
                           env={**__import__("os").environ, "GIT_TERMINAL_PROMPT": "0"})
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git {' '.join(args[:2])} timed out after {timeout or cfg.get('BRAIN_GIT_TIMEOUT')}s") from None
    except FileNotFoundError:
        raise RuntimeError("git is not installed or not on PATH") from None
    if r.returncode != 0:
        msg = re.sub(r"Authorization: Basic \S+", "Authorization: ***", (r.stderr or r.stdout).strip())
        raise RuntimeError(f"git {' '.join(args[:2])}: {msg[-500:]}")
    return r.stdout.strip()


def head(root: Path, ref: str = "HEAD") -> str:
    return git(root, "rev-parse", ref, timeout=60)


def _rmtree(p: Path) -> None:
    """Delete a folder, including git's read-only object files (Windows)."""
    shutil.rmtree(p, onexc=lambda fn, path, _e: (os.chmod(path, stat.S_IWRITE), fn(path)))


def keep_checkouts() -> bool:
    return bool(cfg.get("BRAIN_KEEP_CHECKOUTS"))


def clone(r: dict, root: Path, branch: str, log) -> None:
    """Clone the tracked branch. BRAIN_GIT_BLOBLESS: a partial clone (--filter=blob:none) has every commit and tree
    but fetches file contents only for the commits checked out (main and the overlay worktrees, which share its
    object store); later fetches keep the filter. A server that refuses partial clone gets a full clone.
    Without BRAIN_KEEP_CHECKOUTS the clone checks nothing out (--no-checkout)."""
    args = ["clone", "--branch", branch, "--single-branch", "--no-tags",
            *([] if keep_checkouts() else ["--no-checkout"]), remote(r), str(root)]
    if cfg.get("BRAIN_GIT_BLOBLESS"):
        log(f"cloning {r['name']} ({branch}, blobless)")
        if root.exists():
            _rmtree(root)
        try:
            git(None, args[0], "--filter=blob:none", *args[1:], url=remote(r), repo=r)
            return
        except RuntimeError as exc:
            log(f"{r['name']}: partial clone refused ({exc}); cloning everything")
    else:
        log(f"cloning {r['name']} ({branch})")
    if root.exists():
        _rmtree(root)
    git(None, *args, url=remote(r), repo=r)


def update_checkout(r: dict, log) -> Path:
    """Bring the checkout to the latest commit of the tracked branch."""
    root, branch = checkout(r), r["branch"]
    if managed(r):
        if not (root / ".git").exists():
            clone(r, root, branch, log)
        else:
            log(f"fetching {r['name']} ({branch})")
            git(root, "remote", "set-url", "origin", remote(r), timeout=60)
            git(root, "fetch", "--prune", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", url=remote(r), repo=r)
            if keep_checkouts():
                git(root, "checkout", "-B", branch, f"origin/{branch}", timeout=120)
                git(root, "reset", "--hard", f"origin/{branch}", timeout=120)
            else:
                git(root, "update-ref", f"refs/heads/{branch}", f"refs/remotes/origin/{branch}", timeout=60)
                git(root, "symbolic-ref", "HEAD", f"refs/heads/{branch}", timeout=60)
        if not keep_checkouts():
            empty_checkout(root, log)
        return root
    if not root.is_dir():
        raise RuntimeError(f"{r['name']}: path not found: {root}")
    if (root / ".git").exists():
        try:
            current = git(root, "rev-parse", "--abbrev-ref", "HEAD", timeout=30)
            remotes = git(root, "remote", timeout=30)
            dirty = git(root, "status", "--porcelain", "--untracked-files=no", timeout=60)
            if remotes and current == branch and not dirty:
                log(f"fast-forwarding {r['name']} ({branch})")
                git(root, "pull", "--ff-only", "origin", branch, url=git(root, "remote", "get-url", "origin", timeout=30), repo=r)
            elif current != branch:
                log(f"{r['name']}: local checkout is on '{current}', not '{branch}'; indexing it as it is")
        except RuntimeError as exc:
            log(f"{r['name']}: git update skipped: {exc}")
    return root


def empty_checkout(root: Path, log=lambda m, p=None: None) -> int:
    """Remove the checked-out files of a server-managed clone (only .git stays) and empty its index, so the clone
    is an object store. A clone made with BRAIN_KEEP_CHECKOUTS=true is converted this way. Returns entries removed."""
    gone = [p for p in root.iterdir() if p.name != ".git"]
    for p in gone:
        _rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink(missing_ok=True)
    if (root / ".git" / "index").exists():
        git(root, "read-tree", "--empty", timeout=60)
    if gone:
        log(f"{root.name}: checked-out files removed; source is read from git")
    return len(gone)


@contextlib.contextmanager
def materialize(r: dict, root: Path, ref: str, project: str, log):
    """A folder with the files of `ref` to index. With checked-out files kept (or a local repository) that is the
    checkout itself for the main project. Otherwise a detached worktree at data/worktrees/<project> (a stable path,
    so the code engine sees the same root every time) that is removed again afterwards; overlays always use one,
    and keep it only with BRAIN_KEEP_CHECKOUTS."""
    keep = keep_checkouts() or not managed(r)
    if not ref and keep:
        yield root
        return
    wt = cfg.path("worktrees") / project
    url = remote(r) or git(root, "remote", "get-url", "origin", timeout=30)
    if wt.exists():
        try:
            git(root, "worktree", "remove", "--force", str(wt), timeout=120)
        except RuntimeError:
            _rmtree(wt)
    git(root, "worktree", "prune", timeout=60)
    # url/repo: in a blobless clone the checkout fetches the blobs it lacks, with the repository's credentials
    git(root, "worktree", "add", "--detach", "--force", str(wt), ref or "HEAD", timeout=600, url=url, repo=r)
    try:
        yield wt
    finally:
        if not keep:
            drop_worktree(root, wt)


def drop_worktree(root: Path, wt: Path) -> None:
    try:
        git(root, "worktree", "remove", "--force", str(wt), timeout=120)
    except RuntimeError:
        if wt.exists():
            _rmtree(wt)
        try:
            git(root, "worktree", "prune", timeout=60)
        except RuntimeError:
            pass


# ---------------------------------------------------------------- sync (update + index)
def sync_repo(name: str, job: jobs.Job | None = None) -> dict:
    r = repo(name)
    log = (lambda m, p=None: job.log(m, p)) if job else (lambda m, p=None: None)
    t0 = time.time()
    try:
        root = update_checkout(r, log)
        commit = head(root) if (root / ".git").exists() else ""
        with materialize(r, root, "", r["name"], log) as tree:
            res = providers.code().index(r["name"], str(tree), log)
            info = {"commit": commit, "indexed_at": time.time(), "seconds": round(time.time() - t0, 1),
                    "project": res.get("project", r["name"]), "nodes": res.get("nodes"), "edges": res.get("edges"),
                    "error": None}
            info["vectors"] = _vectors(info["project"], log)   # reads the symbols' text while the files are there
            try:
                from . import memory
                stale = memory.check_stale(r["name"], tree)
                if stale:
                    log(f"{r['name']}: {stale} memory(ies) point at code that no longer exists")
            except Exception as exc:
                log(f"{r['name']}: memory check skipped: {exc}")
    except Exception as exc:
        _save_state(lambda d: d["repos"].setdefault(name, {}).update(error=str(exc), failed_at=time.time()))
        raise
    _save_state(lambda d: d["repos"].__setitem__(name, info))
    reconcile_branches(name, log)
    _sync_mains(r, log)
    return info


def mains(r: dict) -> list[str]:
    """Every main branch of a repository: the main one first, then the others."""
    return [r["branch"], *r.get("mains", [])]


def _sync_mains(r: dict, log) -> None:
    """Index the other main branches of a repository whose overlay is missing or older than the server's head."""
    if not r.get("mains"):
        return
    st = state()["branches"]
    try:
        url = remote(r) or git(checkout(r), "remote", "get-url", "origin", timeout=30)
        heads = dict(reversed(line.split("\trefs/heads/", 1)) for line in
                     git(None, "ls-remote", "--heads", url, url=url, repo=r, timeout=120).splitlines() if "\trefs/heads/" in line)
    except (RuntimeError, ValueError) as exc:
        log(f"{r['name']}: other main branches not checked: {exc}")
        return
    for m in r["mains"]:
        have = st.get(f"{r['name']}@{m}")
        if m not in heads:
            log(f"{r['name']}: main branch {m} does not exist on the server")
        elif not have or have.get("commit") != heads[m]:
            try:
                index_branch(r["name"], m, log)
            except Exception as exc:
                log(f"{r['name']}: main branch {m} not indexed: {exc}")


def base_of(r: dict, branch: str, root: Path, url: str) -> str:
    """The main branch a pushed branch derives from: the one with the fewest commits the branch does not share
    (git rev-list --count origin/<main>..origin/<branch>). The repository's main branch when in doubt."""
    cands = [m for m in mains(r) if m != branch]
    if len(cands) <= 1:
        return cands[0] if cands else r["branch"]
    best = (float("inf"), r["branch"])
    for m in cands:
        try:
            git(root, "fetch", "origin", f"+refs/heads/{m}:refs/remotes/origin/{m}", url=url, repo=r)
            n = int(git(root, "rev-list", "--count", f"origin/{m}..origin/{branch}", timeout=60))
        except (RuntimeError, ValueError):
            continue
        if n < best[0]:
            best = (n, m)
    return best[1]


def _vectors(project: str, log) -> dict | None:
    """Corporate multilingual code vectors for a freshly indexed project. Never fails the sync."""
    if not codevec.enabled():
        return None
    try:
        return codevec.update(project, log)
    except Exception as exc:
        log(f"{project}: code vectors not updated: {exc}")
        return {"error": str(exc)}


def sync_all(job: jobs.Job, names: list[str] | None = None) -> dict:
    names = names or [r["name"] for r in all_repos()]
    out, errors = {}, {}
    with _sync_lock:
        for i, n in enumerate(names):
            job.log(f"[{i + 1}/{len(names)}] {n}", i / max(1, len(names)))
            try:
                out[n] = sync_repo(n, job)
            except Exception as exc:
                errors[n] = str(exc)
                job.log(f"{n} failed: {exc}")
    if errors and not out:
        raise RuntimeError("; ".join(f"{k}: {v}" for k, v in errors.items()))
    return {"synced": out, "errors": errors}


def request_sync(name: str | list[str] | None = None, reason: str = "manual") -> jobs.Job | None:
    """Start an update (pull + incremental index) in the background at once. A request for a repository whose update
    is already running is not lost and not run twice in parallel: that update runs once more when it finishes, so
    changes that arrived meanwhile (a merge fires both a merge and a push event) are always picked up.
    Returns the new job, or None when every requested repository was already being updated (it is queued)."""
    names = [name] if isinstance(name, str) else list(name or []) or [r["name"] for r in all_repos()]
    with _flags:
        fresh = [n for n in names if n not in _active]
        _again.update(n for n in names if n in _active)
        _active.update(fresh)
    if not fresh:
        return None

    def work(job):
        try:
            result = sync_all(job, fresh)
            while True:
                with _flags:
                    again = [n for n in fresh if n in _again]
                    _again.difference_update(again)
                    if not again:
                        _active.difference_update(fresh)
                        return result
                job.log(f"new changes were announced during the update; updating again: {', '.join(again)}")
                more = sync_all(job, again)
                result["synced"].update(more["synced"])
                result["errors"].update(more["errors"])
        except BaseException:
            with _flags:
                _active.difference_update(fresh)
                _again.difference_update(fresh)
            raise
    return jobs.start("sync", f"Update code graph: {', '.join(fresh)} ({reason})", work)


def watch_local() -> None:
    """Re-index a local checkout every time its tracked branch moves: a `git pull`, a merge or a commit on `main`
    changes the branch head, and the next check (every BRAIN_WATCH_LOCAL_SECONDS) starts an update. Server-managed
    clones change only through syncs (webhooks, interval, buttons), so they are not watched. Runs for ever."""
    while True:
        every = cfg.get("BRAIN_WATCH_LOCAL_SECONDS")
        time.sleep(max(5, every if every > 0 else 60))
        if every <= 0 or jobs.running("sync"):
            continue
        known = state()["repos"]
        for r in all_repos():
            root = checkout(r)
            if managed(r) or not (root / ".git").exists():
                continue
            try:
                if git(root, "rev-parse", "--abbrev-ref", "HEAD", timeout=15) != r["branch"]:
                    continue
                commit = head(root)
            except RuntimeError:
                continue
            indexed = known.get(r["name"], {}).get("commit")
            if indexed and commit != indexed:
                request_sync(r["name"], f"local {r['branch']} moved (pull)")


def refresh_stale() -> None:
    """Every repository is updated at least every BRAIN_SYNC_INTERVAL_MINUTES (default 24 hours): once a minute,
    repositories whose last update (successful or failed) is older than that get an update. Webhooks, pulls and
    buttons reset the clock, so a busy repository is not updated twice. Runs for ever."""
    day = 0
    while True:
        time.sleep(60)
        expire_branches()
        if time.time() - day > 86400:
            day = time.time()
            try:
                vectorstore.store().gc(cfg.get("BRAIN_VECTOR_CACHE_DAYS"))
                storage.vacuum()
            except Exception:
                pass
        minutes = cfg.get("BRAIN_SYNC_INTERVAL_MINUTES")
        if minutes <= 0:
            continue
        for name in due([r["name"] for r in all_repos()], state()["repos"], minutes, time.time()):
            with _flags:
                busy = name in _active
            if not busy:
                request_sync(name, f"scheduled: every {minutes // 60 or minutes} {'h' if minutes >= 60 else 'min'}")


def due(names: list[str], known: dict, minutes: int, now: float) -> list[str]:
    """Repositories whose last update (successful or failed) is at least `minutes` old, or that were never updated."""
    return [n for n in names if now - max((known.get(n) or {}).get("indexed_at") or 0,
                                          (known.get(n) or {}).get("failed_at") or 0) >= minutes * 60]


def hook_script(repo: str, branch: str, python: str, brain: str) -> str:
    """A git hook (post-merge = after every `git pull`, post-rewrite = after `git pull --rebase`) that asks AI-BRAIN
    to update `repo` when the pulled branch is the tracked one. Runs in the background; never blocks git."""
    return f"""#!/bin/sh
# ai-brain: update the knowledge base after every pull of {branch} (installed by `brain hook`)
[ "$1" = "amend" ] && exit 0
[ "$(git rev-parse --abbrev-ref HEAD)" = "{branch}" ] || exit 0
"{python}" "{brain}" sync {repo} >/dev/null 2>&1 &
exit 0
"""


# ---------------------------------------------------------------- branch overlays
def slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", text).strip("-") or "branch"


def index_branch(name: str, branch: str, log, base: str | None = None) -> dict:
    """Index a branch as an extra project (<repo>--<branch>) from a git worktree, so work on a branch can be
    searched with that branch's code instead of main's. `base` = the main branch it derives from (found when empty)."""
    r = repo(name)
    root = update_checkout(r, log) if managed(r) else checkout(r)
    url = remote(r) or git(root, "remote", "get-url", "origin", timeout=30)
    log(f"fetching branch {branch}")
    git(root, "fetch", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", url=url, repo=r)
    project = f"{r['name']}--{slug(branch)}"
    with materialize(r, root, f"origin/{branch}", project, log) as wt:
        res = providers.code().index(project, str(wt), log)
        is_main = branch in r.get("mains", [])
        info = {"repo": r["name"], "branch": branch, "project": res.get("project"), "commit": head(wt),
                "path": str(wt), "indexed_at": time.time(), "main": is_main,
                "base": None if is_main else (base if base in mains(r) else base_of(r, branch, root, url))}
        _save_state(lambda d: d["branches"].__setitem__(f"{r['name']}@{branch}", info))
        _vectors(info["project"], log)   # after the state: the vectors are filed under the overlay's repository and branch
    return info


def remove_branch(name: str, branch: str) -> None:
    key = f"{name}@{branch}"
    info = state()["branches"].get(key)
    if not info:
        raise KeyError(f"no branch overlay {key}")
    try:
        providers.code().remove(info["project"])
        codevec.remove(info["project"])
    finally:
        r = repo(name)
        if Path(info["path"]).exists():
            drop_worktree(checkout(r), Path(info["path"]))
        _save_state(lambda d: d["branches"].pop(key, None))
        storage.vacuum()


def request_branch(name: str, branch: str, reason: str = "manual", base: str | None = None) -> jobs.Job | None:
    """Index (or update) a branch overlay in the background; None when that branch is already being indexed."""
    key = f"{name}@{branch}"
    with _flags:
        if key in _active:
            return None
        _active.add(key)

    def work(job):
        try:
            return index_branch(name, branch, job.log, base)
        finally:
            with _flags:
                _active.discard(key)
    return jobs.start("branch", f"Index branch {key} ({reason})", work)


def drop_branch(name: str, branch: str, reason: str, log=lambda m, p=None: None) -> bool:
    """Remove a branch overlay if there is one (branch deleted, merged or expired). Never raises."""
    if f"{name}@{branch}" not in state()["branches"]:
        return False
    try:
        remove_branch(name, branch)
        log(f"branch overlay {name}@{branch} removed: {reason}")
        return True
    except Exception as exc:
        log(f"branch overlay {name}@{branch} not removed: {exc}")
        return False


def reconcile_branches(name: str, log=lambda m, p=None: None) -> list[str]:
    """Remove the overlays of this repository whose branch no longer exists on the server (`git ls-remote --heads`):
    the safety net for deletions that sent no webhook. One cheap git call, only when the repository has overlays."""
    mine = [b for b in state()["branches"].values() if b["repo"] == name]
    if not mine:
        return []
    r = repo(name)
    try:
        root = checkout(r)
        url = remote(r) or git(root, "remote", "get-url", "origin", timeout=30)
        heads = git(root if root.is_dir() else None, "ls-remote", "--heads", url, url=url, repo=r, timeout=120)
    except (RuntimeError, ValueError) as exc:
        log(f"{name}: branch check skipped: {exc}")
        return []
    alive = {line.split("refs/heads/", 1)[1] for line in heads.splitlines() if "refs/heads/" in line}
    return [b["branch"] for b in mine
            if b["branch"] not in alive and drop_branch(name, b["branch"], "branch deleted on the server", log)]


def expire_branches(now: float | None = None) -> list[str]:
    """Remove overlays not indexed or used for BRAIN_BRANCH_TTL_DAYS days (0 = never)."""
    days = cfg.get("BRAIN_BRANCH_TTL_DAYS")
    if days <= 0:
        return []
    now = now or time.time()
    return [k for k, b in state()["branches"].items() if not b.get("main")
            and now - max(b.get("indexed_at") or 0, b.get("used_at") or 0) > days * 86400
            and drop_branch(b["repo"], b["branch"], f"not used for {days} days")]


def expires_at(b: dict) -> float | None:
    days = cfg.get("BRAIN_BRANCH_TTL_DAYS")
    return max(b.get("indexed_at") or 0, b.get("used_at") or 0) + days * 86400 if days > 0 and not b.get("main") else None


def webhook_info(r: dict, base: str) -> dict:
    """The repository's own webhook: URL, secret and where to enter them on GitLab / TFS."""
    url = f"{base}/webhooks/repo/{r['name']}"
    if r["provider"] == "tfs":
        how = ("TFS / Azure DevOps: Project settings > Service hooks > Web Hooks; triggers 'Pull request merge "
               f"attempted' (target branch {r['branch']}) and 'Code pushed' (any branch: a deleted branch then "
               "removes its overlay at once); URL above; basic authentication: any user name, password = the secret.")
    else:
        how = ("GitLab: project > Settings > Webhooks; URL above; Secret token = the secret; triggers 'Merge request "
               "events' and 'Push events' on all branches (a deleted branch then removes its overlay at once).")
    return {"url": url, "secret": r["webhook_secret"], "provider": r["provider"], "how": how}


def overview(base: str = "") -> list[dict]:
    st = state()
    indexed = {p["name"]: p for p in providers.code().projects()}
    member = {}
    for sname, names in cfg.load_sets().items():
        for n in names:
            member.setdefault(n, []).append(sname)
    out = []
    for r in all_repos():
        s = st["repos"].get(r["name"], {})
        try:
            resolved = remote(r)
        except ValueError as exc:
            resolved = f"(error: {exc})"
        out.append({**{k: v for k, v in r.items() if k != "token"}, "token_set": bool(r["token"]),
                    "remote": resolved, "managed": managed(r), "checkout": str(checkout(r)),
                    "sets": member.get(r["name"], []), "webhook": webhook_info(r, base),
                    "indexed": r["name"] in indexed, "nodes": indexed.get(r["name"], {}).get("nodes"),
                    "commit": s.get("commit"), "indexed_at": s.get("indexed_at"), "error": s.get("error"),
                    "vectors": s.get("vectors"),
                    "branches": [{**b, "expires_at": expires_at(b)} for b in st["branches"].values()
                                 if b["repo"] == r["name"]]})
    return out
