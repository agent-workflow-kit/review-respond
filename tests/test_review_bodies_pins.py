"""Review bodies, child 7.3 (#107): pins of the thread_id '' normalization at the prompt and the
reply-confirm sites (a review body has no thread; design D-37 and the interface's reply section)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from review_respond import confirmreply
from review_respond.confirmlive import ReplyReads
from review_respond.detect import CommentRead, ReadComment
from review_respond.pending import ReplyRow
from review_respond.prompt import PromptComment, _render_comment  # pyright: ignore[reportPrivateUsage]

RID = "gh:ic:G1"  # a general comment: no thread (a review is judged by the reviews read)


def reply(thread_id: str | None) -> ReplyRow:
    return ReplyRow(RID, thread_id, "0" * 64, "k", "pending", None, None)


def comment(cid: str, thread_id: str, *, resolved: bool) -> ReadComment:
    return ReadComment(
        cid, thread_id, "a", "alice", False, "body", "2026-01-01T00:00:00Z",
        "2026-01-01T00:00:00Z", False, None, resolved, True, None, None, None,
    )  # fmt: skip


def test_the_prompt_prints_no_thread_attribute_for_an_empty_thread_id() -> None:
    text, _ = _render_comment(PromptComment(id=RID, body="x", settle_ts=0.0, thread_id=""), 1000)
    assert "thread=" not in text
    text, _ = _render_comment(PromptComment(id="c", body="x", settle_ts=0.0, thread_id="t1"), 1000)
    assert 'thread="t1"' in text


@pytest.mark.parametrize("thread_id", ["", None])
def test_judge_never_skips_a_reply_without_a_thread_as_thread_resolved(
    thread_id: str | None,
) -> None:
    found = comment(RID, "", resolved=True)
    read = CommentRead("p", "h", True, (found,))
    from review_respond.handled import body_digest

    verdict, _ = confirmreply._judge(  # pyright: ignore[reportPrivateUsage]
        reply(thread_id), ReplyReads(comments=read), {"": True}, {RID: body_digest("body")}
    )
    assert verdict == "post"


def test_judge_skips_a_reply_whose_real_thread_is_resolved() -> None:
    read = CommentRead("p", "h", True, (comment("c1", "t1", resolved=True),))
    verdict, why = confirmreply._judge(  # pyright: ignore[reportPrivateUsage]
        ReplyRow("c1", "t1", "0" * 64, "k", "pending", None, None),
        ReplyReads(comments=read),
        {"t1": True},
        {},
    )
    assert (verdict, why) == ("skip", "thread_resolved")


def test_loop_does_not_map_an_empty_thread_id_to_a_resolved_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, bool]] = []

    def capture(r: ReplyRow, reads: ReplyReads, resolved: dict[str, bool], delivered: Any) -> Any:
        seen.append(dict(resolved))
        return "wait", None

    monkeypatch.setattr(confirmreply, "_judge", capture)
    monkeypatch.setattr(confirmreply, "_delivered", lambda conn, pr: {})
    rc = SimpleNamespace(lease=SimpleNamespace(store=SimpleNamespace(conn=None)))
    record = SimpleNamespace(pr="p", replies=(reply(""),))
    read = CommentRead(
        "p", "h", True, (comment(RID, "", resolved=True), comment("c1", "t1", resolved=True))
    )
    waited = confirmreply._loop(rc, record, ("text",), ReplyReads(comments=read))  # type: ignore[arg-type]  # pyright: ignore
    assert seen == [{"t1": True}] and waited == {RID}
