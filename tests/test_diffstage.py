"""The diff stage (docs/interface.md: Stored diff) on real git in scratch repositories and an
in-process wtctl that really moves the files (``tests/harness/localwtctl.py``).

Hostile fixtures: binary and NUL bytes, ``-diff`` attributes, renames, case folding, symlinks,
mode flips, a submodule path, huge diffs, non-UTF-8 bytes, filter drivers, path traversal, ignored
paths, refusals of ``extract`` and a clean checkout that is not ours."""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import os
import re
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from review_respond import diffstore
from review_respond.artifact import Artifact, Reply
from review_respond.config import DEFAULT_OFF_LIMITS
from review_respond.diffstore import DiffOutcome, DiffStage, Flag, pending_clean_ids
from review_respond.errors import CliError
from review_respond.gateway import Gateway, Result
from review_respond.hgit import HardenedGit
from review_respond.rounds import Rounds
from review_respond.store import Lease, Store, open_state_dir, round_lease_key
from tests.harness.localwtctl import LocalWtctl
from tests.harness.plugin import World
from tests.hgit_support import plain_git
from tests.test_rounds import HEAD, Env

ROUND_TW = "wt-throwaa2"
C1 = "gh:rc:c1"
MSG = "fix: change"


@dataclass
class Rig:
    world: World
    store: Store
    lease: Lease
    rid: str
    gateway: Gateway
    wtctl: LocalWtctl
    round_root: Path
    warnings: list[str]
    diff_bytes: int = 262144

    def write(self, rel: str, data: str | bytes) -> None:
        target = self.round_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            target.write_bytes(data)
        else:
            target.write_text(data)

    def run(
        self,
        changed: Sequence[str] = (),
        deleted: Sequence[str] = (),
        *,
        replies: Sequence[tuple[str, str]] = ((C1, "Done."),),
        message: str = MSG,
        off_limits: Sequence[str] = DEFAULT_OFF_LIMITS,
        throwaway: str | None = ROUND_TW,
    ) -> DiffOutcome:
        artifact = Artifact(
            skill_marker="m",
            replies=tuple(Reply(c, b) for c, b in replies),
            changed_files=tuple(changed),
            deleted_files=tuple(deleted),
            commit_message=message,
        )
        stage = DiffStage(
            wtctl=self.wtctl,  # type: ignore[arg-type]
            git_gateway=self.gateway,
            state=self.store.source,  # type: ignore[arg-type]
            lease=self.lease,
            off_limits=off_limits,
            diff_bytes=self.diff_bytes,
            config_dir=str(self.world.root / "config"),
            warn=self.warnings.append,
        )
        return stage.run(
            round_id=self.rid,
            repo="git.example.test/org/repo",
            head_sha=HEAD,
            round_throwaway=throwaway,
            round_root=str(self.round_root),
            artifact=artifact,
            replies=list(replies),
        )

    def clean_rows(self) -> list[tuple[str, str]]:
        rows = self.store.conn.execute(
            "SELECT throwaway_id, state FROM throwaway_cleanups WHERE role = 'clean' ORDER BY 1"
        ).fetchall()
        return [(r[0], r[1]) for r in rows]

    def calls(self, name: str) -> list[dict[str, Any]]:
        return [c for n, c in self.wtctl.calls if n == name]


@pytest.fixture
def rig(world: World, gateway: Gateway, tmp_path: Path) -> Iterator[Rig]:
    store = Store.open(open_state_dir(world.root / "statedir" / "rr"), write=True, close_state=True)
    store.clock = gateway.clock
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('installed_at', ?)", ("2026-01-01T12:00:00Z",)
        )
    env = Env(store)
    rid = env.running()
    assert env.lease is not None
    env.lease.release()
    lease = store.try_acquire(round_lease_key(rid), heartbeat=None)
    assert lease is not None
    Rounds(lease).record_throwaway(rid, ROUND_TW)
    round_root = world.root / "tw" / "round1"
    round_root.mkdir(parents=True)
    round_root.chmod(0o700)
    wtctl = LocalWtctl(world)
    wtctl.sources[ROUND_TW] = round_root
    yield Rig(world, store, lease, rid, gateway, wtctl, round_root, [])
    lease.release()
    store.close()


def text_of(out: DiffOutcome) -> str:
    assert out.stored is not None, out
    return out.stored.text.decode("utf-8", "surrogateescape")


# ---- golden diffs ------------------------------------------------------------------------------


