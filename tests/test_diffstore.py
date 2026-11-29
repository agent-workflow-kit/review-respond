"""The pure half of the stored diff (docs/interface.md: Stored diff, Off-limits paths): the
off-limits matcher, the listing parsers and the flags. No git, no wtctl."""

from __future__ import annotations

import pytest

from review_respond.config import DEFAULT_OFF_LIMITS
from review_respond.diffstore import (
    MAX_FLAGS,
    DiffParseError,
    Flag,
    NumstatEntry,
    OffLimits,
    assemble,
    parse_name_status,
    parse_numstat,
    review_flags,
)

# ---- the matcher (review-watch's table, row for row) -------------------------------------------


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        (".github/**", ".github/workflows/ci.yml", True),
        (".github/**", "docs/.github/x.yml", False),
        (".github/**", ".github", True),
        ("CODEOWNERS", "docs/CODEOWNERS", True),
        ("**/auth/**", "src/Auth/login.py", True),
        ("docs/**", "Docs/x.md", True),
        ("*.pem", "certs/server.pem", True),
        ("Dockerfile*", "services/api/Dockerfile.prod", True),
        (".env.*", "config/.env.local", True),
        ("a/*.txt", "a/b.txt", True),
        ("a/*.txt", "a/c/b.txt", False),
        ("a/**/b.txt", "a/b.txt", True),
        ("a/**/b.txt", "a/x/y/b.txt", True),
        ("a/**", "a/b", True),
        ("a/**", "ab/c", False),
        ("a?c", "x/abc", True),
        ("a?c", "x/ac", False),
        ("*", "any/thing/at/all", True),
        ("**", "x", True),
        ("a*b*c", "xaXbYc", False),  # a pattern without / matches a whole segment
        ("a*b*c", "x/aXbYc", True),
        ("*.key", "a.key/b", False),  # only the last segment of a slash-less pattern
        ("CLAUDE*.md", "pkg/CLAUDE.md", True),
        ("Makefile", "makefile", True),  # ASCII case folding
        ("Makefile", "Makefile.bak", False),
    ],
)
def test_the_matcher_follows_the_review_watch_table(
    pattern: str, path: str, expected: bool
) -> None:
    assert OffLimits([pattern]).matches(path) is expected


def test_the_default_list_catches_the_documented_families() -> None:
    off = OffLimits(DEFAULT_OFF_LIMITS)
    for path in (
        ".github/workflows/ci.yml",
        ".gitlab-ci.yml",
        "sub/.husky/pre-commit",
        ".gitmodules",
        "pkg/.claude/settings.json",
        "CLAUDE.md",
        "src/.Vscode/tasks.json",
        ".gitattributes",
        "keys/server.PEM",
        ".env",
        "app/.env.production",
        "lib/Auth/token.py",
    ):
        assert off.matches(path), path
    for path in ("src/app.py", "README.md", "docs/guide.md", "github/x.yml"):
        assert not off.matches(path), path


@pytest.mark.parametrize(
    "path",
    [
        '"quoted/path"',
        "back\\slash",
        "ctl\x01char",
        "tab\tchar",
        "",
        "new\nline",
        "del\x7f",
        "\x85",
    ],
)
def test_a_path_the_matcher_cannot_trust_fails_closed(path: str) -> None:
    assert OffLimits(["nothing/matches/this"]).matches(path) is True


def test_a_non_ascii_path_is_not_folded_beyond_ascii() -> None:
    # U+0130 lowercases to "i" plus a dot above under str.lower(): ASCII folding must not do that
    assert OffLimits(["ix"]).matches("İx") is False
    assert OffLimits(["äx"]).matches("Äx") is False


def test_pathological_patterns_stay_linear() -> None:
    off = OffLimits(["*a*a*a**b"])
    assert off.matches("a" * 5000 + "/" + "a" * 5000) is False


# ---- the listings --------------------------------------------------------------------------------


