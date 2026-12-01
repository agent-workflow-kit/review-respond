"""The sibling programs review-respond needs: minimum versions and the probe (interface:
Dependencies).

Every program is run through the gateway, only as ``<tool> --version``. ``validate`` reports each
one; any other command calls ``require`` and exits 12 ``tool_missing`` or ``tool_too_old``.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Final

from .config import Config
from .errors import CliError
from .gateway import Gateway, GatewayError, Result, parse_version

_ORG_URL: Final = "https://github.com/agent-workflow-kit"
_MAX_FOUND_CHARS: Final = 64  # schemas/cli/validate.json


@dataclass(frozen=True)
class Dependency:
    tool: str
    minimum: str  # as written in the Dependencies table
    install: str
    reinstall: str | None = None  # the command that upgrades it; defaults to ``install``

    @property
    def upgrade(self) -> str:
        return self.reinstall or self.install

    @property
    def floor(self) -> tuple[int, int, int]:
        parts = [int(p) for p in self.minimum.split(".")]
        parts += [0] * (3 - len(parts))
        return parts[0], parts[1], parts[2]


def _uv(tool: str, minimum: str, *, link_copy: bool = False) -> Dependency:
    """A uv tool; claude-session needs ``--link-mode=copy`` (its sandboxed kinds refuse to launch
    from a linked install)."""
    flags = " --link-mode=copy" if link_copy else ""
    source = f"git+{_ORG_URL}/{tool}"
    install = f"uv tool install{flags} {source}"
    return Dependency(tool, minimum, install, f"uv tool install --reinstall{flags} {source}")


def safe_path(path: str | None) -> str:
    """``path`` without empty and relative entries (they resolve against the working directory)."""
    return os.pathsep.join(d for d in (path or "").split(os.pathsep) if os.path.isabs(d))


# The Minimum column of docs/interface.md, in its order (the order `validate` reports).
DEPENDENCIES: Final = (
    _uv("forgectl", "0.55.2"),
    _uv("agent-spawn", "0.34.0"),
    _uv("pr-comment", "0.33.0"),
    _uv("wtctl", "0.31.0"),
    _uv("claude-session", "0.45.2", link_copy=True),
    Dependency("git", "2.34", "install git 2.34 or newer with your package manager"),
    _uv("jobsctl", "0.32.1"),
)
BY_TOOL: Final = {dep.tool: dep for dep in DEPENDENCIES}
# The "Conditional minimums" table of docs/interface.md: forgectl's `reviews` reports `minimized`
# from this release, needed only while review bodies are on for some repo (design D-36).
# TODO(#107): detect.py (`_require`) and job.py pass `reviews_on=review_bodies_on(config)` once
# check/respond read reviews.
# TODO(#109): confirm.py passes it when an open reply targets a review (D-39).
FORGECTL_REVIEWS_MINIMUM: Final = "0.57.0"


def effective(dep: Dependency, *, reviews_on: bool) -> Dependency:
    """``dep`` with the minimum that applies: forgectl's higher one while review bodies are on."""
    if dep.tool != "forgectl" or not reviews_on:
        return dep
    return replace(dep, minimum=FORGECTL_REVIEWS_MINIMUM)


def review_bodies_on(config: Config | None) -> bool:
    """True when review bodies are on for some repo: the global key is true (it covers every repo
    without an entry of its own) or any ``repos.<id>.review_bodies.enabled`` is true."""
    if config is None:
        return False
    return config.review_bodies.enabled or any(
        entry.review_bodies.enabled is True for entry in config.repos.values()
    )


# Required whatever the config says; claude-session depends on `sandbox`, jobsctl is optional.
ALWAYS_REQUIRED: Final = frozenset({"forgectl", "agent-spawn", "pr-comment", "wtctl", "git"})


@dataclass(frozen=True)
class DepStatus:
    tool: str
    required: bool
    minimum: str
    found: str | None
    ok: bool
    code: str | None  # tool_missing | tool_too_old | None
    unreadable: bool  # the version could not be read (a warning, never a failure)
    message: str  # names the install command when not ok; for display only


def _versions(gateway: Gateway) -> dict[str, Callable[[], Result]]:
    return {
        "forgectl": gateway.forgectl.version,
        "agent-spawn": gateway.agent_spawn.version,
        "pr-comment": gateway.pr_comment.version,
        "wtctl": gateway.wtctl.version,
        "claude-session": gateway.claude_session.version,
        "git": gateway.git.version,
        "jobsctl": gateway.jobsctl.version,
    }


def probe(gateway: Gateway, dep: Dependency, *, required: bool) -> DepStatus:
    """Run ``<tool> --version`` and compare it with the minimum.

    A program that cannot be started, exits non-zero or times out counts as missing. One that
    prints no readable version, or ``0.0.0`` (a package that hard-codes its version), is
    "unreadable": it passes with a warning. An optional program that is absent passes.
    """
    # Resolve first: an absent program is "missing" without trying to start it.
    if shutil.which(dep.tool, path=safe_path(gateway.env.get("PATH"))) is None:
        return _absent(dep, required)
    try:
        result = _versions(gateway)[dep.tool]()
    except GatewayError:
        return _absent(dep, required, on_path=True)
    if result.overflow:  # a hostile or broken program flooded its output: unreadable, not missing
        return DepStatus(dep.tool, required, dep.minimum, None, True, None, True, "")
    if not result.ok:
        return _absent(dep, required, on_path=True)
    triple = _read_version(result.stdout) or _read_version(result.stderr)
    if triple is None or triple == (0, 0, 0):
        found = "0.0.0" if triple == (0, 0, 0) else None
        return DepStatus(dep.tool, required, dep.minimum, found, True, None, True, "")
    found = ".".join(str(n) for n in triple)
    if len(found) > _MAX_FOUND_CHARS:
        return DepStatus(dep.tool, required, dep.minimum, None, True, None, True, "")
    if triple < dep.floor:
        message = (
            f"{dep.tool} {found} is older than the minimum {dep.minimum}; upgrade: {dep.upgrade}"
        )
        return DepStatus(
            dep.tool, required, dep.minimum, found, False, "tool_too_old", False, message
        )
    return DepStatus(dep.tool, required, dep.minimum, found, True, None, False, "")


def _read_version(text: str) -> tuple[int, int, int] | None:
    try:
        return parse_version(text)
    except ValueError:  # a many-thousand-digit number: int() refuses it
        return None


def _absent(dep: Dependency, required: bool, *, on_path: bool = False) -> DepStatus:
    """An optional program passes; one that is on the PATH but does not answer is a warning."""
    if not required:
        return DepStatus(dep.tool, required, dep.minimum, None, True, None, on_path, "")
    message = f"{dep.tool} is not installed or does not run; install it: {dep.install}"
    return DepStatus(dep.tool, required, dep.minimum, None, False, "tool_missing", False, message)


def require(gateway: Gateway, *tools: str, reviews_on: bool = False) -> None:
    """Exit 12 ``tool_missing`` or ``tool_too_old`` for the first of ``tools`` that fails.

    ``gateway`` must be built with ``validate.child_env`` (or an env whose ``PATH`` went through
    ``safe_path``): only that cleaning keeps a relative or empty PATH entry from resolving a
    program out of the current directory.
    """
    for tool in tools:
        status = probe(gateway, effective(BY_TOOL[tool], reviews_on=reviews_on), required=True)
        if status.ok:
            continue
        # a failed status always carries its code; anything else is a bug here
        raise CliError(status.code or "internal", status.message)
