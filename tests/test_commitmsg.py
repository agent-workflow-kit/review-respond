"""``sanitize_message`` (docs/interface.md: Commit): every rule of the closed procedure."""

from __future__ import annotations

import time

import pytest

from review_respond.commitmsg import (
    DEFAULT_SUBJECT,
    MAX_BODY_BYTES,
    MAX_SUBJECT_CHARS,
    fill_trailer,
    removed_line_count,
    sanitize_message,
)

TRAILER = "Assisted-by: review-respond (confirmed by Tester)"


def clean(raw: str, trailer: str = TRAILER) -> str:
    return sanitize_message(raw, trailer).text


# ---- the dropping rules -------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "# a comment",
        "   # indented comment",
        "\t# tab-indented",
        "#",
        "Fixes #9",
        "see owner/repo#9",
        "see group/sub/repo#12",
        "PROJ-1 #done",
        "closes #abc",
        "a#1",
        "Fixes ＃123",  # fullwidth number sign (compatibility form)
        "see https://example.test/x",
        "HTTP://EXAMPLE.TEST",
        "ssh://host/path",
        "relates to GH-12",
        "gh-7 again",
        "GH－7",  # fullwidth hyphen-minus
        "[skip ci]",
        "[ci skip]",
        "[CI SKIP]",
        "[no ci]",
        "[skip-ci]",
        "[skip_ci]",
        "text [skip ci] more",
        "[ci]",
        "[skip]",
        "NO_CI",
        "run no_ci please",
        "ＮＯ＿ＣＩ",  # fullwidth NO_CI
        "［ｓｋｉｐ　ｃｉ］",  # fullwidth brackets and letters
        "［ＣＩ］",
        "https：／／x.test",  # fullwidth colon and slashes
    ],
)
def test_a_line_each_dropping_rule_matches_is_dropped_and_counted(line: str) -> None:
    got = sanitize_message(f"Fix the thing\n\nKeep this line.\n{line}\nKeep that line.", TRAILER)
    assert line not in got.text
    assert got.removed == (line,)
    assert got.removed_count == 1
    assert "Keep this line.\nKeep that line." in got.text


@pytest.mark.parametrize(
    "line",
    [
        "a # b",
        "Fix issue # 9",
        "price is 5#",
        "use [brackets] freely",
        "an [option] here",
        "[docs] update",
        "a Ci build system",
        "skip the step",
        "a:b",
        "No url: example dot test",
        "GH- is not a ref",
        "ghost-1",
    ],
)
def test_a_line_no_rule_matches_survives(line: str) -> None:
    got = sanitize_message(f"Fix the thing\n\nKeep.\n{line}\nKeep too.", TRAILER)
    assert line in got.text
    assert got.removed == () and got.removed_count == 0


def test_a_dropped_subject_is_replaced_by_the_next_line() -> None:
    assert sanitize_message("#9 stuff\nReal subject", TRAILER).subject == "Real subject"


def test_a_message_of_only_dropped_lines_gets_the_default_subject() -> None:
    got = sanitize_message("Fixes #1\n# note\nhttps://x.test", TRAILER)
    assert got.subject == DEFAULT_SUBJECT and got.removed_count == 3
    assert got.text == f"{DEFAULT_SUBJECT}\n\n{TRAILER}\n"


@pytest.mark.parametrize("empty", ["", "\n\n", "   \n \t\n"])
def test_an_empty_message_gets_the_default_subject(empty: str) -> None:
    assert clean(empty) == f"{DEFAULT_SUBJECT}\n\n{TRAILER}\n"


# ---- trailer-like lines of the last paragraph -------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "Signed-off-by: A <a@example.test>",
        "Co-authored-by: B <b@example.test>",
        "Closes: nothing",
        "Fixes: thing",
        "Assisted-by: someone",
        "  Reviewed-by : C",
        "Key:\tvalue",
        "x: y",
        "Fixes： thing",  # fullwidth colon
        "SIGNED-OFF-BY: shouting",
    ],
)
def test_trailer_like_lines_of_the_last_paragraph_are_dropped(line: str) -> None:
    got = sanitize_message(f"Fix the thing\n\nBody text.\n\n{line}", TRAILER)
    assert line not in got.text
    assert got.removed == (line,)
    assert got.text == f"Fix the thing\n\nBody text.\n\n{TRAILER}\n"


