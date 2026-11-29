"""The commit identity (docs/interface.md: Commit).

``git.user_name`` and ``git.user_email`` win; a key left unset is read from the global git
configuration files, parsed here: no git process, no ``include`` or ``includeIf`` (never
followed), only the ``[user]`` section's ``name`` and ``email``. The files are the user's own:
a regular file (a symlink to one is followed) owned by the current user, not world-writable
(group-writable is common under a private-group umask) and at most 1 MiB; anything else is
ignored, as is a file that does not parse (git itself would refuse it, so none of its values is
trusted). A leading UTF-8 byte order mark is skipped, as git does; a key without ``=`` is an
unset value that overrides an earlier one (git's last-wins gives it no value).

No text of a repository or of an agent is read here.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Mapping
from typing import Any, Final

from .errors import CliError

MAX_CONFIG_BYTES: Final = 1024 * 1024
MAX_IDENTITY_CHARS: Final = 1024
# git trims these from both ends of a name and an email (its ``crud``): control characters, space
# and ``. , : ; < > " ' \``; a value that is nothing else makes git refuse the commit.
_CRUD: Final = "".join(chr(c) for c in range(33)) + ".,:;<>\"'\\"
_SECTION: Final = re.compile(r"[A-Za-z0-9.-]+")
_KEY: Final = re.compile(r"[A-Za-z][A-Za-z0-9-]*")
_ESCAPES: Final = {"n": "\n", "t": "\t", "b": "\b", '"': '"', "\\": "\\"}
_WANTED: Final = frozenset({"user.name", "user.email"})


class _Syntax(ValueError):
    pass


def parse_git_config(text: str) -> dict[str, str | None] | None:
    """``{"user.name": ..., "user.email": ...}`` (only keys the file sets, the last value wins; a
    key without ``=`` is None), or None when the file is not valid git configuration syntax."""
    try:
        return _parse(text)
    except _Syntax:
        return None


def _parse(text: str) -> dict[str, str | None]:
    text = text.removeprefix("\ufeff")
    out: dict[str, str | None] = {}
    section: str | None = None  # lower-cased name; "" inside a subsection; None before any
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
        elif ch in "#;":
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "[":
            section, i = _header(text, i)
        else:
            if section is None:
                raise _Syntax("a key outside any section")
            m = _KEY.match(text, i)
            if m is None:
                raise _Syntax("bad key")
            key = m.group(0).lower()
            i = m.end()
            while i < n and text[i] in " \t":
                i += 1
            value: str | None = None
            if i < n and text[i] == "=":
                value, i = _value(text, i + 1)
            elif i < n and text[i] not in "\r\n#;":
                raise _Syntax("junk after a key")
            if f"{section}.{key}" in _WANTED:
                out[f"{section}.{key}"] = value
    return out


def _header(text: str, i: int) -> tuple[str, int]:
    """``[name]``, ``[name "sub"]``; returns the lower-cased name, or ``""`` for a section with a
    subsection (its keys are never the user's identity)."""
    n = len(text)
    i += 1
    m = _SECTION.match(text, i)
    if m is None:
        raise _Syntax("bad section")
    name = m.group(0)
    i = m.end()
    sub = False
    if "." in name:
        sub = True  # the deprecated [section.sub] form: a subsection, never the user section
    while i < n and text[i] in " \t":
        i += 1
    if i < n and text[i] == '"':
        sub = True
        i += 1
        while True:
            if i >= n or text[i] == "\n":
                raise _Syntax("unterminated subsection")
            if text[i] == "\\":
                i += 2
                continue
            if text[i] == '"':
                i += 1
                break
            i += 1
    while i < n and text[i] in " \t":
        i += 1
    if i >= n or text[i] != "]":
        raise _Syntax("unterminated section header")
    return ("" if sub else name.lower()), i + 1


def _value(text: str, i: int) -> tuple[str, int]:
    n = len(text)
    out: list[str] = []
    quoted = False
    pending_space = 0  # unquoted whitespace is kept only when more value follows
    while i < n:
        ch = text[i]
        if ch == "\n":
            break
        if ch == "\\":
            nxt = text[i + 1] if i + 1 < n else ""
            if nxt == "\n":
                i += 2
                continue
            if nxt == "\r" and text[i + 2 : i + 3] == "\n":
                i += 3
                continue
            if nxt not in _ESCAPES:
                raise _Syntax("bad escape")
            out.append(" " * pending_space + _ESCAPES[nxt])
            pending_space = 0
            i += 2
            continue
        if ch == '"':
            quoted = not quoted
            out.append(" " * pending_space)
            pending_space = 0
            i += 1
            continue
        if not quoted and ch in "#;":
            while i < n and text[i] != "\n":
                i += 1
            break
        if not quoted and ch in " \t\r":
            if out:
                pending_space += 1
            i += 1
            continue
        out.append(" " * pending_space + ch)
        pending_space = 0
        i += 1
    if quoted:
        raise _Syntax("unterminated quote")
    return "".join(out), i


# ---- the files ----------------------------------------------------------------------------


def _read_config(path: str, uid: int) -> dict[str, str | None]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return {}
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != uid
            or st.st_mode & 0o002
            or st.st_size > MAX_CONFIG_BYTES
        ):
            return {}
        data = os.read(fd, MAX_CONFIG_BYTES + 1)
    except OSError:
        return {}
    finally:
        os.close(fd)
    if len(data) > MAX_CONFIG_BYTES:
        return {}
    try:
        parsed = parse_git_config(data.decode("utf-8"))
    except UnicodeDecodeError:
        return {}
    return parsed or {}


