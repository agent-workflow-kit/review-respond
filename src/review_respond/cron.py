"""``cron install`` and ``cron uninstall``: the one managed block of the user's crontab
(docs/interface.md: ``cron``, Files and state).

The block is the header ``# review-respond managed v1 every=5m``, a ``PATH=`` line, one entry that
runs ``check --quiet`` (with ``XDG_CONFIG_HOME=`` and ``XDG_STATE_HOME=`` as an inline prefix when
those variables are set, so they reach no other entry) and the line
``# review-respond managed end``. The rest of the crontab is bytes that come back unchanged (CRLF
and bytes that are not UTF-8 included); the one addition is a final newline when the table would
otherwise not end in one (cron refuses such a table).

Rules where the interface is silent (the conservative reading in each case):

- A crontab whose block is not exactly one start line followed later by one end line (no end, a
  second start or end, an end before the start) or that holds a line that looks like a marker
  without being one (other spacing) is refused untouched by both commands: exit 2 ``usage`` with
  ``details.kind: malformed_crontab``.
- A value that cannot go into the block safely is refused, never quoted or skipped: whitespace,
  control, format and separator characters and ``' " ` % $ \\ ; & | < > ( ) { } [ ] * ? ! # ^``
  in a directory, the binary path or an XDG value (exit 2 ``usage``, ``details.kind:
  unsafe_value``), a ``:`` in a directory, a relative path, a line over 999 bytes. Any problem
  with ``cron.env_file`` (unsafe character, relative, too long on its own) is ``config_invalid``;
  directories, the binary path and XDG values are ``unsafe_value``. A PATH directory that is
  world-writable is ``unsafe_value`` too. Messages never carry the offending value.
- The table is changed only through ``crontab -`` (stdin) or ``crontab -r`` (nothing left). It is
  read again just before the write (an edit in between starts over, three times at most) and read
  back after it. There is no lock and no backup file: the crontab program is the only writer.
- The text of ``crontab``'s stderr is never put in an error (it can echo crontab lines).
- A crontab larger than 1 MiB or holding a NUL byte is not touched (``internal``).
- ``install`` needs the programs ``check`` runs (``deps.require``); ``uninstall`` needs none.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Final

from .config import Config
from .deps import require, safe_path
from .errors import CliError
from .gateway import CRONTAB_TABLE_CAP, Gateway, GatewayError, Result, SpawnError
from .output import Context, Outcome, sanitize_line

EVERY: Final = "5m"
SCHEDULE: Final = "*/5 * * * *"
HEADER: Final = f"# review-respond managed v1 every={EVERY}"
END_LINE: Final = "# review-respond managed end"
_START_PREFIX: Final = b"# review-respond managed v"
_END: Final = END_LINE.encode()
_LOOKS_LIKE_MARKER: Final = re.compile(rb"\s*#\s*review-respond\s+managed(\s|$)")
MAX_LINE_BYTES: Final = 999  # cron reads a line into a 1000-byte buffer with its terminator
MAX_BLOCK_LINES: Final = 16  # schemas/cli/cron-*.json
MAX_BLOCK_LINE_CHARS: Final = 4096
_ATTEMPTS: Final = 3
XDG_NAMES: Final = ("XDG_CONFIG_HOME", "XDG_STATE_HOME")
# What `check` runs, by name, in the order of the PATH line (agent-spawn resolves claude-session on
# the PATH of the cron environment) and the one that is optional.
CRON_TOOLS: Final = ("forgectl", "agent-spawn", "claude-session", "pr-comment", "wtctl", "git")
OPTIONAL_TOOL: Final = "jobsctl"
SYSTEM_DIRS: Final = ("/usr/local/bin", "/usr/bin", "/bin")
_REFUSED_CHARS: Final = frozenset("'\"`%$\\;&|<>(){}[]*?!#^")

_SOURCES: Final = re.compile(r"(?:\S+ ){5}\. '([^']*)' && ")

_isdir = os.path.isdir  # seam: tests patch this name, not the shared `os.path` module


def _mode(path: str) -> int:
    """The st_mode of a PATH directory; the seam that keeps tests off the real system dirs."""
    return os.stat(path).st_mode


class UnsafeValueError(Exception):
    """A value that cannot be written into the block; the message never holds the value."""

    def __init__(self, message: str, *, field: str = "block") -> None:
        super().__init__(message)
        self.field = field


class MalformedCrontab(Exception):
    """The crontab holds a managed block that cannot be read unambiguously."""


# ---- the block ----------------------------------------------------------------------------


def _plain(text: str) -> bool:
    return bool(text) and not any(
        ch in _REFUSED_CHARS or ch.isspace() or not ch.isprintable() for ch in text
    )


def _need_path(what: str, text: str, *, field: str = "block", colon: bool = False) -> None:
    if not text.startswith("/"):
        raise UnsafeValueError(f"{what} is not an absolute path", field=field)
    if not _plain(text) or (colon and ":" in text):
        raise UnsafeValueError(
            f"{what} has whitespace or characters that cannot go in a crontab", field=field
        )


def _too_long(line: str) -> bool:
    return len(line.encode("utf-8", "surrogateescape")) > MAX_LINE_BYTES


def build_block(
    dirs: Sequence[str],
    binary: str,
    env_file: str | None,
    xdg: Mapping[str, str],
) -> list[str]:
    """The block's lines. Every value is checked again here, whoever checked it before."""
    for path in dirs:
        _need_path("a directory of the cron PATH", path, colon=True)
    _need_path("the path of review-respond", binary)
    if env_file is not None:
        _need_path("cron.env_file", env_file, field="env_file")
    for name, value in xdg.items():
        _need_path(name, value)
    source = f". '{env_file}' && " if env_file else ""
    inline = "".join(f"{name}='{value}' " for name, value in xdg.items())
    entry = f"{SCHEDULE} {source}{inline}'{binary}' check --quiet"
    lines = [HEADER, "PATH=" + ":".join(dirs), entry, END_LINE]
    for line in lines:
        if _too_long(line):
            # the env file is to blame only when the line fits without it
            blame = line is entry and bool(source) and not _too_long(line.replace(source, "", 1))
            what = "cron.env_file" if blame else "a line of the block"
            raise UnsafeValueError(
                f"{what} would make a crontab line longer than {MAX_LINE_BYTES} bytes",
                field="env_file" if blame else "block",
            )
    return lines