def test_trailer_like_lines_elsewhere_than_the_last_paragraph_survive() -> None:
    got = sanitize_message("Fix the thing\n\nNote: this stays.\n\nPlain last paragraph.", TRAILER)
    assert "Note: this stays." in got.text and got.removed_count == 0


def test_the_rule_repeats_until_the_last_paragraph_has_none() -> None:
    raw = "Fix it\n\nBody.\n\nSigned-off-by: A\n\nCo-authored-by: B\nFixes: C\n\nCloses: D"
    got = sanitize_message(raw, TRAILER)
    assert got.text == f"Fix it\n\nBody.\n\n{TRAILER}\n"
    assert got.removed_count == 4


def test_a_paragraph_that_becomes_empty_is_removed_not_left_as_a_blank_run() -> None:
    got = sanitize_message("Fix it\n\nBody.\n\nSigned-off-by: A", TRAILER)
    assert "\n\n\n" not in got.text


def test_a_single_paragraph_message_is_the_last_paragraph() -> None:
    # the documented rule is literal: a prefixed subject is a trailer-like line
    got = sanitize_message("fix: x", TRAILER)
    assert got.subject == DEFAULT_SUBJECT and got.removed == ("fix: x",)


def test_a_prefixed_subject_with_a_scope_is_not_trailer_like() -> None:
    assert sanitize_message("fix(scope): x", TRAILER).subject == "fix(scope): x"


def test_the_agent_cannot_close_an_issue_or_add_a_trailer() -> None:
    raw = (
        "Fix it\n\nCloses #9\nFixes owner/repo#10\nResolves GH-11\n\nSigned-off-by: Evil <e@x.test>"
    )
    got = clean(raw)
    for bad in ("#9", "#10", "GH-11", "Signed-off-by", "Evil"):
        assert bad not in got
    assert got.endswith(f"\n\n{TRAILER}\n")


# ---- the subject -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "subject"),
    [
        ("fixup! Fix x", "Fix x"),
        ("squash! Fix x", "Fix x"),
        ("amend! Fix x", "Fix x"),
        ("fixup! squash! amend! fixup! Fix x", "Fix x"),
        ("FIXUP!   Fix x", "Fix x"),
        ("Fixup! Squash! Fix x", "Fix x"),
        ("fixup!", DEFAULT_SUBJECT),
        ("fixup! squash! ", DEFAULT_SUBJECT),
        ("Fix fixup! x", "Fix fixup! x"),
    ],
)
def test_leading_fixup_squash_and_amend_markers_are_stripped(raw: str, subject: str) -> None:
    assert sanitize_message(raw, TRAILER).subject == subject


@pytest.mark.parametrize(
    ("raw", "subject"),
    [
        ("#x\nfixup! y\n\nbody", "y"),
        ("[skip ci] a\nsquash! y", "y"),
        ("http://a\nsquash! y", "y"),
        ("fixup!\nfixup! y", "y"),
        ("  fixup! x", "x"),
        ("\tamend!   x", "x"),
        ("   Plain subject", "Plain subject"),
        ("#x\n   fixup! squash! y", "y"),
        ("fixup!\n#x\nfixup! y", "y"),
        ("#x\nfixup! # y\nz", "z"),  # the exposed line is judged by the rules again
        ("#x\nfixup! fix: y", DEFAULT_SUBJECT),  # and by the last-paragraph rule
    ],
)
def test_a_marker_on_the_line_that_becomes_the_subject_is_stripped_and_the_output_is_stable(
    raw: str, subject: str
) -> None:
    got = sanitize_message(raw, TRAILER)
    assert got.subject == subject
    again = sanitize_message(got.text, TRAILER)
    assert again.text == got.text  # idempotent
    assert again.removed == (TRAILER,)  # only the old trailer paragraph, replaced by the same