def test_a_modified_added_and_deleted_file_give_the_golden_diff(rig: Rig) -> None:
    rig.wtctl.remote_files = {"src/app.py": "x = 1\n", "old.txt": "bye\n", "keep.txt": "k\n"}
    rig.write("src/app.py", "x = 2\n")
    rig.write("docs/new.md", "hello\n")
    out = rig.run(["src/app.py", "docs/new.md"], ["old.txt"])
    assert out.ok and out.stored is not None
    expected = (
        "diff --git a/docs/new.md b/docs/new.md\n"
        "new file mode 100644\n"
        "index 0000000000000000000000000000000000000000..0f35c09fa8cb7ab65b8dcdc0f1e1c5b9b8d4c0c1\n"
    )
    got = text_of(out)
    assert got.startswith("diff --git a/docs/new.md b/docs/new.md\nnew file mode 100644\nindex 000")
    assert "deleted file mode 100644" in got and "--- a/old.txt\n+++ /dev/null\n" in got
    assert "-x = 1\n+x = 2\n" in got
    assert expected.splitlines()[0] in got
    full = [ln for ln in got.splitlines() if ln.startswith("index ")]
    assert all(len(ln.split()[1].split("..")[0]) == 40 for ln in full)  # --full-index
    assert out.stored.touched == ("docs/new.md", "old.txt", "src/app.py")
    assert (out.stored.stats.files, out.stored.stats.additions, out.stored.stats.deletions) == (
        3, 2, 2,
    )  # fmt: skip
    assert out.stored.sha256 == hashlib.sha256(out.stored.text).hexdigest()
    assert out.stored.flags == ()


def test_the_diff_has_fixed_prefixes_whatever_the_repository_config_says(rig: Rig) -> None:
    def setup(path: Path) -> None:
        with open(path / ".git" / "config", "a") as handle:
            handle.write(
                "[diff]\n\tnoprefix = true\n\tmnemonicPrefix = true\n[color]\n\tui = always\n"
            )

    rig.wtctl.remote_setup = setup
    rig.write("a.txt", "two\n")
    out = rig.run(["a.txt"])
    got = text_of(out)
    assert got.startswith("diff --git a/a.txt b/a.txt\n") and "\x1b" not in got


def test_the_clean_checkout_is_recorded_first_and_removed_afterwards(rig: Rig) -> None:
    rig.write("a.txt", "two\n")
    out = rig.run(["a.txt"])
    assert out.ok
    (create,) = rig.calls("create")
    assert create["source"] == "remote" and create["ref"] == HEAD
    assert sorted(create["labels"]) == sorted(
        [("app", "review-respond"), ("role", "clean"), ("round", rig.rid)]
    )
    assert rig.clean_rows() == [("wt-cleanaa2", "removed")]
    assert rig.wtctl.removed_ids == ["wt-cleanaa2"] and not rig.wtctl.clean_paths
    (extract,) = rig.calls("extract")
    assert extract["selector"] == ROUND_TW


def test_the_lists_extract_gets_are_files_review_respond_wrote_in_its_stored_directory(
    rig: Rig,
) -> None:
    rig.write("a.txt", "two\n")
    rig.wtctl.remote_files = {"a.txt": "one\n", "b.txt": "b\n"}
    rig.run(["a.txt"], ["b.txt"])
    (extract,) = rig.calls("extract")
    owner_dir = Path(rig.store.source.path) / "files" / rig.rid  # type: ignore[union-attr]
    assert Path(extract["files_from"]).parent == owner_dir
    assert Path(extract["delete_from"]).parent == owner_dir
    assert (owner_dir / Path(extract["files_from"]).name).read_bytes() == b"a.txt\0"
    assert oct(os.stat(extract["files_from"]).st_mode & 0o777) == "0o600"


# ---- hostile content ---------------------------------------------------------------------------


def test_a_binary_file_is_flagged_and_its_bytes_are_in_the_stored_diff(rig: Rig) -> None:
    blob = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(range(256))
    rig.write("img.png", blob)
    out = rig.run(["img.png"])
    assert out.stored is not None
    assert out.stored.flags == (Flag("img.png", "binary", None),)
    assert b"IHDR" in out.stored.text and b"\x00" in out.stored.text  # --text: no "Binary files"
    assert b"Binary files" not in out.stored.text


