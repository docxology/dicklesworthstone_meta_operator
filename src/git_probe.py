from __future__ import annotations

import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Final

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS: Final[float] = 60.0
ORIG_HEAD_LOCK_NAME: Final[str] = "ORIG_HEAD.lock"
STALE_LOCK_AGE_SECONDS: Final[float] = 600.0


def checkout_git_command(root: Path, args: list[str]) -> tuple[Path, list[str], dict[str, str]]:
    """Bind probes and sync operations to the same checkout and its own index."""
    root = Path(root).resolve()
    marker = root / ".git"
    argv = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
            f"--git-dir={marker}", f"--work-tree={root}", *args]
    # Keep the caller's transport limits, including for recursive submodules.
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("GIT_") or key in {"GIT_ALLOW_PROTOCOL", "GIT_PROTOCOL_FROM_USER"}
    }
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    return root, argv, env


def run_git(root: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    """Probe an explicit checkout; timeout is an unsuccessful exit-124 result."""
    root, argv, env = checkout_git_command(root, args)
    marker = root / ".git"
    if not marker.is_dir() and not marker.is_file():
        return subprocess.CompletedProcess(argv, 1, "", "target has no .git marker")
    try:
        return subprocess.run(argv, cwd=root, env=env, capture_output=True, text=True, check=False, timeout=DEFAULT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", "git probe timed out")


def _remove_lock(lock: Path) -> bool:
    """Unlink ``lock``; a lock that vanished first counts as handled."""
    try:
        lock.unlink()
    except FileNotFoundError:
        return False
    return True


def sweep_orig_head_locks(
    repos_dir: Path,
    *,
    min_age_s: float = STALE_LOCK_AGE_SECONDS,
    now: float | None = None,
) -> tuple[list[Path], list[Path]]:
    """Remove provably stale ``.git/ORIG_HEAD.lock`` files under ``repos_dir``.

    Only locks older than ``min_age_s`` are removed; younger locks may belong
    to a live git operation and are returned untouched. Returns
    ``(removed, kept)`` sorted by path. A lock that disappears between the
    scan and the delete is ignored rather than aborting the sweep.
    """
    reference = time.time() if now is None else now
    removed: list[Path] = []
    kept: list[Path] = []
    if not repos_dir.is_dir():
        return removed, kept
    for repo in sorted(repos_dir.iterdir()):
        git_dir = repo / ".git"
        if not git_dir.is_dir():
            continue
        lock = git_dir / ORIG_HEAD_LOCK_NAME
        try:
            age = reference - lock.stat().st_mtime
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning("cannot stat pull lock %s: %s", lock, exc)
            kept.append(lock)
            continue
        if age < min_age_s:
            kept.append(lock)
            continue
        try:
            if _remove_lock(lock):
                removed.append(lock)
        except OSError as exc:
            logger.warning("cannot remove stale pull lock %s: %s", lock, exc)
            kept.append(lock)
    return removed, kept