def test_a_marker_that_hides_a_dropped_line_is_still_dropped() -> None:
    got = sanitize_message("fixup! # note\nReal subject", TRAILER)
    assert got.subject == "Real subject" and got.removed == ("fixup! # note",)


def test_the_subject_is_cut_at_72_characters() -> None:
    got = sanitize_message("x" * 200, TRAILER)
    assert got.subject == "x" * MAX_SUBJECT_CHARS
    assert clean("y" * 72).startswith("y" * 72 + "\n\n")
    assert clean("z" * 73).startswith("z" * 72 + "\n\n")


def test_a_subject_cut_never_ends_in_whitespace() -> None:
    got = sanitize_message("a" * 71 + "   tail", TRAILER)
    assert got.subject == "a" * 71


def test_a_subject_cut_never_splits_a_marker() -> None:
    marker = "<U+0000>"
    got = sanitize_message("x" * 70 + "\x00tail", TRAILER)
    assert got.subject == "x" * 70  # the marker would have been cut after 2 characters
    whole = sanitize_message("x" * 64 + "\x00tail", TRAILER)
    assert whole.subject == "x" * 64 + marker  # exactly 72 characters, kept whole
    assert sanitize_message("x" * 65 + "\x00tail", TRAILER).subject == "x" * 65


def test_the_lines_after_the_subject_become_the_body_after_a_blank_line() -> None:
    assert clean("Subject\nline two\nline three") == (
        f"Subject\n\nline two\nline three\n\n{TRAILER}\n"
    )


def test_leading_blank_lines_are_ignored() -> None:
    assert clean("\n\n  \nSubject\n\nBody.") == f"Subject\n\nBody.\n\n{TRAILER}\n"


# ---- the body ----------------------------------------------------------------------------


def test_the_body_is_at_most_4_kib() -> None:
    lines = [f"line {i:04d} " + "x" * 40 for i in range(400)]
    got = sanitize_message("Subject\n\n" + "\n".join(lines), TRAILER)
    assert len(got.body.encode("utf-8")) <= MAX_BODY_BYTES
    assert got.body.startswith("line 0000")
    assert got.removed_count == 400 - len(got.body.split("\n"))  # the cut lines are counted


def test_lines_cut_by_the_body_limit_are_removed_lines_and_counted() -> None:
    lines = [f"line {i:04d} " + "x" * 40 for i in range(400)]
    raw = "Subject\n\n" + "\n".join(lines)
    got = sanitize_message(raw, TRAILER)
    kept = len(got.body.split("\n"))
    assert 0 < kept < 400
    assert got.removed == tuple(lines[kept:])
    assert got.removed_count == 400 - kept
    assert removed_line_count(raw) == got.removed_count


def test_a_cut_line_and_a_dropped_line_are_both_counted() -> None:
    lines = [f"line {i:04d} " + "x" * 40 for i in range(400)]
    raw = "Subject\n\nFixes #1\n" + "\n".join(lines)
    got = sanitize_message(raw, TRAILER)
    assert got.removed[0] == "Fixes #1"
    assert got.removed_count == 1 + 400 - len(got.body.split("\n"))


def test_a_cut_body_still_ends_with_the_trailer_and_no_trailer_like_last_paragraph() -> None:
    body = "Body.\n\n" + "filler line\n" * 400 + "\nSigned-off-by: A"
    got = sanitize_message("Subject\n\n" + body, TRAILER)
    assert got.text.endswith(f"\n\n{TRAILER}\n")
    assert "Signed-off-by" not in got.text


def test_a_body_cut_inside_a_multibyte_character_stays_valid_text() -> None:
    got = sanitize_message("S\n\n" + "é" * 5000, TRAILER)
    assert len(got.body.encode("utf-8")) <= MAX_BODY_BYTES
    got.text.encode("utf-8")


def test_a_huge_message_is_handled_quickly_and_bounded() -> None:
    raw = "Subject\n\n" + ("a line of text #x\n" * 2000 + "plain\n") * 40
    start = time.monotonic()
    got = sanitize_message(raw, TRAILER)
    assert time.monotonic() - start < 5
    assert len(got.text.encode("utf-8")) < MAX_BODY_BYTES + 1024
    assert got.removed_count == 2000 * 40