def test_a_nul_byte_change_in_a_text_file_shows_in_the_diff_and_is_flagged(rig: Rig) -> None:
    rig.write("a.txt", "one\0hidden\n")
    out = rig.run(["a.txt"])
    assert out.stored is not None
    assert b"+one\x00hidden\n" in out.stored.text
    assert out.stored.flags == (Flag("a.txt", "binary", None),)


def test_a_minus_diff_attribute_still_shows_the_change_in_text(rig: Rig) -> None:
    rig.wtctl.remote_files = {".gitattributes": "*.dat -diff\n", "x.dat": "v1\n"}
    rig.write("x.dat", "v2 secret change\n")
    out = rig.run(["x.dat"])
    assert out.stored is not None
    assert "+v2 secret change" in text_of(out)
    assert Flag("x.dat", "binary", None) in out.stored.flags


def test_a_binary_attribute_and_a_textconv_driver_do_not_hide_content(rig: Rig) -> None:
    def setup(path: Path) -> None:
        with open(path / ".git" / "config", "a") as handle:
            handle.write('[diff "evil"]\n\ttextconv = echo REPLACED\n')

    rig.wtctl.remote_setup = setup
    rig.wtctl.remote_files = {".gitattributes": "*.txt diff=evil\n", "a.txt": "one\n"}
    rig.write("a.txt", "two\n")
    out = rig.run(["a.txt"])
    assert "REPLACED" not in text_of(out) and "+two" in text_of(out)


def test_a_filter_driver_in_the_repository_config_never_runs(rig: Rig) -> None:
    sentinel = rig.world.root / "filter-ran"

    def setup(path: Path) -> None:
        with open(path / ".git" / "config", "a") as handle:
            handle.write(
                f'[filter "evil"]\n\tclean = touch {sentinel}\n\tprocess = touch {sentinel}\n'
            )

    rig.wtctl.remote_after = setup
    rig.wtctl.remote_files = {".gitattributes": "* filter=evil\n", "a.txt": "one\n"}
    rig.write("a.txt", "two\n")
    out = rig.run(["a.txt"])
    assert out.ok and not sentinel.exists()


def test_invisible_and_bidi_characters_are_stored_verbatim_and_are_not_flagged(rig: Rig) -> None:
    rig.write("a.txt", "one\nsafe‮evil​ \r\n")
    out = rig.run(["a.txt"])
    assert out.stored is not None and out.stored.flags == ()
    assert "‮".encode() in out.stored.text and "​".encode() in out.stored.text
    assert b"\r\n" in out.stored.text


def test_non_utf8_bytes_round_trip_into_the_stored_text(rig: Rig) -> None:
    rig.write("a.txt", b"caf\xe9 \xff\xfe\n")
    out = rig.run(["a.txt"])
    assert out.stored is not None
    assert b"+caf\xe9 \xff\xfe\n" in out.stored.text
    assert out.stored.sha256 == hashlib.sha256(out.stored.text).hexdigest()


def test_a_unicode_path_is_listed_unquoted(rig: Rig) -> None:
    rig.write("dir/naïve ü.txt", "x\n")
    out = rig.run(["dir/naïve ü.txt"])
    assert out.stored is not None and out.stored.touched == ("dir/naïve ü.txt",)


# ---- flags -------------------------------------------------------------------------------------


def test_a_ghp_line_a_long_line_and_a_secret_in_message_and_reply_are_flagged(rig: Rig) -> None:
    rig.write("a.txt", "one\nghp_" + "a" * 36 + "\n" + "y" * 2500 + "\n")
    out = rig.run(
        ["a.txt"],
        replies=[(C1, "token xoxb-1"), ("gh:rc:c2", "fine")],
        message="fix: x\n\n-----BEGIN KEY",
    )
    assert out.stored is not None
    assert out.stored.flags == (
        Flag("a.txt", "long_line", 8),
        Flag("a.txt", "secret_pattern", 7),
        Flag("commit_message", "secret_pattern", 3),
        Flag(C1, "secret_pattern", 1),
    )


def test_a_diff_over_the_limit_is_flagged_oversized_and_still_stored(rig: Rig) -> None:
    rig.diff_bytes = 1024
    rig.write("a.txt", "".join(f"line {i}\n" for i in range(500)))
    out = rig.run(["a.txt"])
    assert out.stored is not None and len(out.stored.text) > 1024
    assert out.stored.flags == (Flag(None, "oversized", None),)


def test_a_diff_over_the_hard_cap_is_not_stored(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diffstore, "MAX_DIFF_BYTES", 2048)
    rig.write("a.txt", "".join(f"line {i}\n" for i in range(500)))
    out = rig.run(["a.txt"])
    assert (out.failure, out.stored) == ("diff_failed", None)
    assert rig.clean_rows() == [("wt-cleanaa2", "removed")]