def test_name_status_parses_every_status_and_keeps_odd_paths() -> None:
    raw = b"A\0new file.txt\0M\0src/a.py\0D\0gone\0T\0t\0"
    assert parse_name_status(raw) == [
        ("A", "new file.txt"),
        ("M", "src/a.py"),
        ("D", "gone"),
        ("T", "t"),
    ]
    assert parse_name_status(b"") == []


@pytest.mark.parametrize(
    "raw",
    [
        b"A\0",  # no path
        b"A\0x",  # not terminated
        b"R100\0a\0b\0",  # a rename: --no-renames forbids it
        b"C100\0a\0b\0",
        b"X\0a\0",  # unknown status
        b"M\0\0",  # empty path
        b"M\0a\0M\0",  # trailing status without a path
    ],
)
def test_a_malformed_name_status_is_refused(raw: bytes) -> None:
    with pytest.raises(DiffParseError):
        parse_name_status(raw)


def test_a_non_utf8_path_is_decoded_lossily_not_dropped() -> None:
    (entry,) = parse_name_status(b"M\0bad\xff\xfename\0")
    assert entry[0] == "M" and "�" in entry[1]


def test_numstat_parses_counts_and_binary_dashes() -> None:
    raw = b"3\t1\tsrc/a.py\0-\t-\timg.png\x000\t7\tdel.txt\0"
    assert parse_numstat(raw) == [
        NumstatEntry(3, 1, "src/a.py"),
        NumstatEntry(None, None, "img.png"),
        NumstatEntry(0, 7, "del.txt"),
    ]


@pytest.mark.parametrize(
    "raw",
    [
        b"3\t1\tx",
        b"3\t1\0",
        b"a\tb\tc\0",
        b"-\t2\tc\0",
        b"3\t1\t\0",
        b"1\t2\t3\t4\0",
        b"01\t2\tp\0",
    ],
)
def test_a_malformed_numstat_is_refused(raw: bytes) -> None:
    with pytest.raises(DiffParseError):
        parse_numstat(raw)


# ---- flags -------------------------------------------------------------------------------------


def patch(path: str, *added: str) -> bytes:
    body = "".join(f"+{line}\n" for line in added)
    return (
        f"diff --git a/{path} b/{path}\nnew file mode 100644\nindex 0000000..1111111\n"
        f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(added)} @@\n{body}"
    ).encode()


def flags_of(
    *,
    touched: tuple[str, ...] = ("a.py",),
    numstat: tuple[NumstatEntry, ...] = (NumstatEntry(1, 0, "a.py"),),
    text: bytes = b"",
    message: str = "fix: x",
    replies: tuple[tuple[str, str], ...] = (),
    patterns: tuple[str, ...] = ("**/never/**",),
    diff_bytes: int = 1 << 30,
) -> tuple[Flag, ...]:
    return review_flags(
        touched=list(touched),
        numstat=list(numstat),
        text=text,
        message=message,
        replies=list(replies),
        off_limits=OffLimits(patterns),
        diff_bytes=diff_bytes,
    )


def test_a_clean_diff_has_no_flags() -> None:
    assert flags_of(text=patch("a.py", "x = 1")) == ()


def test_a_touched_off_limits_path_is_flagged_with_its_path() -> None:
    got = flags_of(touched=("src/a.py", ".github/ci.yml"), patterns=(".github/**",))
    assert got == (Flag(".github/ci.yml", "off_limits", None),)


def test_binary_paths_are_flagged_from_the_numstat_dashes() -> None:
    got = flags_of(numstat=(NumstatEntry(None, None, "img.png"), NumstatEntry(1, 0, "a.py")))
    assert got == (Flag("img.png", "binary", None),)


def test_oversized_is_flagged_when_the_text_is_over_the_limit_and_not_at_it() -> None:
    text = patch("a.py", "x")
    assert flags_of(text=text, diff_bytes=len(text)) == ()
    assert flags_of(text=text, diff_bytes=len(text) - 1) == (Flag(None, "oversized", None),)


