"""Tests for ``src/upstream_check.py`` — real git, real repos, zero mocks.

Every scenario is manufactured with actual git commands against fixture
repositories built in ``tmp_path``: a bare upstream initialized on ``main``,
a seed clone that pushes the first commit, and per-scenario working clones
mutated with real ``git checkout`` / ``commit`` / ``fetch`` operations.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from dataclasses import replace

from src.models import UpstreamStatus, from_dict, to_dict
from src.upstream_check import (
    build_report,
    find_unborn,
    load_prev_tips,
    plan_sync,
    verify_all,
    verify_one,
)


@pytest.mark.parametrize("do_fetch,smart_fetch", [(False, False), (True, False), (True, True)])
def test_slow_git_reports_error_and_preserves_following_repos(fleet, tmp_path: Path, monkeypatch, do_fetch: bool, smart_fetch: bool) -> None:
    from src import git_probe

    slow, fast = fleet("slow"), fleet("fast")
    real_git = shutil.which("git")
    assert real_git is not None
    executable = tmp_path / "probe-bin" / "git"
    executable.parent.mkdir()
    executable.write_text('#!/bin/sh\ncase "$*" in *"/slow/.git"*) exec /bin/sleep 2;; esac\nexec ' + shlex.quote(real_git) + ' "$@"\n')
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(executable.parent))
    monkeypatch.setattr(git_probe, "DEFAULT_TIMEOUT_SECONDS", 1.0)

    rows = verify_all([("a-slow", slow, "main"), ("b-fast", fast, "main"), ("c-absent", tmp_path / "absent", "main")],
                      do_fetch=do_fetch, smart_fetch=smart_fetch)

    assert [row.name for row in rows] == ["a-slow", "b-fast", "c-absent"]
    report = build_report(rows)
    assert report["checked"] == 3
    assert report["ok"] == 1
    assert report["repos"][0]["state"] == "error"
    assert "timed out" in report["repos"][0]["error"]
    assert report["repos"][1]["state"] == "on_upstream"
    assert report["repos"][2]["state"] == "missing"


def test_smart_tip_timeout_is_a_per_repo_error(fleet, tmp_path: Path, monkeypatch) -> None:
    from src import git_probe

    slow, fast = fleet("slow"), fleet("fast")
    real_git = shutil.which("git")
    assert real_git is not None
    executable = tmp_path / "tip-bin" / "git"
    executable.parent.mkdir()
    executable.write_text('#!/bin/sh\ncase "$*" in *"/slow/.git"*"ls-remote"*) exec /bin/sleep 2;; esac\nexec ' + shlex.quote(real_git) + ' "$@"\n')
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(executable.parent))
    monkeypatch.setattr(git_probe, "DEFAULT_TIMEOUT_SECONDS", 1.0)

    rows = verify_all([("a-slow", slow, "main"), ("b-fast", fast, "main")], smart_fetch=True)

    report = build_report(rows)
    assert report["checked"] == 2 and report["ok"] == 1
    assert report["repos"][0]["state"] == "error"
    assert "timed out" in report["repos"][0]["error"]
    assert report["repos"][1]["state"] == "on_upstream"


def test_unavailable_git_reports_each_error_without_claiming_a_classification(fleet, tmp_path: Path, monkeypatch) -> None:
    first, second = fleet("first"), fleet("second")
    monkeypatch.setenv("PATH", str(tmp_path / "missing-programs"))

    rows = verify_all([("first", first, "main"), ("second", second, "main"), ("absent", tmp_path / "absent", "main")], do_fetch=False)

    report = build_report(rows)
    assert report["checked"] == 3 and report["ok"] == 0
    assert [row["name"] for row in report["repos"]] == ["absent", "first", "second"]
    for row in report["repos"][1:]:
        assert row["state"] == "error" and "git" in row["error"]
        assert "head_sha" not in row and "on_upstream_default" not in row

DEFAULT_BRANCH = "main"
GIT_IDENTITY = ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.com"]


def git(args: list[str], cwd: Path) -> str:
    """Run a real git command and assert success, returning stdout."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    proc = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", *args], cwd=str(cwd), env=env,
        stdin=subprocess.DEVNULL, text=True, capture_output=True
    )
    assert proc.returncode == 0, f"git {args} failed: {proc.stderr}"
    return proc.stdout


def commit_all(repo: Path, message: str) -> str:
    """Stage everything in ``repo`` and create one real commit; return sha."""
    git(["add", "."], repo)
    git([*GIT_IDENTITY, "commit", "-m", message], repo)
    return git(["rev-parse", "HEAD"], repo).strip()


