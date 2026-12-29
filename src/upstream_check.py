"""Upstream verification: is every local clone on its upstream default branch?

Implements the "confirm we are on all upstream mains" directive. For each repo
path, determines one of the states in ``UPSTREAM_STATES`` by real ``git``
subprocess inspection (only Git contacts the remote):

1. ``unborn``  — clean symbolic HEAD without a commit and no known upstream
   branch. Online verification inspects the advertised heads of empty clones.
2. ``detached`` — HEAD is not a symbolic ref (detached checkout).
3. ``dirty``   — worktree has uncommitted/untracked changes (porcelain output
   non-empty). Branch/sha info is still reported; ``on_upstream_default`` is
   computed from the locally-known ``origin/<default>`` when both resolve.
4. Otherwise the ``origin/<default>`` ref is refreshed by ``git fetch`` (when
   allowed) and ahead/behind counts decide ``on_upstream`` / ``ahead`` /
   ``behind`` / ``diverged``; a branch other than the default is
   ``off_default``.

A successful probe that lacks the expected branch means ``missing``, even
if a stale tracking ref survives locally. Only a confirmed matching tip
can serve a cache hit.

Unexpected git failures raise ``RuntimeError`` with context; only the
enumerated conditions above map to states. A non-existent path maps to
``missing`` in :func:`verify_all` (the caller never has to pre-check).
"""

from __future__ import annotations

import logging
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from src.models import UPSTREAM_OK_STATES, UpstreamStatus, VerificationError, to_dict
from src.git_probe import run_git

logger = logging.getLogger(__name__)

__all__ = ["_run_git", "verify_one", "verify_all", "build_report", "load_prev_tips", "plan_sync"]


@dataclass(frozen=True, slots=True)
class GitProbeTimeout(RuntimeError):
    repo: Path

    def __str__(self) -> str:
        return f"git probe timed out in {self.repo}"


