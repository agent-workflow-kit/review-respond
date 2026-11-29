"""The pending record: ids, the one-transaction recording, the content hash, the stored files and
their checks, ``pending`` and ``show`` (docs/interface.md: Record, Stored diff, show, pending)."""

# ruff: noqa: F811
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from review_respond import pending
from review_respond.artifact import Artifact, Reply
from review_respond.diffstore import Flag, Stats, StoredDiff, digest
from review_respond.errors import CliError
from review_respond.pending import (
    content_hash,
    get_record,
    insert_record,
    new_record_id,
    record_open,
    resolve_record_id,
    store_files,
)
from review_respond.rounds import round_facts
from review_respond.store import Store
from tests.test_check import PR7, agent_spawn, run, valid  # noqa: F401 - autouse
from tests.test_rounds import C1, C2, HEAD, Env, env, store  # noqa: F401 - fixtures
from tests.test_rounds_cli import Harness, config, seeded, state  # noqa: F401 - fixtures

DIFF = (
    b"diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n"
    b"-x = 0\n+x = 'caf\xc3\xa9'\n"
)
SHA = "ab" * 32


def artifact(**over: Any) -> Artifact:
    base: dict[str, Any] = {
        "skill_marker": "m",
        "replies": (Reply(C1, "Renamed it."),),
        "changed_files": ("src/app.py",),
        "deleted_files": (),
        "commit_message": "Rename x",
    }
    return Artifact(**(base | over))


def stored_diff(text: bytes = DIFF, flags: tuple[Flag, ...] = ()) -> StoredDiff:
    stats = Stats(1, 1, 1) if text else Stats(0, 0, 0)
    return StoredDiff(text, digest(text) if text else None, stats, flags, ("src/app.py",))


def record(
    env: Env,
    art: Artifact | None = None,
    stored: StoredDiff | None = None,
    ttl: float = 7 * 86400.0,
    ids: tuple[str, ...] = (C1, C2),
) -> str:
    """A running round turned into a pending record the way ``Job._record_pending`` does."""
    art = art or artifact()
    stored = stored or stored_diff()
    rid = env.running(ids)
    record_id = new_record_id()
    state = env.store.source
    assert state is not None
    files = store_files(state, record_id, stored, art)
    moved = env.rounds.to_pending(
        rid,
        extra=lambda conn, row: insert_record(
            conn,
            record_id=record_id,
            round_id=rid,
            repo="h/org/repo",
            artifact=art,
            stored=stored,
            files=files,
            delivered=row.comment_ids,
            ttl_seconds=ttl,
            now=1000.0,
        ),
    )
    assert moved.changed
    return record_id


# ---- ids and the content hash --------------------------------------------------------------


def test_a_new_id_is_rp_and_eight_base32_characters() -> None:
    ids = {new_record_id() for _ in range(200)}
    assert len(ids) == 200 and all(re.fullmatch(r"rp-[a-z2-7]{8}", i) for i in ids)


def test_content_hash_changes_with_the_diff_the_message_and_each_reply() -> None:
    base = content_hash(SHA, "11" * 32, [(C1, "22" * 32), (C2, "33" * 32)])
    assert re.fullmatch(r"[0-9a-f]{64}", base)
    changed = {
        content_hash("cd" * 32, "11" * 32, [(C1, "22" * 32), (C2, "33" * 32)]),
        content_hash(None, "11" * 32, [(C1, "22" * 32), (C2, "33" * 32)]),
        content_hash(SHA, "12" * 32, [(C1, "22" * 32), (C2, "33" * 32)]),
        content_hash(SHA, "11" * 32, [(C1, "23" * 32), (C2, "33" * 32)]),
        content_hash(SHA, "11" * 32, [(C1, "22" * 32), (C2, "34" * 32)]),
        content_hash(SHA, "11" * 32, [(C2, "33" * 32), (C1, "22" * 32)]),  # the order counts
        content_hash(SHA, "11" * 32, [(C1, "22" * 32)]),
    }
    assert base not in changed and len(changed) == 7


def test_content_hash_is_the_documented_text() -> None:
    import hashlib

    text = f"diff:{SHA}\nmessage:{'11' * 32}\nreply:{C1}:{'22' * 32}"
    assert (
        content_hash(SHA, "11" * 32, [(C1, "22" * 32)]) == hashlib.sha256(text.encode()).hexdigest()
    )
    none = f"diff:none\nmessage:{'11' * 32}"
    assert content_hash(None, "11" * 32, []) == hashlib.sha256(none.encode()).hexdigest()