def _home(env: Mapping[str, str]) -> str | None:
    home = env.get("HOME") or os.path.expanduser("~")
    return home if home and os.path.isabs(home) else None


def global_identity(env: Mapping[str, str], *, uid: int | None = None) -> dict[str, str | None]:
    """``user.name`` and ``user.email`` from ``$XDG_CONFIG_HOME/git/config`` (an absolute
    ``XDG_CONFIG_HOME``, else ``~/.config``) then ``~/.gitconfig``, which wins, key by key."""
    owner = os.geteuid() if uid is None else uid
    home = _home(env)
    paths: list[str] = []
    xdg = env.get("XDG_CONFIG_HOME", "")
    if xdg and os.path.isabs(xdg):
        paths.append(os.path.join(xdg, "git", "config"))
    elif home is not None:
        paths.append(os.path.join(home, ".config", "git", "config"))
    if home is not None:
        paths.append(os.path.join(home, ".gitconfig"))
    merged: dict[str, str | None] = {}
    for path in paths:
        merged.update(_read_config(path, owner))
    return merged


def _usable(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    return value


def resolve_identity(
    git: Any, env: Mapping[str, str], *, uid: int | None = None
) -> tuple[str, str]:
    """``(name, email)`` for the commit: ``git.user_name`` and ``git.user_email`` of the config,
    each falling back alone to the global git configuration. Neither found, or a value hardened
    git would refuse (control character, ``<``, ``>``, a leading dash, nothing left after git's
    trimming, over 1024 characters), is ``identity_missing``."""
    name, email = _usable(git.user_name), _usable(git.user_email)
    if name is None or email is None:
        found = global_identity(env, uid=uid)
        name = name if name is not None else _usable(found.get("user.name"))
        email = email if email is not None else _usable(found.get("user.email"))
    if name is None or email is None:
        raise CliError(
            "identity_missing",
            "no commit identity: set git.user_name and git.user_email in the config,"
            " or user.name and user.email in your global git config",
        )
    problem = identity_problem(name, email)
    if problem is not None:
        raise CliError("identity_missing", problem)
    return name, email


def value_problem(value: object) -> bool:
    """True when hardened git would refuse this name or email: not text, blank or nothing left
    after git trims its crud characters from both ends (git dies on such a name and commits an
    empty email), longer than ``MAX_IDENTITY_CHARS``, a leading dash, a line break, NUL, ``<``,
    ``>`` or another control character."""
    return (
        not isinstance(value, str)
        or not value.strip(_CRUD)
        or len(value) > MAX_IDENTITY_CHARS
        or value.startswith("-")
        or any(c in value for c in "\n\r\0<>")
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
    )


def identity_problem(name: str, email: str) -> str | None:
    """Why hardened git would refuse this identity (:func:`value_problem`), or None."""
    for what, value in (("name", name), ("email", email)):
        if value_problem(value):
            return f"the commit identity {what} cannot be used by git"
    return None
