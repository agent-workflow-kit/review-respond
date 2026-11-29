"""The answer of ``claude-session kinds --kind respond --json`` for the sandbox probe tests."""

from __future__ import annotations

from typing import Any

from .fakes import Fakes


def profile(**over: Any) -> dict[str, Any]:
    """A schema-valid ``respond`` profile whose sandbox works; ``over`` replaces members."""
    doc: dict[str, Any] = {
        "name": "respond",
        "builtin": True,
        "fallback": False,
        "permission_profile": "respond",
        "sandbox": "required",
        "sandbox_available": True,
        "sandbox_problems": [],
        "reads_third_party": True,
        "implicit_done": False,
        "setting_sources": ["user"],
        "mcp": "none",
        "cwd": "caller",
        "env": {"inherit": False, "allow": [], "set_names": [], "path_prepend": []},
        "required_env_names": [],
        "path": "/usr/bin:/bin",
        "read_dirs": [],
        "write_dirs": [],
        "timeout": None,
        "interactive_timeout": None,
        "max_turns": None,
        "auto_exit": True,
        "backstop": False,
        "notes_context": False,
        "model": None,
        "claude_args": [],
        "warnings": [],
    }
    doc.update(over)
    return doc


def kinds_document(*profiles: dict[str, Any]) -> dict[str, Any]:
    return {
        "default_kind": "review",
        "repo": None,
        "claude_bin_resolved": None,
        "claude_version": None,
        "claude_version_ok": None,
        "state_dir_warnings": [],
        "min_claude_version": "2.0.0",
        "kinds": list(profiles) if profiles else [profile()],
        "warnings": [],
    }


def script_kinds(fakes: Fakes, document: dict[str, Any] | None = None, **kwargs: Any) -> None:
    """Answer every ``kinds`` call (``times=None``) with ``document`` or a working sandbox,
    replacing an earlier answer of this helper (the fake takes the first entry that matches)."""
    kwargs.setdefault("times", None)
    script = fakes._load()  # noqa: SLF001
    script["entries"] = [
        e for e in script["entries"] if (e["tool"], e["command"]) != ("claude-session", "kinds")
    ]
    fakes._save(script)  # noqa: SLF001
    if "stdout" in kwargs:
        fakes.script("claude-session", "kinds", **kwargs)
    else:
        fakes.script(
            "claude-session",
            "kinds",
            json=document if document is not None else kinds_document(),
            **kwargs,
        )
