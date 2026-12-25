"""Smoke tests for scripts/: preflight subprocess run + compile checks.

Scripts delegate everything to tested ``src/`` modules; these checks prove the
wiring (paths, argparse, exit codes) works as invoked from a real shell.
"""

from __future__ import annotations

import json
import py_compile
import re
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = sorted((PROJECT_ROOT / "scripts").glob("*.py"))


def test_all_scripts_compile(tmp_path: Path):
    assert len(SCRIPTS) == 11
    for script in SCRIPTS:
        py_compile.compile(str(script), cfile=str(tmp_path / (script.name + ".pyc")), doraise=True)


def test_preflight_offline_succeeds():
    """Real subprocess: --offline skips gh auth; toolchain checks still run."""
    proc = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "scripts" / "00_preflight.py"), "--offline"],
        capture_output=True,
        text=True,
        cwd=str(PROJECT_ROOT),
    )
    assert proc.returncode == 0, proc.stderr
    assert "preflight OK" in proc.stdout


def _preflight_fixture(tmp_path: Path, config_text: str) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    for directory in ("src", "scripts"):
        shutil.copytree(
            PROJECT_ROOT / directory,
            project / directory,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    (project / "data").mkdir()
    (project / "data" / "operator_config.yaml").write_text(config_text, encoding="utf-8")
    return project


def test_preflight_probes_configured_repos_dir(tmp_path: Path):
    project = _preflight_fixture(tmp_path, "repos_dir: alt_fleet\n")
    proc = subprocess.run(
        [sys.executable, str(project / "scripts" / "00_preflight.py"), "--offline"],
        capture_output=True,
        text=True,
        cwd=str(project),
    )
    assert proc.returncode == 0, proc.stderr
    assert (project / "alt_fleet").is_dir()
    assert not (project / "repos").exists()
    assert "alt_fleet/" in proc.stdout


def test_preflight_invalid_config_fails(tmp_path: Path):
    project = _preflight_fixture(tmp_path, "repos_dir: /absolute/path\n")
    proc = subprocess.run(
        [sys.executable, str(project / "scripts" / "00_preflight.py"), "--offline"],
        capture_output=True,
        text=True,
        cwd=str(project),
    )
    assert proc.returncode == 1
    assert "invalid operator config" in proc.stderr
    assert not (project / "repos").exists()


def test_generate_figures_as_of_is_byte_deterministic(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    for directory in ("src", "scripts"):
        shutil.copytree(
            PROJECT_ROOT / directory,
            project / directory,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    data = project / "output" / "data"
    data.mkdir(parents=True)
    for name in ("repo_registry.json", "upstream_status.json", "inventory.json"):
        shutil.copy2(PROJECT_ROOT / "output" / "data" / name, data / name)
    outputs = []
    for label in ("one", "two"):
        out = project / "figures" / label
        proc = subprocess.run(
            [
                sys.executable,
                str(project / "scripts" / "65_generate_figures.py"),
                "--out-dir",
                str(out),
                "--as-of",
                "2026-09-04T00:00:00+00:00",
            ],
            capture_output=True,
            text=True,
            cwd=str(project),
        )
        assert proc.returncode == 0, proc.stderr
        outputs.append(out)
    first = (outputs[0] / "fig_staleness.png").read_bytes()
    second = (outputs[1] / "fig_staleness.png").read_bytes()
    assert first == second


def test_generate_figures_naive_as_of_fails(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    for directory in ("src", "scripts"):
        shutil.copytree(
            PROJECT_ROOT / directory,
            project / directory,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    data = project / "output" / "data"
    data.mkdir(parents=True)
    for name in ("repo_registry.json", "upstream_status.json", "inventory.json"):
        shutil.copy2(PROJECT_ROOT / "output" / "data" / name, data / name)
    proc = subprocess.run(
        [
            sys.executable,
            str(project / "scripts" / "65_generate_figures.py"),
            "--out-dir",
            str(project / "figures"),
            "--as-of",
            "2026-09-04T00:00:00",
        ],
        capture_output=True,
        text=True,
        cwd=str(project),
    )
    assert proc.returncode == 1
    assert "timezone" in proc.stderr


def test_orchestrate_help_exit_zero():
    proc = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "scripts" / "50_orchestrate.py"), "--help"],
        capture_output=True,
        text=True,
        cwd=str(PROJECT_ROOT),
    )
    assert proc.returncode == 0
    assert "--auto" in proc.stdout
    assert "cma-analyze" in proc.stdout


def test_health_gate_help_exit_zero():
    proc = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "scripts" / "70_health_gate.py"), "--help"],
        capture_output=True,
        text=True,
        cwd=str(PROJECT_ROOT),
    )
    assert proc.returncode == 0
    assert "--from-github" in proc.stdout


