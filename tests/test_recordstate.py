"""Every cell of the record state-by-command table (docs/interface.md: Record), written out from
the interface table, not from the code: seven states by five commands and two events."""

from __future__ import annotations

import pytest

from review_respond.pending import STATES
from review_respond.recordstate import (
    COLUMNS,
    COMMANDS,
    EVENTS,
    TABLE,
    Do,
    Never,
    Noop,
    Nothing,
    Refuse,
    dispatch,
)

NP = Refuse("not_pending")

# state -> confirm, reject, reject --redo, edit, drop-reply, expiry, PR closed
EXPECTED = {
    "pending": [
        Do("full_order"),
        Do("end_record:rejected"),
        Do("end_record:rejected_then_redo"),
        Do("edit", human=True),
        Do("drop_reply", human=True),
        Do("end_record:expired"),
        Do("end_record:closed"),
    ],
    "pushing": [
        Do("resume_pushing"),
        NP,
        NP,
        NP,
        NP,
        Never("post-attention confirm_incomplete once"),
        Never("resume_pushing decides"),
    ],  # fmt: skip
    "pushed": [
        Do("resume_replies"),
        NP,
        NP,
        NP,
        Do("drop_open_reply", human=True),
        Never("post-attention confirm_incomplete once"),
        Never("replies are allowed on closed PRs"),
    ],  # fmt: skip
    "done": [NP, NP, NP, NP, NP, Nothing(), Nothing()],
    "rejected": [NP, Noop(), Do("redo_once"), NP, NP, Nothing(), Nothing()],
    "expired": [
        Refuse("expired"),
        Noop(),
        Do("redo_once"),
        Refuse("expired"),
        Refuse("expired"),
        Nothing(),
        Nothing(),
    ],  # fmt: skip
    "closed": [
        Refuse("pr_closed"),
        Noop(),
        Refuse("pr_closed"),
        Refuse("pr_closed"),
        Refuse("pr_closed"),
        Nothing(),
        Nothing(),
    ],  # fmt: skip
}

CELLS = [(s, c, EXPECTED[s][i]) for s in STATES for i, c in enumerate(COLUMNS)]


def test_the_table_has_a_cell_for_every_state_and_column() -> None:
    assert list(TABLE) == list(STATES) and set(EXPECTED) == set(STATES)
    assert COLUMNS == (*COMMANDS, *EVENTS) and len(CELLS) == 49
    assert all(list(row) == list(COLUMNS) for row in TABLE.values())


@pytest.mark.parametrize(("state", "column", "cell"), CELLS, ids=[f"{s}-{c}" for s, c, _ in CELLS])
def test_each_cell(state: str, column: str, cell: object) -> None:
    assert dispatch(state, column) == cell


@pytest.mark.parametrize("state", ["rejected", "expired"])
def test_the_second_redo_is_a_no_op(state: str) -> None:
    assert dispatch(state, "reject_redo", redone=False) == Do("redo_once")
    assert dispatch(state, "reject_redo", redone=True) == Noop()


@pytest.mark.parametrize("redone", [False, True])
def test_redone_changes_no_other_cell(redone: bool) -> None:
    for state, column, cell in CELLS:
        if column != "reject_redo" or state not in ("rejected", "expired"):
            assert dispatch(state, column, redone=redone) == cell


def test_only_the_documented_cells_need_a_human() -> None:
    humans = {(s, c) for s, c, cell in CELLS if isinstance(cell, Do) and cell.human}
    assert humans == {("pending", "edit"), ("pending", "drop_reply"), ("pushed", "drop_reply")}


def test_an_unknown_state_or_column_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        dispatch("queued", "confirm")
    with pytest.raises(ValueError):
        dispatch("pending", "stop")
