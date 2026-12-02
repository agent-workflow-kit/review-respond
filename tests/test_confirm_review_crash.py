"""``confirm`` killed at the key points of the replies with a reply that targets a review body
(child 7.5, #109; the suite of ``tests/test_confirm_crash.py`` with its second reply aimed at a
review): the review is judged by the reviews read, the reply is posted once per dedupe key, and an
edit or a deletion while the process was dead is caught (design D-39)."""

# ruff: noqa: F811
from __future__ import annotations

from pathlib import Path

import pytest

from review_respond.gateway import Gateway
from tests.confirm_crash_support import Crashing, build
from tests.harness.plugin import World
from tests.test_check import PR7, agent_spawn, write_config  # noqa: F401  (autouse)
from tests.test_confirm import _no_cleanup, _short_wait, key_of  # noqa: F401  (autouse)
from tests.test_confirm_push_cli import cfg  # noqa: F401  (a fixture)
from tests.test_rounds_cli import C1, Harness, config, seeded, state  # noqa: F401

R1 = "gh:r:R1"
RBODY = "Please rework the API."


@pytest.fixture
def rig(world: World, gateway: Gateway, seeded: Harness, cfg: Path) -> Crashing:
    return build(world, gateway, seeded, cfg, review=(R1, RBODY))


POINTS = [
    ("after_reply_sent", 2),
    ("after_reply_stored", 1),
    ("after_reply_stored", 2),
    ("before_finish", 1),
]


@pytest.mark.parametrize(("point", "nth"), POINTS, ids=[f"{p}-{n}" for p, n in POINTS])
def test_a_kill_at_the_replies_then_a_rerun_posts_the_review_reply_once_per_key(
    rig: Crashing, point: str, nth: int
) -> None:
    rig.script()
    rig.kill_at(point, nth)
    assert rig.rec().state == "pushed"
    if point == "after_reply_sent":  # the answer of the call died with the process
        assert rig.reply_status()[R1][0] == "unknown"
    rig.script()
    again = rig.run()
    assert again.code == 0, again
    assert again.doc["state"] == "done" and again.doc["replies_posted"] == 2, again.doc
    assert rig.reply_status() == {C1: ("posted", None), R1: ("posted", None)}
    assert [r.threaded for r in rig.rec().replies] == [True, False]  # a general comment
    sent = rig.reply_calls()
    assert sent[C1] == 1
    assert sent[R1] == (2 if point == "after_reply_sent" else 1)
    assert rig.reply_keys()[R1] == [key_of(rig.rid, R1)] * sent[R1]  # one key, every call
    assert rig.pushes() == 1 and rig.ahead() == 1


@pytest.mark.parametrize("point", ["after_reply_sent", "after_reply_stored", "before_finish"])
def test_a_review_edited_while_the_process_was_dead_is_not_posted_again(
    rig: Crashing, point: str
) -> None:
    rig.script()
    rig.kill_at(point, 1 if point != "after_reply_sent" else 2)
    sent_before = rig.reply_calls().get(R1, 0)
    rig.reviews = {R1: RBODY + " (edited)"}
    rig.script()
    again = rig.run()
    assert again.code == 0, again
    status = rig.reply_status()[R1]
    if sent_before == 0:  # never sent: the edit skips it
        assert status == ("skipped", "comment_edited")
    assert rig.reply_calls().get(R1, 0) == sent_before


def test_a_review_deleted_while_the_process_was_dead_is_skipped_not_posted(rig: Crashing) -> None:
    rig.script()
    rig.kill_at("after_reply_stored", 1)  # the comment reply is posted, the review's is not sent
    rig.reviews_deleted = {R1}
    rig.script()
    again = rig.run()
    assert again.code == 0, again
    assert rig.reply_status() == {C1: ("posted", None), R1: ("skipped", "comment_deleted")}
    assert R1 not in rig.reply_calls()
