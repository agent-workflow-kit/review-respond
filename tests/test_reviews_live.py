"""The real forgectl `reviews` (``live``: never run in CI; needs forgectl 0.57.0 or newer).

Not run for the commit that added it. ``REVIEW_RESPOND_LIVE_REVIEWS_PR`` names a PR of a throwaway
repository you own (``host/owner/repo#N``) that has at least one submitted review; set it and run
``pytest -m live tests/test_reviews_live.py``. The tests only read, and skip without the variable
or without a real forgectl on the PATH (the world's fake forgectl never counts).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

from tests.harness import guard, schemas
from tests.harness.plugin import World

pytestmark = pytest.mark.live
ENV_PR = "REVIEW_RESPOND_LIVE_REVIEWS_PR"
# Read at import: the world fixture scrubs REVIEW_RESPOND_* from the environment of each test.
LIVE_PR = os.environ.get(ENV_PR)


def real_forgectl(world: World) -> tuple[str, dict[str, str]]:
    """The real forgectl and an environment without the fakes' directory, or a skip."""
    fake = str(world.fakes.bin_dir)
    kept = [p for p in world.env["PATH"].split(":") if p and p != fake]
    path = ":".join(kept)
    found = shutil.which("forgectl", path=path)
    if found is None:
        pytest.skip("forgectl is not installed")
    guard.deactivate()  # live tests talk to the real tool (under the world's private HOME/XDG)
    return found, {**world.env, "PATH": path}


def test_live_the_installed_forgectl_is_at_the_pinned_version_or_newer(world: World) -> None:
    prog, env = real_forgectl(world)
    out = subprocess.run(  # noqa: S603
        [prog, "--version"], capture_output=True, text=True, timeout=30, check=True, env=env
    ).stdout
    found = tuple(int(p) for p in out.split()[-1].split("."))
    assert found >= tuple(int(p) for p in schemas.pin("forgectl")["version"].split("."))


def test_live_reviews_answer_fits_the_pinned_schema_with_minimized(world: World) -> None:
    if not LIVE_PR:
        pytest.skip(f"{ENV_PR} is not set")
    prog, env = real_forgectl(world)
    out = subprocess.run(  # noqa: S603
        [prog, "reviews", LIVE_PR, "--json"],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
        env=env,
    ).stdout
    doc = json.loads(out)
    schemas.validate("forgectl/cli/reviews.json", doc)
    assert all(isinstance(r["minimized"], bool) for r in doc["reviews"])