def locate_binary(argv0: str, path_env: str) -> str:
    """The absolute path of this program: ``argv[0]`` when it is the installed script, else the
    first ``review-respond`` on ``path_env`` (a ``python -m`` run). Symlinks are kept, so an
    upgrade that re-points them keeps working."""
    found: str | None = None
    if os.path.basename(argv0) == "review-respond":
        found = os.path.abspath(argv0) if "/" in argv0 else shutil.which(argv0, path=path_env)
    if found is None:
        found = shutil.which("review-respond", path=path_env)
    if found is None:
        raise CliError("internal", "cannot find the review-respond executable; put it on PATH")
    found = os.path.abspath(found)
    if not os.path.isfile(found) or not os.access(found, os.X_OK):
        raise CliError("internal", "the review-respond executable is not an executable file")
    return found


def _which(tool: str, path_env: str) -> str | None:
    found = shutil.which(tool, path=path_env)
    return os.path.abspath(found) if found else None


def path_dirs(binary: str, path_env: str, home: str) -> list[str]:
    """The directories of the ``PATH=`` line: those of the binaries ``check`` runs, then the
    default ones that exist. Each is checked here so the message can name what is wrong."""
    dirs: list[str] = [os.path.dirname(binary)]
    for tool in (*CRON_TOOLS, OPTIONAL_TOOL):
        found = _which(tool, path_env)
        if found is None:
            continue  # a required one was checked by `require`; jobsctl is optional
        dirs.append(os.path.dirname(found))
    if os.path.isabs(home):
        dirs.append(f"{home}/.local/bin")
    dirs.extend(SYSTEM_DIRS)
    out: list[str] = []
    for path in dirs:
        if path in out:
            continue
        if path in SYSTEM_DIRS or path.endswith("/.local/bin"):
            if not _isdir(path):
                continue
        _refuse_world_writable(path)
        out.append(path)
    return out


