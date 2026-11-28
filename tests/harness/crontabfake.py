"""Drives the fake ``crontab`` of one test (tests/fakebin/crontab): the table and its call log.

The table lives in the world's private state directory; nothing here touches a real crontab.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .plugin import World


@dataclass(frozen=True)
class CrontabCall:
    argv: list[str]
    stdin: bytes | None
    env: dict[str, str]
    table_before: bytes | None


class FakeCrontab:
    def __init__(self, world: World) -> None:
        self.dir = world.fakes.state_dir
        self.table_path = self.dir / "crontab.txt"

    @property
    def table(self) -> bytes | None:
        """The stored table, None when the user has no crontab."""
        return self.table_path.read_bytes() if self.table_path.exists() else None

    def set_table(self, data: bytes | None) -> None:
        if data is None:
            self.table_path.unlink(missing_ok=True)
        else:
            self.table_path.write_bytes(data)

    def fail(self, form: str, *, exit: int = 1, stderr: str = "", times: int | None = None) -> None:
        """Make ``crontab <form>`` (``-l``, ``-`` or ``-r``) fail, ``times`` calls or always."""
        path = self.dir / "crontab.fail.json"
        doc: dict[str, Any] = json.loads(path.read_text()) if path.exists() else {}
        spec: dict[str, Any] = {"exit": exit, "stderr": stderr}
        if times is not None:
            spec["times"] = times
        doc[form] = spec
        path.write_text(json.dumps(doc))

    def calls(self) -> list[CrontabCall]:
        path = self.dir / "crontab.calls.jsonl"
        if not path.exists():
            return []
        out: list[CrontabCall] = []
        for line in path.read_text().splitlines():
            rec = json.loads(line)
            stdin = bytes.fromhex(rec["stdin_hex"]) if rec["stdin_hex"] is not None else None
            before = bytes.fromhex(rec["table_hex"]) if rec["table_hex"] is not None else None
            out.append(CrontabCall(rec["argv"][1:], stdin, rec["env"], before))
        return out

    def writes(self) -> list[CrontabCall]:
        """The calls that change the table (``-`` and ``-r``)."""
        return [c for c in self.calls() if c.argv in (["-"], ["-r"])]
