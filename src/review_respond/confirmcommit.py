"""``confirm`` step 6: the commit (docs/interface.md: Confirm order, Commit).

Runs under the PR's lease on the clean checkout step 5 kept (``confirmdiff.Rebuilt``), through
hardened git only (``hgit.HardenedGit``: hooks off, signing off, repository config that could run
a program refused, an environment built from scratch). Untrusted text never reaches argv or the
environment: the message and the path list travel in files of the record's own stored-file
directory (``-F`` and ``--pathspec-from-file``); the author, committer and user come from the
identity the caller resolved.

Before anything is committed the checkout is checked again, because a commit made from an index
nobody reviewed would be the worst outcome of this tool:

1. HEAD is exactly the recorded ``head_sha``;
2. the listed paths are staged again with literal pathspecs;
3. the staged patch is byte-identical to the stored one (``diff_sha256``): nothing else is staged
   and nothing changed since step 5;
4. the staged raw listing carries no mode this tool does not write: a new file is ``100644``, an
   existing file keeps its mode (``100644`` or ``100755``), and a symlink, a gitlink (submodule), a
   type change or any mode change is refused. File modes are never copied from the round.

After the commit the new commit is checked the same way: one parent equal to ``head_sha`` and a
patch against it that equals the stored diff. Nothing is pushed here (``confirmpush``).
"""

from __future__ import annotations

import os
import re
from typing import Final

from .confirmdiff import Rebuilt
from .diffstore import digest
from .errors import CliError
from .gateway import Gateway
from .gitident import identity_problem
from .hgit import HardenedGit, HardenedGitError
from .pending import Record
from .store import FILES_DIR, StateDir

MAX_PATCH_BYTES: Final = 32 * 1024 * 1024
MAX_LISTING_BYTES: Final = 8 * 1024 * 1024
_OID: Final = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_RAW: Final = re.compile(r":([0-7]{6}) ([0-7]{6}) [0-9a-f]{40,64} [0-9a-f]{40,64} ([A-Z])[0-9]*")
_FILE_MODES: Final = ("100644", "100755")
_ABSENT: Final = "000000"
NEW_FILE_MODE: Final = "100644"


def _failed(message: str) -> CliError:
    return CliError("lower_failed", message, lower={"code": "commit_failed"})


def parse_raw_modes(data: bytes) -> str | None:
    """Why the staged ``diff --cached --raw -z`` listing carries a mode (or a status) a commit
    must not, or None. The listing is NUL terminated: ``:src dst sha sha STATUS NUL path NUL``."""
    if not data:
        return None
    if not data.endswith(b"\0"):
        return "the staged listing is not NUL terminated"
    fields = data[:-1].split(b"\0")
    if len(fields) % 2:
        return "the staged listing has an entry without a path"
    for i in range(0, len(fields), 2):
        meta = _RAW.fullmatch(fields[i].decode("ascii", "replace"))
        if meta is None or not fields[i + 1]:
            return "the staged listing does not parse"
        src, dst, status = meta.group(1), meta.group(2), meta.group(3)
        if status == "A" and src == _ABSENT and dst == NEW_FILE_MODE:
            continue
        if status == "M" and src == dst and src in _FILE_MODES:
            continue
        if status == "D" and src in _FILE_MODES and dst == _ABSENT:
            continue
        return (
            "a staged change carries a mode or kind review-respond does not commit"
            f" (status {status}, modes {src} -> {dst}): symlinks, submodules, type and mode"
            " changes are refused"
        )
    return None


def _stored(state: StateDir, owner: str, data: bytes) -> str:
    name = state.put_file(owner, data)
    return os.fspath(state.path / FILES_DIR / owner / name)


def _out(git: HardenedGit, sub: str, args: list[str], cap: int) -> bytes:
    try:
        result = git.run(sub, args, max_output=cap)
    except HardenedGitError as exc:
        raise _failed(f"git {sub} was refused: {exc}") from None
    if not result.ok:
        why = "output over the limit" if result.overflow else f"exit {result.returncode}"
        raise _failed(f"git {sub} failed ({why})")
    return result.stdout.encode("utf-8", "surrogateescape")


def rev_oid(git: HardenedGit, revision: str) -> str:
    found = _out(git, "rev-parse", ["--verify", revision], 4096).decode("ascii", "replace").strip()
    if _OID.fullmatch(found) is None:
        raise _failed(f"git rev-parse {revision} gave no object id")
    return found


def _changed() -> CliError:
    return CliError(
        "refused",
        "the diff is no longer what was recorded",
        reason="diff_changed",
        details={"cause": "recomputed"},
    )


def commit_clean(
    *,
    gateway: Gateway,
    state: StateDir,
    record: Record,
    built: Rebuilt,
    message: str,
    identity: tuple[str, str],
) -> str:
    """Stage exactly the stored diff's paths in the clean checkout and commit them with
    ``identity`` and ``message`` (the cleaned text, trailer included). Returns the new commit's
    sha. Raises ``identity_missing`` (an identity git would refuse), ``diff_changed`` (the index
    is not the stored diff) or ``lower_failed`` (anything else); a refusal leaves no commit."""
    if record.diff_sha256 is None or not built.stored.touched:
        raise ValueError("a record without a diff has nothing to commit")
    problem = identity_problem(*identity)
    if problem is not None:
        raise CliError("identity_missing", problem)
    try:
        git = HardenedGit(
            gateway, checkout=built.clean_root, home=os.fspath(state.path), identity=identity
        )
    except HardenedGitError as exc:
        raise _failed(f"the clean checkout cannot be used: {exc}") from None
    if rev_oid(git, "HEAD") != record.head_sha:
        raise _failed("the clean checkout is not at the recorded head")
    listing = b"".join(p.encode("utf-8") + b"\0" for p in built.stored.touched)
    pathspec = _stored(state, record.id, listing)
    _out(git, "add", [f"--pathspec-from-file={pathspec}", "--pathspec-file-nul"], 4096)
    if digest(_out(git, "diff", ["--cached"], MAX_PATCH_BYTES)) != record.diff_sha256:
        raise _changed()
    bad = parse_raw_modes(_out(git, "diff", ["--cached", "--raw", "-z"], MAX_LISTING_BYTES))
    if bad is not None:
        raise _failed(bad)
    message_file = _stored(state, record.id, message.encode("utf-8"))
    _out(git, "commit", ["--quiet", "-F", message_file], 1024 * 1024)
    sha = rev_oid(git, "HEAD")
    if rev_oid(git, "HEAD^1") != record.head_sha:
        raise _failed("the new commit is not a child of the recorded head")
    if digest(_out(git, "diff", ["HEAD^1", "HEAD"], MAX_PATCH_BYTES)) != record.diff_sha256:
        raise _failed("the new commit does not carry the stored diff")
    return sha
