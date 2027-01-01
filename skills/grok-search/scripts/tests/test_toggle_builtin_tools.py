"""Security and compatibility checks for the project settings toggle."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))

from groksearch.commands import cmd_toggle_builtin_tools  # noqa: E402


def _arguments(root: Path, action: str) -> SimpleNamespace:
    return SimpleNamespace(root=str(root), action=action)


@pytest.mark.asyncio
async def test_toggle_preserves_unrelated_settings(tmp_path):
    project = tmp_path / "project"
    settings_path = project / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps(
            {
                "permissions": {"deny": ["Bash"], "allow": ["Read"]},
                "projectSetting": {"kept": True},
            }
        ),
        encoding="utf-8",
    )

    await cmd_toggle_builtin_tools(_arguments(project, "on"))

    disabled = json.loads(settings_path.read_text(encoding="utf-8"))
    assert disabled["permissions"]["deny"] == ["Bash", "WebFetch", "WebSearch"]
    assert disabled["permissions"]["allow"] == ["Read"]
    assert disabled["projectSetting"] == {"kept": True}

    await cmd_toggle_builtin_tools(_arguments(project, "off"))

    enabled = json.loads(settings_path.read_text(encoding="utf-8"))
    assert enabled["permissions"]["deny"] == ["Bash"]
    assert enabled["permissions"]["allow"] == ["Read"]
    assert enabled["projectSetting"] == {"kept": True}


@pytest.mark.asyncio
async def test_status_does_not_create_settings(tmp_path):
    project = tmp_path / "project"
    project.mkdir()

    await cmd_toggle_builtin_tools(_arguments(project, "status"))

    assert not (project / ".claude").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink boundary")
@pytest.mark.parametrize("linked_component", ["directory", "file"])
@pytest.mark.asyncio
async def test_toggle_refuses_settings_symlinks(tmp_path, linked_component):
    project = tmp_path / "project"
    outside = tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    outside_settings = outside / "settings.json"
    outside_settings.write_text('{"permissions":{"deny":["Bash"]}}', encoding="utf-8")
    original = outside_settings.read_bytes()

    if linked_component == "directory":
        (project / ".claude").symlink_to(outside, target_is_directory=True)
    else:
        (project / ".claude").mkdir()
        (project / ".claude" / "settings.json").symlink_to(outside_settings)

    with pytest.raises(SystemExit) as stopped:
        await cmd_toggle_builtin_tools(_arguments(project, "on"))

    assert stopped.value.code == 1
    assert outside_settings.read_bytes() == original


@pytest.mark.skipif(os.name != "posix", reason="descriptor-relative POSIX publication")
@pytest.mark.asyncio
async def test_atomic_publish_replaces_raced_symlink(tmp_path, monkeypatch):
    from groksearch import secure_settings

    project = tmp_path / "project"
    settings_path = project / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text('{"permissions":{"deny":[]}}', encoding="utf-8")
    outside = tmp_path / "outside.json"
    outside.write_text('{"keep":"unchanged"}', encoding="utf-8")
    original = outside.read_bytes()
    real_replace = secure_settings.os.replace

    def race_before_replace(source, destination, *, src_dir_fd, dst_dir_fd):
        os.unlink(destination, dir_fd=dst_dir_fd)
        os.symlink(str(outside), destination, dir_fd=dst_dir_fd)
        real_replace(source, destination, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(secure_settings.os, "replace", race_before_replace)

    await cmd_toggle_builtin_tools(_arguments(project, "on"))

    assert outside.read_bytes() == original
    assert not settings_path.is_symlink()
    assert json.loads(settings_path.read_text(encoding="utf-8"))["permissions"]["deny"] == [
        "WebFetch",
        "WebSearch",
    ]


@pytest.mark.skipif(os.name != "nt", reason="Windows junction boundary")
@pytest.mark.asyncio
async def test_toggle_refuses_windows_settings_junction(tmp_path):
    import _winapi

    project = tmp_path / "project"
    outside = tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    outside_settings = outside / "settings.json"
    outside_settings.write_text('{"permissions":{"deny":["Bash"]}}', encoding="utf-8")
    original = outside_settings.read_bytes()
    _winapi.CreateJunction(str(outside), str(project / ".claude"))

    with pytest.raises(SystemExit) as stopped:
        await cmd_toggle_builtin_tools(_arguments(project, "on"))

    assert stopped.value.code == 1
    assert outside_settings.read_bytes() == original