def _refuse_world_writable(path: str) -> None:
    """Anyone could plant a program in a world-writable directory that cron then trusts. Group
    write stays allowed (Homebrew)."""
    try:
        mode = _mode(path)
    except OSError:
        return
    if mode & 0o002:
        raise UnsafeValueError("a directory of the cron PATH is writable by everyone")


# ---- the crontab text ---------------------------------------------------------------------


def _split(raw: bytes) -> list[bytes]:
    lines = raw.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return lines


def _is_end(line: bytes) -> bool:
    return line.rstrip(b" \t\r") == _END


def _is_start(line: bytes) -> bool:
    return line.rstrip(b" \t\r").startswith(_START_PREFIX)


def _malformed(problem: str) -> MalformedCrontab:
    return MalformedCrontab(
        f"the crontab {problem}; it is unchanged: repair or remove the block by hand"
    )


def locate(lines: list[bytes]) -> tuple[int, int] | None:
    """(start, end) of the one block, None when there is none; anything else raises."""
    starts: list[int] = []
    ends: list[int] = []
    for index, line in enumerate(lines):
        if _is_end(line):
            ends.append(index)
        elif _is_start(line):
            starts.append(index)
        elif _LOOKS_LIKE_MARKER.match(line):
            raise _malformed("has a line that looks like a review-respond marker but is not one")
    if not starts and not ends:
        return None
    if not ends:
        raise _malformed("has a '# review-respond managed' line but no end line")
    if not starts:
        raise _malformed("has a '# review-respond managed end' line with no start line")
    if len(starts) > 1 or len(ends) > 1:
        raise _malformed("has more than one managed block")
    if ends[0] < starts[0]:
        raise _malformed("has its end line before its start line")
    return starts[0], ends[0]


def _check_table(raw: bytes) -> None:
    if b"\0" in raw:
        raise CliError("internal", "the existing crontab contains a NUL byte; not touching it")


def splice(table: bytes | None, block: Sequence[str]) -> tuple[bytes, bool]:
    """``table`` with the block appended or replaced in place, and whether one was there."""
    raw = table or b""
    _check_table(raw)
    lines = _split(raw)
    new = [line.encode("utf-8", "surrogateescape") for line in block]
    where = locate(lines)
    if where is None:
        return b"\n".join([*lines, *new]) + b"\n", False
    start, end = where
    if lines[start : end + 1] == new:
        return raw, True  # already current: not even a final newline is added
    return b"\n".join([*lines[:start], *new, *lines[end + 1 :]]) + b"\n", True


def remove_block(table: bytes | None) -> tuple[bytes, list[bytes] | None]:
    """``table`` without the block, and the block's lines (None when there was none)."""
    raw = table or b""
    _check_table(raw)
    lines = _split(raw)
    where = locate(lines)
    if where is None:
        return raw, None
    start, end = where
    rest = [*lines[:start], *lines[end + 1 :]]
    return (b"\n".join(rest) + b"\n" if rest else b""), lines[start : end + 1]


def block_of(table: bytes | None) -> list[str] | None:
    """The managed block's lines as text, None when there is none (``validate``)."""
    found = locate(_split(table or b""))
    if found is None:
        return None
    lines = _split(table or b"")[found[0] : found[1] + 1]
    return [x.rstrip(b"\r").decode("utf-8", "replace") for x in lines]


# ---- the crontab program ------------------------------------------------------------------


def _fail(message: str) -> CliError:
    return CliError("internal", message)


def _failure(result: Result) -> str:
    """The exit code only: crontab's stderr can echo crontab lines (which may hold secrets)."""
    if result.timed_out:
        return "it timed out"
    return f"exit {result.returncode}"


def crontab_found(gateway: Gateway) -> bool:
    return shutil.which("crontab", path=safe_path(gateway.env.get("PATH"))) is not None


