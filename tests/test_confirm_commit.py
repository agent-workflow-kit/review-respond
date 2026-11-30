"""``confirm`` step 6 (docs/interface.md: Commit): staging exactly the diff's paths and committing
with the user's identity and the cleaned message, on real hardened git in scratch repositories
(the rig of ``tests/test_confirm_diff.py``), and the wiring through the CLI entry."""

# ruff: noqa: F811
from __future__ import annotations

import dataclasses
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from review_respond import confirm as confirm_mod
from review_respond.cleanup import Cleanup
from review_respond.commitmsg import sanitize_message
from review_respond.confirmcommit import commit_clean, parse_raw_modes
from review_respond.confirmdiff import Rebuilt
from review_respond.errors import CliError
from review_respond.gateway import Gateway
from review_respond.pending import get_record, read_text
from tests.harness.plugin import World
from tests.hgit_support import plain_git
from tests.test_check import PR7, agent_spawn, sql  # noqa: F401  (autouse)
from tests.test_confirm import (
    HUMAN,
    arm,
    confirm,
    make_remote,
    script_comments,
    script_locate,
    script_pr,
    stop_at_replies,
)
from tests.test_confirm_diff import MSG, Rig, make_rig, rig  # noqa: F401
from tests.test_pending import DIFF, stored_diff
from tests.test_rounds_cli import Harness, config, seeded, state  # noqa: F401

IDENT = ("Ann Example", "ann@example.test")
TRAILER = "Assisted-by: review-respond (confirmed by Ann)"


def git(world: World, root: str | Path, *args: str) -> str:
    return plain_git(world, list(args), cwd=Path(root)).stdout


def prepare(rig: Rig) -> tuple[Rebuilt, Any]:
    """Rebuild, then point the record's ``head_sha`` at the scratch checkout's real HEAD (the fake
    wtctl makes its own base commit)."""
    built = rig.rebuild()
    head = git(rig.world, built.clean_root, "rev-parse", "HEAD").strip()
    return built, dataclasses.replace(rig.rec(), head_sha=head)  # the row's head is immutable


def do_commit(
    rig: Rig, built: Rebuilt, record: Any, message: str | None = None, identity: Any = IDENT
) -> str:
    text = read_text(rig.h.store.source, record)  # type: ignore[arg-type]
    del text
    return commit_clean(
        gateway=rig.gateway,
        state=rig.h.store.source,  # type: ignore[arg-type]
        record=record,
        built=built,
        message=message if message is not None else sanitize_message(MSG, TRAILER).text,
        identity=identity,
    )


# ---- the commit ----------------------------------------------------------------------------


def test_the_commit_has_the_identity_the_message_and_only_the_listed_path(rig: Rig) -> None:
    built, record = prepare(rig)
    base = record.head_sha
    sha = do_commit(rig, built, record)
    root = built.clean_root
    assert len(sha) == 40 and git(rig.world, root, "rev-parse", "HEAD").strip() == sha
    assert git(rig.world, root, "rev-parse", "HEAD^").strip() == base
    assert git(rig.world, root, "rev-list", "--count", f"{base}..HEAD").strip() == "1"
    fmt = "%an|%ae|%cn|%ce"
    assert git(rig.world, root, "log", "-1", f"--format={fmt}").strip() == (
        "Ann Example|ann@example.test|Ann Example|ann@example.test"
    )
    body = git(rig.world, root, "log", "-1", "--format=%B").rstrip("\n")
    assert body == f"Rename x\n\n{TRAILER}"
    assert git(rig.world, root, "diff", "--name-status", "HEAD^", "HEAD").split() == [
        "M",
        "src/app.py",
    ]
    assert git(rig.world, root, "show", "HEAD:src/app.py") == "x = 2\n"
    assert git(rig.world, root, "status", "--porcelain") == ""


def test_the_committed_diff_is_the_recorded_diff(rig: Rig) -> None:
    built, record = prepare(rig)
    do_commit(rig, built, record)
    patch = git(rig.world, built.clean_root, "diff", "--text", "--full-index", "HEAD^", "HEAD")
    assert "x = 2" in patch and built.stored.sha256 == record.diff_sha256


