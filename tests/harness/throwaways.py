"""wtctl throwaway answers as the pinned schemas describe them, for the cleanup tests.

``record`` builds the wtctl record of a throwaway (``show`` prints it bare, ``list`` holds a list
of them), ``removed`` is the answer of a completed ``remove``, ``wt_error`` the error envelope with
an optional refusal reason. Every builder validates when a test scripts it through ``Fakes.script``
(the default schema of the command), so a drift from the pinned wtctl fails at script time.
"""

from __future__ import annotations

from typing import Any

from tests.harness.agents import wt_record

TS = "2026-01-01T12:00:00Z"
HEAD = "e" * 40
APP_LABEL = "app=review-respond"


def labels_of(round_id: str, *, role: str = "round", pending: str | None = None) -> list[str]:
    items = [APP_LABEL, f"role={role}", f"round={round_id}"]
    if pending is not None:
        items.append(f"pending={pending}")
    return sorted(items)


def record(
    wt_id: str,
    round_id: str | None,
    *,
    role: str = "round",
    pending: str | None = None,
    **over: Any,
) -> dict[str, Any]:
    """A live throwaway record labeled the way review-respond labels its own."""
    labels = [] if round_id is None else labels_of(round_id, role=role, pending=pending)
    base = wt_record(wt_id, None) | {
        "object_type": "throwaway", "owned": None, "common_dir": None, "common_id": None,
        "admin_dir": None, "name": None, "branch": None, "created_branch": None, "base": None,
        "base_sha": None, "head_at_create": None, "remote": None, "baseline_digest": None,
        "bootstrap": None, "base_dir": "/work/tw", "root_id": "1:9", "holders": [],
        "sparse": None, "ref": HEAD, "source": "remote", "depth": 1,
        "path": f"/work/tw/{wt_id}", "labels": labels,
    }  # fmt: skip
    return base | over


def list_doc(*records: dict[str, Any]) -> dict[str, Any]:
    return {"records": list(records), "foreign": []}


def removed(wt_id: str, round_id: str | None = None, **over: Any) -> dict[str, Any]:
    return {
        "record": record(wt_id, round_id, state="removed", removed_at=TS),
        "checks": {},
        "overridden": [],
        "branch_deleted": False,
        "branch_kept_reason": None,
        "warnings": [],
    } | over


def wt_error(code: str, reason: str | None = None, message: str = "refused") -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if reason is not None:
        error["reason"] = reason
    if reason == "in_use":
        error["processes"] = []
    return {"error": error}