def test_a_long_added_line_is_flagged_with_its_path_and_diff_line() -> None:
    text = patch("a.py", "ok", "y" * 2001, "z" * 2000)
    assert flags_of(text=text) == (Flag("a.py", "long_line", 8),)


def test_a_long_removed_or_context_line_is_not_flagged() -> None:
    text = (
        b"diff --git a/a.py b/a.py\nindex 1..2 100644\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,2 @@\n"
        + b"-"
        + b"y" * 5000
        + b"\n "
        + b"z" * 5000
        + b"\n+ok\n"
    )
    assert flags_of(text=text) == ()


@pytest.mark.parametrize(
    "secret",
    [
        "-----BEGIN RSA PRIVATE KEY-----",
        "token = ghp_abcdef",
        "gho_x",
        "ghs_x",
        "ghu_x",
        "github_pat_11AAA",
        "glpat-xxxx",
        "key AKIAABCDEFGHIJKLMNOP",
        "xoxb-123",
        "xoxa-123",
        "xoxp-123",
    ],
)
def test_each_secret_pattern_in_an_added_line_is_flagged(secret: str) -> None:
    text = patch("a.py", "ok", secret)
    assert flags_of(text=text) == (Flag("a.py", "secret_pattern", 8),)


@pytest.mark.parametrize(
    "line",
    ["-----BEGIN", "-----BEGINNING x", "AKIAabcdefghijklmnop", "AKIAABCDEFGHIJKLMNO", "xoxc-1",
     "ghx_abc", "GHP_abc", "glpat_x"],
)  # fmt: skip
def test_near_misses_of_the_secret_list_are_not_flagged(line: str) -> None:
    assert flags_of(text=patch("a.py", line)) == ()


def test_a_secret_on_a_removed_or_context_line_is_not_flagged() -> None:
    text = (
        b"diff --git a/a.py b/a.py\nindex 1..2 100644\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,1 @@\n"
        b"-ghp_old\n ghp_context\n+ok\n"
    )
    assert flags_of(text=text) == ()


def test_a_secret_in_the_message_and_in_a_reply_is_flagged_with_the_line() -> None:
    got = flags_of(
        message="fix: x\n\nsee ghp_abc\n",
        replies=(("gh:rc:1", "fine"), ("gh:rc:2", "one\ntwo\nxoxb-9")),
    )
    assert got == (
        Flag("commit_message", "secret_pattern", 3),
        Flag("gh:rc:2", "secret_pattern", 3),
    )


def test_an_added_line_that_looks_like_a_header_is_still_an_added_line() -> None:
    text = patch("a.py", "++ b/evil", "-- a/evil", "ghp_x")
    assert flags_of(text=text) == (Flag("a.py", "secret_pattern", 9),)


def test_the_file_of_a_flag_is_the_one_whose_hunk_holds_the_line() -> None:
    text = patch("a.py", "ok") + patch("b/c d.py", "ghp_x")
    got = flags_of(
        touched=("a.py", "b/c d.py"),
        numstat=(NumstatEntry(1, 0, "a.py"), NumstatEntry(1, 0, "b/c d.py")),
        text=text,
    )
    assert got == (Flag("b/c d.py", "secret_pattern", 14),)


def test_flags_are_capped_at_100_and_then_one_truncated_entry_follows() -> None:
    paths = tuple(f".github/f{i}" for i in range(150))
    got = flags_of(touched=paths, patterns=(".github/**",))
    assert len(got) == MAX_FLAGS + 1
    assert got[-1] == Flag(None, "truncated", None)
    assert all(f.cause == "off_limits" for f in got[:-1])
    assert flags_of(touched=paths[:100], patterns=(".github/**",))[-1].cause == "off_limits"
    assert len(flags_of(touched=paths[:100], patterns=(".github/**",))) == 100