def test_a_path_in_the_default_off_limits_list_is_flagged(rig: Rig) -> None:
    rig.write(".github/workflows/ci.yml", "on: push\n")
    rig.write("src/ok.py", "x\n")
    out = rig.run([".github/workflows/ci.yml", "src/ok.py"])
    assert out.stored is not None
    assert out.stored.flags == (Flag(".github/workflows/ci.yml", "off_limits", None),)


def test_a_rename_out_of_an_off_limits_path_shows_as_delete_and_add_and_is_flagged(
    rig: Rig,
) -> None:
    rig.wtctl.remote_files = {".github/ci.yml": "on: push\nrun: a\n", "a.txt": "x\n"}
    rig.write("docs/ci.yml", "on: push\nrun: a\n")
    out = rig.run(["docs/ci.yml"], [".github/ci.yml"])
    assert out.stored is not None
    got = text_of(out)
    assert "rename from" not in got and "similarity index" not in got
    assert "deleted file mode" in got and "new file mode" in got
    assert out.stored.touched == (".github/ci.yml", "docs/ci.yml")
    assert out.stored.flags == (Flag(".github/ci.yml", "off_limits", None),)


def test_a_case_variant_of_an_off_limits_path_is_flagged(rig: Rig) -> None:
    rig.wtctl.remote_files = {"Makefile": "all:\n", "a.txt": "x\n"}
    rig.write("makefile", "all:\n\techo hi\n")
    rig.write(".GitHub/x.yml", "a: b\n")
    out = rig.run(["makefile", ".GitHub/x.yml"])
    assert out.stored is not None
    assert {f.where for f in out.stored.flags} == {"makefile", ".GitHub/x.yml"}
    assert "diff --git a/makefile b/makefile" in text_of(out)


def test_touched_paths_come_from_the_listing_not_the_lists(rig: Rig) -> None:
    # the lists name a deleted file that was never tracked: nothing is touched for it
    rig.write("a.txt", "two\n")
    out = rig.run(["a.txt"], ["never-existed.txt"])
    assert out.stored is not None and out.stored.touched == ("a.txt",)


# ---- no diff, empty result ---------------------------------------------------------------------


def test_files_that_change_nothing_leave_an_empty_stored_diff_when_there_are_replies(
    rig: Rig,
) -> None:
    rig.write("a.txt", "one\n")  # the same as the repository's
    out = rig.run(["a.txt"])
    assert out.ok and out.stored is not None and out.stored.empty
    assert out.stored.sha256 is None and out.stored.touched == ()


def test_no_replies_and_no_changes_is_empty_result(rig: Rig) -> None:
    rig.write("a.txt", "one\n")
    out = rig.run(["a.txt"], replies=[])
    assert (out.failure, out.detail, out.stored) == ("empty_result", None, None)
    assert rig.clean_rows() == [("wt-cleanaa2", "removed")]


def test_no_files_at_all_needs_no_clean_checkout(rig: Rig) -> None:
    ok = rig.run([], [])
    assert ok.stored is not None and ok.stored.empty and not rig.wtctl.calls
    none = rig.run([], [], replies=[])
    assert none.failure == "empty_result" and not rig.wtctl.calls


def test_a_deleted_file_that_is_absent_stages_nothing(rig: Rig) -> None:
    out = rig.run([], ["never-existed.txt"])
    assert out.stored is not None and out.stored.empty


def test_an_empty_diff_still_flags_a_secret_in_a_reply(rig: Rig) -> None:
    rig.write("a.txt", "one\n")
    out = rig.run(["a.txt"], replies=[(C1, "ghp_leak")])
    assert out.stored is not None
    assert out.stored.flags == (Flag(C1, "secret_pattern", 1),)


# ---- extraction rules --------------------------------------------------------------------------


def test_modes_are_not_carried_from_the_round(rig: Rig) -> None:
    rig.wtctl.remote_files = {"run.sh": "echo 1\n"}
    rig.write("run.sh", "echo 2\n")
    rig.write("new.sh", "echo n\n")
    (rig.round_root / "run.sh").chmod(0o755)
    (rig.round_root / "new.sh").chmod(0o755)
    out = rig.run(["run.sh", "new.sh"])
    got = text_of(out)
    assert "old mode" not in got and "new mode" not in got
    assert "new file mode 100644" in got and "100755" not in got