# ---- the recording transaction -------------------------------------------------------------


def test_the_record_round_and_comments_move_together(env: Env) -> None:
    record_id = record(env)
    rec = get_record(env.store.conn, record_id)
    assert rec is not None
    rid = rec.round
    assert (rec.pr, rec.state, rec.repo) == (PR7, "pending", "h/org/repo")
    assert env.row(rid).state == "pending"
    assert env.comment(C1)[0] == "handled" and env.comment(C2)[0] == "handled"
    assert (rec.head_sha, rec.head_ref, rec.base_ref) == (HEAD, "feat/x", "main")
    assert rec.created_at == 1000.0 and rec.expires_at == 1000.0 + 7 * 86400
    assert (rec.diff_files, rec.diff_additions, rec.diff_deletions) == (1, 1, 1)
    assert rec.changed_files == ("src/app.py",) and rec.action == "push_and_reply"
    assert rec.no_reply_comment_ids == (C2,)  # delivered, no reply
    assert (rec.edited, rec.commit_shas, rec.commit_sha, rec.removed_line_count) == (
        False,
        (),
        None,
        0,
    )


def test_a_reply_keeps_its_thread_a_pending_status_and_the_documented_dedupe_key(env: Env) -> None:
    import hashlib

    record(env)
    rec = pending.list_open(env.store.conn)[0]
    (reply,) = rec.replies
    thread = env.store.conn.execute(
        "SELECT thread_id FROM comments WHERE comment_id = ?", (C1,)
    ).fetchone()[0]
    assert (reply.comment_id, reply.thread_id, reply.status, reply.threaded) == (
        C1, thread, "pending", None,
    )  # fmt: skip
    key = f"respond:{rec.id}:{hashlib.sha256(C1.encode()).hexdigest()[:20]}"
    assert reply.dedupe_key == key


def test_a_record_with_no_diff_clears_its_file_lists_and_is_a_reply_action(env: Env) -> None:
    record(env, artifact(changed_files=("a.py",), deleted_files=("b.py",)), stored_diff(b""))
    rec = pending.list_open(env.store.conn)[0]
    assert (rec.diff_sha256, rec.diff_file_sha256, rec.changed_files, rec.deleted_files) == (
        None, None, (), (),
    )  # fmt: skip
    assert rec.action == "reply" and rec.diff_files == 0


def test_a_record_with_deleted_files_only_is_a_push_and_reply_action(env: Env) -> None:
    record(env, artifact(changed_files=(), deleted_files=("b.py",)))
    assert pending.list_open(env.store.conn)[0].action == "push_and_reply"


def test_a_failed_insert_leaves_the_round_running_and_the_comments_delivered(env: Env) -> None:
    rid = env.running()
    state = env.store.source
    assert state is not None

    def boom(conn: sqlite3.Connection, row: Any) -> None:
        raise sqlite3.IntegrityError("no")

    with pytest.raises(sqlite3.IntegrityError):
        env.rounds.to_pending(rid, extra=boom)
    assert env.row(rid).state == "running" and env.comment(C1)[0] == "delivered"
    assert env.store.conn.execute("SELECT count(*) FROM records").fetchone()[0] == 0


def test_the_flags_are_kept_in_order_with_their_lines(env: Env) -> None:
    flags = (Flag("src/app.py", "long_line", 6), Flag(None, "truncated", None))
    record(env, stored=stored_diff(flags=flags))
    assert pending.list_open(env.store.conn)[0].flags == flags


# ---- the open record -----------------------------------------------------------------------


def test_an_open_record_is_what_record_open_and_the_round_facts_report(env: Env) -> None:
    assert not record_open(env.store.conn, PR7)
    assert not round_facts(env.store.conn, PR7).record_open
    record(env)
    assert record_open(env.store.conn, PR7) and round_facts(env.store.conn, PR7).record_open
    assert pending.open_record_id(env.store.conn, PR7) is not None


@pytest.mark.parametrize("state", ["done", "rejected", "expired", "closed"])
def test_an_ended_record_is_not_open(env: Env, state: str) -> None:
    record(env)
    with env.store.transaction() as conn:
        if state == "done":
            conn.execute("UPDATE records SET state = 'pushed'")
        conn.execute("UPDATE records SET state = ?, ended_at = 5", (state,))
    assert not record_open(env.store.conn, PR7)


def test_a_second_open_record_for_a_pr_is_refused_by_the_database(env: Env) -> None:
    first = record(env)
    with pytest.raises(sqlite3.IntegrityError):
        clone(env.store, first, "rp-aaaaaaaa", env.queued(), state="pending")


