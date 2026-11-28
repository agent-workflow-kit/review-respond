"""The test guard never lets the real ``crontab`` run, by name, by path or through a launcher.

A past probe wrote a real user's crontab, so the arguments here are harmless even if the guard
were ever removed: ``-V`` makes no crontab program read or write anything.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from .harness.guard import GuardViolation
from .harness.plugin import World

pytestmark = pytest.mark.provokes_guard


def test_the_real_crontab_by_absolute_path_never_runs() -> None:
    with pytest.raises(GuardViolation, match="crontab"):
        subprocess.run(["/usr/bin/crontab", "-V"], check=False)
    with pytest.raises(GuardViolation, match="crontab"):
        subprocess.run(["/usr/bin/crontab", "-V"], env={"PATH": "/usr/bin:/bin"}, check=False)


def test_the_real_crontab_by_name_never_runs(world: World) -> None:
    with pytest.raises(GuardViolation, match="crontab"):
        subprocess.run(["crontab", "-V"], env={"PATH": "/usr/bin:/bin"}, check=False)


def test_a_crontab_missing_from_the_path_is_a_violation_not_a_filenotfound() -> None:
    with pytest.raises(GuardViolation, match="crontab"):
        subprocess.run(["crontab", "-V"], env={"PATH": "/nonexistent-bin"}, check=False)


def test_env_and_sh_cannot_launch_the_real_crontab(world: World) -> None:
    for argv in (
        ["env", "crontab", "-V"],
        ["env", "/usr/bin/crontab", "-V"],
        ["env", "-i", "PATH=/usr/bin:/bin", "crontab", "-V"],
        ["sh", "-c", "crontab -V"],
        ["sh", "-c", "exec /usr/bin/crontab -V"],
        ["bash", "-c", "true; /usr/bin/crontab -V"],
        ["nice", "crontab", "-V"],
        ["timeout", "5", "crontab", "-V"],
    ):
        with pytest.raises(GuardViolation, match="crontab"):
            subprocess.run(argv, env=world.env, check=False)
    with pytest.raises(GuardViolation, match="crontab"):
        subprocess.run("crontab -V", shell=True, check=False)  # noqa: S602


def test_a_link_to_a_real_crontab_under_another_name_is_blocked(
    world: World, tmp_path: Path
) -> None:
    real = Path("/usr/bin/crontab")
    if not real.exists():
        pytest.skip("no crontab program on this machine")
    link = world.root / "innocent"
    link.symlink_to(real)
    with pytest.raises(GuardViolation, match="crontab"):
        subprocess.run([str(link), "-V"], check=False)
    inside = world.fakes.bin_dir / "tool"
    inside.symlink_to(real)  # a link inside the fakes directory does not launder it
    with pytest.raises(GuardViolation, match="crontab"):
        subprocess.run([str(inside), "-V"], check=False)


def test_the_path_resolves_crontab_to_the_fake_only(world: World) -> None:
    import shutil

    assert shutil.which("crontab", path=world.env["PATH"]) == str(world.fakes.bin_dir / "crontab")


def test_the_installed_fake_crontab_does_run(world: World) -> None:
    result = subprocess.run(
        [str(world.fakes.bin_dir / "crontab"), "-l"], capture_output=True, check=False
    )
    assert result.returncode == 1  # no crontab yet
    assert b"no crontab for" in result.stderr