@pytest.fixture
def fleet(tmp_path: Path):
    """Bare upstream on main + factory for fresh working clones."""
    upstream = tmp_path / "upstream.git"
    git(["init", "--bare", "-b", DEFAULT_BRANCH, str(upstream)], tmp_path)
    seed = tmp_path / "seed"
    git(["clone", str(upstream), str(seed)], tmp_path)
    (seed / "README.md").write_text("# fleet\n", encoding="utf-8")
    commit_all(seed, "init")
    git(["push", "origin", DEFAULT_BRANCH], seed)

    def clone(name: str) -> Path:
        dest = tmp_path / name
        git(["clone", str(upstream), str(dest)], tmp_path)
        return dest

    return clone


def test_on_upstream(fleet) -> None:
    work = fleet("work")
    status = verify_one(work, DEFAULT_BRANCH)
    assert status.state == "on_upstream"
    assert status.on_upstream_default is True
    assert status.dirty is False
    assert status.detached is False
    assert status.unborn is False
    assert status.ahead == 0
    assert status.behind == 0
    assert status.checked_out_branch == DEFAULT_BRANCH
    assert status.head_sha == git(["rev-parse", "HEAD"], work).strip()
    assert status.remote_sha == git(
        ["rev-parse", f"origin/{DEFAULT_BRANCH}"], work
    ).strip()


def test_behind_after_upstream_moves(fleet) -> None:
    work = fleet("work")
    other = fleet("other")
    (other / "move.txt").write_text("upstream\n", encoding="utf-8")
    commit_all(other, "upstream moves")
    git(["push", "origin", DEFAULT_BRANCH], other)
    status = verify_one(work, DEFAULT_BRANCH)
    assert status.state == "behind"
    assert status.behind == 1
    assert status.ahead == 0
    assert status.on_upstream_default is False


def test_ahead_with_local_commit(fleet) -> None:
    work = fleet("work")
    (work / "local.txt").write_text("local\n", encoding="utf-8")
    commit_all(work, "local only")
    status = verify_one(work, DEFAULT_BRANCH)
    assert status.state == "ahead"
    assert status.ahead == 1
    assert status.behind == 0
    assert status.on_upstream_default is False


def test_diverged(fleet) -> None:
    work = fleet("work")
    other = fleet("other")
    (work / "local.txt").write_text("local\n", encoding="utf-8")
    commit_all(work, "local only")
    (other / "move.txt").write_text("upstream\n", encoding="utf-8")
    commit_all(other, "upstream moves")
    git(["push", "origin", DEFAULT_BRANCH], other)
    git(["fetch", "origin", DEFAULT_BRANCH, "--quiet"], work)
    status = verify_one(work, DEFAULT_BRANCH)
    (other / "move.txt").write_text("upstream\n", encoding="utf-8")
    assert status.ahead == 1
    assert status.behind == 1
    assert status.state == "diverged"
    assert status.on_upstream_default is False
    assert status.fetched is True


def test_dirty_untracked_file(fleet) -> None:
    work = fleet("work")
    (work / "stray.txt").write_text("untracked\n", encoding="utf-8")
    status = verify_one(work, DEFAULT_BRANCH)
    assert status.state == "dirty"
    assert status.dirty is True
    assert status.checked_out_branch == DEFAULT_BRANCH
    assert status.head_sha != ""
    # Locally origin/main equals HEAD, so alignment is computable even dirty.
    assert status.on_upstream_default is True


def test_dirty_modified_tracked_file_not_on_default(fleet) -> None:
    work = fleet("work")
    (work / "README.md").write_text("modified\n", encoding="utf-8")
    status = verify_one(work, DEFAULT_BRANCH)
    assert status.state == "dirty"
    assert status.dirty is True
    # Branch == default and HEAD == origin/default: alignment is True even dirty.
    assert status.on_upstream_default is True


def test_detached_head(fleet) -> None:
    work = fleet("work")
    git(["checkout", "--detach", "HEAD"], work)
    status = verify_one(work, DEFAULT_BRANCH)
    assert status.state == "detached"
    assert status.detached is True
    assert status.checked_out_branch == ""
    assert status.head_sha == git(["rev-parse", "HEAD"], work).strip()
    assert status.on_upstream_default is False


def test_off_default_branch(fleet) -> None:
    work = fleet("work")
    git(["checkout", "-b", "feature"], work)
    status = verify_one(work, DEFAULT_BRANCH)
    assert status.state == "off_default"
    assert status.checked_out_branch == "feature"
    assert status.on_upstream_default is False
    assert status.head_sha != ""