@pytest.mark.parametrize("count", [100, 101, 102])
def test_the_cap_is_100_flags_plus_one_truncated_for_more(count: int) -> None:
    paths = tuple(f".github/f{i}" for i in range(count))
    got = flags_of(touched=paths, patterns=(".github/**",))
    if count == 100:
        assert len(got) == 100 and all(f.cause == "off_limits" for f in got)
    else:
        assert len(got) == 101
        assert got[-1] == Flag(None, "truncated", None)
        assert all(f.cause == "off_limits" for f in got[:100])
        assert got[99] == Flag(".github/f99", "off_limits", None)


def test_the_hunk_state_is_reset_on_every_file_header() -> None:
    """The second file's own header lines (``+++ b/ghp_x.py``, a >2000 byte path) are not added
    lines, whatever state the first file's hunk left."""
    long_name = "d" * 2100 + ".py"
    text = patch("a.py", "ok") + patch("ghp_x.py", "ok") + patch(long_name, "ok")
    got = flags_of(
        touched=("a.py", "ghp_x.py", long_name),
        numstat=tuple(NumstatEntry(1, 0, p) for p in ("a.py", "ghp_x.py", long_name)),
        text=text,
    )
    assert got == ()


def test_an_added_line_starting_with_plus_plus_space_is_still_scanned() -> None:
    assert flags_of(text=patch("a.py", "++ ghp_x")) == (Flag("a.py", "secret_pattern", 7),)
    assert flags_of(text=patch("a.py", "-- ghp_x")) == (Flag("a.py", "secret_pattern", 7),)


def test_two_secret_lines_in_one_file_give_two_flags() -> None:
    got = flags_of(text=patch("a.py", "ghp_a", "ok", "ghp_b"))
    assert got == (Flag("a.py", "secret_pattern", 7), Flag("a.py", "secret_pattern", 9))


def test_two_secret_lines_in_one_message_give_two_flags() -> None:
    got = flags_of(message="ghp_a\nok\nglpat-b")
    assert got == (
        Flag("commit_message", "secret_pattern", 1),
        Flag("commit_message", "secret_pattern", 3),
    )


def test_a_typechange_prints_two_headers_and_the_assembly_fails_closed() -> None:
    """``T`` lists one path but git prints a deletion and an addition: the positional mapping of
    added lines to paths would blame the wrong file, so the stored diff is refused."""
    text = (
        b"diff --git a/link b/link\ndeleted file mode 120000\nindex 1111111..0000000\n"
        b"--- a/link\n+++ /dev/null\n@@ -1 +0,0 @@\n-target\n\\ No newline at end of file\n"
        b"diff --git a/link b/link\nnew file mode 100644\nindex 0000000..2222222\n"
        b"--- /dev/null\n+++ b/link\n@@ -0,0 +1 @@\n+content\n"
    ) + patch("b.py", "ghp_x")
    with pytest.raises(DiffParseError):
        assemble(
            text=text,
            name_status=b"T\0link\0A\0b.py\0",
            numstat=b"1\t1\tlink\x001\t0\tb.py\0",
            message="m",
            replies=(),
            off_limits=OffLimits(["nothing"]),
            diff_bytes=1 << 30,
        )


def test_the_order_is_off_limits_binary_oversized_long_secret() -> None:
    text = patch("x.pem", "ghp_a", "y" * 3000)
    got = flags_of(
        touched=("x.pem",),
        numstat=(NumstatEntry(None, None, "x.pem"),),
        text=text,
        message="ghp_m",
        replies=(("c1", "ghp_r"),),
        patterns=("*.pem",),
        diff_bytes=10,
    )
    assert [f.cause for f in got] == [
        "off_limits", "binary", "oversized", "long_line", "secret_pattern", "secret_pattern",
        "secret_pattern",
    ]  # fmt: skip


def test_non_ascii_and_invisible_text_is_not_a_flag_by_itself() -> None:
    text = patch("a.py", "café ‮ ​")
    assert flags_of(text=text, message="fix ‮ x") == ()