def test_the_record_state_table_is_kept_by_the_database(env: Env) -> None:
    record(env)
    with pytest.raises(sqlite3.DatabaseError, match="state table"):
        with env.store.transaction() as conn:
            conn.execute("UPDATE records SET state = 'done', ended_at = 1")  # pending -> done
    with env.store.transaction() as conn:
        conn.execute("UPDATE records SET state = 'rejected', ended_at = 1")
    with pytest.raises(sqlite3.DatabaseError, match="ended keeps"):
        with env.store.transaction() as conn:
            conn.execute("UPDATE records SET content_sha256 = ?", ("0" * 64,))
    with env.store.transaction() as conn:  # the one redo may still be recorded
        conn.execute("UPDATE records SET redone_at = 7")


# ---- ids: prefixes ---------------------------------------------------------------------------


COLUMNS = (
    "pr, repo, head_sha, head_ref, base_ref, agent_id, throwaway_id, changed_files,"
    " deleted_files, message_sha256, diff_sha256, diff_file_sha256, content_sha256, diff_files,"
    " diff_additions, diff_deletions, flags, no_reply_comment_ids, created_at, expires_at"
)


def clone(
    store: Store, record_id: str, new_id: str, round_id: str, state: str = "rejected"
) -> None:
    """A second record (by default already ended) sharing the id prefix (rows only; no files)."""
    with store.transaction() as conn:
        conn.execute(
            f"INSERT INTO records (id, round, state, ended_at, {COLUMNS})"
            f" SELECT ?, ?, ?, 1, {COLUMNS} FROM records WHERE id = ?",
            (new_id, round_id, state, record_id),
        )


def test_a_prefix_resolves_when_unique_and_is_not_found_otherwise(env: Env) -> None:
    record_id = record(env)
    for n in (4, 6, 8):
        assert resolve_record_id(env.store.conn, record_id[: 3 + n]) == record_id
    other = "rp-" + ("aaaa" if record_id[3:7] != "aaaa" else "bbbb")
    with pytest.raises(CliError) as err:
        resolve_record_id(env.store.conn, other)
    assert err.value.code == "not_found"


def test_a_prefix_that_matches_two_records_is_ambiguous(env: Env) -> None:
    record_id = record(env)
    clone(env.store, record_id, record_id[:7] + "zzzz"[: 11 - 7], env.queued())
    assert resolve_record_id(env.store.conn, record_id) == record_id  # a full id is exact
    with pytest.raises(CliError) as err:
        resolve_record_id(env.store.conn, record_id[:7])
    assert err.value.code == "ambiguous" and err.value.exit_code == 21


@pytest.mark.parametrize("text", ["rp-", "rp-abc", "rp-ABCD", "rp-abcdefghi", "rd-abcd", "x"])
def test_a_malformed_pending_id_is_a_usage_error(env: Env, text: str) -> None:
    with pytest.raises(CliError) as err:
        resolve_record_id(env.store.conn, text)
    assert err.value.code == "usage"


# ---- the stored files and their checks -------------------------------------------------------


def stored_file(store: Store, record_id: str, sha: str) -> Path:
    assert store.source is not None
    return store.source.path / "files" / record_id / sha


def test_the_stored_text_is_read_back_and_checked(env: Env) -> None:
    record_id = record(env)
    rec = get_record(env.store.conn, record_id)
    assert rec is not None and env.store.source is not None
    text = pending.read_text(env.store.source, rec)
    assert (text.diff, text.message, text.replies) == (DIFF, "Rename x", ("Renamed it.",))


@pytest.mark.parametrize("which", ["diff", "message", "reply"])
def test_a_stored_file_that_differs_from_its_record_is_state_unsafe(env: Env, which: str) -> None:
    record_id = record(env)
    rec = get_record(env.store.conn, record_id)
    assert rec is not None and env.store.source is not None
    sha = {
        "diff": rec.diff_file_sha256,
        "message": rec.message_sha256,
        "reply": rec.replies[0].body_sha256,
    }[which]
    assert sha is not None
    stored_file(env.store, record_id, sha).write_bytes(b"changed")
    with pytest.raises(CliError) as err:
        pending.read_text(env.store.source, rec)
    assert err.value.code == "state_unsafe"


def test_a_missing_stored_file_is_state_unsafe(env: Env) -> None:
    record_id = record(env)
    rec = get_record(env.store.conn, record_id)
    assert rec is not None and env.store.source is not None and rec.diff_file_sha256 is not None
    stored_file(env.store, record_id, rec.diff_file_sha256).unlink()
    with pytest.raises(CliError) as err:
        pending.read_text(env.store.source, rec)
    assert err.value.code == "state_unsafe"