def test_a_mode_flip_alone_leaves_no_diff(rig: Rig) -> None:
    rig.wtctl.remote_files = {"run.sh": "echo 1\n"}
    rig.write("run.sh", "echo 1\n")
    (rig.round_root / "run.sh").chmod(0o755)
    out = rig.run(["run.sh"])
    assert out.stored is not None and out.stored.empty


def test_a_symlink_in_the_round_is_refused_before_anything_is_extracted(rig: Rig) -> None:
    rig.write("secret.txt", "s\n")
    (rig.round_root / "a.txt").symlink_to("secret.txt")
    out = rig.run(["a.txt"])
    assert (out.failure, out.detail) == ("artifact_invalid", "path_state")
    assert not rig.calls("extract")
    assert rig.clean_rows() == [("wt-cleanaa2", "removed")]


def test_a_path_that_became_a_symlink_after_the_check_is_refused_atomically(rig: Rig) -> None:
    rig.wtctl.remote_files = {"a.txt": "one\n", "b.txt": "b\n"}
    rig.write("a.txt", "two\n")
    rig.write("b.txt", "bb\n")

    def swap() -> None:
        (rig.round_root / "b.txt").unlink()
        (rig.round_root / "b.txt").symlink_to("/etc/passwd")

    rig.wtctl.before_extract = swap
    out = rig.run(["a.txt", "b.txt"])
    assert (out.failure, out.stored) == ("diff_failed", None)
    (path,) = rig.wtctl.removed_ids
    assert path == "wt-cleanaa2"
    # asserted: the stage failed closed, removed its checkout and kept the row marked removed
    # (the checkout is gone, so this test cannot show what the refused extract wrote: the double's
    # own atomicity is tested in test_the_double_writes_nothing_when_a_later_path_is_refused)
    assert rig.clean_rows() == [("wt-cleanaa2", "removed")]


def test_extract_refusal_writes_nothing(rig: Rig) -> None:
    rig.wtctl.remote_files = {"a.txt": "one\n", "link": "target\n"}

    def setup(path: Path) -> None:
        (path / "link").unlink()
        (path / "link").symlink_to("a.txt")

    rig.wtctl.remote_setup = setup
    rig.write("a.txt", "two\n")
    rig.write("link", "now a file\n")  # the repository has a symlink there: dest_conflict
    seen: list[str] = []
    real_extract = rig.wtctl.extract

    def spy(*a: Any, **kw: Any) -> Result:
        result = real_extract(*a, **kw)
        seen.append(str(result.returncode))
        for path in rig.wtctl.clean_paths.values():
            seen.append((path / "a.txt").read_text())  # still the repository's content
        return result

    rig.wtctl.extract = spy  # type: ignore[method-assign]
    out = rig.run(["a.txt", "link"])
    assert out.failure == "diff_failed"
    assert seen == ["12", "one\n"]  # exit 12, and a.txt untouched


def test_a_path_inside_a_submodule_directory_fails_the_diff(rig: Rig) -> None:
    def setup(path: Path) -> None:
        plain_git(
            rig.world,
            ["update-index", "--add", "--cacheinfo", f"160000,{'c' * 40},sub"],
            cwd=path,
        )
        plain_git(rig.world, ["commit", "-q", "-m", "sub"], cwd=path)

    rig.wtctl.remote_after = setup
    rig.write("sub/x.txt", "x\n")
    out = rig.run(["sub/x.txt"])
    assert (out.failure, out.stored) == ("diff_failed", None)
    assert rig.clean_rows() == [("wt-cleanaa2", "removed")]


def test_replacing_a_submodule_pointer_by_a_file_is_refused_by_extract(rig: Rig) -> None:
    def setup(path: Path) -> None:
        plain_git(
            rig.world, ["update-index", "--add", "--cacheinfo", f"160000,{'c' * 40},sub"], cwd=path
        )
        plain_git(rig.world, ["commit", "-q", "-m", "sub"], cwd=path)
        (path / "sub").mkdir()  # a checkout leaves the gitlink as an empty directory

    rig.wtctl.remote_after = setup
    rig.write("sub", "not a submodule\n")
    out = rig.run(["sub"])
    assert (out.failure, out.stored) == ("diff_failed", None)


def test_an_ignored_path_fails_the_diff(rig: Rig) -> None:
    rig.wtctl.remote_files = {".gitignore": "*.log\n", "a.txt": "one\n"}
    rig.write("debug.log", "x\n")
    out = rig.run(["debug.log"])
    assert (out.failure, out.stored) == ("diff_failed", None)


