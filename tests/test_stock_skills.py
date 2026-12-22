"""Exercise the offline installer in disposable projects. Never apply to this checkout."""

import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/create_stock_skills.py"
SKILLS = Path(".agents/skills")
NAMES = {
    f"jp-stock-{key}" for key in ("data", "screen", "backtest", "execution", "paper", "report")
}


def run_cli(project, *options, code=0):
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", SCRIPT, "--project", project, *options],
        capture_output=True,
        encoding="utf-8",
        timeout=15,
    )
    assert result.returncode == code, (result.stdout, result.stderr)
    return result.stdout


def snapshot(project):
    return {
        p.relative_to(project): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in project.rglob("*")
        if p.is_file()
    }


def test_repository_matches_installer():
    run_cli(ROOT, "--check")


def test_preview_check_and_show_are_read_only(tmp_path):
    run_cli(tmp_path)
    run_cli(tmp_path, "--check", code=1)
    shown = run_cli(tmp_path, "--show")
    assert all(f"name: {name}\n" in shown for name in NAMES)
    assert not list(tmp_path.iterdir())


def test_apply_packages_and_repeat_without_writes(tmp_path):
    unrelated = tmp_path / SKILLS / "other" / "SKILL.md"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_bytes(b"unrelated")
    run_cli(tmp_path, "--apply")
    first = snapshot(tmp_path)
    expected = {
        SKILLS / name / file for name in NAMES for file in ("SKILL.md", "agents/openai.yaml")
    }
    assert set(first) == expected | {unrelated.relative_to(tmp_path)}
    assert unrelated.read_bytes() == b"unrelated"
    for name in NAMES:
        folder = tmp_path / SKILLS / name
        md = (folder / "SKILL.md").read_text(encoding="utf-8")
        assert md.startswith(f"---\nname: {name}\n")
        ui = (folder / "agents/openai.yaml").read_text(encoding="utf-8")
        fields = dict(line.strip().split(": ", 1) for line in ui.splitlines()[1:])
        assert json.loads(fields["default_prompt"]).startswith(f"${name} ")
        assert 25 <= len(json.loads(fields["short_description"])) <= 64
    run_cli(tmp_path, "--check")
    run_cli(tmp_path, "--apply")
    assert snapshot(tmp_path) == first


def test_keep_identical_crlf_package_and_add_missing_ones(tmp_path):
    dest = tmp_path / SKILLS / "jp-stock-report"
    shutil.copytree(ROOT / SKILLS / dest.name, dest)
    file = dest / "SKILL.md"
    file.write_bytes(file.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    before = snapshot(dest)
    run_cli(tmp_path, "--apply")
    run_cli(tmp_path, "--check")
    assert snapshot(dest) == before


@pytest.mark.parametrize("change", ["modified", "missing", "extra", "extra_ui"])
def test_conflict_aborts_entire_batch(tmp_path, change):
    dest = tmp_path / SKILLS / "jp-stock-report"
    shutil.copytree(ROOT / SKILLS / dest.name, dest)
    if change == "modified":
        (dest / "SKILL.md").write_bytes(b"edited")
    elif change == "missing":
        (dest / "agents/openai.yaml").unlink()
    else:
        folder = dest / "agents" if change == "extra_ui" else dest
        (folder / "other.txt").write_bytes(b"extra")
    before = snapshot(tmp_path)
    run_cli(tmp_path, "--apply", code=2)
    run_cli(tmp_path, "--check", code=2)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("name", ["OneDrive", "onedrive - Example", "custom"])
def test_reject_sync_roots(tmp_path, monkeypatch, name):
    project = tmp_path / name / "project"
    project.mkdir(parents=True)
    if name == "custom":
        monkeypatch.setenv("OneDriveCommercial", str(project.parent))
    run_cli(project, "--apply", code=2)
    assert not (project / ".agents").exists()


@pytest.mark.parametrize("location", ["share", "sync", "custom"])
def test_reject_location_before_filesystem_lookup(tmp_path, monkeypatch, location):
    local_project = runpy.run_path(str(SCRIPT))["local_project"]
    project = {
        "share": Path("//example.invalid/share/project"),
        "sync": tmp_path / "OneDrive" / "project",
        "custom": tmp_path / "custom" / "project",
    }[location]
    monkeypatch.setenv("OneDriveConsumer", str(tmp_path / "custom"))

    def unexpected_lookup(path):
        pytest.fail(f"Unexpected filesystem lookup: {path}")

    with monkeypatch.context() as guard:
        guard.setattr(Path, "lstat", unexpected_lookup)
        with pytest.raises(ValueError, match="ローカル"):
            local_project(project)


@pytest.mark.parametrize("ancestor", [True, False])
def test_reject_linked_ancestor_or_skill_root(tmp_path, ancestor):
    target = tmp_path / "target"
    (target / "project").mkdir(parents=True)
    link = tmp_path / ("linked" if ancestor else ".agents")
    if os.name == "nt":
        # A directory junction works without Windows developer mode.
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
    project = link / "project" if ancestor else tmp_path
    run_cli(project, "--apply", code=2)
    assert not list((target / "project").iterdir())
    assert not (target / "skills").exists()