# ---- the trailer -------------------------------------------------------------------------


def test_the_last_paragraph_is_always_the_trailer() -> None:
    for raw in ("", "Subject", "Subject\n\nBody.", "Subject\n\nSigned-off-by: x", "#1"):
        text = clean(raw)
        assert text.rsplit("\n\n", 1)[1] == TRAILER + "\n"
        assert text.count(TRAILER) == 1


def test_an_agent_written_copy_of_the_trailer_does_not_survive() -> None:
    got = clean(f"Subject\n\n{TRAILER}")
    assert got.count(TRAILER) == 1  # the real one only, as the last paragraph
    assert got == f"Subject\n\n{TRAILER}\n"


def test_the_trailer_is_filled_with_the_name() -> None:
    assert (
        fill_trailer("Assisted-by: review-respond (confirmed by <me.name>)", "Ann")
        == "Assisted-by: review-respond (confirmed by Ann)"
    )
    assert fill_trailer("No placeholder", "Ann") == "No placeholder"
    assert fill_trailer("<me.name> and <me.name>", "Ann") == "Ann and Ann"


def test_a_name_with_a_marker_like_text_is_not_expanded_twice() -> None:
    assert fill_trailer("x <me.name>", "<me.name>") == "x <me.name>"


def test_a_multi_line_trailer_is_one_line_not_marker_text() -> None:
    got = sanitize_message("Subject\n\nBody.", "Assisted-by: a\nb\r\nc\u2028d")
    assert got.trailer == "Assisted-by: a b c d"
    assert "<U+" not in got.trailer


# ---- hostile text ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "Subject\x00NUL",
        "Subject\x1b[31mred",
        "Subject\rSigned-off-by: Evil <e@x.test>",
        "Sub‮ject⁦ hidden⁩",
        "zero​width⁠joiner﻿",
        "tags\U000e0041\U000e0042",
        "line\u2028sep\u2029para",
        "var️iation",
        "nel\x85here",
        "lone \ud800 surrogate".encode("utf-8", "surrogatepass").decode("utf-8", "surrogatepass"),
        "\x07bell\x08back\x7f",
    ],
)
def test_control_and_invisible_characters_become_visible_markers(raw: str) -> None:
    text = clean(raw)
    for ch in text:
        assert ch in "\n\t" or (ch.isprintable() and ord(ch) not in range(0x80, 0xA0)), repr(ch)
    for bad in ("‮", "​", "\u2028", "\x1b", "\x00", "\r", "﻿", "\x85"):
        assert bad not in text
    assert "<U+" in text
    text.encode("utf-8")  # always valid UTF-8


def test_a_lone_carriage_return_cannot_hide_a_trailer_line() -> None:
    text = clean("Subject\rSigned-off-by: Evil")
    assert "\r" not in text
    assert text.count("\n") == 3  # subject, blank, trailer: still one subject line


def test_the_message_is_never_option_shaped_text_for_git() -> None:
    # it travels in a file, so an option-looking subject is just text
    assert clean("--amend --no-verify").startswith("--amend --no-verify\n\n")
    assert clean("-F /etc/passwd").startswith("-F /etc/passwd\n\n")


def test_look_alike_hash_and_slash_forms_are_dropped_through_compatibility_folding() -> None:
    got = sanitize_message("Subject\n\nsee ＃ 9\nsee ＃９\nhttps：//x.test", TRAILER)
    assert got.removed == ("see ＃９", "https：//x.test")


def test_the_removed_lines_are_marker_text_only() -> None:
    got = sanitize_message("Subject\n\nhttps://x.test/‮\x1b[0m", TRAILER)
    (line,) = got.removed
    assert "‮" not in line and "\x1b" not in line and "<U+202E>" in line


def test_the_procedure_is_deterministic_and_total() -> None:
    raw = "fixup! Subject #1\n\n# x\nBody https://x\nSigned-off-by: a\n" * 3
    assert sanitize_message(raw, TRAILER) == sanitize_message(raw, TRAILER)
