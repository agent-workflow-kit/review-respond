"""The live reads of ``confirm`` step 2 (docs/interface.md: Confirm order, Push).

Everything here only reads: ``forgectl show``, ``forgectl comments``, ``forgectl compare``,
``wtctl locate`` and ``ls-remote --symref`` through the hardened-git module. What a read decides
(a closed PR ends the record, a late push moves it to ``pushed``) is done by ``confirm.py`` under
the PR's lease; nothing here writes.

``ls-remote`` needs a checkout to run in (the hardened-git module takes none other), and step 2
comes before the clean checkout exists, so ``probe_checkout`` makes an empty repository skeleton in
a fresh private directory under the state directory (no git process, no agent ever writes there)
and removes it afterwards (a probe directory a crash left behind is swept at the start of the next
probe once it is an hour old). The network allowlist of the module still reads that skeleton's
config.

Credentials (``pushcreds.Auth``: the host's token as the one URL-scoped header of the module, or
``SSH_AUTH_SOCK`` for ssh) come from the caller; ``landed`` is the Push section's function and
``confirmpush`` uses it too.
"""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Final

from . import hgit
from .detect import CommentRead, ReviewRead, read_pr_comments, read_pr_reviews
from .errors import CliError
from .gateway import Gateway, GatewayError, Result
from .hgit import HardenedGit, HardenedGitError
from .pending import Record
from .pushcreds import Auth

PROBE_PREFIX: Final = "probe-"
STALE_PROBE_SECONDS: Final = 3600.0
LANDED_STATUSES: Final = ("ahead", "identical")


# ---- the checkout ls-remote runs in ---------------------------------------------------------


def sweep_stale_probes(base: str) -> None:
    """Remove the ``probe-*`` directories of ``base`` that a crash left behind: real directories
    (never a symlink or file) owned by this user and older than an hour, each by its exact name
    with a no-follow ``rmtree``. Best effort: an entry that cannot be removed stays."""
    try:
        names = os.listdir(base)
    except OSError:
        return
    cutoff = time.time() - STALE_PROBE_SECONDS
    for name in names:
        if not name.startswith(PROBE_PREFIX):
            continue
        path = os.path.join(base, name)
        try:
            info = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mtime >= cutoff:
            continue
        shutil.rmtree(path, ignore_errors=True)  # never follows a link inside or at the top


@contextmanager
def probe_checkout(state_dir: str | os.PathLike[str]) -> Iterator[str]:
    """A fresh empty repository skeleton (``.git`` with ``HEAD``, ``objects`` and ``refs``) in a
    new 0700 directory of the state directory, removed on exit. Made with plain file calls: no
    git process runs before the module has looked at the checkout."""
    base = os.fspath(state_dir)
    sweep_stale_probes(base)
    root = tempfile.mkdtemp(prefix=PROBE_PREFIX, dir=base)  # 0700, ours
    try:
        git_dir = os.path.join(root, ".git")
        os.mkdir(git_dir, 0o700)
        for name in ("objects", "refs"):
            os.mkdir(os.path.join(git_dir, name), 0o700)
        with open(os.path.join(git_dir, "HEAD"), "w", encoding="ascii") as head:
            head.write("ref: refs/heads/main\n")
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ---- the reads ------------------------------------------------------------------------------


def fetch_url(gateway: Gateway, repo: str) -> str:
    """``fetch_url`` of ``wtctl locate`` (the push target). A failed or misfit answer is
    ``lower_failed``."""
    try:
        result = gateway.wtctl.locate(repo)
    except GatewayError:
        raise CliError(
            "lower_failed", "wtctl locate could not run", lower={"code": "spawn_failed"}
        ) from None
    doc: Any = result.json
    url = doc.get("fetch_url") if isinstance(doc, dict) else None
    if not result.ok or not isinstance(url, str) or not url:
        error: Any = doc.get("error") if isinstance(doc, dict) else None
        lower = error if isinstance(error, dict) else {"code": "bad_output"}
        raise CliError("lower_failed", "wtctl locate gave no usable fetch URL", lower=lower)
    return url


def _push_failed(why: str) -> CliError:
    return CliError("push_failed", f"cannot read the remote: {why}")


