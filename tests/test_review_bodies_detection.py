"""Review bodies, child 7.3 (#107): detection (the second read), eligibility, the handled set, the
per-repo watermark, the off-switch and the exclusions (docs/interface.md: Review bodies: detection,
eligibility, handled set; design D-32 to D-37, D-40)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from review_respond import due, prstate, respond, reviewsrc
from review_respond.audit import LogWriter, open_jsonl_files
from review_respond.config import Config
from review_respond.detect import (
    CommentRead,
    Detection,
    ReadComment,
    get_pr,
    read_cost,
)
from review_respond.errors import CliError
from review_respond.gateway import Gateway
from review_respond.handled import CommentRecord, HandledSet, read_records
from review_respond.store import Lease, Store, open_state_dir, pass_lease_key
from tests.harness import builders
from tests.harness.builders import HOST, REVIEWER
from tests.harness.fakes import Fakes
from tests.test_detect import ACCOUNTS, insert_pr

BEFORE = "2026-01-01T11:00:00Z"  # before the fake clock's start (the watermark)
AFTER = "2026-01-01T13:00:00Z"
ALICE = {"login": "alice", "id": "acct-alice", "is_bot": False}


@pytest.fixture
def store(tmp_path: Path, gateway: Gateway) -> Iterator[Store]:
    opened = Store.open(open_state_dir(tmp_path / "state" / "rr"), write=True, close_state=True)
    opened.clock = gateway.clock
    yield opened
    opened.close()


@pytest.fixture
def lease(store: Store) -> Iterator[Lease]:
    held = store.try_acquire(pass_lease_key(), heartbeat=None)
    assert held is not None
    yield held
    held.release()


def config(*, on: bool = True, states: list[str] | None = None, **extra: Any) -> Config:
    bodies: dict[str, Any] = {"enabled": on}
    if states is not None:
        bodies["states"] = states
    return Config.model_validate(
        {
            "hosts_to_check": [HOST],
            "me": {"accounts": ACCOUNTS},
            "reviewers": [f"{HOST}:{REVIEWER['id']}"],
            "review_bodies": bodies,
            **extra,
        }
    )


class Rig:
    """One stored PR, a handled set and a way to run one `read_comments` per scripted pair of
    answers (the comments read is empty unless a test says otherwise)."""

    def __init__(self, gateway: Gateway, fakes: Fakes, store: Store, lease: Lease) -> None:
        self.gateway, self.fakes, self.store, self.lease = gateway, fakes, store, lease
        self.pr = insert_pr(store, 1)
        self.open_record = False
        self.hs = HandledSet(lease, record_open=lambda conn, pr: self.open_record)
        self.config = config()
        files = open_jsonl_files(store.source)  # type: ignore[arg-type]
        self.files = files
        self.log = LogWriter(files[1], clock=gateway.clock)

    def read(
        self,
        *reviews: dict[str, Any],
        complete: bool = True,
        fail: bool = False,
        bad: bool = False,
        threads: list[dict[str, Any]] | None = None,
        config: Config | None = None,
        comments_fail: bool = False,
    ) -> CommentRead:
        """One `read_comments` of the PR (a new Detection: a new command start)."""
        self.fakes.script(
            "forgectl",
            "comments",
            json=(
                builders.error_envelope("upstream_error", "boom")
                if comments_fail
                else builders.forgectl_comments(threads or [], pr=self.pr)
            ),
            exit=12 if comments_fail else 0,
            match={"positionals": {"pr": self.pr}},
        )
        cfg = config or self.config
        on = cfg.review_bodies.enabled or any(e.review_bodies.enabled for e in cfg.repos.values())
        if on and not comments_fail:
            if fail:
                self.fakes.script(
                    "forgectl",
                    "reviews",
                    json=builders.error_envelope("upstream_error", "boom"),
                    exit=12,
                )
            elif bad:
                self.fakes.script("forgectl", "reviews", json={"nope": 1}, schema=False)
            else:
                self.fakes.script(
                    "forgectl",
                    "reviews",
                    json=builders.forgectl_reviews(list(reviews), pr=self.pr, complete=complete),
                    match={"positionals": {"pr": self.pr}},
                )
        det = Detection(self.gateway, self.lease, cfg, log=self.log, on_read=self.hs.record_read)
        return det.read_comments(self.pr)

    def record(self, rid: str) -> CommentRecord:
        found = self.hs.get(self.pr, rid)
        assert found is not None, rid
        return found

    def flag(self) -> int:
        row = self.store.conn.execute(
            "SELECT review_records_current FROM prs WHERE pr = ?", (self.pr,)
        ).fetchone()
        return int(row[0])

    def warnings(self) -> list[dict[str, Any]]:
        for f in self.files:
            f.close()
        path = self.store.state_path / "log.jsonl"
        text = path.read_text() if path.exists() else ""
        return [
            r for r in (json.loads(line) for line in text.splitlines()) if r["event"] == "warning"
        ]


@pytest.fixture
def rig(gateway: Gateway, fakes: Fakes, store: Store, lease: Lease) -> Rig:
    return Rig(gateway, fakes, store, lease)


def rv(rid: str, body: str = "please fix", **kw: Any) -> dict[str, Any]:
    kw.setdefault("submitted_at", AFTER)
    return builders.review(rid, body, **kw)


def reviews_calls(fakes: Fakes) -> int:
    return len(fakes.calls("forgectl", "reviews"))


# ---- detection ------------------------------------------------------------------------------


def test_reviews_are_read_second_and_stored_as_review_records(rig: Rig) -> None:
    rig.read(rv("gh:r:R1", "needs work", state="changes_requested"))
    order = [c.command for c in rig.fakes.calls("forgectl") if c.command in ("comments", "reviews")]
    assert order == ["comments", "reviews"]
    rec = rig.record("gh:r:R1")
    assert (rec.kind, rec.review_state, rec.thread_id, rec.state) == (
        "review", "changes_requested", "", "unhandled",
    )  # fmt: skip
    assert (rec.eligible, rec.reason, rec.path, rec.line, rec.review_id) == (
        True, None, None, None, None,
    )  # fmt: skip
    assert rec.created_at == AFTER and rec.author_id == REVIEWER["id"]
    assert rig.hs.body(rig.pr, "gh:r:R1").text == "needs work"
    assert rig.flag() == 1


def test_the_body_hash_is_of_the_body_as_forgectl_sent_it(rig: Rig) -> None:
    from review_respond.handled import body_digest

    body = "line\r\nwith <untrusted> and ‮ bidi \x07"
    rig.read(rv("gh:r:R1", body))
    assert rig.record("gh:r:R1").body_sha256 == body_digest(body)


def test_with_the_source_off_no_reviews_call_is_made(rig: Rig) -> None:
    rig.read(rv("gh:r:R1"), config=config(on=False))
    assert reviews_calls(rig.fakes) == 0
    assert read_records(rig.store.conn, rig.pr) == []
    assert rig.flag() == 0


def whoami_config(**extra: Any) -> Config:
    """No configured account id, so the read asks `whoami` (which names the host's backend)."""
    return Config.model_validate(
        {
            "hosts_to_check": [HOST],
            "reviewers": [f"{HOST}:{REVIEWER['id']}"],
            "review_bodies": {"enabled": True},
            **extra,
        }
    )


def test_a_host_whoami_names_gitlab_makes_no_reviews_call_and_reads_as_complete_and_empty(
    rig: Rig,
) -> None:
    rig.fakes.script(
        "forgectl", "whoami", json=builders.forgectl_whoami_hosts(HOST, backends={HOST: "gitlab"})
    )
    rig.fakes.script(
        "forgectl", "comments", json=builders.forgectl_comments([], pr=rig.pr),
        match={"positionals": {"pr": rig.pr}},
    )  # fmt: skip
    det = Detection(
        rig.gateway, rig.lease, whoami_config(), log=rig.log, on_read=rig.hs.record_read
    )
    read = det.read_comments(rig.pr)
    assert reviews_calls(rig.fakes) == 0
    assert read.reviews is not None and read.reviews.complete and read.reviews.reviews == ()
    assert rig.flag() == 1 and rig.warnings() == []  # as for a complete read that found nothing


def test_a_host_whoami_names_github_still_reads_reviews(rig: Rig) -> None:
    rig.fakes.script("forgectl", "whoami", json=builders.forgectl_whoami_hosts(HOST))
    rig.fakes.script(
        "forgectl", "comments", json=builders.forgectl_comments([], pr=rig.pr),
        match={"positionals": {"pr": rig.pr}},
    )  # fmt: skip
    rig.fakes.script(
        "forgectl", "reviews", json=builders.forgectl_reviews([rv("gh:r:R1")], pr=rig.pr),
        match={"positionals": {"pr": rig.pr}},
    )  # fmt: skip
    det = Detection(
        rig.gateway, rig.lease, whoami_config(), log=rig.log, on_read=rig.hs.record_read
    )
    det.read_comments(rig.pr)
    assert reviews_calls(rig.fakes) == 1 and rig.record("gh:r:R1").kind == "review"


def test_with_a_configured_account_the_backend_is_unknown_and_reviews_are_read(rig: Rig) -> None:
    rig.read(rv("gh:r:R1"))  # `me.accounts` is set: whoami is not asked, so no backend is known
    assert reviews_calls(rig.fakes) == 1 and rig.fakes.calls("forgectl", "whoami") == []


def test_a_repo_override_turns_the_source_on_for_that_repo(rig: Rig) -> None:
    cfg = config(on=False, repos={f"{HOST}/org/repo": {"review_bodies": {"enabled": True}}})
    rig.read(rv("gh:r:R1"), config=cfg)
    assert reviews_calls(rig.fakes) == 1
    assert rig.record("gh:r:R1").kind == "review"


def test_the_flag_is_cleared_at_the_start_and_set_by_a_complete_read(rig: Rig) -> None:
    rig.read(rv("gh:r:R1"))
    assert rig.flag() == 1
    rig.read(rv("gh:r:R1"))  # an unchanged review: still set
    assert rig.flag() == 1
    rig.read()  # a PR with no reviews: a complete read too
    assert rig.flag() == 1


def test_a_failed_then_an_incomplete_then_a_complete_read_and_the_flag(rig: Rig) -> None:
    rig.read(rv("gh:r:R1"))
    assert rig.flag() == 1
    rig.read(fail=True)
    assert rig.flag() == 0
    assert rig.record("gh:r:R1").state == "unhandled"  # records unchanged, not deleted
    rig.read(rv("gh:r:R1"), complete=False)
    assert rig.flag() == 0
    rig.read(rv("gh:r:R1"))
    assert rig.flag() == 1


def test_a_failed_reviews_read_logs_the_warning_and_never_changes_the_comment_path(
    rig: Rig,
) -> None:
    thread = builders.thread("gh:rt:t1", [builders.comment("gh:rc:c1", "inline", created_at=AFTER)])
    read = rig.read(fail=True, threads=[thread])
    assert [c.id for c in read.comments] == ["gh:rc:c1"] and read.reviews is None
    assert rig.record("gh:rc:c1").state == "unhandled"
    row = rig.store.conn.execute(
        "SELECT records_current, read_failures, last_comments_read_at IS NOT NULL FROM prs"
    ).fetchone()
    assert tuple(row) == (1, 0, 1)  # the comment read counted as a read
    (warning,) = rig.warnings()
    assert warning["code"] == "reviews_read_failed"
    assert warning["key"] == get_pr(rig.store.conn, rig.pr).digest  # type: ignore[union-attr]


def test_a_bad_output_reviews_read_is_a_failed_read_too(rig: Rig) -> None:
    rig.read(rv("gh:r:R1"))
    read = rig.read(bad=True)
    assert read.reviews is None and rig.flag() == 0
    assert rig.record("gh:r:R1").state == "unhandled"
    assert [w["code"] for w in rig.warnings()] == ["reviews_read_failed"]


def test_a_failed_comments_read_makes_no_reviews_call_and_leaves_the_flag_cleared(
    rig: Rig,
) -> None:
    rig.read(rv("gh:r:R1"))
    calls = reviews_calls(rig.fakes)
    with pytest.raises(CliError) as caught:
        rig.read(comments_fail=True)
    assert caught.value.code == "lower_failed"
    assert reviews_calls(rig.fakes) == calls
    assert rig.flag() == 0


def test_a_stored_review_absent_from_a_complete_read_is_deleted(rig: Rig) -> None:
    rig.read(rv("gh:r:R1"), rv("gh:r:R2"))
    rig.read(rv("gh:r:R1"))
    assert rig.record("gh:r:R2").state == "deleted"
    assert rig.record("gh:r:R1").state == "unhandled"


def test_a_stored_review_absent_from_an_incomplete_read_is_not_deleted(rig: Rig) -> None:
    rig.read(rv("gh:r:R1"), rv("gh:r:R2"))
    rig.read(rv("gh:r:R1"), complete=False)
    assert rig.record("gh:r:R2").state == "unhandled"


def test_a_comment_read_never_deletes_a_review_record(rig: Rig) -> None:
    rig.read(rv("gh:r:R1"))
    rig.read(config=config(on=False))  # a complete comment read with no review in it
    assert rig.record("gh:r:R1").state == "unhandled"


def test_a_delivered_review_is_not_deleted(rig: Rig) -> None:
    rig.read(rv("gh:r:R1"))
    rig.hs.deliver(rig.pr, ["gh:r:R1"], round_id="rd-aaaaaaaa")
    rig.read()
    assert rig.record("gh:r:R1").state == "delivered"


# ---- eligibility ----------------------------------------------------------------------------


def verdict(rig: Rig, rid: str) -> tuple[bool, str | None]:
    rec = rig.record(rid)
    return rec.eligible, rec.reason


def test_the_default_states_make_approved_and_dismissed_ineligible(rig: Rig) -> None:
    rig.read(
        rv("gh:r:A", state="approved"),
        rv("gh:r:C", state="commented"),
        rv("gh:r:X", state="changes_requested"),
        rv("gh:r:D", state="dismissed"),
    )
    assert verdict(rig, "gh:r:A") == (False, "review_state")
    assert verdict(rig, "gh:r:D") == (False, "review_state")
    assert verdict(rig, "gh:r:C") == (True, None)
    assert verdict(rig, "gh:r:X") == (True, None)


def test_a_configured_state_list_decides(rig: Rig) -> None:
    rig.config = config(states=["approved"])
    rig.read(rv("gh:r:A", state="approved"), rv("gh:r:C", state="commented"))
    assert verdict(rig, "gh:r:A") == (True, None)
    assert verdict(rig, "gh:r:C") == (False, "review_state")


def test_a_per_repo_state_list_overrides_the_global_one(rig: Rig) -> None:
    rig.config = config(repos={f"{HOST}/org/repo": {"review_bodies": {"states": ["dismissed"]}}})
    rig.read(rv("gh:r:D", state="dismissed"), rv("gh:r:C", state="commented"))
    assert verdict(rig, "gh:r:D") == (True, None)
    assert verdict(rig, "gh:r:C") == (False, "review_state")


def test_a_minimized_review_is_ineligible_and_costs_no_lookup(rig: Rig) -> None:
    rig.read(rv("gh:r:H", "hidden", minimized=True, author=ALICE))
    assert verdict(rig, "gh:r:H") == (False, "minimized")
    assert rig.fakes.calls("forgectl", "access") == []


def test_a_never_stored_empty_review_is_not_stored(rig: Rig) -> None:
    rig.read(rv("gh:r:E", ""), rv("gh:r:W", " ​\n\t "), rv("gh:r:T", "text"))
    assert [r.id for r in read_records(rig.store.conn, rig.pr)] == ["gh:r:T"]


def test_a_stored_review_that_becomes_empty_is_upserted_as_empty_body(rig: Rig) -> None:
    rig.read(rv("gh:r:R1", "words"))
    before = rig.record("gh:r:R1")
    rig.gateway.clock.advance(60)  # type: ignore[attr-defined]
    rig.read(rv("gh:r:R1", ""))
    after = rig.record("gh:r:R1")
    assert (after.eligible, after.reason) == (False, "empty_body")
    assert after.body_sha256 != before.body_sha256 and after.body_seen_at > before.body_seen_at
    assert rig.hs.body(rig.pr, "gh:r:R1").text == ""


def test_an_empty_body_review_gaining_text_becomes_eligible_with_a_new_hash(rig: Rig) -> None:
    rig.read(rv("gh:r:R1", "words"))
    rig.read(rv("gh:r:R1", ""))
    rig.gateway.clock.advance(60)  # type: ignore[attr-defined]
    rig.read(rv("gh:r:R1", "new words"))
    after = rig.record("gh:r:R1")
    assert (after.eligible, after.reason, after.state) == (True, None, "unhandled")
    assert rig.hs.body(rig.pr, "gh:r:R1").text == "new words"


def test_own_bot_and_unknown_author_reasons_apply_to_reviews(rig: Rig) -> None:
    me = {"login": "me-user", "id": "acct-me", "is_bot": False}
    bot = {"login": "ci[bot]", "id": "acct-bot", "is_bot": True}
    rig.read(rv("gh:r:own", author=me), rv("gh:r:bot", author=bot))
    assert verdict(rig, "gh:r:own") == (False, "own")
    assert verdict(rig, "gh:r:bot") == (False, "bot")


def test_the_reporting_order_puts_minimized_before_empty_body_before_review_state(
    rig: Rig,
) -> None:
    rig.read(
        rv("gh:r:1", "", state="approved", minimized=True),  # never stored: empty
        rv("gh:r:2", "text", state="approved", minimized=True),
        rv("gh:r:3", "text", state="approved"),
    )
    rig.read(
        rv("gh:r:1", "", state="approved", minimized=True),
        rv("gh:r:2", "text", state="approved", minimized=True),
        rv("gh:r:3", "text", state="approved"),
    )
    assert verdict(rig, "gh:r:2") == (False, "minimized")
    assert verdict(rig, "gh:r:3") == (False, "review_state")
    # a stored review that reads empty, minimized and in a wrong state: minimized first
    rig.read(rv("gh:r:3", "", state="approved", minimized=True))
    assert verdict(rig, "gh:r:3") == (False, "minimized")
    rig.read(rv("gh:r:3", "", state="approved"))
    assert verdict(rig, "gh:r:3") == (False, "empty_body")


def test_write_access_applies_to_review_authors_with_the_same_cache(rig: Rig) -> None:
    rig.fakes.script(
        "forgectl",
        "access",
        json=builders.forgectl_access(write_access=False, user="alice", repo=builders.REPO),
        match={"positionals": {"repo": builders.REPO, "user": "alice"}},
    )
    rig.read(rv("gh:r:A1", author=ALICE), rv("gh:r:A2", author=ALICE))
    assert verdict(rig, "gh:r:A1") == (False, "no_access")
    assert verdict(rig, "gh:r:A2") == (False, "no_access")
    assert len(rig.fakes.calls("forgectl", "access")) == 1  # one lookup for both


def test_a_listed_reviewer_needs_no_lookup(rig: Rig) -> None:
    rig.read(rv("gh:r:R1"))
    assert rig.fakes.calls("forgectl", "access") == []
    assert verdict(rig, "gh:r:R1") == (True, None)


# ---- the handled set ------------------------------------------------------------------------


def test_a_review_before_the_watermark_is_seen_and_a_later_one_unhandled(rig: Rig) -> None:
    rig.read(rv("gh:r:old", submitted_at=BEFORE), rv("gh:r:new", submitted_at=AFTER))
    assert rig.record("gh:r:old").state == "seen"
    assert rig.record("gh:r:new").state == "unhandled"
    assert rig.record("gh:r:new").first_seen_at == rig.record("gh:r:new").body_seen_at


def test_the_watermark_is_set_once_by_the_first_read_that_finds_the_source_on(rig: Rig) -> None:
    repo = f"{HOST}/org/repo"
    assert reviewsrc.watermark(rig.store.conn, repo) is None
    rig.read()
    first = reviewsrc.watermark(rig.store.conn, repo)
    assert first == rig.gateway.clock.now().timestamp()
    rig.gateway.clock.advance(3600)  # type: ignore[attr-defined]
    rig.read()
    assert reviewsrc.watermark(rig.store.conn, repo) == first


def test_the_watermark_is_not_set_with_the_source_off(rig: Rig) -> None:
    rig.read(config=config(on=False))
    assert reviewsrc.watermark(rig.store.conn, f"{HOST}/org/repo") is None


def test_an_edit_after_it_was_handled_makes_the_review_unhandled_again(rig: Rig) -> None:
    rig.read(rv("gh:r:R1", "v1"))
    rig.hs.deliver(rig.pr, ["gh:r:R1"], round_id="rd-aaaaaaaa")
    rig.hs.mark_handled(rig.pr, "rd-aaaaaaaa")
    assert rig.record("gh:r:R1").state == "handled"
    rig.read(rv("gh:r:R1", "v1"))  # unchanged: stays handled
    assert rig.record("gh:r:R1").state == "handled"
    rig.read(rv("gh:r:R1", "v2"))
    after = rig.record("gh:r:R1")
    assert (after.state, after.edited) == ("unhandled", True)


def test_an_edit_does_not_reopen_a_review_while_a_record_is_open(rig: Rig) -> None:
    rig.read(rv("gh:r:R1", "v1"))
    rig.hs.deliver(rig.pr, ["gh:r:R1"], round_id="rd-aaaaaaaa")
    rig.hs.mark_handled(rig.pr, "rd-aaaaaaaa")
    rig.open_record = True
    rig.read(rv("gh:r:R1", "v2"))
    assert rig.record("gh:r:R1").state == "handled"


def test_an_edit_that_leaves_the_review_ineligible_does_not_reopen_it(rig: Rig) -> None:
    rig.read(rv("gh:r:R1", "v1"))
    rig.hs.deliver(rig.pr, ["gh:r:R1"], round_id="rd-aaaaaaaa")
    rig.hs.mark_handled(rig.pr, "rd-aaaaaaaa")
    rig.read(rv("gh:r:R1", "v2", state="approved"))  # edited and no longer in the state list
    after = rig.record("gh:r:R1")
    assert (after.state, after.eligible, after.reason) == ("handled", False, "review_state")


def test_a_state_change_alone_is_not_an_edit(rig: Rig) -> None:
    rig.read(rv("gh:r:R1", "same", state="commented"))
    before = rig.record("gh:r:R1")
    rig.gateway.clock.advance(60)  # type: ignore[attr-defined]
    rig.read(rv("gh:r:R1", "same", state="changes_requested"))
    after = rig.record("gh:r:R1")
    assert after.review_state == "changes_requested"
    assert (after.edited, after.body_seen_at, after.state) == (
        False,
        before.body_seen_at,
        "unhandled",
    )


def test_a_state_change_alone_never_skips_a_handled_review(rig: Rig) -> None:
    rig.read(rv("gh:r:R1", "same", state="changes_requested"))
    rig.hs.deliver(rig.pr, ["gh:r:R1"], round_id="rd-aaaaaaaa")
    rig.hs.mark_handled(rig.pr, "rd-aaaaaaaa")
    rig.read(rv("gh:r:R1", "same", state="dismissed"))
    after = rig.record("gh:r:R1")
    assert (after.state, after.reason, after.edited, after.round) == (
        "handled", "review_state", False, "rd-aaaaaaaa",
    )  # fmt: skip


def test_a_review_dismissed_while_unhandled_is_never_delivered(rig: Rig) -> None:
    rig.read(rv("gh:r:R1", "fix", state="changes_requested"))
    rig.read(rv("gh:r:R1", "fix", state="dismissed"))
    assert verdict(rig, "gh:r:R1") == (False, "review_state")
    assert due.eligible_ids(rig.store.conn, rig.pr) == []
    done = rig.hs.deliver(rig.pr, ["gh:r:R1"], round_id="rd-aaaaaaaa")
    assert list(done) == []
    assert rig.record("gh:r:R1").state == "unhandled"


def test_a_dismissed_review_that_is_undismissed_is_eligible_again(rig: Rig) -> None:
    rig.read(rv("gh:r:R1", "fix", state="dismissed"))
    rig.read(rv("gh:r:R1", "fix", state="changes_requested"))
    assert verdict(rig, "gh:r:R1") == (True, None)


def test_every_review_row_has_kind_review_and_a_review_state(rig: Rig) -> None:
    rig.read(rv("gh:r:1", state="approved"), rv("gh:r:2", ""), rv("gh:r:3", "x", minimized=True))
    rig.read(rv("gh:r:1", "", state="approved"), rv("gh:r:3", "x"))
    rows = rig.store.conn.execute(
        "SELECT kind, review_state, thread_id FROM comments WHERE comment_id LIKE 'gh:r:%'"
    ).fetchall()
    assert rows and all(r[0] == "review" and r[1] is not None and r[2] == "" for r in rows)
    assert (
        rig.store.conn.execute(
            "SELECT count(*) FROM comments WHERE kind = 'review' AND review_state IS NULL"
        ).fetchone()[0]
        == 0
    )


def test_a_deleted_review_is_never_revived(rig: Rig) -> None:
    rig.read(rv("gh:r:R1"))
    rig.read()
    assert rig.record("gh:r:R1").state == "deleted"
    rig.read(rv("gh:r:R1"))
    assert rig.record("gh:r:R1").state == "deleted"


# ---- the exclusions: failed read, incomplete read, source off ----------------------------------


def eligible(rig: Rig, cfg: Config | None = None) -> list[str]:
    return due.eligible_ids(rig.store.conn, rig.pr, cfg or rig.config)


def test_review_records_are_excluded_after_a_failed_read_until_a_complete_one(rig: Rig) -> None:
    thread = builders.thread("gh:rt:t1", [builders.comment("gh:rc:c1", "inline", created_at=AFTER)])
    rig.read(rv("gh:r:R1"), threads=[thread])
    assert eligible(rig) == ["gh:r:R1", "gh:rc:c1"] or eligible(rig) == ["gh:rc:c1", "gh:r:R1"]
    rig.read(fail=True, threads=[thread])
    assert eligible(rig) == ["gh:rc:c1"]  # the comment path is unaffected
    rig.read(rv("gh:r:R1"), complete=False, threads=[thread])
    assert eligible(rig) == ["gh:rc:c1"]
    rig.read(rv("gh:r:R1"), threads=[thread])
    assert sorted(eligible(rig)) == ["gh:r:R1", "gh:rc:c1"]


def test_an_unhandled_review_with_the_source_off_in_config_is_excluded_whatever_its_state(
    rig: Rig,
) -> None:
    rig.read(rv("gh:r:R1"))
    assert eligible(rig) == ["gh:r:R1"]
    off = config(on=False)
    assert eligible(rig, off) == []
    assert rig.record("gh:r:R1").state == "unhandled"  # in memory only: nothing was written
    counts = prstate.counts(rig.store.conn, rig.pr, reviews_on=False)
    assert counts["unhandled"] == 0 and counts["ineligible"] == 0
    assert prstate.counts(rig.store.conn, rig.pr, reviews_on=True)["unhandled"] == 1
    assert (
        respond.comment_ids(rig.store.conn, rig.pr, include_existing=True, reviews_on=False) == []
    )
    assert respond.comment_ids(rig.store.conn, rig.pr, include_existing=False, reviews_on=True) == [
        "gh:r:R1"
    ]


def test_the_exclusion_covers_the_due_inputs(rig: Rig) -> None:
    from review_respond.due import RoundFacts

    rig.read(rv("gh:r:R1"))
    now = rig.gateway.clock.now().timestamp() + 10_000
    on = due.load_inputs(rig.store.conn, rig.config, rig.pr, now=now, facts=RoundFacts())
    off = due.load_inputs(rig.store.conn, config(on=False), rig.pr, now=now, facts=RoundFacts())
    assert [c.id for c in on.eligible] == ["gh:r:R1"] and on.reviews_on
    assert off.eligible == () and not off.reviews_on


def test_deliver_still_refuses_an_ineligible_review(rig: Rig) -> None:
    rig.read(rv("gh:r:R1", state="approved"))
    assert list(rig.hs.deliver(rig.pr, ["gh:r:R1"], round_id="rd-aaaaaaaa")) == []


# ---- the off-switch -------------------------------------------------------------------------


def repo_since(rig: Rig) -> float | None:
    return reviewsrc.watermark(rig.store.conn, f"{HOST}/org/repo")


def begin(rig: Rig, cfg: Config) -> reviewsrc.Switched:
    return reviewsrc.begin_command(rig.lease, cfg, rig.gateway.clock.now().timestamp())


def test_the_off_switch_clears_the_watermark_and_moves_unhandled_reviews_to_seen(rig: Rig) -> None:
    rig.read(rv("gh:r:U", "x"), rv("gh:r:H", "y"))
    rig.hs.deliver(rig.pr, ["gh:r:H"], round_id="rd-aaaaaaaa")
    rig.hs.mark_handled(rig.pr, "rd-aaaaaaaa")
    done = begin(rig, config(on=False))
    assert (done.cleared, done.seen) == ((f"{HOST}/org/repo",), 1)
    assert repo_since(rig) is None
    assert rig.record("gh:r:U").state == "seen"
    assert rig.record("gh:r:H").state == "handled"  # left to its round and record


def test_the_off_switch_never_touches_comments(rig: Rig) -> None:
    thread = builders.thread("gh:rt:t1", [builders.comment("gh:rc:c1", "x", created_at=AFTER)])
    rig.read(threads=[thread])
    begin(rig, config(on=False))
    assert rig.record("gh:rc:c1").state == "unhandled"


def test_the_start_of_a_command_sets_a_missing_watermark_for_a_repo_with_the_source_on(
    rig: Rig,
) -> None:
    done = begin(rig, config())
    assert done.set_for == (f"{HOST}/org/repo",)
    assert repo_since(rig) == rig.gateway.clock.now().timestamp()
    rig.gateway.clock.advance(100)  # type: ignore[attr-defined]
    assert begin(rig, config()).set_for == ()
    assert repo_since(rig) == rig.gateway.clock.now().timestamp() - 100


def test_on_off_on_again_with_reviews_written_in_between_answers_none_of_them(
    rig: Rig,
) -> None:
    clock: Any = rig.gateway.clock
    begin(rig, config())  # on: the watermark is the command start
    rig.read(rv("gh:r:one", submitted_at="2026-01-01T12:30:00Z"))
    assert rig.record("gh:r:one").state == "unhandled"
    clock.advance(3600)
    begin(rig, config(on=False))  # off: watermark cleared, the unhandled one is seen
    assert repo_since(rig) is None
    assert rig.record("gh:r:one").state == "seen"
    clock.advance(3600)  # reviews are written while it is off (never read)
    written_off = "2026-01-01T14:30:00Z"
    clock.advance(3600)
    begin(rig, config())  # on again: a new watermark (15:00 and later)
    rig.read(
        rv("gh:r:one", submitted_at="2026-01-01T12:30:00Z"),
        rv("gh:r:two", submitted_at=written_off),
        rv("gh:r:three", submitted_at="2026-01-01T15:30:00Z"),
    )
    assert rig.record("gh:r:one").state == "seen"
    assert rig.record("gh:r:two").state == "seen"  # written while off: never answered
    assert rig.record("gh:r:three").state == "unhandled"  # after the new watermark


def test_the_off_switch_runs_without_any_pr_read(rig: Rig) -> None:
    rig.read(rv("gh:r:U"))
    calls = len(rig.fakes.calls("forgectl"))
    begin(rig, config(on=False))
    assert len(rig.fakes.calls("forgectl")) == calls


def test_a_repo_override_off_switches_only_that_repo(rig: Rig) -> None:
    rig.read(rv("gh:r:U"))
    cfg = config(repos={f"{HOST}/other/repo": {"review_bodies": {"enabled": False}}})
    begin(rig, cfg)
    assert rig.record("gh:r:U").state == "unhandled"  # this repo's source is still on
    cfg = config(repos={f"{HOST}/org/repo": {"review_bodies": {"enabled": False}}})
    begin(rig, cfg)
    assert rig.record("gh:r:U").state == "seen"


# ---- review_id, budget and the minimum -------------------------------------------------------


def test_an_inline_comment_stores_the_review_id_forgectl_names(rig: Rig) -> None:
    named = builders.comment("gh:rc:c1", "inline", created_at=AFTER) | {"review_id": "gh:r:R1"}
    plain = builders.comment("gh:rc:c2", "other", created_at=AFTER)
    read = rig.read(threads=[builders.thread("gh:rt:t1", [named, plain])])
    assert {c.id: c.review_id for c in read.comments} == {"gh:rc:c1": "gh:r:R1", "gh:rc:c2": None}
    assert rig.record("gh:rc:c1").review_id == "gh:r:R1"
    assert rig.record("gh:rc:c2").review_id is None
    assert rig.record("gh:rc:c1").kind == "comment"


def test_the_review_id_is_stored_with_the_source_off_too(rig: Rig) -> None:
    named = builders.comment("gh:rc:c1", "inline", created_at=AFTER) | {"review_id": "gh:r:R1"}
    rig.read(threads=[builders.thread("gh:rt:t1", [named])], config=config(on=False))
    assert rig.record("gh:rc:c1").review_id == "gh:r:R1"


def test_the_reviews_read_costs_one_more_in_the_estimate() -> None:
    assert read_cost(0) == 1 and read_cost(250) == 3
    assert read_cost(0, reviews=True) == 2 and read_cost(250, reviews=True) == 4


def test_the_forgectl_minimum_rises_only_while_the_source_is_on(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_respond import deps

    seen: list[bool] = []

    def fake(gateway: Gateway, *tools: str, reviews_on: bool = False) -> None:
        seen.append(reviews_on)

    monkeypatch.setattr(deps, "require", fake)
    Detection(rig.gateway, rig.lease, config())._require()
    Detection(rig.gateway, rig.lease, config(on=False))._require()
    assert seen == [True, False]


def test_a_pass_charges_the_reviews_read_to_the_budget(rig: Rig, store: Store) -> None:
    fakes = rig.fakes
    fakes.script(
        "forgectl",
        "prs",
        json=builders.forgectl_prs([builders.pr_item(1)], host=HOST),
        match={"flags": {"--host": HOST}},
    )
    rig.fakes.script(
        "forgectl",
        "comments",
        json=builders.forgectl_comments([], pr=rig.pr),
        match={"positionals": {"pr": rig.pr}},
    )
    fakes.script(
        "forgectl",
        "reviews",
        json=builders.forgectl_reviews([], pr=rig.pr),
        match={"positionals": {"pr": rig.pr}},
    )
    result = Detection(rig.gateway, rig.lease, config(), on_read=rig.hs.record_read).run()
    # listing 1 + the read (1 comments + 1 reviews)
    assert result.hosts[0].spent == 3


# ---- the five raw thread_id sites ------------------------------------------------------------


def test_the_comment_read_dataclass_keeps_working_without_reviews() -> None:
    read = CommentRead("p", "h", True, ())
    assert read.reviews is None and dict(read.review_verdicts) == {} and read.review_since is None
    assert ReadComment.__dataclass_fields__["review_id"].default is None


# ---- round 1 review findings (R2 to R13) -------------------------------------------------------

NOW_ISO = "2026-01-01T12:00:00Z"  # the fake clock's start: the first watermark
LATER_ISO = "2026-01-01T12:30:00Z"


def attention_events(rig: Rig) -> int:
    return int(
        rig.store.conn.execute(
            "SELECT count(*) FROM outbox WHERE reason = 'ineligible_comment'"
        ).fetchone()[0]
    )


def test_ineligible_attention_counts_a_review_row_only_while_the_source_is_on(rig: Rig) -> None:
    """R2: a stored no_access review never fires `ineligible_comment` with the source off."""
    rig.fakes.script(
        "forgectl",
        "access",
        json=builders.forgectl_access(write_access=False, user="alice", repo=builders.REPO),
        match={"positionals": {"repo": builders.REPO, "user": "alice"}},
    )
    rig.read(rv("gh:r:A1", author=ALICE))  # stored with the attention switch off
    assert verdict(rig, "gh:r:A1") == (False, "no_access") and attention_events(rig) == 0
    rig.hs = HandledSet(rig.lease, attention_ineligible=True)
    rig.read(config=config(on=False))  # a pass with the source off: the review row is no signal
    assert attention_events(rig) == 0
    rig.read(rv("gh:r:A1", author=ALICE))  # the source on
    assert attention_events(rig) == 1


def test_a_comment_still_fires_the_ineligible_attention_with_the_source_off(rig: Rig) -> None:
    rig.fakes.script(
        "forgectl",
        "access",
        json=builders.forgectl_access(write_access=False, user="alice", repo=builders.REPO),
        match={"positionals": {"repo": builders.REPO, "user": "alice"}},
    )
    rig.hs = HandledSet(rig.lease, attention_ineligible=True)
    thread = builders.thread("gh:rt:t1", [builders.comment("gh:rc:c1", "x", author=ALICE)])
    rig.read(threads=[thread], config=config(on=False))
    assert attention_events(rig) == 1


@pytest.mark.parametrize("body", ["", "  \n", "​", "⠀", " ​\n\t "])
def test_empty_and_zero_width_never_stored_reviews_write_no_body_file(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    """R3: the guard is the one rule (`body_is_empty`), so nothing is written for such a review."""
    from review_respond.store import StateDir

    put: list[bytes] = []
    real = StateDir.put_file

    def spy(self: StateDir, owner: str, data: bytes) -> str:
        put.append(data)
        return real(self, owner, data)

    monkeypatch.setattr(StateDir, "put_file", spy)
    rig.read(rv("gh:r:E", body), rv("gh:r:T", "text"))
    assert put == [b"text"]
    assert [r.id for r in read_records(rig.store.conn, rig.pr)] == ["gh:r:T"]


def test_list_counts_after_a_failed_reviews_read_follow_the_due_exclusion(rig: Rig) -> None:
    """R4: unhandled/seen need source on and a current flag; ineligible/edited need the source
    only, and neither counts while the source is off (D-40)."""
    rig.read(rv("gh:r:U"), rv("gh:r:X", state="approved"), rv("gh:r:E", "v1"))
    rig.hs.deliver(rig.pr, ["gh:r:E"], round_id="rd-aaaaaaaa")
    rig.hs.mark_handled(rig.pr, "rd-aaaaaaaa")
    rig.read(rv("gh:r:U"), rv("gh:r:X", state="approved"), rv("gh:r:E", "v2"))
    assert prstate.counts(rig.store.conn, rig.pr, reviews_on=True) == {
        "unhandled": 2, "seen": 0, "ineligible": 1, "edited": 1,
    }  # fmt: skip
    rig.read(fail=True)
    assert rig.flag() == 0
    assert prstate.counts(rig.store.conn, rig.pr, reviews_on=True) == {
        "unhandled": 0, "seen": 0, "ineligible": 1, "edited": 1,
    }  # fmt: skip
    assert prstate.counts(rig.store.conn, rig.pr, reviews_on=False) == {
        "unhandled": 0, "seen": 0, "ineligible": 0, "edited": 0,
    }  # fmt: skip
    rig.read(rv("gh:r:U"), rv("gh:r:X", state="approved"), rv("gh:r:E", "v2"))
    assert prstate.counts(rig.store.conn, rig.pr, reviews_on=True)["unhandled"] == 2


def veto(rig: Rig, cfg: Config) -> None:
    with rig.lease.transaction() as conn:
        from review_respond.hooks import PreResult, apply_verdict

        now = rig.gateway.clock.now().timestamp()
        assert apply_verdict(conn, rig.pr, PreResult("veto"), now=now, config=cfg)


def check_block(rig: Rig, cfg: Config) -> due.Applied:
    inputs = due.load_inputs(
        rig.store.conn, cfg, rig.pr, now=rig.gateway.clock.now().timestamp(), facts=due.RoundFacts()
    )
    return due.apply(rig.lease, rig.pr, inputs)


def stored_block_hash(rig: Rig) -> str | None:
    block = due.get_block(rig.store.conn, rig.pr)
    return None if block is None else block.comment_set_sha256


def test_a_hook_veto_survives_a_failed_then_a_complete_reviews_read(rig: Rig) -> None:
    """R5: the block's hash ignores `review_records_current`."""
    thread = builders.thread("gh:rt:t1", [builders.comment("gh:rc:c1", "inline", created_at=AFTER)])
    rig.read(rv("gh:r:R1"), threads=[thread])
    veto(rig, rig.config)
    both = due.comment_set_sha256(["gh:r:R1", "gh:rc:c1"])
    assert stored_block_hash(rig) == both
    rig.read(fail=True, threads=[thread])
    assert rig.flag() == 0
    assert check_block(rig, rig.config).cleared is None
    assert stored_block_hash(rig) == both
    rig.read(rv("gh:r:R1"), threads=[thread])
    assert check_block(rig, rig.config).cleared is None
    assert stored_block_hash(rig) == both


def test_a_veto_set_while_the_flag_is_clear_covers_the_review_set(rig: Rig) -> None:
    thread = builders.thread("gh:rt:t1", [builders.comment("gh:rc:c1", "inline", created_at=AFTER)])
    rig.read(rv("gh:r:R1"), threads=[thread])
    rig.read(fail=True, threads=[thread])
    veto(rig, rig.config)
    assert stored_block_hash(rig) == due.comment_set_sha256(["gh:r:R1", "gh:rc:c1"])
    rig.read(rv("gh:r:R1"), threads=[thread])
    assert check_block(rig, rig.config).cleared is None


def test_a_veto_with_the_source_switched_off_hashes_the_comments_only(rig: Rig) -> None:
    """R6 (check/respond `apply_verdict` config): the flag is still 1 but the source is off."""
    thread = builders.thread("gh:rt:t1", [builders.comment("gh:rc:c1", "inline", created_at=AFTER)])
    rig.read(rv("gh:r:R1"), threads=[thread])
    assert rig.flag() == 1
    off = config(on=False)
    veto(rig, off)
    assert stored_block_hash(rig) == due.comment_set_sha256(["gh:rc:c1"])
    assert check_block(rig, off).cleared is None
    assert due.block_ids(rig.store.conn, rig.pr, off) == ["gh:rc:c1"]
    assert due.eligible_ids(rig.store.conn, rig.pr, off) == ["gh:rc:c1"]  # check.py refresh_base


def test_a_round_end_block_uses_the_config_of_the_machine(rig: Rig) -> None:
    """R6 (`Rounds._block`): with the source off the hash is the comment-only one."""
    from types import SimpleNamespace

    from review_respond.rounds import Rounds

    thread = builders.thread("gh:rt:t1", [builders.comment("gh:rc:c1", "inline", created_at=AFTER)])
    rig.read(rv("gh:r:R1"), threads=[thread])
    machine = Rounds(rig.lease, config=config(on=False))
    with rig.lease.transaction() as conn:
        assert machine._block(conn, SimpleNamespace(pr=rig.pr), "failed")  # type: ignore[arg-type]
    assert stored_block_hash(rig) == due.comment_set_sha256(["gh:rc:c1"])
    assert check_block(rig, config(on=False)).cleared is None


def test_the_budget_estimate_counts_the_stored_review_rows(rig: Rig) -> None:
    """R7: `2 + stored records / 100` with the review rows among the records."""
    rig.read(*[rv(f"gh:r:R{n}") for n in range(120)])
    det = Detection(rig.gateway, rig.lease, config())
    (work,) = det._work(HOST, {rig.pr})
    assert work == (rig.pr, 120, True) and read_cost(work[1], reviews=work[2]) == 3
    off = Detection(rig.gateway, rig.lease, config(on=False))
    assert off._work(HOST, {rig.pr}) == [(rig.pr, 0, False)]


class _Boom(Exception):
    pass


@pytest.mark.parametrize("how", ["raise", "retry"])
def test_the_flag_stays_clear_when_the_review_processing_fails_mid_read(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """R9: the flag is cleared first and set only in the transaction that finished."""
    from review_respond.handled import HandledSet as Set
    from review_respond.handled import _Retry  # pyright: ignore[reportPrivateUsage]

    rig.read(rv("gh:r:R1"))
    assert rig.flag() == 1 and due.eligible_ids(rig.store.conn, rig.pr, rig.config) == ["gh:r:R1"]

    def broken(*args: Any, **kwargs: Any) -> None:
        raise _Boom if how == "raise" else _Retry

    monkeypatch.setattr(Set, "_apply_reviews", broken)
    with pytest.raises(_Boom if how == "raise" else CliError):
        rig.read(rv("gh:r:R1"), rv("gh:r:R2"))
    assert rig.flag() == 0
    assert due.eligible_ids(rig.store.conn, rig.pr, rig.config) == []
    assert [r.id for r in read_records(rig.store.conn, rig.pr)] == ["gh:r:R1"]  # rolled back


def test_a_review_submitted_exactly_at_the_watermark_is_unhandled(rig: Rig) -> None:
    """R10 (5a): only a review before the watermark is seen."""
    rig.read()  # the watermark is the clock now
    assert reviewsrc.watermark(rig.store.conn, f"{HOST}/org/repo") == (
        rig.gateway.clock.now().timestamp()
    )
    rig.read(
        rv("gh:r:at", submitted_at=NOW_ISO), rv("gh:r:before", submitted_at="2026-01-01T11:59:59Z")
    )
    assert rig.record("gh:r:at").state == "unhandled"
    assert rig.record("gh:r:before").state == "seen"


def test_the_cutoff_is_the_watermark_not_the_clock_of_the_read(rig: Rig) -> None:
    """R10 (5c): watermark T0, an hour later a review from T0 + 30 min is unhandled."""
    rig.read()
    rig.gateway.clock.advance(3600)  # type: ignore[attr-defined]
    rig.read(rv("gh:r:mid", submitted_at=LATER_ISO))
    assert rig.record("gh:r:mid").state == "unhandled"


def test_a_read_without_a_watermark_cuts_off_at_now(rig: Rig) -> None:
    """R10 (5d): review_since None (never set by the reader) is the recording time."""
    rig.read()  # stores installed_at
    stored = get_pr(rig.store.conn, rig.pr)
    assert stored is not None
    from review_respond.detect import ReadReview, ReviewRead
    from review_respond.eligibility import ELIGIBLE

    old = ReadReview("gh:r:old", "acct-r", "r", False, "commented", None, BEFORE, "x", False)
    new = ReadReview("gh:r:new", "acct-r", "r", False, "commented", None, AFTER, "y", False)
    rig.hs.record_read(
        stored,
        CommentRead(
            rig.pr, builders.HEAD_A, True, (), {},
            reviews=ReviewRead(rig.pr, builders.HEAD_A, True, (old, new)),
            review_verdicts={"gh:r:old": ELIGIBLE, "gh:r:new": ELIGIBLE}, review_since=None,
        ),
    )  # fmt: skip
    assert rig.record("gh:r:old").state == "seen"  # 11:00 is before now (12:00)
    assert rig.record("gh:r:new").state == "unhandled"  # 13:00 is after it


def test_a_state_flip_with_the_same_body_keeps_a_handled_review_handled(rig: Rig) -> None:
    """R11: COMMENTED -> CHANGES_REQUESTED alone is not an edit."""
    rig.read(rv("gh:r:R1", "same", state="commented"))
    rig.hs.deliver(rig.pr, ["gh:r:R1"], round_id="rd-aaaaaaaa")
    rig.hs.mark_handled(rig.pr, "rd-aaaaaaaa")
    rig.read(rv("gh:r:R1", "same", state="changes_requested"))
    after = rig.record("gh:r:R1")
    assert (after.state, after.edited, after.review_state, after.eligible) == (
        "handled", False, "changes_requested", True,
    )  # fmt: skip


@pytest.mark.parametrize("body", ["", "  \n", "​", "⠀"])
def test_a_stored_review_that_reads_empty_is_empty_body_and_not_eligible(
    rig: Rig, body: str
) -> None:
    """R12: every blank spelling is `empty_body`, and the review leaves the eligible set."""
    rig.read(rv("gh:r:R1", "words"))
    rig.read(rv("gh:r:R1", body))
    assert verdict(rig, "gh:r:R1") == (False, "empty_body")
    assert due.eligible_ids(rig.store.conn, rig.pr, rig.config) == []


def test_begin_command_sets_a_watermark_for_a_configured_repo_with_no_stored_pr(
    rig: Rig,
) -> None:
    """R13 (11c)."""
    other = f"{HOST}/other/fresh"
    cfg = config(on=False, repos={other: {"review_bodies": {"enabled": True}}})
    done = begin(rig, cfg)
    assert done.set_for == (other,)
    assert reviewsrc.watermark(rig.store.conn, other) == rig.gateway.clock.now().timestamp()
    assert repo_since(rig) is None  # the stored PR's repo has the source off


def test_begin_command_deletes_a_leftover_watermark_of_a_repo_with_no_pr_and_no_config(
    rig: Rig,
) -> None:
    """R13 (11d)."""
    gone = f"{HOST}/gone/repo"
    with rig.lease.transaction() as conn:
        conn.execute("INSERT INTO review_bodies_since (repo, since) VALUES (?, ?)", (gone, 1.0))
    done = begin(rig, config(on=False))
    assert gone in done.cleared
    assert reviewsrc.watermark(rig.store.conn, gone) is None


@pytest.mark.fakes_may_remain  # the scripted reviews answer is never asked for
def test_a_reviews_read_error_other_than_lower_failed_propagates_unlogged(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R15 (12a): only `lower_failed` is a failed read; a missing tool is not swallowed."""
    from review_respond import detect

    def missing(gateway: Gateway, pr: str) -> None:
        raise CliError("tool_missing", "forgectl is missing")

    monkeypatch.setattr(detect, "read_pr_reviews", missing)
    with pytest.raises(CliError) as caught:
        rig.read(rv("gh:r:R1"))
    assert caught.value.code == "tool_missing"
    assert rig.warnings() == []
    assert rig.flag() == 0
