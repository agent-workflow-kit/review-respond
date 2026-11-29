"""The environment of a child process that runs review-respond (``python -m review_respond``).

The audit-hook guard (``guard.py``) only sees the test process itself, so a child must not be able
to reach a real ``crontab`` at all: ``validate`` runs ``crontab -l``. The child PATH therefore holds
one scratch directory with a stub ``crontab`` and nothing else (no ``/usr/bin``, no ``/bin``).
"""

from __future__ import annotations

import os
from pathlib import Path

STUB_MARK = "# review-respond test stub: never a real crontab"
_STUB = f"#!/bin/sh\n{STUB_MARK}\necho 'crontab: no crontab for test' >&2\nexit 1\n"


def child_path(root: Path) -> str:
    """A PATH for a child process: only a scratch directory holding the stub ``crontab``."""
    bin_dir = root / "child-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / "crontab"
    stub.write_text(_STUB)
    stub.chmod(0o755)
    return str(bin_dir)


def real_crontabs(path: str) -> list[str]:
    """The ``crontab`` executables reachable through ``path`` that are not the stub of this module
    (a stub is a regular file, not a link, that carries ``STUB_MARK``)."""
    found: list[str] = []
    for entry in path.split(os.pathsep):
        candidate = Path(entry or ".") / "crontab"
        if not (candidate.is_file() and os.access(candidate, os.X_OK)):
            continue
        if candidate.is_symlink() or not _is_stub(candidate):
            found.append(str(candidate.resolve()))
    return found


def _is_stub(path: Path) -> bool:
    try:
        return STUB_MARK in path.read_text()
    except (OSError, UnicodeDecodeError):
        return False
