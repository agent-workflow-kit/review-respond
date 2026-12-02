"""Pure helpers of the live tests (``tests/test_reviews_live.py``), testable offline."""

from __future__ import annotations

import re
from collections.abc import Mapping

CREDENTIAL_NAMES = ("GH_TOKEN", "GITHUB_TOKEN", "GITLAB_TOKEN", "GLAB_TOKEN")
CREDENTIAL_PREFIXES = ("FORGECTL_", "PR_COMMENT_")


def credential_env(environ: Mapping[str, str]) -> dict[str, str]:
    """The host credential variables the real forgectl and pr-comment read (an allowlist)."""
    return {
        k: v
        for k, v in environ.items()
        if v and (k in CREDENTIAL_NAMES or k.startswith(CREDENTIAL_PREFIXES))
    }


def version_tuple(text: str) -> tuple[int, ...]:
    """The leading numeric parts of the last word of ``text`` (``v0.57.0-dev`` is (0, 57, 0))."""
    words = text.split()
    match = re.search(r"\d+(?:\.\d+)*", words[-1]) if words else None
    if match is None:
        raise ValueError(f"no version in {text!r}")
    return tuple(int(p) for p in match.group(0).split("."))
