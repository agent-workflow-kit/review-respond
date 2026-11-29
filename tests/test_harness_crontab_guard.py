"""The test guard never lets the real ``crontab`` run, by name, by path or through a launcher.

A past probe wrote a real user's crontab, so the arguments here are harmless even if the guard
were ever removed: ``-V`` makes no crontab program read or write anything.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from .harness import guard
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


def decoy_crontab(world: World) -> Path:
    """A directory holding an executable named crontab that is not a fake. Never executed."""
    other = world.root / "decoy"
    other.mkdir()
    (other / "crontab").write_text("#!/bin/sh\nexit 0\n")
    (other / "crontab").chmod(0o755)
    return other


def test_posix_spawn_searches_the_parents_path_too(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """posix_spawnp looks a bare name up in the parent's PATH, not in the `env` argument."""
    monkeypatch.setenv("PATH", str(decoy_crontab(world)))
    env = {"PATH": str(world.fakes.bin_dir)}  # the env argument alone resolves to the fake
    guard.check_exec("crontab", ["crontab", "-V"], env)  # exec-style: only env is searched
    with pytest.raises(GuardViolation, match="parent's PATH"):
        guard.check_exec("crontab", ["crontab", "-V"], env, parent_path=True)
    with pytest.raises(GuardViolation, match="parent's PATH"):
        guard._hook("os.posix_spawn", ("crontab", ["crontab", "-V"], env))


def test_posix_spawn_of_the_fake_found_on_both_paths_is_fine(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(world.fakes.bin_dir))
    env = {"PATH": str(world.fakes.bin_dir)}
    guard.check_exec("crontab", ["crontab", "-V"], env, parent_path=True)


@pytest.mark.parametrize(
    "launcher",
    [
        "flock", "taskset", "ionice", "chrt", "find", "sudo", "su", "script", "perl", "python3",
        "python3.12", "awk", "parallel", "xargs", "setsid", "stdbuf", "nohup",
    ],
)  # fmt: skip
def test_every_launcher_is_scanned_for_a_crontab_word(world: World, launcher: str) -> None:
    """Only the guard check runs: nothing is executed."""
    with pytest.raises(GuardViolation, match="crontab"):
        guard.check_exec(launcher, [launcher, "x", "crontab", "-V"], world.env)
    guard.check_exec(launcher, [launcher, "x", "true"], world.env)


@pytest.mark.parametrize("shell", ["sh", "bash", "dash", "zsh"])
@pytest.mark.parametrize(
    "command",
    ["x=cron; ${x}tab -V", "`echo crontab` -V", "$(echo crontab) -V", "/usr/bin/cron* -V",
     "/usr/bin/cronta? -V", "/usr/bin/[c]rontab -V"],
)  # fmt: skip
def test_a_shell_command_string_that_cannot_be_read_is_refused(
    world: World, shell: str, command: str
) -> None:
    with pytest.raises(GuardViolation, match="undecidable"):
        guard.check_exec(shell, [shell, "-c", command], world.env)
    with pytest.raises(GuardViolation, match="undecidable"):
        guard.check_exec(shell, [shell, "-lc", command], world.env)
    guard.check_exec(shell, [shell, "-c", "true"], world.env)


@pytest.mark.parametrize(
    "argv",
    [
        ["env", "bash", "-c", "c=cron; ${c}tab -l"],
        ["timeout", "5", "bash", "-c", "c=cron; ${c}tab -l"],
        ["nice", "-n", "5", "sh", "-lc", "`echo crontab` -l"],
        ["flock", "f", "sh", "-c", "$(echo crontab) -l"],
        ["nohup", "dash", "-c", "/usr/bin/cron* -l"],
        ["setsid", "zsh", "-c", "/usr/bin/[c]rontab -l"],
        ["xargs", "bash", "-c", "x=cron; ${x}tab"],
        ["sudo", "sh", "-c", "c=cron; ${c}tab -l"],
        ["su", "-c", "c=cron; ${c}tab -l"],
        ["find", ".", "-exec", "bash", "-c", "c=cron; ${c}tab", ";"],
        ["busybox", "sh", "-c", "c=cron; ${c}tab"],
        ["env", "FOO=1", "busybox", "sh", "-c", "$(echo crontab)"],
        ["python3", "-c", "import os; os.system('x')"],
        ["env", "python3.12", "-c", "import os"],
        ["timeout", "5", "perl", "-e", "system('x')"],
        ["perl", "-E", "say 1"],
        ["ruby", "-e", "system 'x'"],
        ["node", "-e", "require('x')"],
        ["nice", "awk", "-e", "BEGIN{system(1)}"],
    ],
)
def test_wrapped_shells_and_interpreters_are_scanned(world: World, argv: list[str]) -> None:
    with pytest.raises(GuardViolation, match="undecidable"):
        guard.check_exec(argv[0], argv, world.env)


@pytest.mark.parametrize(
    "argv",
    [
        ["timeout", "5", "sh", "script.sh"],
        ["env", "FOO=1", "python", "script.py"],
        ["env", "bash", "-c", "true"],
        ["nice", "python3", "-c", "script.py"],
    ],
)
def test_a_wrapped_call_without_undecidable_constructs_is_allowed(
    world: World, argv: list[str]
) -> None:
    guard.check_exec(argv[0], argv, world.env)


def test_the_runs_own_interpreter_started_directly_may_take_code(world: World) -> None:
    import sys

    guard.check_exec(sys.executable, [sys.executable, "-c", "print(1)"], world.env)
    with pytest.raises(GuardViolation, match="undecidable"):
        guard.check_exec("env", ["env", sys.executable, "-c", "print(1)"], world.env)
