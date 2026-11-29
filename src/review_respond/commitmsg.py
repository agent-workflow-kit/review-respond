"""The commit-message procedure (docs/interface.md: Commit).

``sanitize_message`` turns the agent's stored (raw) message into the text that is committed. The
record keeps the raw text (its hash covers it); this procedure runs wherever the message is shown
or committed, always on the verified stored text, and is a pure function.

Judgment calls (conservative readings of the closed procedure):

- Every rule matches on the NFKC form of the line, so compatibility look-alikes (a fullwidth
  ``＃`` or ``：``) count; the line itself is kept or dropped as it is.
- ``[`` ... ``]`` holding ``skip`` or ``ci`` means those letters as a whole word (a neighbour
  that is a letter or digit makes it another word), so ``[skip_ci]`` and ``[skip-ci]`` match.
- A leading ``fixup!``/``squash!``/``amend!`` is stripped from the first line before the drop
  rules run, so a marker cannot hide a line the rules drop.
- The 4 KiB body limit is applied (at a line boundary) before the last-paragraph rule, so the
  paragraph that rule inspects is the one that stays.
- The trailer-like rule is literal: a message of one paragraph is its own last paragraph, so
  ``fix: x`` loses its only line (``fix(scope): x`` is not trailer-like).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Final

from .prompt import sanitize

DEFAULT_SUBJECT: Final = "Address review comments"
MAX_SUBJECT_CHARS: Final = 72
MAX_BODY_BYTES: Final = 4096
NAME_PLACEHOLDER: Final = "<me.name>"

_HASH_REF: Final = re.compile(r"#[^\W_]")
_GH_REF: Final = re.compile(r"gh-\d")
_CI_WORD: Final = re.compile(r"(?<![^\W_])(?:skip|ci)(?![^\W_])")
_BRACKET: Final = re.compile(r"\[([^\]]*)\]")
_TRAILER_LIKE: Final = re.compile(r"\s*[A-Za-z][A-Za-z0-9-]*\s*:\s")
_FIXUP: Final = re.compile(r"(?:fixup|squash|amend)!\s*", re.IGNORECASE)


@dataclass(frozen=True)
class CleanedMessage:
    """The committed message in parts: ``removed`` are the dropped lines (already sanitized)."""

    subject: str
    body: str
    removed: tuple[str, ...]
    trailer: str

    @property
    def removed_count(self) -> int:
        return len(self.removed)

    @property
    def text(self) -> str:
        parts = [self.subject]
        if self.body:
            parts.append(self.body)
        parts.append(self.trailer)
        return "\n\n".join(parts) + "\n"


def fill_trailer(template: str, name: str) -> str:
    """``git.trailer`` with every ``<me.name>`` replaced (once, so a name that looks like the
    placeholder is not expanded again)."""
    return template.replace(NAME_PLACEHOLDER, name)


def _folded(line: str) -> str:
    return unicodedata.normalize("NFKC", line).casefold()


def _dropped(line: str) -> bool:
    low = _folded(line)
    if low.lstrip().startswith("#") or _HASH_REF.search(low) or "://" in low:
        return True
    if _GH_REF.search(low) or "no_ci" in low:
        return True
    return any(_CI_WORD.search(m.group(1)) for m in _BRACKET.finditer(low))


def _trailer_like(line: str) -> bool:
    return _TRAILER_LIKE.match(unicodedata.normalize("NFKC", line)) is not None


def _blank(line: str) -> bool:
    return not line.strip()


def _split(lines: list[str]) -> list[list[str]]:
    """Paragraphs: runs of non-blank lines."""
    out: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        if _blank(line):
            if current:
                out.append(current)
                current = []
        else:
            current.append(line)
    if current:
        out.append(current)
    return out


def _cut_body(paragraphs: list[list[str]]) -> list[list[str]]:
    """Keep the first line (the subject) and lines after it up to ``MAX_BODY_BYTES`` bytes of
    body (blank separators counted), cutting at a line boundary."""
    if not paragraphs:
        return paragraphs
    flat: list[str | None] = []  # None is a blank separator
    for i, para in enumerate(paragraphs):
        if i:
            flat.append(None)
        flat.extend(para)
    kept: list[str | None] = [flat[0]]
    size = 0
    for item in flat[1:]:
        size += len((item or "").encode("utf-8")) + 1
        if size > MAX_BODY_BYTES + 1:  # the newline after the last line is not body text
            break
        kept.append(item)
    out: list[list[str]] = []
    current: list[str] = []
    for item in kept:
        if item is None:
            if current:
                out.append(current)
                current = []
        else:
            current.append(item)
    if current:
        out.append(current)
    return out


def sanitize_message(raw: str, trailer: str) -> CleanedMessage:
    """The closed procedure. ``trailer`` is ``git.trailer`` with the name already filled
    (:func:`fill_trailer`); it is the last paragraph of the result, always."""
    text = sanitize(raw, newlines=True)
    shown = [ln.rstrip() for ln in text.split("\n")]
    worked = _strip_fixup(shown)
    removed: list[str] = []
    kept: list[str] = []
    for original, line in zip(shown, worked, strict=True):
        if not _blank(line) and _dropped(line):
            removed.append(original)  # shown as the agent wrote it (marker text only)
        else:
            kept.append(line)
    paragraphs = _cut_body(_split(kept))
    while paragraphs:
        last = paragraphs[-1]
        if not any(_trailer_like(x) for x in last):
            break
        removed += [x for x in last if _trailer_like(x)]
        rest = [x for x in last if not _trailer_like(x)]
        if rest:
            paragraphs[-1] = rest
        else:
            paragraphs.pop()
    subject, body_lines = "", []
    if paragraphs:
        flat = [ln for para in paragraphs for ln in [*para, ""]]
        subject = flat[0]
        body_lines = flat[1:]
    subject = subject[:MAX_SUBJECT_CHARS].rstrip() or DEFAULT_SUBJECT
    body = "\n".join(body_lines).strip("\n")
    return CleanedMessage(subject, body, tuple(removed), _one_line(trailer))


def _strip_fixup(lines: list[str]) -> list[str]:
    for i, line in enumerate(lines):
        if _blank(line):
            continue
        stripped = line
        while True:
            match = _FIXUP.match(stripped)
            if match is None:
                break
            stripped = stripped[match.end() :]
        return [*lines[:i], stripped, *lines[i + 1 :]]
    return lines


def _one_line(trailer: str) -> str:
    cleaned = " ".join(sanitize(trailer).split())
    if not cleaned:
        raise ValueError("the trailer is empty")
    return cleaned


def removed_line_count(raw: str) -> int:
    """How many lines the procedure drops from ``raw`` (independent of the trailer): the
    record's ``removed_line_count``."""
    return sanitize_message(raw, "x").removed_count
