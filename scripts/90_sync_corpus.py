#!/usr/bin/env python3
"""Sync every clone with its upstream: ``git pull --ff-only`` per repo.

The corpus is a mirror. Skip confirmed empty origins and admit a first
fast-forward pull once the configured upstream branch exists. Report
blocked first pulls and exit nonzero so the operator can inspect them.

    uv run python projects/ongoing/Code_Tools/dicklesworthstone_meta_operator/scripts/90_sync_corpus.py

With ``--submodules``, repos containing ``.gitmodules`` additionally run
``git submodule update --init --recursive``. Writes run artifacts like
script 50 and exits 1 when any repo failed.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from src.config import load_config  # noqa: E402
from src.git_probe import sweep_orig_head_locks  # noqa: E402
from src.orchestrator import checkout_git_runner, run_and_save, summarize  # noqa: E402
from src.upstream_check import plan_sync  # noqa: E402
from src.registry import load_registry, registry_metas  # noqa: E402

logger = logging.getLogger(__name__)


def main() -> int:
    """Pull every clone (fast-forward-only); exit 1 on any failure."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--submodules",
        action="store_true",
        help="also run `git submodule update --init --recursive` where .gitmodules exists",
    )
    parser.add_argument("--no-forks", action="store_true", help="skip fork repos")
    parser.add_argument("--workers", type=int, help="parallel repos (default: config)")
    parser.add_argument("--timeout-s", type=int, dest="timeout_s", help="per-repo timeout")
    args = parser.parse_args()

    config = load_config(REPO_ROOT)
    registry = load_registry(REPO_ROOT)
    metas = registry_metas(registry)
    names = sorted(metas)
    if args.no_forks:
        names = [n for n in names if not metas[n].fork]
    if not names:
        print("registry is empty — run scripts/10_build_registry.py first")
        return 1
    repos_dir = REPO_ROOT / config.repos_dir
    # Sweep only provably stale ORIG_HEAD.lock files (transient git-pull
    # state; leftovers after a killed pull block every subsequent pull with
    # 'cannot lock ref'). Fresh locks may belong to a live git process.
    removed, kept = sweep_orig_head_locks(repos_dir)
    for lock in removed:
        logger.warning("removed stale pull lock: %s", lock)
    for lock in kept:
        logger.warning(
            "left live pull lock in place (remove manually if no git is running): %s",
            lock,
        )
    names, unborn, blocked = plan_sync(
        {name: metas[name].default_branch for name in names}, repos_dir
    )
    if unborn:
        print(f"skipping {len(unborn)} unborn repos (empty upstream, nothing to pull): "
              + ", ".join(unborn))

    for name, reason in blocked.items():
        print(f"cannot pull {name}: {reason}", file=sys.stderr)
    failed = bool(blocked)

    def run_pass(names_: list[str], command: str, label: str) -> None:
        nonlocal failed
        if not names_:
            print(f"{label}: nothing to do")
            return
        print(f"{label}: running in {len(names_)} repos: {command}")
        run_id, artifact = run_and_save(
            names_,
            command,
            project_root=REPO_ROOT,
            repos_dir=repos_dir,
            selector_desc=label,
            workers=args.workers or config.run_workers,
            runner=checkout_git_runner(
                timeout_s=args.timeout_s or config.run_timeout_s,
                tail_bytes=config.stream_tail_bytes,
            ),
        )
        summary = summarize(artifact)
        print(
            f"{label} run {run_id}: {summary['ok']} ok / {summary['failed']} failed / "
            f"{summary['timed_out']} timed out / {summary['skipped']} skipped"
        )
        if summary["failed"] or summary["timed_out"]:
            failed = True

    run_pass(names, "git pull --ff-only", "pull")
    if args.submodules:
        with_modules = [
            name for name in names if (repos_dir / name / ".gitmodules").is_file()
        ]
        run_pass(
            with_modules, "git submodule update --init --recursive", "submodules"
        )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