def test_health_gate_script_runs_against_real_tree(tmp_path: Path):
    """Gate runs end-to-end (exit 0 GO / 1 NO-GO) and always prints a verdict."""
    fixture = tmp_path / "project"
    fixture.mkdir()
    for directory in ("src", "scripts", "data", "output/data"):
        source = PROJECT_ROOT / directory
        if source.exists():
            shutil.copytree(source, fixture / directory, ignore=shutil.ignore_patterns("__pycache__", "runs", "cma"))
    proc = subprocess.run(
        [sys.executable, str(fixture / "scripts" / "70_health_gate.py")],
        capture_output=True,
        text=True,
        cwd=str(fixture),
    )
    assert proc.returncode in (0, 1)
    assert "HEALTH GATE:" in proc.stdout
    for line in proc.stdout.splitlines():
        if line.startswith("  ["):
            assert ("[PASS]" in line) ^ ("[FAIL]" in line)


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _stage50_fixture(tmp_path: Path) -> Path:
    """Project fixture with one fork and one non-fork repo."""
    project = tmp_path / "project"
    project.mkdir()
    for directory in ("src", "scripts", "data"):
        shutil.copytree(
            PROJECT_ROOT / directory,
            project / directory,
            ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"),
        )
    repos = project / "repos"
    for name in ("alpha", "beta"):
        subprocess.run(["git", "init", "-q", str(repos / name)], check=True)
    data = project / "output" / "data"
    repo_metas = []
    profiles = []
    for name, fork in (("alpha", False), ("beta", True)):
        repo_metas.append(
            {
                "name": name,
                "html_url": f"https://github.com/Dicklesworthstone/{name}",
                "clone_url": f"https://github.com/Dicklesworthstone/{name}.git",
                "default_branch": "main",
                "language": "Python",
                "description": f"demo {name}",
                "size_kb": 10,
                "pushed_at": "2026-08-01T00:00:00Z",
                "fork": fork,
                "archived": False,
                "topics": [],
            }
        )
        profiles.append(
            {
                "name": name,
                "primary_language": "Python",
                "languages": {".py": 1},
                "total_loc": 1,
                "file_count": 1,
                "readme_title": "",
                "readme_summary": "",
                "manifests": {},
                "entry_points": [],
                "has_tests": False,
                "test_cmd": None,
                "auto_cmds": {},
                "last_commit_sha": "",
                "last_commit_date": "",
                "last_commit_message": "",
            }
        )
    _write_json(
        data / "repo_registry.json",
        {
            "generated_at": "2026-08-02T00:00:00Z",
            "github_user": "Dicklesworthstone",
            "include_forks": True,
            "repos": repo_metas,
        },
    )
    _write_json(
        data / "inventory.json",
        {"generated_at": "2026-08-02T00:00:00Z", "repos": profiles, "missing": []},
    )
    return project


def _run_stage50(project: Path, *extra: str) -> list[str]:
    proc = subprocess.run(
        [
            sys.executable,
            str(project / "scripts" / "50_orchestrate.py"),
            "--command",
            "git rev-parse --git-dir",
            "--set",
            "alpha",
            "beta",
            "--workers",
            "1",
            *extra,
        ],
        capture_output=True,
        text=True,
        cwd=str(project),
    )
    assert proc.returncode == 0, proc.stderr
    match = re.search(r"run (\S+):", proc.stdout)
    assert match is not None, proc.stdout
    run_id = match.group(1)
    artifact = json.loads(
        (project / "output" / "data" / "runs" / run_id / "results.json").read_text(
            encoding="utf-8"
        )
    )
    return sorted(row["name"] for row in artifact["repos"])


def test_orchestrate_no_forks_excludes_forks(tmp_path: Path):
    project = _stage50_fixture(tmp_path)
    assert _run_stage50(project) == ["alpha", "beta"]
    assert _run_stage50(project, "--no-forks") == ["alpha"]