VerificationResult = UpstreamStatus | VerificationError


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run one ``git`` command in ``cwd`` with text-mode captured output."""
    result = run_git(cwd, args)
    if result.returncode == 124:
        raise GitProbeTimeout(cwd)
    return result


def _resolve_head(repo: Path) -> tuple[bool, bool, str, str]:
    """Inspect HEAD: (rev_ok, symbolic_ok, sha, checked_out_branch).

    ``rev_ok``  — ``git rev-parse --verify -q HEAD`` succeeded.
    ``sym_ok``  — ``git symbolic-ref -q HEAD`` succeeded (HEAD is a branch).
    ``sha``     — commit sha when ``rev_ok``, else "".
    ``branch``  — short symbolic-ref name when ``sym_ok``, else "".
    """
    rev = _run_git(["rev-parse", "--verify", "-q", "HEAD"], repo)
    sym = _run_git(["symbolic-ref", "-q", "--short", "HEAD"], repo)
    rev_ok = rev.returncode == 0
    sym_ok = sym.returncode == 0
    return rev_ok, sym_ok, (rev.stdout.strip() if rev_ok else ""), (
        sym.stdout.strip() if sym_ok else ""
    )


def _resolve_remote(repo: Path, default_branch: str) -> str:
    """Resolve ``origin/<default_branch>`` to a sha, or "" when unresolvable."""
    proc = _run_git(["rev-parse", "--verify", "-q", f"origin/{default_branch}"], repo)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _is_dirty(repo: Path, *, include_ignored: bool = False) -> bool:
    """Include ignored files before a first pull into an unborn checkout."""
    args = ["status", "--porcelain"]
    if include_ignored:
        args.extend(["--ignored", "--untracked-files=all"])
    proc = _run_git(args, repo)
    if proc.returncode != 0:
        raise RuntimeError(
            f"git status --porcelain failed in {repo}: rc={proc.returncode} "
            f"stderr={proc.stderr.strip()!r}"
        )
    return bool(proc.stdout.strip())


def _verify_existing(
    repo: Path, default_branch: str, *, do_fetch: bool, observed_tip: str | None = None,
) -> UpstreamStatus:
    """Verify one repo whose path exists (unborn/detached/dirty/fetch path)."""
    rev_ok, sym_ok, sha, branch = _resolve_head(repo)
    if not _run_git(["rev-parse", "--git-dir"], repo).stdout.strip():
        # A stray directory (not a git repository — e.g. a failed clone left
        # behind): classify as missing instead of aborting the fleet report.
        return UpstreamStatus(
            name=repo.name,
            default_branch=default_branch,
            checked_out_branch="",
            head_sha="",
            remote_sha="",
            on_upstream_default=False,
            ahead=0,
            behind=0,
            dirty=False,
            detached=False,
            unborn=False,
            state="missing",
        )

    # A symbolic HEAD without a commit does not establish that origin is empty.
    if not rev_ok and sym_ok:
        return _verify_unborn(repo, default_branch, branch, do_fetch=do_fetch)

    # 2. detached: HEAD is not a symbolic ref.
    if not sym_ok:
        return UpstreamStatus(
            name=repo.name,
            default_branch=default_branch,
            checked_out_branch="",
            head_sha=sha,
            remote_sha="",
            on_upstream_default=False,
            ahead=0,
            behind=0,
            dirty=_is_dirty(repo),
            detached=True,
            unborn=False,
            state="detached",
        )

    # 3. dirty: uncommitted/untracked changes shadow branch alignment.
    dirty = _is_dirty(repo)
    if dirty:
        remote_sha = _resolve_remote(repo, default_branch)
        on_default = bool(
            rev_ok and remote_sha and sha == remote_sha and branch == default_branch
        )
        return UpstreamStatus(
            name=repo.name,
            default_branch=default_branch,
            checked_out_branch=branch,
            head_sha=sha,
            remote_sha=remote_sha,
            on_upstream_default=on_default,
            ahead=0,
            behind=0,
            dirty=True,
            detached=False,
            unborn=False,
            state="dirty",
        )

    # A failed fetch can leave a deleted branch's old tracking ref intact.
    fetched = do_fetch and bool(default_branch) and _fetch_default(repo, default_branch)
    remote_sha = _resolve_remote(repo, default_branch)
    # A successful smart probe already established drift. A stale tracking
    # ref cannot disprove it if the fetch fails or updates a different ref.
    if observed_tip is not None and (not fetched or remote_sha != observed_tip):
        raise RuntimeError(f"could not verify changed origin/{default_branch} in {repo}")
    if do_fetch and default_branch and not fetched:
        heads = _remote_heads(repo, default_branch)
        if heads is not None:
            tip = heads.get(default_branch, "")
            if tip and tip != remote_sha:
                raise RuntimeError(f"could not fetch changed origin/{default_branch} in {repo}")
            remote_sha = tip

    # 5./6./7. branch alignment and ahead/behind accounting.
    if branch != default_branch:
        return UpstreamStatus(
            name=repo.name,
            default_branch=default_branch,
            checked_out_branch=branch,
            head_sha=sha,
            remote_sha=remote_sha,
            on_upstream_default=False,
            ahead=0,
            behind=0,
            dirty=False,
            detached=False,
            unborn=False,
            state="off_default",
            fetched=fetched,
        )

    if not remote_sha:
        # Branch == default but origin/<default> is unresolvable even after a
        # (possibly successful) fetch: the upstream default ref was not found.
        return UpstreamStatus(
            name=repo.name,
            default_branch=default_branch,
            checked_out_branch=branch,
            head_sha=sha,
            remote_sha="",
            on_upstream_default=False,
            ahead=0,
            behind=0,
            dirty=False,
            detached=False,
            unborn=False,
            state="missing",
            fetched=fetched,
        )

    counts = _run_git(
        ["rev-list", "--left-right", "--count", f"HEAD...origin/{default_branch}"],
        repo,
    )
    if counts.returncode != 0:
        raise RuntimeError(
            f"git rev-list --left-right --count failed in {repo}: "
            f"rc={counts.returncode} stderr={counts.stderr.strip()!r}"
        )
    ahead_s, behind_s = counts.stdout.split()
    ahead, behind = int(ahead_s), int(behind_s)
    if ahead > 0 and behind > 0:
        state = "diverged"
    elif behind > 0:
        state = "behind"
    elif ahead > 0:
        state = "ahead"
    else:
        state = "on_upstream"
    return UpstreamStatus(
        name=repo.name,
        default_branch=default_branch,
        checked_out_branch=branch,
        head_sha=sha,
        remote_sha=remote_sha,
        on_upstream_default=(state == "on_upstream"),
        ahead=ahead,
        behind=behind,
        dirty=False,
        detached=False,
        unborn=False,
        state=state,
        fetched=fetched,
    )


def _no_local_head(repo: Path) -> bool:
    if not repo.is_dir():
        return False
    proc = _run_git(["rev-parse", "--verify", "-q", "HEAD"], repo)
    if proc.returncode not in (0, 1):
        raise RuntimeError(f"cannot inspect HEAD in {repo}")
    return proc.returncode == 1


def find_unborn(names: list[str], repos_dir: Path) -> list[str]:
    """Local checkouts without a commit. See :func:`plan_sync` for pull eligibility."""
    return [name for name in sorted(set(names)) if _no_local_head(repos_dir / name)]


def _remote_heads(repo: Path, branch: str = "") -> dict[str, str] | None:
    """Return advertised tips, {} for no matching heads, or None on probe failure."""
    args = ["ls-remote", "--heads", "origin"]
    if branch:
        args.append(f"refs/heads/{branch}")
    probe = _run_git(args, repo)
    if probe.returncode != 0:
        logger.warning("git ls-remote origin failed in %s: %s", repo, probe.stderr.strip())
        return None
    heads: dict[str, str] = {}
    for line in probe.stdout.splitlines():
        sha, sep, ref = line.partition("\t")
        if not sep or not sha or not ref.startswith("refs/heads/"):
            raise RuntimeError(f"invalid ls-remote response in {repo}")
        heads[ref.removeprefix("refs/heads/")] = sha
    return heads


def _fetch_default(repo: Path, branch: str) -> bool:
    fetch = _run_git(["fetch", "--quiet", "origin", f"refs/heads/{branch}"], repo)
    if fetch.returncode != 0:
        logger.warning("git fetch origin %s failed in %s: %s", branch, repo, fetch.stderr.strip())
        return False
    return True


def _has_origin(repo: Path) -> bool:
    # A preference such as remote.origin.followRemoteHEAD can make
    # `git remote` list origin in a fresh repository without a URL.
    origin = _run_git(["remote", "get-url", "origin"], repo)
    if origin.returncode == 2:  # Git reports that the named remote is absent.
        return False
    if origin.returncode != 0 or not origin.stdout.strip():
        raise RuntimeError(f"could not resolve origin in {repo}")
    return True


def _verify_unborn(repo: Path, default_branch: str, branch: str, *, do_fetch: bool) -> UpstreamStatus:
    """Classify an empty local branch without touching HEAD or the worktree."""
    dirty = _is_dirty(repo)
    row = UpstreamStatus(
        name=repo.name, default_branch=default_branch, checked_out_branch=branch,
        head_sha="", remote_sha="", on_upstream_default=False, ahead=0, behind=0,
        dirty=dirty, detached=False, unborn=True, state="dirty" if dirty else "unborn",
    )
    if dirty:
        return row
    cached = _resolve_remote(repo, default_branch) if default_branch else ""
    if do_fetch and _has_origin(repo):
        # A registry built before the first push may have no default, or the
        # upstream may have chosen a different one. Check for any branch.
        heads = _remote_heads(repo)
        if heads is None:
            raise RuntimeError(f"could not verify empty origin in {repo}")
        if not heads:
            return row
        if default_branch not in heads:
            return replace(row, state="missing")
        tip = heads[default_branch]
        if branch != default_branch:
            return replace(row, state="off_default", remote_sha=tip)
        if tip != cached:
            if not _fetch_default(repo, default_branch) or _resolve_remote(repo, default_branch) != tip:
                raise RuntimeError(f"could not verify origin/{default_branch} in {repo}")
            row = replace(row, fetched=True)
            cached = tip
    if not cached:
        return row
    if branch != default_branch:
        return replace(row, state="off_default", remote_sha=cached)
    # With no local commits, every reachable upstream commit is outstanding.
    count = _run_git(["rev-list", "--count", cached], repo)
    if count.returncode != 0:
        raise RuntimeError(f"could not count commits on origin/{default_branch} in {repo}")
    return replace(row, state="behind", remote_sha=cached, behind=int(count.stdout))


def plan_sync(
    defaults: dict[str, str], repos_dir: Path,
) -> tuple[list[str], list[str], dict[str, str]]:
    """Return pull targets, confirmed empty origins and blocked local HEADs."""
    targets: list[str] = []
    empty: list[str] = []
    blocked: dict[str, str] = {}
    for name, branch in sorted(defaults.items()):
        repo = repos_dir / name
        try:
            if not _no_local_head(repo):
                targets.append(name)
                continue
            if not _has_origin(repo):
                raise RuntimeError("no origin configured")
            heads = _remote_heads(repo)
            if heads is None:
                raise RuntimeError("could not inspect origin")
            if _is_dirty(repo, include_ignored=True):
                raise RuntimeError("local changes on unborn branch")
            if not heads:
                empty.append(name)
                continue
            if not branch or branch not in heads:
                raise RuntimeError("default branch missing on origin, refresh the registry")
            # A first pull must use the existing configured tracking branch.
            checks = [
                (["symbolic-ref", "-q", "HEAD"], f"refs/heads/{branch}"),
                (["config", "--get-all", f"branch.{branch}.remote"], "origin"),
                (["config", "--get-all", f"branch.{branch}.merge"], f"refs/heads/{branch}"),
            ]
            for args, expected in checks:
                result = _run_git(args, repo)
                if result.returncode != 0 or result.stdout.splitlines() != [expected]:
                    raise RuntimeError("inspect the local branch and its upstream before pulling")
            targets.append(name)
        except (OSError, RuntimeError) as error:
            blocked[name] = str(error)
    return targets, empty, blocked


def load_prev_tips(artifact: dict | None) -> dict[str, tuple[str, str]]:
    """Extract the incremental-verify cache from the previous artifact.

    Maps repo name -> ``(default_branch, remote_sha)`` for repos whose
    previous verification ended in an upstream-ok state with a resolved
    ``origin/<default>`` sha. Anything else (old artifacts, missing keys,
    malformed rows, non-ok states, unborn clones) simply yields no entry,
    so the loader is backward compatible by construction: an old
    ``upstream_status.json`` that predates the cache still loads and just
    produces zero hits on the first post-upgrade run.
    """
    tips: dict[str, tuple[str, str]] = {}
    if not isinstance(artifact, dict):
        return tips
    entries = artifact.get("repos")
    if not isinstance(entries, list):
        return tips
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        branch = entry.get("default_branch")
        sha = entry.get("remote_sha")
        if name and branch and sha and entry.get("state") in UPSTREAM_OK_STATES:
            tips[name] = (branch, sha)
    return tips


def verify_one(repo_path: Path, default_branch: str, *, do_fetch: bool = True) -> UpstreamStatus:
    """Verify one local clone against its upstream default branch.

    Never inspects the network directly — only ``git`` does. Raises
    ``RuntimeError`` on unexpected git failures; the caller is responsible for
    existence of ``repo_path`` (see :func:`verify_all` for the batch shape).
    """
    if not repo_path.is_dir():
        return UpstreamStatus(
            name=repo_path.name,
            default_branch=default_branch,
            checked_out_branch="",
            head_sha="",
            remote_sha="",
            on_upstream_default=False,
            ahead=0,
            behind=0,
            dirty=False,
            detached=False,
            unborn=False,
            state="missing",
        )
    return _verify_existing(repo_path, default_branch, do_fetch=do_fetch)


def _verify_batch(
    repo: Path, default_branch: str, *, do_fetch: bool, observed_tip: str | None = None,
) -> VerificationResult:
    try:
        return _verify_existing(repo, default_branch, do_fetch=do_fetch, observed_tip=observed_tip)
    except (OSError, RuntimeError) as error:
        return VerificationError(name=repo.name, default_branch=default_branch, error=str(error))


def verify_all(
    requests: list[tuple[str, Path, str]],
    *,
    do_fetch: bool = True,
    fetch_workers: int = 8,
    smart_fetch: bool = False,
    prev_tips: dict[str, tuple[str, str]] | None = None,
) -> list[VerificationResult]:
    """Verify many (name, repo_path, default_branch) requests, sorted by name.

    Missing paths map to the ``missing`` state without touching git. When
    ``do_fetch`` is true the per-repo verification (including its fetch) runs
    in a ``ThreadPoolExecutor(max_workers=fetch_workers)``; otherwise each
    repo is verified sequentially with ``do_fetch=False`` (cached remote refs
    only, fully offline).

    With ``smart_fetch`` (and ``do_fetch``), a first offline pass over cached
    refs classifies every clone. Repos not cleanly on their upstream get a
    fetched re-verification; clean repos get a cheap ``git ls-remote`` tip
    probe — if the remote tip moved past the cached ref, they are fetched and
    re-verified too. A synced corpus thus costs only lightweight network
    probes instead of full fetches, while still detecting upstream movement.
    A missing advertised default is non-OK even with a cached tracking ref.
    Locally unborn clones check all advertised heads before counting as empty.

    With ``prev_tips`` (from :func:`load_prev_tips` over the previous
    artifact), clean repos whose locally observed tip still equals the sha
    recorded by the previous fully verified run AND whose default branch is
    unchanged are *cache candidates* — but equality with a previous artifact's
    own ``remote_sha`` is never proof the remote is unchanged. Every candidate
    still gets the cheap ``git ls-remote`` tip probe; only when that probe
    confirms the remote tip still matches the cached ref is the repo recorded
    as ``cache_hit=True`` without a fetch. Any moved remote tip is fetched and
    re-verified just like an uncached repo.
    """
    results: dict[str, VerificationResult] = {}
    existing: list[tuple[str, Path, str]] = []
    for name, repo_path, default_branch in requests:
        if not repo_path.is_dir():
            results[name] = UpstreamStatus(
                name=name,
                default_branch=default_branch,
                checked_out_branch="",
                head_sha="",
                remote_sha="",
                on_upstream_default=False,
                ahead=0,
                behind=0,
                dirty=False,
                detached=False,
                unborn=False,
                state="missing",
            )
        else:
            existing.append((name, repo_path, default_branch))

    fetch_targets = existing
    moved_tips: dict[str, str] = {}
    if do_fetch and smart_fetch:
        for name, repo, branch in existing:
            results[name] = replace(
                _verify_batch(repo, branch, do_fetch=False), name=name
            )
        stale_names = {
            name
            for name, repo, branch in existing
            if results[name].state not in {"on_upstream", "error"}
        }
        tip_targets = [
            (name, repo, branch)
            for name, repo, branch in existing
            if results[name].state == "on_upstream"
        ]
        cache_candidates: set[str] = set()
        for name, _repo, branch in tip_targets:
            entry = (prev_tips or {}).get(name)
            if entry is not None and entry[0] == branch and entry[1] == results[name].remote_sha:
                cache_candidates.add(name)
        with ThreadPoolExecutor(max_workers=max(1, fetch_workers)) as probe_pool:
            probes = [
                (name, branch, probe_pool.submit(_remote_heads, repo, branch))
                for name, repo, branch in tip_targets
            ]
            for name, branch, future in probes:
                try:
                    heads = future.result()
                except (OSError, RuntimeError) as error:
                    results[name] = VerificationError(name=name, default_branch=branch, error=str(error))
                    continue
                if heads is None:
                    # Probe unavailable: keep the offline classification and
                    # do not claim a cache hit without remote confirmation.
                    continue
                tip = heads.get(branch)
                if tip is None:
                    results[name] = replace(
                        results[name], state="missing", remote_sha="", on_upstream_default=False
                    )
                elif tip != results[name].remote_sha:
                    moved_tips[name] = tip
                    stale_names.add(name)
                elif name in cache_candidates:
                    results[name] = replace(results[name], cache_hit=True)
        fetch_targets = [
            (name, repo, branch)
            for name, repo, branch in existing
            if name in stale_names
        ]

    if do_fetch:
        with ThreadPoolExecutor(max_workers=max(1, fetch_workers)) as pool:
            futures = [
                (name, pool.submit(
                    _verify_batch, repo, branch, do_fetch=True, observed_tip=moved_tips.get(name)
                ))
                for name, repo, branch in fetch_targets
            ]
            for name, future in futures:
                results[name] = replace(future.result(), name=name)
    else:
        for name, repo, branch in existing:
            results[name] = replace(
                _verify_batch(repo, branch, do_fetch=False), name=name
            )

    return [results[name] for name in sorted(results)]


def build_report(
    statuses: list[VerificationResult], *, generated_at: str | None = None
) -> dict:
    """Assemble the ``upstream_status.json`` artifact payload (exact shape)."""
    if generated_at is None:
        from datetime import datetime, timezone

        generated_at = datetime.now(timezone.utc).isoformat(
            timespec="seconds"
        ).replace("+00:00", "Z")
    ok = sum(1 for s in statuses if s.state in UPSTREAM_OK_STATES)
    return {
        "generated_at": generated_at,
        "checked": len(statuses),
        "ok": ok,
        "repos": [to_dict(s) for s in statuses],
    }