def test_a_content_hash_that_does_not_match_its_parts_is_state_unsafe(env: Env) -> None:
    record_id = record(env)
    with env.store.transaction() as conn:
        conn.execute("UPDATE records SET content_sha256 = ?", ("0" * 64,))
    rec = get_record(env.store.conn, record_id)
    assert rec is not None and env.store.source is not None
    with pytest.raises(CliError) as err:
        pending.read_text(env.store.source, rec)
    assert err.value.code == "state_unsafe"


def test_the_files_of_two_records_are_kept_apart(env: Env) -> None:
    a = record(env)
    with env.store.transaction() as conn:  # a PR has one open record: end the first
        conn.execute("UPDATE records SET state = 'rejected', ended_at = 1")
        conn.execute(
            "UPDATE comments SET state = 'unhandled', round = NULL, delivered_sha256 = NULL,"
            " delivered_from = NULL, handled_sha256 = NULL"
        )
    b = record(
        env,
        art=artifact(commit_message="Another message", replies=(Reply(C1, "Other reply."),)),
        stored=stored_diff(DIFF + b"+other\n"),
    )
    assert env.store.source is not None
    files = env.store.source.path / "files"
    digests = {}
    for record_id in (a, b):
        rec = get_record(env.store.conn, record_id)
        assert rec is not None and rec.diff_file_sha256 is not None
        digests[record_id] = {rec.diff_file_sha256, rec.message_sha256} | {
            r.body_sha256 for r in rec.replies
        }
        assert {p.name for p in (files / record_id).iterdir()} == digests[record_id]
    assert not digests[a] & digests[b]


# ---- show and pending through the CLI --------------------------------------------------------


def seed_record(h: Harness, **over: Any) -> str:
    """The record of a round of PR7 made through the module, as the job does."""
    rid = h.rounds.create(PR7).id
    h.rounds.start(rid, (C1,), head_sha=HEAD)
    art = over.get("art") or artifact()
    stored = over.get("stored") or stored_diff()
    record_id = new_record_id()
    state = h.store.source
    assert state is not None
    files = store_files(state, record_id, stored, art)
    h.rounds.to_pending(
        rid,
        extra=lambda conn, row: insert_record(
            conn,
            record_id=record_id,
            round_id=rid,
            repo="h/org/repo",
            artifact=art,
            stored=stored,
            files=files,
            delivered=row.comment_ids,
            ttl_seconds=3600.0,
            now=1_700_000_000.0,
        ),
    )
    return record_id


