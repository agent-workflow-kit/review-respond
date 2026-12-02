"""The real forgectl `reviews` (``live``: never run in CI; needs forgectl 0.57.0 or newer).

Not run for the commit that added it. ``REVIEW_RESPOND_LIVE_REVIEWS_PR`` names a PR of a throwaway
repository you own (``host/owner/repo#N``) that has at least one submitted review; set it and run
``pytest -m live tests/test_reviews_live.py``. The tests only read, and skip without the variable
or without a real forgectl on the PATH (the world's fake forgectl never counts).

V-20 to V-22 (docs/review-bodies-live.md) also use ``REVIEW_RESPOND_LIVE_HIDDEN_REVIEW_ID`` (a
review of that PR you minimized by hand), ``REVIEW_RESPOND_LIVE_REVIEW_ID`` (a ``gh:r:`` id of a
review of that PR) and, for the one test that posts a comment, ``REVIEW_RESPOND_LIVE_POST=1``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid

import pytest

from tests.harness import guard, schemas
from tests.harness.plugin import World

pytestmark = pytest.mark.live
ENV_PR = "REVIEW_RESPOND_LIVE_REVIEWS_PR"
# Read at import: the world fixture scrubs REVIEW_RESPOND_* from the environment of each test.
LIVE_PR = os.environ.get(ENV_PR)
LIVE_HIDDEN_ID = os.environ.get("REVIEW_RESPOND_LIVE_HIDDEN_REVIEW_ID")
LIVE_REVIEW_ID = os.environ.get("REVIEW_RESPOND_LIVE_REVIEW_ID")
LIVE_POST = os.environ.get("REVIEW_RESPOND_LIVE_POST") == "1"


def real_forgectl(world: World) -> tuple[str, dict[str, str]]:
    """The real forgectl and an environment without the fakes' directory, or a skip."""
    return real_tool(world, "forgectl")


def real_tool(world: World, tool: str) -> tuple[str, dict[str, str]]:
    """The real ``tool`` and an environment without the fakes' directory, or a skip."""
    fake = str(world.fakes.bin_dir)
    kept = [p for p in world.env["PATH"].split(":") if p and p != fake]
    path = ":".join(kept)
    found = shutil.which(tool, path=path)
    if found is None:
        pytest.skip(f"{tool} is not installed")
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


def test_live_v20_a_hidden_review_reports_minimized_true(world: World) -> None:
    if not (LIVE_PR and LIVE_HIDDEN_ID):
        pytest.skip(f"{ENV_PR} and REVIEW_RESPOND_LIVE_HIDDEN_REVIEW_ID are not both set")
    prog, env = real_forgectl(world)
    out = subprocess.run(  # noqa: S603
        [prog, "reviews", LIVE_PR, "--json"],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
        env=env,
    ).stdout
    reviews = {r["id"]: r for r in json.loads(out)["reviews"]}
    assert reviews[LIVE_HIDDEN_ID]["minimized"] is True


def _reply(
    world: World, *, dry_run: bool, key: str, body: str = "review-respond live check (V-21)\n"
) -> dict[str, object]:
    assert LIVE_PR and LIVE_REVIEW_ID
    prog, env = real_tool(world, "pr-comment")
    args = [prog, "--json", "--actor", "human:live-check"]
    args += ["--dry-run"] if dry_run else ["--yes"]
    args += ["reply", LIVE_PR, "--to", LIVE_REVIEW_ID, "--body-file", "-", "--dedupe-key", key]
    proc = subprocess.run(  # noqa: S603
        args, input=body, capture_output=True, text=True, timeout=120, check=True, env=env
    )
    return json.loads(proc.stdout)


def test_live_v21_a_dry_run_reply_to_a_review_id_is_not_threaded(world: World) -> None:
    if not (LIVE_PR and LIVE_REVIEW_ID):
        pytest.skip(f"{ENV_PR} and REVIEW_RESPOND_LIVE_REVIEW_ID are not both set")
    doc = _reply(world, dry_run=True, key="rr-live-v21-dry")
    schemas.validate("pr-comment/cli/reply.json", doc)
    assert doc["threaded"] is False
    assert doc["to"] == LIVE_REVIEW_ID


def test_live_v21_a_real_reply_posts_one_general_comment_and_the_key_dedupes(
    world: World,
) -> None:
    """Posts ONE comment on the throwaway PR; only with ``REVIEW_RESPOND_LIVE_POST=1``."""
    if not (LIVE_PR and LIVE_REVIEW_ID and LIVE_POST):
        pytest.skip("REVIEW_RESPOND_LIVE_POST=1 with the PR and review id is needed (it posts)")
    key = f"rr-live-v21-{uuid.uuid4().hex[:12]}"
    first = _reply(world, dry_run=False, key=key)
    schemas.validate("pr-comment/cli/reply.json", first)
    assert first["threaded"] is False
    assert first["already_posted"] is False
    assert len(first["ids"]) == 1  # type: ignore[arg-type]
    second = _reply(world, dry_run=False, key=key)
    assert second["already_posted"] is True