def test_unborn_repo_with_origin_preference_but_no_url(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text('[remote "origin"]\n    followRemoteHEAD = never\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    empty = tmp_path / "unborn_preference"
    git(["init", "-b", DEFAULT_BRANCH, str(empty)], tmp_path)

    status = verify_one(empty, DEFAULT_BRANCH)
    assert status.state == "unborn"
    assert not status.fetched
    assert status.remote_sha == ""


def test_unborn_empty_repo(tmp_path: Path) -> None:
    empty = tmp_path / "unborn"
    git(["init", "-b", DEFAULT_BRANCH, str(empty)], tmp_path)
    status = verify_one(empty, DEFAULT_BRANCH)
    assert status.state == "unborn"
    assert status.unborn is True
    assert status.head_sha == ""
    assert status.remote_sha == ""
    assert status.ahead == 0
    assert status.behind == 0
    assert status.checked_out_branch == DEFAULT_BRANCH


def test_unborn_clone_of_empty_upstream(tmp_path: Path) -> None:
    empty_bare = tmp_path / "empty.git"
    git(["init", "--bare", "-b", DEFAULT_BRANCH, str(empty_bare)], tmp_path)
    work = tmp_path / "work_unborn"
    proc = subprocess.run(
        ["git", "clone", str(empty_bare), str(work)],
        cwd=str(tmp_path),
        text=True,
        capture_output=True,
    )
    assert proc.returncode == 0  # git warns about the empty clone but works
    status = verify_one(work, DEFAULT_BRANCH)
    assert status.state == "unborn"
    assert status.unborn is True


def test_missing_path(tmp_path: Path) -> None:
    status = verify_one(tmp_path / "does_not_exist", DEFAULT_BRANCH)
    assert status.state == "missing"
    assert status.name == "does_not_exist"
    assert status.head_sha == ""
    assert status.on_upstream_default is False


def test_verify_all_sorted_with_missing_and_names(fleet, tmp_path: Path) -> None:
    work = fleet("repo_b")
    git(["checkout", "-b", "feature"], work)
    requests = [
        ("zeta", tmp_path / "nope", DEFAULT_BRANCH),
        ("beta", work, DEFAULT_BRANCH),
        ("alpha", fleet("repo_a"), DEFAULT_BRANCH),
    ]
    statuses = verify_all(requests, fetch_workers=2)
    assert [s.name for s in statuses] == ["alpha", "beta", "zeta"]
    by_name = {s.name: s for s in statuses}
    assert by_name["alpha"].state == "on_upstream"
    assert by_name["beta"].state == "off_default"
    assert by_name["zeta"].state == "missing"
    # verify_all stamps the request name even when it differs from the dir.
    assert by_name["beta"].name == "beta"


def test_verify_all_do_fetch_false_uses_cached_refs(fleet) -> None:
    work = fleet("work")
    other = fleet("other")
    (other / "move.txt").write_text("upstream\n", encoding="utf-8")
    commit_all(other, "upstream moves")
    git(["push", "origin", DEFAULT_BRANCH], other)
    # do_fetch=False the clone reads as on_upstream (stale but offline-safe).
    statuses = verify_all([("stale", work, DEFAULT_BRANCH)], do_fetch=False)
    assert statuses[0].state == "on_upstream"


def test_build_report_ok_count_and_shape(fleet, tmp_path: Path) -> None:
    work = fleet("work")
    statuses = [
        verify_one(work, DEFAULT_BRANCH),  # on_upstream -> ok
        verify_one(tmp_path / "gone", DEFAULT_BRANCH),  # missing -> not ok
        UpstreamStatus(
            name="blank",
            default_branch=DEFAULT_BRANCH,
            checked_out_branch=DEFAULT_BRANCH,
            head_sha="",
            remote_sha="",
            on_upstream_default=False,
            ahead=0,
            behind=0,
            dirty=False,
            detached=False,
            unborn=True,
            state="unborn",  # unborn -> ok
        ),
        UpstreamStatus(
            name="dirty_one",
            default_branch=DEFAULT_BRANCH,
            checked_out_branch=DEFAULT_BRANCH,
            head_sha="abc",
            remote_sha="abc",
            on_upstream_default=True,
            ahead=0,
            behind=0,
            dirty=True,
            detached=False,
            unborn=False,
            state="dirty",  # dirty -> not ok
        ),
    ]
    report = build_report(statuses, generated_at="2026-09-02T00:00:00Z")
    assert report["generated_at"] == "2026-09-02T00:00:00Z"
    assert report["checked"] == 4
    assert report["ok"] == 2
    assert [r["name"] for r in report["repos"]] == [
        "work",
        "gone",
        "blank",
        "dirty_one",
    ]
    assert report["repos"][0]["state"] == "on_upstream"
    # Round-trip: to_dict -> from_dict reconstructs the frozen dataclass.
    rebuilt = from_dict(UpstreamStatus, report["repos"][2])
    assert rebuilt == statuses[2]


def test_build_report_generated_at_defaults(tmp_path: Path) -> None:
    report = build_report(
        [verify_one(tmp_path / "gone", DEFAULT_BRANCH)]
    )
    assert report["checked"] == 1
    assert report["ok"] == 0
    assert report["generated_at"].endswith("Z")
    # The payload must be JSON-serializable end to end.
    json.dumps(report)


def test_stray_directory_maps_to_missing(tmp_path) -> None:
    """A non-git directory verifies as 'missing' instead of aborting the fleet."""
    stray = tmp_path / "stray"
    stray.mkdir()
    (stray / "junk.txt").write_text("not a repo\n", encoding="utf-8")
    status = verify_one(stray, DEFAULT_BRANCH)
    assert status.state == "missing"
    assert status.head_sha == ""


def test_smart_fetch_probes_clean_and_refetches_drifted(tmp_path) -> None:
    """Smart mode: tip-probed clean repo stays unfetched; moved repo is caught.

    Two independent upstreams: `clean` never moves (ls-remote confirms the
    cached ref -> no fetch, still on_upstream); `drifted` moves upstream after
    cloning -> the tip probe differs from the cached ref -> fetched
    re-verification reports `behind`.
    """
    def corpus(tag: str):
        up = tmp_path / f"{tag}.git"
        git(["init", "--bare", "-b", DEFAULT_BRANCH, str(up)], tmp_path)
        seed = tmp_path / f"{tag}_seed"
        git(["clone", str(up), str(seed)], tmp_path)
        (seed / "r.md").write_text(f"# {tag}\n", encoding="utf-8")
        commit_all(seed, "init")
        git(["push", "origin", DEFAULT_BRANCH], seed)
        work = tmp_path / f"{tag}_work"
        git(["clone", str(up), str(work)], tmp_path)
        return seed, work

    _seed_a, clean = corpus("alpha")
    seed_b, drifted = corpus("beta")
    (seed_b / "new.txt").write_text("upstream moves\n", encoding="utf-8")
    commit_all(seed_b, "upstream moves")
    git(["push", "origin", DEFAULT_BRANCH], seed_b)

    requests = [("clean", clean, DEFAULT_BRANCH), ("drifted", drifted, DEFAULT_BRANCH)]
    statuses = {s.name: s for s in verify_all(requests, smart_fetch=True)}
    assert statuses["clean"].state == "on_upstream"
    assert statuses["clean"].fetched is False
    assert statuses["drifted"].state == "behind"
    assert statuses["drifted"].fetched is True
    assert statuses["drifted"].behind == 1


def test_find_unborn(tmp_path) -> None:
    """Empty repo -> unborn; committed repo and missing clone -> not listed."""
    empty = tmp_path / "empty"
    git(["init", "-b", DEFAULT_BRANCH, str(empty)], tmp_path)
    seeded = tmp_path / "seeded"
    git(["init", "-b", DEFAULT_BRANCH, str(seeded)], tmp_path)
    (seeded / "f.txt").write_text("x\n", encoding="utf-8")
    commit_all(seeded, "init")

    result = find_unborn(["empty", "seeded", "absent"], tmp_path)
    assert result == ["empty"]


def _corpus_pair(tmp_path: Path, tag: str) -> tuple[Path, Path]:
    """Bare upstream on main + a fresh working clone (seed pushed)."""
    upstream = tmp_path / f"{tag}.git"
    git(["init", "--bare", "-b", DEFAULT_BRANCH, str(upstream)], tmp_path)
    seed = tmp_path / f"{tag}_seed"
    git(["clone", str(upstream), str(seed)], tmp_path)
    (seed / "r.md").write_text(f"# {tag}\n", encoding="utf-8")
    commit_all(seed, "init")
    git(["push", "origin", DEFAULT_BRANCH], seed)
    work = tmp_path / f"{tag}_work"
    git(["clone", str(upstream), str(work)], tmp_path)
    return seed, work


def _empty_clone(tmp_path: Path) -> Path:
    upstream = tmp_path / "empty.git"
    work = tmp_path / "work"
    git(["init", "--bare", "-b", DEFAULT_BRANCH, str(upstream)], tmp_path)
    git(["-c", "init.defaultBranch=main", "clone", str(upstream), str(work)], tmp_path)
    return work


def _populate_origin(tmp_path: Path) -> str:
    seed = tmp_path / "seed"
    git(["init", "-b", DEFAULT_BRANCH, str(seed)], tmp_path)
    (seed / "first.txt").write_text("first\n", encoding="utf-8")
    commit_all(seed, "first")
    (seed / "next.txt").write_text("second\n", encoding="utf-8")
    tip = commit_all(seed, "second")
    git(["push", str(tmp_path / "empty.git"), DEFAULT_BRANCH], seed)
    return tip


@pytest.mark.parametrize("smart", [True, False])
def test_empty_clone_detects_first_push_without_checking_out(tmp_path: Path, smart: bool) -> None:
    work = _empty_clone(tmp_path)
    requests = [("alias", work, DEFAULT_BRANCH)]
    (empty,) = verify_all(requests, smart_fetch=smart)
    assert empty.state == "unborn" and not empty.cache_hit
    assert plan_sync({"work": DEFAULT_BRANCH}, tmp_path) == ([], ["work"], {})

    tip = _populate_origin(tmp_path)
    (offline,) = verify_all(requests, do_fetch=False, smart_fetch=smart)
    assert offline.state == "unborn" and not offline.fetched
    (status,) = verify_all(requests, smart_fetch=smart)
    assert status.name == "alias" and status.state == "behind"
    assert status.remote_sha == tip and status.behind == 2
    assert status.unborn and not status.head_sha and not status.on_upstream_default
    assert status.fetched and not status.cache_hit
    assert build_report([status])["ok"] == 0
    assert not (work / "first.txt").exists()
    assert find_unborn(["work"], tmp_path) == ["work"]
    assert verify_one(work, DEFAULT_BRANCH, do_fetch=False).state == "behind"
    assert plan_sync({"work": DEFAULT_BRANCH}, tmp_path) == (["work"], [], {})
    git(["pull", "--ff-only"], work)
    assert git(["rev-parse", "HEAD"], work).strip() == tip
    assert verify_one(work, DEFAULT_BRANCH, do_fetch=False).state == "on_upstream"


def test_sync_stage_pulls_newly_populated_clone_and_reports_blocked_peer(tmp_path: Path) -> None:
    """Run the actual stage in an isolated project with only file-path remotes."""
    source = Path(__file__).resolve().parents[1]
    script = tmp_path / "scripts" / "90_sync_corpus.py"
    script.parent.mkdir()
    shutil.copyfile(source / "scripts" / script.name, script)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "operator_config.yaml").write_text(
        "repos_dir: local-clones\n", encoding="utf-8"
    )
    repos = tmp_path / "local-clones"
    repos.mkdir()
    work = _empty_clone(repos)
    blocked = repos / "blocked"
    origin = repos / "empty.git"
    git(["-c", "init.defaultBranch=main", "clone", str(origin), str(blocked)], repos)
    (blocked / "local.txt").write_text("preserve me", encoding="utf-8")
    _populate_origin(repos)

    # A plain git pull with the inherited selectors would fast-forward this
    # unrelated clone. Its upstream also supplies a real local submodule.
    decoy_seed, decoy = _corpus_pair(tmp_path, "decoy")
    decoy_head = git(["rev-parse", "HEAD"], decoy).strip()
    decoy_index = (decoy / ".git/index").read_bytes()
    decoy_file = (decoy / "r.md").read_bytes()
    (decoy_seed / "r.md").write_text("new contents\n", encoding="utf-8")
    module_tip = commit_all(decoy_seed, "advance decoy origin")
    git(["push", "origin", DEFAULT_BRANCH], decoy_seed)
    seed = repos / "seed"
    git(["-c", "protocol.file.allow=always", "submodule", "add",
         str(tmp_path / "decoy.git"), "nested"], seed)
    tip = commit_all(seed, "add a submodule")
    git(["push", str(origin), DEFAULT_BRANCH], seed)
    registry = tmp_path / "output" / "data" / "repo_registry.json"
    registry.parent.mkdir(parents=True)
    registry.write_text(json.dumps({"repos": [
        {"name": repo.name, "html_url": "", "clone_url": str(origin), "default_branch": "main",
         "language": "", "description": "", "size_kb": 0, "pushed_at": "",
         "fork": False, "archived": False}
        for repo in (work, blocked)
    ]}), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        PYTHONPATH=str(source), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
        GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0",
        GIT_DIR=str(decoy / ".git"), GIT_WORK_TREE=str(decoy),
        GIT_COMMON_DIR=str(decoy / ".git"), GIT_INDEX_FILE=str(decoy / ".git/index"),
    )
    result = subprocess.run(
        [sys.executable, str(script), "--workers", "1", "--submodules"], cwd=tmp_path, env=env,
        text=True, stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
    )
    assert result.returncode == 1 and "cannot pull blocked" in result.stderr
    assert git(["rev-parse", "HEAD"], decoy).strip() == decoy_head
    assert (decoy / ".git/index").read_bytes() == decoy_index
    assert (decoy / "r.md").read_bytes() == decoy_file
    assert git(["rev-parse", "HEAD"], work).strip() == tip
    assert (work / "first.txt").read_text(encoding="utf-8") == "first\n"
    assert git(["rev-parse", "HEAD"], work / "nested").strip() == module_tip
    assert (work / "nested/r.md").read_text(encoding="utf-8") == "new contents\n"
    assert not (blocked / "first.txt").exists()
    assert (blocked / "local.txt").read_text(encoding="utf-8") == "preserve me"


@pytest.mark.parametrize("default", ["", "old-default"])
def test_empty_clone_cannot_confirm_an_unknown_default(tmp_path: Path, default: str) -> None:
    work = _empty_clone(tmp_path)
    _populate_origin(tmp_path)
    (status,) = verify_all([("work", work, default)], smart_fetch=True)
    assert status.state == "missing" and not status.cache_hit
    assert not status.fetched and not status.remote_sha
    targets, empty, blocked = plan_sync({"work": default}, tmp_path)
    assert targets == empty == []
    assert "registry" in blocked["work"]


@pytest.mark.parametrize("problem", ["dirty", "ignored", "branch", "remote", "merge", "unavailable"])
def test_first_pull_blocks_unsafe_or_unverified_clones(tmp_path: Path, problem: str) -> None:
    work = _empty_clone(tmp_path)
    _populate_origin(tmp_path)
    if problem == "dirty":
        (work / "local.txt").write_text("preserve me", encoding="utf-8")
    elif problem == "ignored":
        (work / ".git/info/exclude").write_text("first.txt\n", encoding="utf-8")
        (work / "first.txt").write_text("preserve me", encoding="utf-8")
    elif problem == "branch":
        git(["symbolic-ref", "HEAD", "refs/heads/other"], work)
    elif problem == "remote":
        git(["config", "branch.main.remote", "other"], work)
    elif problem == "merge":
        git(["config", "branch.main.merge", "refs/heads/other"], work)
    else:
        git(["remote", "set-url", "origin", str(tmp_path / "absent.git")], work)
    targets, empty, blocked = plan_sync({"work": DEFAULT_BRANCH}, tmp_path)
    assert targets == empty == [] and set(blocked) == {"work"}
    if problem == "ignored":
        assert (work / "first.txt").read_text(encoding="utf-8") == "preserve me"
    else:
        assert not (work / "first.txt").exists()
    if problem in {"dirty", "branch", "unavailable"}:
        (status,) = verify_all([("work", work, DEFAULT_BRANCH)], smart_fetch=True)
        assert status.state == {
            "dirty": "dirty", "branch": "off_default", "unavailable": "error"
        }[problem]
        assert build_report([status])["ok"] == 0


@pytest.mark.parametrize("smart", [True, False])
def test_renamed_branch_cannot_confirm_a_stale_tip(tmp_path: Path, smart: bool) -> None:
    _, work = _corpus_pair(tmp_path, "rename")
    requests = [("renamed", work, DEFAULT_BRANCH)]
    tips = load_prev_tips(build_report(verify_all(requests, do_fetch=False)))
    git(["branch", "-m", DEFAULT_BRANCH, "trunk"], tmp_path / "rename.git")
    assert git(["ls-remote", "--heads", "origin", "refs/heads/main"], work) == ""
    (status,) = verify_all(requests, smart_fetch=smart, prev_tips=tips)
    assert status.state == "missing" and status.remote_sha == ""
    assert not status.cache_hit and not status.fetched and not status.on_upstream_default
    report = build_report([status])
    assert report["ok"] == 0 and load_prev_tips(report) == {}
    # The stale tracking ref is still there. Verification never prunes it.
    assert git(["rev-parse", "origin/main"], work).strip() == tips["renamed"][1]


def test_moved_tip_then_unavailable_origin_cannot_restore_stale_success(
    tmp_path: Path, monkeypatch,
) -> None:
    seed, work = _corpus_pair(tmp_path, "vanishing")
    requests = [("work", work, DEFAULT_BRANCH)]
    tips = load_prev_tips(build_report(verify_all(requests, do_fetch=False)))
    (seed / "new.txt").write_text("new tip\n", encoding="utf-8")
    commit_all(seed, "advance upstream")
    git(["push", "origin", DEFAULT_BRANCH], seed)

    # Serve the real advertisement, then take the local origin offline before fetch.
    real_git = shutil.which("git")
    assert real_git is not None
    origin = tmp_path / "vanishing.git"
    offline = tmp_path / "offline.git"
    executable = tmp_path / "bin" / "git"
    executable.parent.mkdir()
    executable.write_text(
        "#!/bin/sh\n"
        f'{shlex.quote(real_git)} "$@" || exit $?\n'
        'case " $* " in *" ls-remote "*) '
        f'{shlex.join(["mv", str(origin), str(offline)])} ;; esac\n',
        encoding="utf-8",
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(executable.parent) + os.pathsep + os.environ["PATH"])
    (status,) = verify_all(requests, smart_fetch=True, prev_tips=tips)
    assert offline.is_dir()
    assert status.state == "error" and not status.cache_hit
    report = build_report([status])
    assert report["ok"] == 0 and "changed origin/main" in report["repos"][0]["error"]
    assert git(["rev-parse", "origin/main"], work).strip() == tips["work"][1]


def test_unavailable_probe_does_not_confirm_a_cache_hit(tmp_path: Path) -> None:
    _, work = _corpus_pair(tmp_path, "unavailable")
    requests = [("work", work, DEFAULT_BRANCH)]
    tips = load_prev_tips(build_report(verify_all(requests, do_fetch=False)))
    git(["remote", "set-url", "origin", str(tmp_path / "absent.git")], work)
    (status,) = verify_all(requests, smart_fetch=True, prev_tips=tips)
    assert status.state == "on_upstream" and status.remote_sha == tips["work"][1]
    assert not status.cache_hit and not status.fetched


def test_load_prev_tips_filters_and_tolerates_old_shapes() -> None:
    """Only upstream-ok rows with a resolved tip are cached; old/malformed
    artifacts (missing keys, non-dict rows, empty repos) load as no cache."""
    artifact = {
        "generated_at": "2026-09-01T00:00:00Z",
        "checked": 4,
        "ok": 2,
        "repos": [
            {
                "name": "good",
                "default_branch": "main",
                "remote_sha": "abc123",
                "state": "on_upstream",
            },
            {
                "name": "behind_repo",
                "default_branch": "main",
                "remote_sha": "def456",
                "state": "behind",
            },
            {
                "name": "unborn_repo",
                "default_branch": "main",
                "remote_sha": "",
                "state": "unborn",
            },
            "not-a-dict",
            {"name": "no_sha", "default_branch": "main", "state": "on_upstream"},
        ],
    }
    assert load_prev_tips(artifact) == {"good": ("main", "abc123")}
    assert load_prev_tips(None) == {}
    assert load_prev_tips({}) == {}
    assert load_prev_tips({"repos": []}) == {}
    assert load_prev_tips({"repos": "junk"}) == {}


def test_prev_tips_cache_hits_and_moved_tip_reverify(tmp_path) -> None:
    """Incremental verify: unchanged tips are cache hits with no fetch; a tip
    that moved since the previous artifact is always fully re-verified."""
    stable_seed, stable = _corpus_pair(tmp_path, "stable")
    drift_seed, drifted = _corpus_pair(tmp_path, "drift")
    requests = [
        ("drifted", drifted, DEFAULT_BRANCH),
        ("stable", stable, DEFAULT_BRANCH),
    ]

    first = verify_all(requests, smart_fetch=True)
    tips = load_prev_tips(build_report(first))
    assert tips == {
        "drifted": (DEFAULT_BRANCH, git(["rev-parse", "HEAD"], drifted).strip()),
        "stable": (DEFAULT_BRANCH, git(["rev-parse", "HEAD"], stable).strip()),
    }

    second = {s.name: s for s in verify_all(requests, smart_fetch=True, prev_tips=tips)}
    assert second["stable"].cache_hit is True
    assert second["stable"].fetched is False
    assert second["stable"].state == "on_upstream"
    assert second["drifted"].cache_hit is True
    assert second["drifted"].state == "on_upstream"

    # Mutation: upstream of `drifted` moves AND the clone observes it (the
    # stage-90 sync shape: fetch updates the cached origin ref). The stale
    # prev tip must not serve a cache hit.
    (drift_seed / "new.txt").write_text("upstream moves\n", encoding="utf-8")
    commit_all(drift_seed, "upstream moves")
    git(["push", "origin", DEFAULT_BRANCH], drift_seed)
    git(["fetch", "origin", "--quiet"], drifted)

    third = {s.name: s for s in verify_all(requests, smart_fetch=True, prev_tips=tips)}
    assert third["drifted"].cache_hit is False
    assert third["drifted"].fetched is True
    assert third["drifted"].state == "behind"
    assert third["drifted"].behind == 1
    assert third["stable"].cache_hit is True


def test_prev_tips_branch_or_sha_mismatch_defeats_cache(tmp_path) -> None:
    """A cached entry for a different default branch, or a tip sha that no
    longer matches the locally observed origin ref, never serves a hit."""
    _seed, work = _corpus_pair(tmp_path, "br")
    requests = [("work", work, DEFAULT_BRANCH)]
    wrong_branch = {"work": ("master", git(["rev-parse", "HEAD"], work).strip())}
    wrong_sha = {"work": (DEFAULT_BRANCH, "0" * 40)}
    for tips in (wrong_branch, wrong_sha, {}):
        (status,) = verify_all(requests, smart_fetch=True, prev_tips=tips)
        assert status.cache_hit is False
        assert status.state == "on_upstream"


def test_prev_tips_candidate_is_still_probed_for_remote_drift(tmp_path) -> None:
    """Equality with the previous artifact's remote_sha is not proof the
    remote is unchanged: advancing the upstream without a local fetch must
    still be detected through the lightweight ``ls-remote`` probe."""
    drift_seed, drifted = _corpus_pair(tmp_path, "drift_probe")
    stable_seed, stable = _corpus_pair(tmp_path, "stable_probe")
    requests = [
        ("drifted", drifted, DEFAULT_BRANCH),
        ("stable", stable, DEFAULT_BRANCH),
    ]

    first = verify_all(requests, smart_fetch=True)
    tips = load_prev_tips(build_report(first))
    assert set(tips) == {"drifted", "stable"}

    # Advance the upstream, but do NOT fetch into the working clone.
    (drift_seed / "new.txt").write_text("upstream moves\n", encoding="utf-8")
    commit_all(drift_seed, "upstream moves")
    git(["push", "origin", DEFAULT_BRANCH], drift_seed)

    second = {s.name: s for s in verify_all(requests, smart_fetch=True, prev_tips=tips)}
    assert second["drifted"].state == "behind"
    assert second["drifted"].cache_hit is False
    assert second["drifted"].fetched is True
    assert second["drifted"].behind == 1
    assert second["stable"].state == "on_upstream"
    assert second["stable"].cache_hit is True
    assert second["stable"].fetched is False

    # A second consecutive run over an unchanged upstream remains a cache hit
    # (the probe is cheap; no fetch happens).
    tips2 = load_prev_tips(build_report(list(second.values())))
    third = {s.name: s for s in verify_all(requests, smart_fetch=True, prev_tips=tips2)}
    assert third["stable"].cache_hit is True
    assert third["stable"].fetched is False
    assert third["stable"].state == "on_upstream"


def test_upstream_status_row_backward_compat() -> None:
    """Old artifact rows (pre-cache_hit) reconstruct via from_dict with the
    default False; new rows round-trip the flag through to_dict."""
    old_row = {
        "name": "legacy",
        "default_branch": "main",
        "checked_out_branch": "main",
        "head_sha": "a" * 40,
        "remote_sha": "b" * 40,
        "on_upstream_default": True,
        "ahead": 0,
        "behind": 0,
        "dirty": False,
        "detached": False,
        "unborn": False,
        "state": "on_upstream",
    }
    status = from_dict(UpstreamStatus, old_row)
    assert status.cache_hit is False
    assert status.fetched is False
    status = replace(status, cache_hit=True)
    assert to_dict(status)["cache_hit"] is True


@pytest.mark.parametrize("selector", ["repository", "index", "objects", "config", "global-config"])
def test_fixture_git_ignores_inherited_selectors(tmp_path: Path, selector: str) -> None:
    """Fixture Git cannot borrow the caller's repository, storage, or config."""
    work, decoy = tmp_path / "work", tmp_path / "decoy"
    git(["init", "-b", DEFAULT_BRANCH, str(work)], tmp_path)
    git(["init", "-b", DEFAULT_BRANCH, str(decoy)], tmp_path)
    env = os.environ.copy()
    args = ["rev-parse", "--show-toplevel"]
    expected = work
    if selector == "repository":
        env.update(GIT_DIR=str(decoy / ".git"), GIT_WORK_TREE=str(decoy))
    elif selector == "index":
        env["GIT_INDEX_FILE"] = str(decoy / "alternate-index")
        args = ["rev-parse", "--path-format=absolute", "--git-path", "index"]
        expected = work / ".git/index"
    elif selector == "objects":
        env["GIT_OBJECT_DIRECTORY"] = str(decoy / ".git/objects")
        args = ["rev-parse", "--path-format=absolute", "--git-path", "objects"]
        expected = work / ".git/objects"
    elif selector == "config":
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="git01.marker", GIT_CONFIG_VALUE_0="caller")
        args = ["config", "--list"]
    else:
        config = tmp_path / "caller.gitconfig"
        config.write_text("[git01]\n\tmarker = caller\n", encoding="utf-8")
        args = ["config", "--list"]
        env["GIT_CONFIG_GLOBAL"] = str(config)
    child = subprocess.run(
        [sys.executable, "-B", "-c", """
import json
from pathlib import Path
import sys
source, work, args = sys.argv[1:]
scope = {"__name__": "fixture_git_probe", "__file__": source}
exec(compile(Path(source).read_bytes(), source, "exec"), scope)
print(scope["git"](json.loads(args), Path(work)).strip())
""", str(Path(__file__).resolve()), str(work), json.dumps(args)],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert child.returncode == 0, child.stderr
    if selector in {"config", "global-config"}:
        assert "git01.marker=caller" not in child.stdout.splitlines()
    else:
        assert Path(child.stdout.strip()).resolve() == expected.resolve()