def test_pending_lists_open_records_with_a_fixed_summary(
    capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    _, doc, _ = run(capsys, "pending", config=config)
    assert doc == {"pending": []}
    record_id = seed_record(seeded)
    code, doc, _ = run(capsys, "pending", config=config)
    assert code == 0
    valid("pending", doc)
    (row,) = doc["pending"]
    assert row["id"] == record_id and row["state"] == "pending" and row["target"] == PR7
    assert row["summary"] == "1 reply, 1 file changed (+1 -1)"
    assert (row["files_changed"], row["reply_count"], row["action"]) == (1, 1, "push_and_reply")
    assert row["diff_sha256"] == digest(DIFF) and row["expires"] == "2023-11-14T23:13:20.000000Z"


def test_pending_does_not_open_a_stored_file(
    capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    record_id = seed_record(seeded)
    rec = get_record(seeded.store.conn, record_id)
    assert rec is not None
    stored_file(seeded.store, record_id, rec.message_sha256).write_bytes(b"x")
    assert run(capsys, "pending", config=config)[0] == 0
    assert run(capsys, "show", record_id, config=config)[0] == 12  # show does


def test_pending_lists_only_open_records(
    capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    seed_record(seeded)
    with seeded.store.transaction() as conn:
        conn.execute("UPDATE records SET state = 'rejected', ended_at = 1")
    assert run(capsys, "pending", config=config)[1] == {"pending": []}


def test_show_prints_the_record_in_full_sanitized_with_the_counts(
    capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    art = artifact(replies=(Reply(C1, "Done ‮éé\x1b[31m"),), commit_message="Msg é")
    record_id = seed_record(seeded, art=art)
    code, doc, _ = run(capsys, "show", record_id, config=config)
    assert code == 0
    valid("show", doc)
    item = doc["pending"]
    assert doc["object_type"] == "pending" and item["id"] == record_id
    assert "‮" not in json.dumps(item, ensure_ascii=False)
    assert "<U+202E>" in item["replies"][0]["body"] and "<U+001B>" in item["replies"][0]["body"]
    assert (doc["non_ascii_added"], doc["non_ascii_message"]) == (1, 1)
    assert doc["non_ascii_replies"] == [{"comment_id": C1, "count": 3}]
    assert "café" in doc["diff"] and item["no_reply_comment_ids"] == []
    assert item["content_sha256"] == pending.get_record(seeded.store.conn, record_id).content_sha256  # type: ignore[union-attr]
    assert item["flags"] == [] and item["state"] == "pending" and item["edited"] is False


def test_show_cuts_neither_the_message_nor_a_reply_where_markers_expand_the_text(
    capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    hidden = "\u200b" * 600  # each becomes an 8-character marker: 4800 characters sanitized
    long_hidden = "\u200b" * 9000  # 72000 characters sanitized, over the old 65536 cap
    art = artifact(
        replies=(Reply(C1, long_hidden + "\nREPLY-TAIL"),),
        commit_message=f"Msg\n\n{hidden}\nSigned-off-by: TRAILER-TAIL",
    )
    record_id = seed_record(seeded, art=art)
    _, doc, _ = run(capsys, "show", record_id, config=config)
    item = doc["pending"]
    assert item["commit_message"].endswith("TRAILER-TAIL")
    assert item["replies"][0]["body"].endswith("REPLY-TAIL")
    out = run_human(capsys, config, record_id)
    # the human text shows the message as committed (the 4800-character line is over the body
    # limit, so it is cut at the line boundary); the reply is not cut
    assert "commit message as committed" in out and "Msg" in out
    assert "REPLY-TAIL" in out


def test_show_lists_the_comments_that_got_no_reply_and_the_flags(
    capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    flags = (Flag("src/a\x1b.py", "off_limits", None),)
    record_id = seed_record(seeded, art=artifact(replies=()), stored=stored_diff(flags=flags))
    _, doc, _ = run(capsys, "show", record_id, config=config)
    valid("show", doc)
    assert doc["pending"]["no_reply_comment_ids"] == [C1]
    assert doc["pending"]["flags"] == [
        {"where": "src/a<U+001B>.py", "cause": "off_limits", "line": None}
    ]
    out = run_human(capsys, config, record_id)
    assert "comments with no reply" in out and C1 in out and "off_limits" in out
    assert "agent-written, untrusted" in out and "\x1b" not in out


def run_human(capsys: pytest.CaptureFixture[str], config: Path, text: str) -> str:
    from review_respond.cli import main

    assert main(["show", text, "--config", str(config)]) == 0
    return capsys.readouterr().out


def test_show_of_a_record_with_a_changed_stored_file_exits_12_state_unsafe(
    capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    record_id = seed_record(seeded)
    rec = get_record(seeded.store.conn, record_id)
    assert rec is not None and rec.diff_file_sha256 is not None
    stored_file(seeded.store, record_id, rec.diff_file_sha256).write_bytes(DIFF + b"+evil\n")
    code, doc, _ = run(capsys, "show", record_id, config=config)
    assert code == 12 and doc["error"]["code"] == "state_unsafe"


def test_show_by_prefix_not_found_ambiguous_and_malformed(
    capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    record_id = seed_record(seeded)
    assert run(capsys, "show", record_id[:7], config=config)[1]["pending"]["id"] == record_id
    code, doc, _ = run(capsys, "show", "rp-aaaaaaaa", config=config)
    assert code == 10 and doc["error"]["code"] == "not_found"
    code, doc, _ = run(capsys, "show", "rp-aaa/b", config=config)
    assert code == 2  # holds a "/": read as a (malformed) PR reference, never as an id
    code, doc, _ = run(capsys, "show", "rp-abc", config=config)
    assert code == 2 and doc["error"]["code"] == "usage"


def test_show_of_an_ambiguous_prefix_exits_21(
    capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    first = seed_record(seeded)
    clone(seeded.store, first, first[:7] + "zzzz"[: 11 - 7], seeded.rounds.create(PR7).id)
    code, doc, _ = run(capsys, "show", first[:7], config=config)
    assert code == 21 and doc["error"]["code"] == "ambiguous"


def test_a_pending_pr_shows_its_pending_id_in_list_and_show(
    capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    record_id = seed_record(seeded)
    _, doc, _ = run(capsys, "list", config=config)
    (row,) = [p for p in doc["prs"] if p["pr"] == PR7]
    assert row["state"] == "pending" and row["pending_id"] == record_id
    valid("list", doc)