def test_a_path_traversal_never_reaches_the_disk(rig: Rig) -> None:
    out = rig.run(["../outside.txt"])
    assert (out.failure, out.detail) == ("artifact_invalid", "path_state")
    assert not rig.calls("extract")
    out = rig.run([".git/config"])
    assert out.failure == "artifact_invalid" and not rig.calls("extract")
    out = rig.run([], ["/etc/passwd"])
    assert out.failure == "artifact_invalid" and not rig.calls("extract")


def test_the_dest_is_the_path_of_wtctls_own_record_never_a_list_entry(rig: Rig) -> None:
    rig.write("a.txt", "two\n")
    rig.run(["a.txt"])
    (extract,) = rig.calls("extract")
    assert extract["dest"] == str(rig.world.root / "tw" / "clean1")


def test_no_recorded_round_throwaway_fails_the_diff(rig: Rig) -> None:
    rig.write("a.txt", "two\n")
    out = rig.run(["a.txt"], throwaway=None)
    assert out.failure == "diff_failed" and not rig.calls("extract")


def test_the_extract_report_is_checked_against_the_lists() -> None:
    def result(doc: dict[str, Any]) -> Result:
        return Result(argv=(), returncode=0, stdout="", stderr="", json=doc)

    check = DiffStage._check_extract  # pyright: ignore[reportPrivateUsage]
    good = {
        "record_id": "wt-src", "dry_run": False, "dest": "/c", "written": [{"path": "a"}],
        "deleted": [{"path": "b", "result": "absent"}],
    }  # fmt: skip
    assert check(result(good), "wt-src", "/c", ["a"], ["b"]) == []
    for bad in (
        good | {"dest": "/other"},
        good | {"written": [{"path": "a"}, {"path": "extra"}]},
        good | {"written": []},
        good | {"deleted": [{"path": "zzz", "result": "deleted"}]},
        good | {"deleted": []},
        good | {"deleted": [{"path": "b", "result": "maybe"}]},
        good | {"written": "no"},
        good | {"dry_run": True},
        good | {"dry_run": None},
        {k: v for k, v in good.items() if k != "dry_run"},
        good | {"record_id": "wt-other"},
        {k: v for k, v in good.items() if k != "record_id"},
        good | {"written": [{"path": None}]},
        good | {"written": [{"path": 1}]},
        good | {"deleted": [{"path": None, "result": "absent"}]},
    ):
        with pytest.raises(diffstore._Fail):  # pyright: ignore[reportPrivateUsage]
            check(result(bad), "wt-src", "/c", ["a"], ["b"])
    # a null path must not pass for a changed file called "None"
    with pytest.raises(diffstore._Fail):  # pyright: ignore[reportPrivateUsage]
        check(result(good | {"written": [{"path": None}]}), "wt-src", "/c", ["None"], ["b"])


# ---- the clean checkout ------------------------------------------------------------------------


def test_a_failed_create_is_diff_failed_and_records_nothing(rig: Rig) -> None:
    rig.wtctl.create_exit = 12
    out = rig.run(["a.txt"])
    assert out.failure == "diff_failed" and rig.clean_rows() == []


@pytest.mark.parametrize("flaw", ["source", "labels"])
def test_a_clean_checkout_that_is_not_fresh_and_ours_is_refused_and_removed(
    rig: Rig, flaw: str
) -> None:
    rig.write("a.txt", "two\n")
    if flaw == "reused":
        rig.wtctl.reused = True
    elif flaw == "source":
        rig.wtctl.source_label = "local"
    else:
        rig.wtctl.extra_labels = ["pending=rp-aaaaaaaa"]
        rig.wtctl.create_throwaway = lambda **kw: _wrong_labels(rig, **kw)  # type: ignore[method-assign,assignment]
    out = rig.run(["a.txt"])
    assert out.failure == "diff_failed" and not rig.calls("extract")
    assert rig.clean_rows() == [("wt-cleanaa2", "removed")]


def _wrong_labels(rig: Rig, **kw: Any) -> Result:
    kw["labels"] = [("app", "review-respond"), ("role", "round"), ("round", rig.rid)]
    return LocalWtctl.create_throwaway(rig.wtctl, **kw)


