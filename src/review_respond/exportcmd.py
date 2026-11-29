"""`export [--since T]`: the records of ``log.jsonl`` and ``audit.jsonl`` (docs/interface.md).

A read-only command: it opens neither writer and takes no lease. Each file is read as an append-only
file of one JSON object per line; a line that is not one (a crashed writer's torn line, a line
over ``MAX_READ_LINE`` bytes, a record without a valid ``ts``) is skipped and counted in one stderr
warning, never printed, so the output is only whole records. The two files are merged by ``ts``
(each file in its own order; a tie prints the audit record first). ``--since`` keeps the records
whose ``ts`` is at or after the given time. Without ``--json`` each record is a line, written as
the merge produces it (nothing is held in memory); with ``--json`` the records are one array
(``schemas/cli/export.json``).
"""

from __future__ import annotations

import argparse
import heapq
import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, Final

from .audit import AUDIT_NAME, LOG_NAME, JsonlFile
from .errors import CliError
from .output import PROG, Context, Outcome, stream_stdout, warn

_TS_RE: Final = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:[.]([0-9]{1,6}))?Z"
)


def _reject_constant(_name: str) -> Any:
    raise ValueError("not JSON")


def parse_ts(value: object) -> datetime | None:
    """The time of a record's ``ts`` (``schemas/defs.json``: UTC, ``Z``); None when invalid."""
    if not isinstance(value, str):
        return None
    found = _TS_RE.fullmatch(value)
    if found is None:
        return None
    year, month, day, hour, minute, second, fraction = found.groups()
    try:
        return datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second),
            int((fraction or "0").ljust(6, "0")), tzinfo=UTC,
        )  # fmt: skip
    except ValueError:
        return None


class _Reader:
    """The whole records of one file, with the count of the lines that were not."""

    def __init__(self, file: JsonlFile) -> None:
        self.file = file
        self.skipped = 0

    def records(self) -> Iterator[tuple[datetime, str, dict[str, Any]]]:
        for raw in self.file.read_lines():
            if not raw:
                if raw is None:
                    self.skipped += 1
                continue  # a blank line is nothing, not damage
            record = self._parse(raw)
            if record is None:
                self.skipped += 1
                continue
            when = parse_ts(record.get("ts"))
            if when is None:
                self.skipped += 1
                continue
            try:
                text = json.dumps(
                    record,
                    ensure_ascii=True,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                )
            except (ValueError, RecursionError):  # a number too large for a float (1e999)
                self.skipped += 1
                continue
            yield when, text, record

    @staticmethod
    def _parse(raw: bytes) -> dict[str, Any] | None:
        try:
            record = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        except (ValueError, RecursionError):  # includes UnicodeDecodeError
            return None
        return record if isinstance(record, dict) else None  # pyright: ignore[reportUnknownVariableType]


def export_records(
    audit: JsonlFile, log: JsonlFile, since: datetime | None
) -> tuple[Iterator[tuple[str, dict[str, Any]]], tuple[_Reader, ...]]:
    """The exported records, one at a time as ``(line, record)``, and the readers (their
    ``skipped`` counts are complete once the iterator is exhausted)."""
    readers = (_Reader(audit), _Reader(log))
    merged = heapq.merge(
        *(r.records() for r in readers), key=lambda item: item[0]
    )  # stable: the audit file comes first on a tie

    def kept() -> Iterator[tuple[str, dict[str, Any]]]:
        for when, text, record in merged:
            if since is None or when >= since:
                yield text, record

    return kept(), readers


def handle(ctx: Context, args: argparse.Namespace) -> Outcome:
    store = ctx.store
    if store is None or store.source is None:
        raise CliError("internal", "export ran without a state directory")
    since: datetime | None = args.since
    show = not ctx.json and not ctx.quiet  # the lines are written as they are read
    keep = ctx.json or ctx.result_file is not None  # the array is built only when it is printed
    document: list[dict[str, Any]] = []
    code, closed = 0, False
    audit = JsonlFile(store.source, AUDIT_NAME)
    try:
        log = JsonlFile(store.source, LOG_NAME)
        try:
            records, readers = export_records(audit, log, since)

            def lines() -> Iterator[str]:
                for text, record in records:
                    if keep:
                        document.append(record)
                    if show:
                        yield text + "\n"

            stream = lines()
            if show:
                code, closed = stream_stdout(stream)
            for _ in stream:  # what stdout did not take is still read into a kept document
                pass
        finally:
            log.close()
    finally:
        audit.close()
    skipped = sum(r.skipped for r in readers)
    if skipped and not ctx.quiet and not closed:
        warn(f"{PROG}: warning: export skipped {skipped} unreadable line(s)\n")
    return Outcome(document, "", code)
