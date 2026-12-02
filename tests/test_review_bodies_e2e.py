"""Review bodies end to end (#109): one review body goes through the real ``check`` (stored), the
real job (delivered in a round, answered by an artifact reply to the review id) and the real
``confirm`` (the reply posted as a general comment). Nothing is seeded in SQL: the stored review
row is the one ``check`` wrote. The forge, ``agent-spawn`` and ``wtctl`` are the fakes."""

# ruff: noqa: F811
from __future__ import annotations

import json

import pytest

from tests.harness.plugin import World
from tests.test_check import PR7, run
from tests.test_confirm import (  # noqa: F401  (the autouse fixtures)
    HUMAN,
    _no_cleanup,
    _short_wait,
    key_of,
    script_pr,
    script_reply,
)
from tests.test_job import (
    artifact_file,
    good_artifact,
    script_label,
    script_reads,
    script_resume,
    script_show,
    script_throwaway,
    script_wait,
    show_after,
)
from tests.test_review_bodies_job import R1, review, sc_with, script_reviews_once

BODY = "Please rework the API."


def test_a_review_body_goes_from_check_through_the_job_to_a_posted_general_reply(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    # stage 1, check: the real pass stores the review row with the source on
    sc = sc_with(world, capsys, [review(R1, BODY, state="changes_requested")])
    assert sc.sql("SELECT kind, state FROM comments WHERE comment_id = ?", R1) == [
        ("review", "unhandled")
    ]
    # stage 2, respond + job: the round delivers the review body; the agent answers it by id
    script_reviews_once(world, review(R1, BODY, state="changes_requested"))
    script_reads(sc, [])  # the review is the only comment-like item
    script_throwaway(sc)
    script_resume(sc)
    script_wait(sc)
    script_label(sc)  # no diff, so no clean throwaway and no extract
    doc = good_artifact(replies=[{"comment_id": R1, "body": "Reworked."}], changed_files=[])
    script_show(sc, show_after(sc, artifact=artifact_file(sc, doc)))
    assert sc.job() == 0
    assert json.loads(sc.sql("SELECT comment_ids FROM rounds")[0][0]) == [R1]
    ((record_id,),) = sc.sql("SELECT id FROM records")
    replies = sc.sql("SELECT comment_id, thread_id FROM record_replies WHERE record = ?", record_id)
    assert replies == [(R1, None)]
    # stage 3, confirm: the reply is posted once, as a general comment, to the review id
    script_pr(world)
    script_reviews_once(world, review(R1, BODY, state="changes_requested"))
    script_reply(world, record_id, R1, threaded=False)
    code, doc, _ = run(capsys, "confirm", record_id, *HUMAN, config=sc.config)
    assert code == 0, doc
    (post,) = sc.fakes.calls("pr-comment", "reply")
    assert post.argv[:4] == ["reply", PR7, "--to", R1]
    assert post.flags["--dedupe-key"] == key_of(record_id, R1)
    assert [(r["comment_id"], r["status"], r["threaded"]) for r in doc["replies"]] == [
        (R1, "posted", False)
    ]
    assert sc.sql("SELECT thread_id FROM record_replies WHERE record = ?", record_id) == [(None,)]