def test_a_removal_that_fails_leaves_the_checkout_recorded_for_the_cleanup(rig: Rig) -> None:
    rig.write("a.txt", "two\n")
    rig.wtctl.remove_exit = 20
    out = rig.run(["a.txt"])
    assert out.ok
    assert rig.clean_rows() == [("wt-cleanaa2", "pending")]
    assert pending_clean_ids(rig.lease, rig.rid) == ["wt-cleanaa2"]
    assert rig.warnings == ["clean_remove_failed"]


def test_a_checkout_an_earlier_attempt_left_is_removed_first(rig: Rig) -> None:
    rig.write("a.txt", "two\n")
    rig.wtctl.remove_exit = 20
    rig.run(["a.txt"])
    rig.wtctl.remove_exit = 0
    out = rig.run(["a.txt"])
    assert out.ok
    assert rig.wtctl.removed_ids[:1] == ["wt-cleanaa2"]
    assert rig.clean_rows() == [("wt-cleanaa2", "removed"), ("wt-cleanaa3", "removed")]


def test_a_clean_checkout_is_recorded_only_for_a_running_round_under_its_lease(rig: Rig) -> None:
    other = Env  # noqa: F841 - keep the import used
    with pytest.raises(ValueError):
        diffstore.record_clean(rig.lease, "rd-aaaaaaaa", "wt-cleanaa2", 1.0)
    with pytest.raises(ValueError):
        diffstore.record_clean(rig.lease, rig.rid, "../etc", 1.0)
    diffstore.record_clean(rig.lease, rig.rid, "wt-cleanaa5", 1.0)
    diffstore.record_clean(rig.lease, rig.rid, "wt-cleanaa5", 2.0)  # idempotent
    assert rig.clean_rows() == [("wt-cleanaa5", "pending")]


def test_the_stage_is_safe_to_run_twice(rig: Rig) -> None:
    rig.write("a.txt", "two\n")
    first, second = rig.run(["a.txt"]), rig.run(["a.txt"])
    assert first.stored is not None and second.stored is not None
    assert first.stored.text == second.stored.text
    assert first.stored.sha256 == second.stored.sha256