def read_table(gateway: Gateway) -> bytes | None:
    """The crontab as stored, None when the user has none."""
    if not crontab_found(gateway):
        raise CliError("tool_missing", "crontab is not installed; install cron to use `cron`")
    try:
        result = gateway.crontab.read()
    except SpawnError:
        raise CliError("tool_missing", "crontab cannot be started; install cron") from None
    except GatewayError as exc:
        raise _fail(f"the crontab command cannot be run ({exc})") from None
    if result.overflow:
        raise _fail("the existing crontab is larger than 1 MiB; not touching it")
    if result.timed_out:
        raise _fail("cannot read the crontab: the crontab command timed out")
    raw = result.stdout.encode("utf-8", "surrogateescape")
    if result.returncode == 0:
        if len(raw) > CRONTAB_TABLE_CAP:
            raise _fail("the existing crontab is larger than 1 MiB; not touching it")
        return raw
    if result.returncode == 1 and "no crontab for" in result.stderr:
        return None
    raise _fail(f"cannot read the crontab ({_failure(result)}); run `crontab -l` by hand")


def _write(gateway: Gateway, data: bytes) -> None:
    """Install ``data``, or remove the crontab when ``data`` is empty."""
    try:
        if data:
            result = gateway.crontab.write(data.decode("utf-8", "surrogateescape"))
        else:
            result = gateway.crontab.remove()
    except GatewayError as exc:
        raise _fail(f"the crontab command cannot be run ({exc})") from None
    removing = not data
    if result.timed_out:
        raise _fail(
            "the crontab command timed out; the crontab may have been changed: check it by hand"
        )
    if not result.ok and not (removing and "no crontab for" in result.stderr):
        raise _fail(f"the crontab command failed ({_failure(result)}); your crontab is unchanged")


def _same(a: bytes | None, b: bytes | None) -> bool:
    return (a or b"") == (b or b"")


def commit[T](
    gateway: Gateway, compute: Callable[[bytes | None], tuple[bytes, T]]
) -> tuple[bool, T]:
    """Read, compute the new table, read again to catch another editor, write, read back and
    compare. Returns whether it wrote and what ``compute`` returned."""
    for _ in range(_ATTEMPTS):
        before = read_table(gateway)
        after, info = compute(before)
        if _same(before, after):
            return False, info
        if not _same(read_table(gateway), before):
            continue  # edited meanwhile: compute again from what is there now
        _write(gateway, after)
        if not _same(read_table(gateway), after):
            raise _fail("the crontab differs from what was written; check it by hand")
        return True, info
    raise _fail("the crontab keeps changing under us; run the command again")


def preview[T](
    gateway: Gateway, compute: Callable[[bytes | None], tuple[bytes, T]]
) -> tuple[bool, T]:
    """``--dry-run``: one read and the same ``compute``; whether a real run would write."""
    before = read_table(gateway)
    after, info = compute(before)
    return not _same(before, after), info


# ---- the commands -------------------------------------------------------------------------


def _text(lines: Sequence[bytes | str]) -> list[str]:
    out = [
        (x.rstrip(b"\r").decode("utf-8", "replace") if isinstance(x, bytes) else x) for x in lines
    ]
    return [x[:MAX_BLOCK_LINE_CHARS] for x in out[:MAX_BLOCK_LINES]]


def _gateway(config: Config) -> Gateway:
    from .validate import child_env  # validate imports this module: import it late

    tokens = {c.token_env for c in config.hosts.values() if c.token_env}
    return Gateway(child_env(dict(os.environ), tokens))


def _usage_unsafe(exc: UnsafeValueError) -> CliError:
    if exc.field == "env_file":
        return CliError("config_invalid", str(exc))
    return CliError("usage", str(exc), details={"kind": "unsafe_value"})


def _malformed_error(exc: MalformedCrontab) -> CliError:
    return CliError("usage", str(exc), details={"kind": "malformed_crontab"})


def _plan_block(config: Config, gateway: Gateway) -> list[str]:
    environ = dict(os.environ)
    path_env = safe_path(environ.get("PATH"))
    try:
        # the cheap checks first: a bad value is reported before any program is run
        if config.cron.env_file is not None:
            _need_path("cron.env_file", config.cron.env_file, field="env_file")
        xdg = {n: environ[n] for n in XDG_NAMES if environ.get(n)}
        for name, value in xdg.items():
            _need_path(name, value)
        require(gateway, *CRON_TOOLS)
        binary = locate_binary(sys.argv[0] if sys.argv else "review-respond", path_env)
        _need_path("the path of review-respond", binary)
        dirs = path_dirs(binary, path_env, environ.get("HOME", ""))
        for path in dirs:
            _need_path("a directory of the cron PATH", path, colon=True)
        return build_block(dirs, binary, config.cron.env_file, xdg)
    except UnsafeValueError as exc:
        raise _usage_unsafe(exc) from None


