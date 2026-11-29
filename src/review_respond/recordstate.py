"""The record state-by-command table as one dispatch table (docs/interface.md: Record).

Every cell of the table is one entry of ``TABLE``: what a command (or an event: expiry, a closed
PR) does to a record in a state. ``dispatch`` is the only reader, so the commands that act on a
record (``confirm`` #32, ``reject`` and ``edit`` and ``drop-reply`` #30, ``check`` #31) share the
one table instead of each repeating its own ``if state ==``.

A cell is one of:

- ``Do(action, human)``: the command goes on; ``human`` says it needs a human actor;
- ``Noop()``: exit 0, nothing changes;
- ``Refuse(reason)``: exit 20 with that refusal reason;
- ``Never(note)``: an event that never ends the record (``note``: what happens instead, if any);
- ``Nothing()``: the interface leaves the cell empty (an ended record has no event to act on).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from .pending import STATES

COMMANDS: Final = ("confirm", "reject", "reject_redo", "edit", "drop_reply")
EVENTS: Final = ("expiry", "pr_closed")
COLUMNS: Final = (*COMMANDS, *EVENTS)


@dataclass(frozen=True)
class Do:
    action: str
    human: bool = False


@dataclass(frozen=True)
class Noop:
    pass


@dataclass(frozen=True)
class Refuse:
    reason: str


@dataclass(frozen=True)
class Never:
    note: str | None = None


@dataclass(frozen=True)
class Nothing:
    pass


Cell = Do | Noop | Refuse | Never | Nothing

_NOT_PENDING = Refuse("not_pending")
_ENDED = (_NOT_PENDING, _NOT_PENDING, _NOT_PENDING, _NOT_PENDING)


def _row(*cells: Cell) -> dict[str, Cell]:
    assert len(cells) == len(COLUMNS)
    return dict(zip(COLUMNS, cells, strict=True))


TABLE: Final[dict[str, dict[str, Cell]]] = {
    "pending": _row(
        Do("full_order"),
        Do("end_record:rejected"),
        Do("end_record:rejected_then_redo"),
        Do("edit", human=True),
        Do("drop_reply", human=True),
        Do("end_record:expired"),
        Do("end_record:closed"),
    ),
    "pushing": _row(
        Do("resume_pushing"),
        _NOT_PENDING,
        _NOT_PENDING,
        _NOT_PENDING,
        _NOT_PENDING,
        Never("post-attention confirm_incomplete once"),
        Never("resume_pushing decides"),
    ),
    "pushed": _row(
        Do("resume_replies"),
        _NOT_PENDING,
        _NOT_PENDING,
        _NOT_PENDING,
        Do("drop_open_reply", human=True),
        Never("post-attention confirm_incomplete once"),
        Never("replies are allowed on closed PRs"),
    ),
    "done": _row(*_ENDED, _NOT_PENDING, Nothing(), Nothing()),
    "rejected": _row(
        _NOT_PENDING,
        Noop(),
        Do("redo_once"),
        _NOT_PENDING,
        _NOT_PENDING,
        Nothing(),
        Nothing(),
    ),
    "expired": _row(
        Refuse("expired"),
        Noop(),
        Do("redo_once"),
        Refuse("expired"),
        Refuse("expired"),
        Nothing(),
        Nothing(),
    ),
    "closed": _row(
        Refuse("pr_closed"),
        Noop(),
        Refuse("pr_closed"),
        Refuse("pr_closed"),
        Refuse("pr_closed"),
        Nothing(),
        Nothing(),
    ),
}


def dispatch(state: str, column: str, *, redone: bool = False) -> Cell:
    """The cell for a record in ``state``. ``redone`` is whether the record already had its one
    ``reject --redo`` (``redone_at`` set): the second redo is a no-op."""
    if state not in STATES:
        raise ValueError(f"not a record state: {state!r}")
    if column not in COLUMNS:
        raise ValueError(f"not a command or event of the record table: {column!r}")
    cell = TABLE[state][column]
    if isinstance(cell, Do) and cell.action == "redo_once" and redone:
        return Noop()
    return cell
