#!/usr/bin/env python3
"""Generate the four manuscript figures from the built artifacts.

Reads the registry, upstream status, and inventory JSON artifacts, then writes
the PNGs into ``output/figures/``. The staleness figure anchors repo ages to
``inventory.generated_at`` by default; ``--as-of`` overrides that anchor for
replay:

    python scripts/65_generate_figures.py
    python scripts/65_generate_figures.py --as-of 2026-09-03T00:00:00+00:00
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from src import jsonio, project_paths  # noqa: E402
from src.figures import build_all_figures  # noqa: E402


def main() -> int:
    """Render all figures; exit 1 when a required upstream artifact is missing."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path)
    parser.add_argument(
        "--as-of",
        type=datetime.fromisoformat,
        help="timezone-aware ISO timestamp for the staleness age anchor "
        "(default: inventory.generated_at)",
    )
    args = parser.parse_args()
    ddir = project_paths.data_dir(REPO_ROOT)
    try:
        registry = jsonio.read_json(ddir / project_paths.REPO_REGISTRY)
        upstream = jsonio.read_json(ddir / project_paths.UPSTREAM_STATUS)
        inventory = jsonio.read_json(ddir / project_paths.INVENTORY)
    except FileNotFoundError as exc:
        sys.stderr.write(f"{exc}\nfix: run scripts/30_verify_upstream.py and scripts/40_inventory.py first\n")
        return 1
    try:
        written = build_all_figures(
            registry,
            upstream,
            inventory,
            args.out_dir or project_paths.figures_dir(REPO_ROOT),
            now=args.as_of,
        )
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    for path in written:
        print(f"figure written: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