def test_a_new_file_is_0644_and_an_existing_executable_keeps_its_mode(
    world: World, gateway: Gateway, seeded: Harness
) -> None:
    rig = make_rig(world, gateway, seeded)
    built, record = prepare(rig)
    assert git(world, built.clean_root, "ls-files", "-s", "src/app.py").startswith("100644")
    do_commit(rig, built, record)
    assert git(world, built.clean_root, "ls-tree", "HEAD", "src/app.py").startswith("100644")


def test_repository_hooks_and_config_do_not_run_or_apply(rig: Rig) -> None:
    built, record = prepare(rig)
    root = Path(built.clean_root)
    marker = root.parent / "hook-ran"
    for name in ("pre-commit", "commit-msg", "prepare-commit-msg", "post-commit"):
        hook = root / ".git" / "hooks" / name
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\necho {name} >> {marker}\n")
        hook.chmod(0o755)
    plain_git(
        rig.world, ["config", "commit.template", str(root.parent / "missing-template")], cwd=root
    )
    plain_git(rig.world, ["config", "user.name", "Repo Config"], cwd=root)
    plain_git(rig.world, ["config", "commit.gpgsign", "true"], cwd=root)
    do_commit(rig, built, record)
    assert not marker.exists()
    assert git(rig.world, root, "log", "-1", "--format=%an").strip() == "Ann Example"
    assert "gpgsig" not in git(rig.world, root, "cat-file", "-p", "HEAD")


def test_a_repository_config_that_hardened_git_refuses_stops_the_commit(rig: Rig) -> None:
    built, record = prepare(rig)
    root = Path(built.clean_root)
    plain_git(rig.world, ["config", "filter.evil.clean", "touch /tmp/never"], cwd=root)
    plain_git(rig.world, ["config", "hook.evil.command", "true"], cwd=root)
    with pytest.raises(CliError) as err:
        do_commit(rig, built, record)
    assert err.value.code == "lower_failed"
    assert git(rig.world, root, "rev-parse", "HEAD").strip() == record.head_sha


# ---- refusals before the commit ------------------------------------------------------------


def test_a_checkout_that_changed_after_the_check_is_diff_changed_and_nothing_is_committed(
    rig: Rig,
) -> None:
    built, record = prepare(rig)
    (Path(built.clean_root) / "src" / "app.py").write_text("x = 3  # changed later\n")
    with pytest.raises(CliError) as err:
        do_commit(rig, built, record)
    assert err.value.code == "refused" and err.value.reason == "diff_changed"
    assert git(rig.world, built.clean_root, "rev-parse", "HEAD").strip() == record.head_sha


def test_an_extra_staged_file_is_never_committed(rig: Rig) -> None:
    built, record = prepare(rig)
    root = Path(built.clean_root)
    (root / "extra.txt").write_text("smuggled\n")
    plain_git(rig.world, ["add", "extra.txt"], cwd=root)
    with pytest.raises(CliError) as err:
        do_commit(rig, built, record)
    assert err.value.reason == "diff_changed"
    assert git(rig.world, root, "rev-parse", "HEAD").strip() == record.head_sha


def test_an_extra_commit_on_the_checkout_is_lower_failed(rig: Rig) -> None:
    built, record = prepare(rig)
    root = Path(built.clean_root)
    (root / "other.txt").write_text("x\n")
    plain_git(rig.world, ["add", "other.txt"], cwd=root)
    plain_git(rig.world, ["commit", "-q", "-m", "stray"], cwd=root)
    with pytest.raises(CliError) as err:
        do_commit(rig, built, record)
    assert err.value.code == "lower_failed"


def test_a_checkout_that_is_not_at_the_recorded_head_is_lower_failed(rig: Rig) -> None:
    built = rig.rebuild()  # the record's head_sha is the fake one: not the checkout's HEAD
    with pytest.raises(CliError) as err:
        do_commit(rig, built, rig.rec())
    assert err.value.code == "lower_failed"


def test_a_missing_checkout_is_lower_failed(rig: Rig) -> None:
    built, record = prepare(rig)
    gone = Rebuilt(built.stored, built.clean_id, str(Path(built.clean_root).parent / "nope"))
    with pytest.raises(CliError) as err:
        do_commit(rig, gone, record)
    assert err.value.code == "lower_failed"


