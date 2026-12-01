"""The real forgectl `reviews` (``live``: never run in CI; needs forgectl 0.57.0 or newer).

Not run for the commit that added it. ``REVIEW_RESPOND_LIVE_REVIEWS_PR`` names a PR of a throwaway
repository you own (``host/owner/repo#N``) that has at least one submitted review; set it and run
``pytest -m live tests/test_reviews_live.py``. The tests only read, and skip without the variable
or without a real forgectl on the PATH.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

from tests.harness import schemas

pytestmark = pytest.mark.live
ENV_PR = "REVIEW_RESPOND_LIVE_REVIEWS_PR"


def real_forgectl() -> str:
    path = shutil.which("forgectl")
    if path is None:
        pytest.skip("forgectl is not installed")
    return path


def test_live_the_installed_forgectl_is_at_the_pinned_version_or_newer() -> None:
    out = subprocess.run(  # noqa: S603
        [real_forgectl(), "--version"], capture_output=True, text=True, timeout=30, check=True
    ).stdout
    found = tuple(int(p) for p in out.split()[-1].split("."))
    assert found >= tuple(int(p) for p in schemas.pin("forgectl")["version"].split("."))


def test_live_reviews_answer_fits_the_pinned_schema_with_minimized() -> None:
    pr = os.environ.get(ENV_PR)
    if not pr:
        pytest.skip(f"{ENV_PR} is not set")
    out = subprocess.run(  # noqa: S603
        [real_forgectl(), "reviews", pr, "--json"],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    ).stdout
    doc = json.loads(out)
    schemas.validate("forgectl/cli/reviews.json", doc)
    assert all(isinstance(r["minimized"], bool) for r in doc["reviews"])