def _install(ctx: Context, config: Config) -> Outcome:
    gateway = _gateway(config)
    block = _plan_block(config, gateway)

    def compute(table: bytes | None) -> tuple[bytes, bool]:
        try:
            return splice(table, block)
        except MalformedCrontab as exc:
            raise _malformed_error(exc) from None

    if ctx.dry_run:
        changed, replaced = preview(gateway, compute)
    else:
        changed, replaced = commit(gateway, compute)
    payload = {
        "action": "install",
        "dry_run": ctx.dry_run,
        "changed": changed,
        "replaced": replaced,
        "block": _text(block),
    }
    verb = "update" if replaced else "install"
    if ctx.dry_run:
        head = (
            "dry run: the review-respond cron block is already current"
            if not changed
            else f"dry run: would {verb} the review-respond cron block"
        )
    elif changed:
        head = f"{'updated' if replaced else 'installed'} the review-respond cron block"
    else:
        head = "the review-respond cron block is already current"
    return Outcome(payload, "\n".join([f"{head} (every {EVERY})", *block]) + "\n")


def _uninstall(ctx: Context, config: Config) -> Outcome:
    gateway = _gateway(config)

    def compute(table: bytes | None) -> tuple[bytes, list[bytes] | None]:
        try:
            return remove_block(table)
        except MalformedCrontab as exc:
            raise _malformed_error(exc) from None

    if ctx.dry_run:
        changed, removed = preview(gateway, compute)
    else:
        changed, removed = commit(gateway, compute)
    block = _text(removed) if removed else None
    payload = {"action": "uninstall", "dry_run": ctx.dry_run, "changed": changed, "block": block}
    if ctx.dry_run:
        head = (
            "dry run: would remove the review-respond cron block"
            if changed
            else "dry run: no review-respond cron block to remove"
        )
    else:
        head = (
            "removed the review-respond cron block"
            if changed
            else "no review-respond cron block to remove"
        )
    shown = [sanitize_line(line) for line in block or []]
    return Outcome(payload, "\n".join([head, *shown]) + "\n")


def handle(ctx: Context, args: argparse.Namespace) -> Outcome:
    config = ctx.settings
    if config is None:  # the dispatcher loads it for every command but `validate`
        raise CliError("internal", "the configuration is not loaded")
    if args.action == "install":
        return _install(ctx, config)
    return _uninstall(ctx, config)


# ---- the `cron_path` check of `validate` --------------------------------------------------


def path_problems(block: Sequence[str], environ: Mapping[str, str]) -> list[str]:
    """What is wrong with the installed block: a PATH directory that is gone, a program ``check``
    runs that no directory of it holds, an env file the entry sources that cannot be read. With
    several ``PATH=`` lines the last wins, as in cron."""
    value = next((x[5:] for x in reversed(block) if x.startswith("PATH=")), None)
    if value is None:
        return ["the block has no PATH line"]
    dirs = [d for d in value.split(":") if d]
    problems = [f"the cron PATH directory {d} does not exist" for d in dirs if not os.path.isdir(d)]
    tools = ["review-respond", *CRON_TOOLS]
    if shutil.which(OPTIONAL_TOOL, path=safe_path(environ.get("PATH"))) is not None:
        tools.append(OPTIONAL_TOOL)  # jobsctl is used when it is installed
    for tool in tools:
        if not any(_is_exe(os.path.join(d, tool)) for d in dirs if os.path.isabs(d)):
            problems.append(f"{tool} is not in any directory of the cron PATH")
    for line in block:
        found = _SOURCES.match(line)
        if found and not _readable_file(found.group(1)):
            problems.append(f"the env file {found.group(1)} is not a readable file")
    return [sanitize_line(p) for p in problems]


def _readable_file(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.R_OK)


def _is_exe(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)