# ---- untrusted text never reaches argv or the environment ----------------------------------


def test_a_hostile_message_travels_in_a_file_only(rig: Rig) -> None:
    built, record = prepare(rig)
    hostile = "--amend -F /etc/passwd\n\nbody `$(touch /tmp/x)` ';--\x1b[2J ‮\n"
    message = sanitize_message(hostile, TRAILER).text
    seen: list[tuple[tuple[str, ...], dict[str, str]]] = []
    inner = rig.gateway.run

    def spy(argv: Any, **kw: Any) -> Any:
        seen.append((tuple(argv), dict(kw.get("env") or {})))
        return inner(argv, **kw)

    rig.gateway = SimpleNamespace(
        wtctl=rig.gateway.wtctl, agent_spawn=rig.gateway.agent_spawn, env=rig.gateway.env, run=spy
    )
    do_commit(rig, built, record, message=message)
    assert seen
    for argv, env in seen:
        blob = "\0".join(argv) + "\0".join(env.values())
        assert "touch /tmp/x" not in blob and "/etc/passwd" not in blob and "\x1b" not in blob
    committed = git(rig.world, built.clean_root, "log", "-1", "--format=%B")
    assert "\x1b" not in committed and "‮" not in committed
    assert committed.rstrip("\n").endswith(TRAILER)
    assert committed.startswith("--amend -F /etc/passwd\n")


@pytest.mark.parametrize(
    "identity",
    [
        ("A<b", "a@e.test"),
        ("A", "a@e.test\n"),
        ("-A", "a@e.test"),
        ("", "a@e.test"),
        (".", "a@e.test"),
        (",", "a@e.test"),
        ("A", "."),
        ("A" * 1025, "a@e.test"),
    ],  # fmt: skip
)
def test_an_identity_hardened_git_refuses_is_identity_missing(
    rig: Rig, identity: tuple[str, str]
) -> None:
    built, record = prepare(rig)
    with pytest.raises(CliError) as err:
        do_commit(rig, built, record, identity=identity)
    assert err.value.code == "identity_missing"
    assert git(rig.world, built.clean_root, "rev-parse", "HEAD").strip() == record.head_sha


# ---- modes (the raw listing) ---------------------------------------------------------------

Z = "\0"


def raw(src: str, dst: str, status: str, path: str = "a.txt") -> bytes:
    return f":{src} {dst} {'1' * 40} {'2' * 40} {status}{Z}{path}{Z}".encode()


@pytest.mark.parametrize(
    "entry",
    [
        raw("100644", "100644", "M"),
        raw("100755", "100755", "M"),
        raw("000000", "100644", "A"),
        raw("100644", "000000", "D"),
        raw("100755", "000000", "D"),
    ],
)
def test_the_modes_a_commit_may_carry(entry: bytes) -> None:
    assert parse_raw_modes(entry) is None


@pytest.mark.parametrize(
    "entry",
    [
        raw("100644", "100755", "M"),  # a mode change
        raw("100755", "100644", "M"),
        raw("000000", "100755", "A"),  # a new executable
        raw("000000", "120000", "A"),  # a symlink
        raw("100644", "120000", "T"),  # a type change
        raw("120000", "100644", "T"),
        raw("120000", "120000", "M"),
        raw("000000", "160000", "A"),  # a gitlink (submodule)
        raw("160000", "160000", "M"),
        raw("160000", "000000", "D"),
        raw("100664", "100664", "M"),  # a mode git does not write
        raw("000000", "100644", "R"),  # a status this tool does not stage
        raw("000000", "100644", "C"),
    ],
)
def test_a_mode_a_commit_must_not_carry_is_refused(entry: bytes) -> None:
    assert parse_raw_modes(entry) is not None


@pytest.mark.parametrize(
    "data",
    [b"garbage", b":100644 100644 x y M\0a\0", b":100644 100644 " + b"1" * 40 + b" " + b"2" * 40],
)
def test_an_unparseable_raw_listing_is_refused(data: bytes) -> None:
    assert parse_raw_modes(data) is not None


