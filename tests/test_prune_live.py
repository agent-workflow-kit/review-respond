"""`prune` against the real wtctl (``live``: never run in CI; needs ``wtctl`` installed).

The real ``wtctl list --throwaways --label app=review-respond --json`` is read under the test's
private HOME and XDG (an empty wtctl state), and prune must take its answer: no warning, nothing
removed, nothing created. Creating a real throwaway needs a clone registered with wtctl (a network
fetch or an adopted local clone), so the removal of a real throwaway stays a manual step of the
release checklist: ``wtctl create --throwaway`` with the three labels, then ``prune --older-than 0
--dry-run`` and ``prune`` on a state whose round is terminal (the age rule is one day).
"""

from __future__ import annotations

import shutil
from datetime import timedelta
from pathlib import Path

import pytest

from review_respond.config import Config
from review_respond.gateway import Gateway, Wtctl
from review_respond.prune import _Prune  # pyright: ignore[reportPrivateUsage]
from review_respond.store import Store, open_state_dir, pass_lease_key
from tests.harness import guard
from tests.harness.plugin import World
from tests.test_prune import add_pr, add_round

pytestmark = pytest.mark.live


def real_path(world: World) -> str | None:
    """The PATH of the world without the fakes' directory, when it still holds a wtctl."""
    fake = str(world.fakes.bin_dir)
    kept = [p for p in world.env["PATH"].split(":") if p and p != fake]
    path = ":".join(kept)
    return path if shutil.which("wtctl", path=path) else None


def test_live_the_real_list_answer_is_read_and_nothing_is_removed(
    world: World, tmp_path: Path
) -> None:
    path = real_path(world)
    if path is None:
        pytest.skip("wtctl is not installed")
    guard.deactivate()  # live tests talk to the real tool (under the world's private HOME/XDG)
    gateway = Gateway({**world.env, "PATH": path})
    store = Store.open(open_state_dir(tmp_path / "state" / "rr"), write=True, close_state=True)
    try:
        add_pr(store, state="open")
        add_round(store, "rd-aaaaaaa2", ended=1.0, number=1)
        lease = store.try_acquire(pass_lease_key(), heartbeat=None)
        assert lease is not None
        try:
            report = _Prune(
                store, Config(), timedelta(days=30), lease=lease, wtctl=Wtctl(gateway), log=None
            ).run()
        finally:
            lease.release()
        assert "throwaway_list_failed" not in report.warnings
        assert [r for r in report.results if r["object_type"] == "throwaway"] == []
    finally:
        store.close()