def default_branch(
    gateway: Gateway, state_dir: str | os.PathLike[str], url: str, auth: Auth | None = None
) -> str | None:
    """The default branch the host advertises: ``ls-remote --symref <url> HEAD``, the line
    ``ref: refs/heads/<name>`` then a tab and ``HEAD``. None when there is no such line (or an
    unacceptable name); ``auth`` is the host's credentials (none: an anonymous read). A refused URL
    or config, a failed or timed-out ``ls-remote`` is exit 12 ``push_failed`` (nothing changes).
    The remote's text is read as data only."""
    try:
        with probe_checkout(state_dir) as root:
            git = HardenedGit(gateway, checkout=root, home=os.fspath(state_dir))
            git.check_version()
            result: Result = git.ls_remote(
                url,
                patterns=("HEAD",),
                symref=True,
                auth_header=auth.header if auth else None,
                ssh_auth_sock=auth.ssh_auth_sock if auth else None,
            )
    except HardenedGitError as exc:
        raise _push_failed(_scrub(auth, str(exc))[:200]) from None
    except (GatewayError, OSError) as exc:
        raise _push_failed(type(exc).__name__) from None
    if not result.ok:
        why = "timed out" if result.timed_out else f"exit {result.returncode}"
        raise _push_failed(why)
    return hgit.default_branch(result.stdout)


def _scrub(auth: Auth | None, text: str) -> str:
    return auth.scrub(text) if auth else text


def default_branch_refusal(default: str | None, *refs: str) -> CliError | None:
    """``ineligible`` (``default_branch``) when no default branch is advertised or a head ref
    equals it (case folded); the head refs given are the PR's and the record's."""
    if default is None or any(ref.casefold() == default.casefold() for ref in refs):
        return CliError(
            "refused",
            "the head ref is the default branch, or the host advertises none",
            reason="ineligible",
            details={"reason": "default_branch"},
        )
    return None


def landed(gateway: Gateway, record: Record, head: str) -> str | None:
    """Push's ``landed(record, remote)``: the commit sha of the record that ``head`` contains, or
    None. ``head`` is one of ``commit_shas``, or ``forgectl compare`` says it is ahead of (or
    identical to) one of them. A compare of ``unavailable`` (forgectl: the forge cannot find the
    commit, as after a force push that dropped ours, or a commit that never reached it) says that
    ours is not in ``head``: it is skipped, and the answer is None (the caller reports
    ``remote_moved``; nothing is pushed on a ``head`` other than the record's own, so this cannot
    cause a second push). A failed call is ``lower_failed``: nothing is concluded from it."""
    if head in record.commit_shas:
        return head
    for sha in reversed(record.commit_shas):
        try:
            result = gateway.forgectl.compare(record.pr, sha, head)
        except GatewayError:
            raise CliError(
                "lower_failed", "forgectl compare could not run", lower={"code": "spawn_failed"}
            ) from None
        doc: Any = result.json
        status = doc.get("status") if isinstance(doc, dict) else None
        if not result.ok or not isinstance(status, str):
            error: Any = doc.get("error") if isinstance(doc, dict) else None
            raise CliError(
                "lower_failed",
                "forgectl compare failed",
                lower=error if isinstance(error, dict) else {"code": "bad_output"},
            )
        if status in LANDED_STATUSES:
            return sha
    return None


REVIEW_ID_PREFIX: Final = "gh:r:"  # a review body's id; pr-comment takes it as `reply --to`


def targets_review(comment_id: str) -> bool:
    """True for the id of a review body: the reads that judge it are the reviews read."""
    return comment_id.startswith(REVIEW_ID_PREFIX)


@dataclass(frozen=True)
class OpenReplies:
    """Which reads Replies needs: the open (not yet settled) replies, split by what they target.
    The reviews read is made only when ``reviews`` is above zero, the comments read only when
    ``others`` is (design D-39)."""

    reviews: int
    others: int

    @property
    def count(self) -> int:
        return self.reviews + self.others

    @property
    def any(self) -> bool:
        return self.count > 0


OPEN_REPLY_STATUSES: Final = ("pending", "failed", "unknown")


def open_replies(record: Record) -> OpenReplies:
    open_ids = [r.comment_id for r in record.replies if r.status in OPEN_REPLY_STATUSES]
    reviews = sum(1 for cid in open_ids if targets_review(cid))
    return OpenReplies(reviews, len(open_ids) - reviews)


@dataclass(frozen=True)
class ReplyReads:
    """The live reads of a confirm call: ``comments`` only when a non-review reply is open,
    ``reviews`` only when a review reply is. A read that was not needed is None."""

    comments: CommentRead | None = None
    reviews: ReviewRead | None = None


def read_for_replies(
    gateway: Gateway, record: Record, have: ReplyReads | None = None
) -> ReplyReads:
    """Every read the open replies of ``record`` need and ``have`` does not already hold, all made
    here so that both precede the first post. A failed read raises ``lower_failed`` and nothing has
    been written."""
    open_ = open_replies(record)
    held = have or ReplyReads()
    comments = held.comments
    if open_.others and comments is None:
        comments = read_pr_comments(gateway, record.pr)
    reviews = held.reviews
    if open_.reviews and reviews is None:
        reviews = read_pr_reviews(gateway, record.pr)
    return ReplyReads(comments, reviews)