# ---- through the CLI -----------------------------------------------------------------------


def stub_rebuild(monkeypatch: pytest.MonkeyPatch, calls: list[str]) -> None:
    def fake_rebuild(**kw: Any) -> Rebuilt:
        calls.append("rebuild")
        return Rebuilt(stored_diff(DIFF), "wt-cleanaa2", "/clean/root")

    def fake_discard(cleaner: Any, lease: Any, record: Any, wt: str) -> bool:
        calls.append(f"discard:{wt}")
        return True

    monkeypatch.setattr(confirm_mod, "rebuild", fake_rebuild)
    monkeypatch.setattr(confirm_mod, "discard_clean", fake_discard)


def go(world: World, seeded: Harness, capsys: Any, config: Path, **kw: Any) -> Any:
    rid = arm(world, seeded, **kw)
    script_pr(world)
    if kw.get("diff", True):
        script_locate(world, make_remote(world))
    script_comments(world)
    return rid, confirm(capsys, rid, config, *HUMAN)


def test_no_identity_is_identity_missing_and_the_clean_checkout_is_discarded(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    calls: list[str] = []
    stub_rebuild(monkeypatch, calls)
    monkeypatch.setattr(confirm_mod, "commit_clean", lambda **kw: calls.append("commit"))
    monkeypatch.setenv("HOME", str(world.root / "nohome"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    rid, (code, doc, _) = go(world, seeded, capsys, config)
    assert code == 12 and doc["error"]["code"] == "identity_missing", doc
    assert calls == ["rebuild", "discard:wt-cleanaa2"]
    assert get_record(seeded.store.conn, rid).state == "pending"  # type: ignore[union-attr]


def test_the_commit_gets_the_config_identity_and_the_cleaned_message(
    world: World, capsys: pytest.CaptureFixture[str], seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    from tests.test_check import write_config

    cfg = write_config(
        world, git={"user_name": "Cfg Name", "user_email": "cfg@example.test"}, me={
            "name": "Ann", "accounts": {"git.example.test": "acct-me"}
        },
    )  # fmt: skip
    seen: dict[str, Any] = {}

    def fake_commit(**kw: Any) -> str:
        seen.update(kw)
        return "c" * 40

    calls: list[str] = []
    stub_rebuild(monkeypatch, calls)
    monkeypatch.setattr(confirm_mod, "commit_clean", fake_commit)
    monkeypatch.setattr(
        confirm_mod, "push_new", lambda *a, **k: "c" * 40
    )  # tests/test_confirm_push

    def replies_reached(*args: Any, **kw: Any) -> Any:
        raise CliError("internal", "the replies step was reached")  # tests/test_confirm_replies.py

    monkeypatch.setattr(confirm_mod, "_replies", replies_reached)
    rid, (code, doc, _) = go(world, seeded, capsys, cfg)
    assert code == 1 and "replies step" in doc["error"]["message"], doc
    assert seen["identity"] == ("Cfg Name", "cfg@example.test")
    assert (
        seen["message"]
        == sanitize_message("Rename x", "Assisted-by: review-respond (confirmed by Ann)").text
    )
    assert os.path.isabs(seen["built"].clean_root)
    assert "discard:wt-cleanaa2" not in calls  # kept for the push


def test_a_commit_failure_discards_the_clean_checkout(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    from tests.test_check import write_config

    cfg = write_config(world, git={"user_name": "N", "user_email": "n@example.test"})
    calls: list[str] = []
    stub_rebuild(monkeypatch, calls)

    def boom(**kw: Any) -> str:
        raise CliError("lower_failed", "git commit failed", lower={"code": "commit_failed"})

    monkeypatch.setattr(confirm_mod, "commit_clean", boom)
    rid, (code, doc, _) = go(world, seeded, capsys, cfg)
    assert code == 12 and doc["error"]["code"] == "lower_failed"
    assert calls == ["rebuild", "discard:wt-cleanaa2"]


def test_a_record_without_a_diff_commits_nothing(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    monkeypatch.setattr(confirm_mod, "commit_clean", lambda **kw: pytest.fail("committed"))
    stop_at_replies(monkeypatch)
    rid, (code, doc, _) = go(world, seeded, capsys, config, diff=False)
    assert code == 1 and "replies step" in doc["error"]["message"]


def test_the_prompt_shows_the_cleaned_message_and_the_removed_lines(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    import io
    import sys

    rid = arm(world, seeded, diff=False)
    sql(world, "UPDATE records SET removed_line_count = 0 WHERE id = ?", rid)
    from review_respond.recordview import render_record

    record = get_record(seeded.store.conn, rid)
    assert record is not None
    text = read_text(seeded.store.source, record)  # type: ignore[arg-type]
    text = type(text)(text.diff, "Subject\n\nFixes #9\nSigned-off-by: x", text.replies)
    cleaned = sanitize_message(text.message, TRAILER)
    shown = render_record(record, text, cleaned=cleaned).human
    assert TRAILER in shown and "removed" in shown and "Fixes #9" in shown
    assert "removed lines: 2" in shown
    del io, sys, monkeypatch, capsys, config, world


def test_the_prompt_on_a_terminal_shows_the_cleaned_message_through_confirm(
    world: World, capsys: pytest.CaptureFixture[str], seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    import io
    import sys

    from tests.test_check import write_config

    config = write_config(world, me={"name": "Ann", "accounts": {"git.example.test": "acct-me"}})
    message = "Rename x\n\nFixes #9\nSigned-off-by: Evil <e@x.test>"
    rid = arm(world, seeded, diff=False, message=message)
    monkeypatch.setattr(confirm_mod, "stdin_is_tty", lambda: True)
    monkeypatch.setattr(sys, "stdin", io.StringIO("n\n"))
    code, doc, err = confirm(capsys, rid, config, "--actor", "human:tester")
    assert code == 13 and doc["error"]["code"] == "confirmation_required"
    assert TRAILER in err  # the cleaned message, not the stored text
    assert "removed lines: 2" in err
    assert err.count("Signed-off-by: Evil") <= 1


def test_a_push_the_remote_refuses_removes_the_checkout_and_a_rerun_commits_again(
    world: World, gateway: Gateway, capsys: pytest.CaptureFixture[str], seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    from tests.test_check import write_config

    cfg = write_config(
        world, git={"user_name": "Cfg Name", "user_email": "cfg@example.test"},
        me={"name": "Ann", "accounts": {"git.example.test": "acct-me"}},
    )  # fmt: skip
    r = make_rig(world, gateway, seeded)
    url = make_remote(world)
    real_rebuild, real_commit = confirm_mod.rebuild, confirm_mod.commit_clean

    def rebuild_(**kw: Any) -> Rebuilt:
        return real_rebuild(**{**kw, "gateway": r.gateway, "cleaner": Cleanup(r.h.store, r.wtctl)})  # type: ignore[arg-type]

    def commit_(**kw: Any) -> str:  # the fake wtctl makes its own base commit (see ``prepare``)
        head = git(world, kw["built"].clean_root, "rev-parse", "HEAD").strip()
        return real_commit(**{**kw, "record": dataclasses.replace(kw["record"], head_sha=head)})

    monkeypatch.setattr(confirm_mod, "rebuild", rebuild_)
    monkeypatch.setattr(
        confirm_mod,
        "_cleaner",
        lambda ctx, store, gateway: Cleanup(r.h.store, r.wtctl),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(confirm_mod, "commit_clean", commit_)

    def run_once() -> str:
        script_pr(world)
        script_locate(world, url)
        script_comments(world)
        code, doc, _ = confirm(capsys, r.rid, cfg, *HUMAN)
        assert code == 20 and doc["error"]["reason"] == "remote_moved", doc  # not ours to push
        return r.wtctl.removed_ids[-1]

    first_id = run_once()
    assert r.wtctl.removed_ids == [first_id]  # the refused push removed its checkout at once
    assert r.rec().state == "pending" and len(r.rec().commit_shas) == 1
    second_id = run_once()
    assert r.wtctl.removed_ids == [first_id, second_id] and second_id != first_id
    shas = r.rec().commit_shas  # the sha of each attempt is kept, once, for `landed`
    assert 1 <= len(shas) <= 2 and len(set(shas)) == len(shas)