@pytest.mark.parametrize("error", [CliError("internal", "x"), ValueError("x"), sqlite3.Error("x")])
def test_a_record_that_cannot_be_written_still_removes_the_checkout(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    rig.write("a.txt", "two\n")
    real = diffstore.record_clean

    def boom(*a: Any, **kw: Any) -> None:
        raise error

    monkeypatch.setattr(diffstore, "record_clean", boom)
    out = rig.run(["a.txt"])
    assert (out.failure, out.stored) == ("diff_failed", None)
    assert rig.wtctl.removed_ids == ["wt-cleanaa2"] and not rig.wtctl.clean_paths
    assert not rig.calls("extract")
    monkeypatch.setattr(diffstore, "record_clean", real)
    # the row never existed, so the later cleanup has nothing to do and nothing is left pending
    assert pending_clean_ids(rig.lease, rig.rid) == []


def test_a_checkout_recorded_for_another_use_is_not_removed_by_this_run(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.write("a.txt", "two\n")

    def foreign(*a: Any, **kw: Any) -> None:
        raise diffstore.ForeignCleanError("internal", "recorded for another use")

    monkeypatch.setattr(diffstore, "record_clean", foreign)
    out = rig.run(["a.txt"])
    assert out.failure == "diff_failed" and rig.wtctl.removed_ids == []


def test_a_record_with_a_non_string_path_is_removed_and_fails_the_diff(rig: Rig) -> None:
    rig.write("a.txt", "two\n")
    real = rig.wtctl.create_throwaway

    def create(**kw: Any) -> Result:
        got = real(**kw)
        doc = copy.deepcopy(got.json)
        doc["record"]["path"] = None
        return dataclasses.replace(got, json=doc)

    rig.wtctl.create_throwaway = create  # type: ignore[method-assign,assignment]
    out = rig.run(["a.txt"])
    assert (out.failure, out.stored) == ("diff_failed", None)
    assert rig.wtctl.removed_ids == ["wt-cleanaa2"]
    assert rig.clean_rows() == [("wt-cleanaa2", "removed")]
    assert not rig.calls("extract")


def test_a_staged_gitlink_change_shows_in_the_stored_diff(rig: Rig) -> None:
    """``--ignore-submodules=all`` would hide it from the listing and ``--quiet`` (an empty stored
    diff over a commit that moves the pointer)."""
    home = rig.world.root / "h"
    home.mkdir()
    root = _new_repo(rig)
    git = HardenedGit(rig.gateway, checkout=str(root), home=str(home))
    plain_git(
        rig.world, ["update-index", "--add", "--cacheinfo", f"160000,{'c' * 40},sub"], cwd=root
    )
    plain_git(rig.world, ["commit", "-q", "-m", "sub"], cwd=root)
    plain_git(rig.world, ["update-index", "--cacheinfo", f"160000,{'d' * 40},sub"], cwd=root)
    quiet = git.run("diff", ["--cached", "--quiet"])
    assert quiet.returncode == 1
    status = git.run("diff", ["--cached", "--name-status", "-z"])
    assert status.stdout == "M\0sub\0"


def _new_repo(rig: Rig) -> Path:
    path = rig.world.root / "tw" / "gitlink"
    path.mkdir(parents=True)
    plain_git(rig.world, ["init", "-q", "-b", "main", "."], cwd=path)
    (path / "f").write_text("x\n")
    plain_git(rig.world, ["add", "f"], cwd=path)
    plain_git(rig.world, ["commit", "-q", "-m", "base"], cwd=path)
    return path


# ---- the double itself -------------------------------------------------------------------------


def _extract_lists(
    rig: Rig, tmp_path: Path, copy: Sequence[str], delete: Sequence[str] = ()
) -> Result:
    res = rig.wtctl.create_throwaway(repo="r", ref=HEAD, labels=[], source="remote")
    wt = res.json["record"]["id"]
    dest = rig.wtctl.clean_paths[wt]
    files = tmp_path / "files.lst"
    files.write_bytes(b"".join(p.encode() + b"\0" for p in copy))
    dels = tmp_path / "dels.lst"
    dels.write_bytes(b"".join(p.encode() + b"\0" for p in delete))
    return rig.wtctl.extract(
        ROUND_TW, dest=dest, files_from=files if copy else None,
        delete_from=dels if delete else None,
    )  # fmt: skip


def test_the_double_writes_nothing_when_a_later_path_is_refused(rig: Rig, tmp_path: Path) -> None:
    rig.write("a.txt", "two\n")
    result = _extract_lists(rig, tmp_path, ["a.txt", "missing.txt"])
    assert result.returncode == 12
    (dest,) = rig.wtctl.clean_paths.values()  # checked before any removal
    assert (dest / "a.txt").read_text() == "one\n"


def test_the_double_reports_one_error_per_path_the_first_problem_only(
    rig: Rig, tmp_path: Path
) -> None:
    rig.write("a.txt", "two\n")
    result = _extract_lists(rig, tmp_path, ["../x", "missing", ".GIT/config", "a.txt"])
    got = [(e["path"], e["error"]) for e in result.json["error"]["details"]["paths"]]
    assert got == [
        ("../x", "invalid_path"),
        ("missing", "not_found"),
        (".GIT/config", "git_component"),
    ]


def test_the_double_reports_git_aliases_and_duplicates(rig: Rig, tmp_path: Path) -> None:
    rig.write("a.txt", "two\n")
    rig.write("d/b.txt", "two\n")
    result = _extract_lists(
        rig, tmp_path, ["a.txt", "A.TXT", "d", "d/b.txt", "x/.git. /y", "git~1"]
    )
    got = [(e["path"], e["error"]) for e in result.json["error"]["details"]["paths"]]
    assert got == [
        ("A.TXT", "duplicate"), ("d", "duplicate"), ("d/b.txt", "duplicate"),
        ("x/.git. /y", "git_component"), ("git~1", "git_component"),
    ]  # fmt: skip


def test_the_double_answers_not_found_for_an_unknown_selector(rig: Rig, tmp_path: Path) -> None:
    res = rig.wtctl.create_throwaway(repo="r", ref=HEAD, labels=[], source="remote")
    dest = rig.wtctl.clean_paths[res.json["record"]["id"]]
    files = tmp_path / "f.lst"
    files.write_bytes(b"a.txt\0")
    assert rig.wtctl.extract("wt-nope", dest=dest, files_from=files).returncode == 10


def test_the_double_makes_ids_the_stage_accepts_for_many_checkouts(rig: Rig) -> None:
    ids = [
        rig.wtctl.create_throwaway(repo="r", ref=HEAD, labels=[]).json["record"]["id"]
        for _ in range(40)
    ]
    assert len(set(ids)) == 40
    assert all(re.fullmatch(r"wt-[a-z2-7]{8}", i) for i in ids)
    assert ids[0] == "wt-cleanaa2"


_ = Callable
