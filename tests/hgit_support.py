"""Helpers for the hardened-git tests: scratch repositories, plain git and hostile payloads.

Everything runs under the test world's private HOME and XDG directories (the isolation guard
checks every git exec). Plain git here is the *control*: a hostile fixture is only a proof when
the same payload fires without the hardened module.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from review_respond.gateway import Gateway

from .harness.plugin import World


def resolve_git() -> str:
    """The git binary under test: ``HGIT_TEST_GIT`` (to run the floor or another version), else the
    first ``git`` on the PATH of the test process. The module is skipped when there is none."""
    found = os.environ.get("HGIT_TEST_GIT") or shutil.which("git")
    if not found:
        pytest.skip("no git binary (set HGIT_TEST_GIT)", allow_module_level=True)
    return os.path.abspath(found)


GIT = resolve_git()
IDENT = ("-c", "user.name=Test User", "-c", "user.email=test@example.test")


def plain_git(
    world: World,
    args: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    check: bool = True,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Un-hardened git with the world's scrubbed environment (the control of a hostile test)."""
    child = {**world.env, **(env or {})}
    done = subprocess.run(
        [GIT, *IDENT, *args],
        cwd=cwd,
        env=child,
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL if input_text is None else None,
        input=input_text,
        check=False,
    )
    if check and done.returncode != 0:
        raise AssertionError(f"git {list(args)} failed: {done.stderr}")
    return done


def make_checkout(world: World, name: str = "co", files: Mapping[str, str] | None = None) -> Path:
    """A repository with one commit holding ``files`` (default ``a.txt``)."""
    path = world.root / name
    path.mkdir()
    plain_git(world, ["init", "-q", "-b", "main", "."], cwd=path)
    for rel, text in (files or {"a.txt": "one\n"}).items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    plain_git(world, ["add", "-A"], cwd=path)
    plain_git(world, ["commit", "-q", "-m", "base"], cwd=path)
    return path


def make_bare(world: World, name: str = "remote.git") -> Path:
    path = world.root / name
    plain_git(world, ["init", "-q", "--bare", "-b", "main", str(path)], cwd=world.root)
    return path


def append_config(checkout: Path, text: str) -> None:
    with open(checkout / ".git" / "config", "a", encoding="utf-8") as handle:
        handle.write(text)


def payload(sentinel: Path) -> str:
    """A shell command that proves it ran by creating ``sentinel``."""
    return f"touch {sentinel}"


def script(path: Path, sentinel: Path) -> Path:
    """An executable that creates ``sentinel`` (a hook, a driver, an editor)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"#!/bin/sh\ntouch {sentinel}\ncat >/dev/null 2>&1 </dev/null || true\nexit 0\n"
    )
    path.chmod(0o755)
    return path


def hostile_gateway(world: World, extra: Mapping[str, str]) -> Gateway:
    """A gateway whose own environment is full of hostile variables (the module must ignore it)."""
    return Gateway({**world.env, **extra}, default_timeout=60.0)


def env_of_hostile_caller(world: World, sentinel: Path) -> dict[str, str]:
    """Variables a hostile or sloppy caller might have set; none may reach hardened git."""
    hook = script(world.root / "envhook", sentinel)
    return {
        "GIT_DIR": str(world.root / "nowhere"),
        "GIT_WORK_TREE": str(world.root / "nowhere"),
        "GIT_EXEC_PATH": str(world.root / "nowhere"),
        "GIT_EXTERNAL_DIFF": str(hook),
        "GIT_PAGER": str(hook),
        "PAGER": str(hook),
        "GIT_EDITOR": str(hook),
        "EDITOR": str(hook),
        "VISUAL": str(hook),
        "GIT_ASKPASS": str(hook),
        "SSH_ASKPASS": str(hook),
        "GIT_SSH": str(hook),
        "GIT_SSH_COMMAND": str(hook),
        "GIT_PROXY_COMMAND": str(hook),
        "GIT_CONFIG_PARAMETERS": f"'core.fsmonitor={hook}' 'core.hooksPath={world.root}'",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "core.fsmonitor",
        "GIT_CONFIG_VALUE_0": str(hook),
        "GIT_CONFIG_KEY_1": "core.hooksPath",
        "GIT_CONFIG_VALUE_1": str(world.root / "evilhooks"),
        "GIT_INDEX_FILE": str(world.root / "evil-index"),
        "GIT_OBJECT_DIRECTORY": str(world.root / "evil-objects"),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(world.root / "evil-objects"),
        "GIT_NAMESPACE": "evil",
        "GIT_TRACE": str(world.root / "trace.log"),
        "GIT_CEILING_DIRECTORIES": "/",
        "LD_PRELOAD": str(world.root / "evil.so"),
        "PATH": f"{world.root}/evilbin:{os.environ.get('PATH', '')}",
    }
