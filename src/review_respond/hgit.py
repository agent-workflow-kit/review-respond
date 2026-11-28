"""The hardened-git module (Stage 4): git on a checkout that no agent wrote, run safely.

It implements architecture section 13.2 rule 10 and docs/interface.md, Hardened git. Later stages
call it and never run git any other way:

- TODO(#28): the stored diff (``add --pathspec-from-file``, ``diff --cached`` in three forms) and
  the extraction into the clean checkout call :meth:`HardenedGit.run`.
- TODO(#33): the commit (``commit -F <message file>``) and its identity call
  :meth:`HardenedGit.run`.
- TODO(#34): the push, ``remote_head`` and the default-branch read call :meth:`HardenedGit.push`
  and :meth:`HardenedGit.ls_remote`, then :func:`parse_ls_remote`, :func:`remote_ref_sha` and
  :func:`default_branch`.

What one call does:

- The environment is built from scratch (:func:`build_env`); nothing of the caller's or of the
  gateway's reaches git. Every ``GIT_*`` name that is set is set here.
- The argv is fixed: ``git --no-pager -c <override>... --git-dir=<> --work-tree=<> <sub>
  <injected flags> <options> [-- <paths>]``. A call names a subcommand from a closed allowlist,
  options from an exact per-subcommand table (an abbreviation is not in the table, so it is
  refused), at most a few option values (a separate token never starts with ``-``; file values are
  absolute) and paths, which always follow a ``--`` the module adds.
- Before each command the repository config is listed (``config --list -z`` under the same
  overrides). Every ``filter.<name>`` driver and every ``http.*extraheader`` key it holds is
  blanked by its exact name through ``GIT_CONFIG_COUNT``. If the listing fails, times out or is
  cut off, nothing runs (fail closed). A network command also refuses a config that could redirect
  it (``url.*.insteadOf``, ``http.*``, ``credential.*``, ``remote.*.uploadpack``, ...).
- Output is capped through the gateway (``max_output``) and every call has a timeout; the
  gateway stops the whole process group on either.
- The checkout must be a directory owned by the current user whose ``.git`` is a real directory (no
  symlink, no pointer file, no ``commondir``); ``--git-dir`` and ``--work-tree`` are always
  explicit,
  so ``core.worktree`` and discovery never apply.

The two documented corrections to the recipe's literal text (interface.md, Hardened git) are
visible here: ``GIT_ALLOW_PROTOCOL`` is the URL's scheme for ``push`` and ``ls-remote`` only and
``none`` otherwise (1), ``GIT_SHALLOW_FILE`` is the checkout's own ``shallow`` file (2), and the
others follow from them: literal pathspecs come from ``GIT_LITERAL_PATHSPECS`` (3),
``core.sshCommand`` is one argv element (4), and ``--text --full-index --no-renames`` are injected
with the other flags and cannot be passed (5).

Untrusted text never travels in argv or the environment: a commit message goes in a file named by
``-F``, a path list in a file named by ``--pathspec-from-file``. The only values that reach argv
are checked paths, checked refs, checked URLs and the identity.
"""

from __future__ import annotations

import math
import os
import re
import stat
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from .artifact import path_problem
from .gateway import Gateway, Result, parse_version

MIN_GIT_VERSION = (2, 34, 0)
DEFAULT_TIMEOUT = 60.0
DEFAULT_NETWORK_TIMEOUT = 120.0
DEFAULT_MAX_OUTPUT = 1024 * 1024
MAX_OUTPUT_LIMIT = 64 * 1024 * 1024
MAX_PATHS = 10_000
MAX_REF_BYTES = 200
VERSION_TIMEOUT = 15.0
VERSION_OUTPUT_CAP = 64 * 1024

# The subcommands review-respond runs on a checkout (interface.md, Hardened git). ``ls-remote``,
# ``push`` and ``check-ref-format`` have their own methods because each has a fixed shape.
SUBCOMMANDS = frozenset(
    {"rev-parse", "config", "ls-remote", "add", "diff", "commit", "push", "check-ref-format"}
)
_LOCAL_SUBCOMMANDS = frozenset({"rev-parse", "config", "add", "diff", "commit"})
_WITH_PATHS = frozenset({"add", "diff"})

# The recipe's override list, on every call (architecture section 13.2 rule 10). The ssh command
# is one element (correction 4); an empty ``core.alternateRefsCommand`` prints an error, so it is
# ``true``; every program a repository could name for signing, signature checks or an editor
# points at a command that does nothing or fails.
OVERRIDES: tuple[tuple[str, str], ...] = (
    ("core.fsmonitor", ""),
    ("core.hooksPath", "/dev/null"),
    ("core.sshCommand", "ssh -o BatchMode=yes"),
    ("credential.helper", ""),
    ("core.askPass", ""),
    ("core.pager", "cat"),
    ("diff.external", ""),
    ("core.attributesFile", "/dev/null"),
    ("log.showSignature", "false"),
    ("fetch.recurseSubmodules", "false"),
    ("submodule.recurse", "false"),
    ("gc.auto", "0"),
    ("maintenance.auto", "false"),
    ("core.useReplaceRefs", "false"),
    ("core.commitGraph", "false"),
    ("http.followRedirects", "false"),
    ("core.alternateRefsCommand", "true"),
    ("gpg.program", "/bin/false"),
    ("gpg.openpgp.program", "/bin/false"),
    ("gpg.x509.program", "/bin/false"),
    ("gpg.ssh.program", "/bin/false"),
    ("core.editor", "true"),
    ("sequence.editor", "true"),
    ("gpg.ssh.defaultKeyCommand", "true"),
    ("commit.gpgsign", "false"),
    ("tag.gpgsign", "false"),
    ("push.gpgsign", "false"),
    ("interactive.diffFilter", ""),
    ("diff.submodule", "short"),
)
NETWORK_OVERRIDES: tuple[tuple[str, str], ...] = (
    ("http.lowSpeedLimit", "1000"),
    ("http.lowSpeedTime", "60"),
)

_FLAG, _VALUE, _PATH, _ATTACHED = "flag", "value", "path", "attached"

# The exact options each subcommand accepts. Anything else, an abbreviation included, is refused:
# adding an option here is a conscious, reviewed step.
_OPTIONS: dict[str, dict[str, str]] = {
    "rev-parse": {
        "--git-dir": _FLAG,
        "--git-common-dir": _FLAG,
        "--show-toplevel": _FLAG,
        "--is-inside-work-tree": _FLAG,
        "--is-shallow-repository": _FLAG,
        "--verify": _FLAG,
        "--quiet": _FLAG,
        "-q": _FLAG,
        "--abbrev-ref": _FLAG,
        "--symbolic-full-name": _FLAG,
        "--short": _FLAG,
    },
    "config": {
        "--list": _FLAG,
        "-l": _FLAG,
        "-z": _FLAG,
        "--null": _FLAG,
        "--get": _FLAG,
        "--get-all": _FLAG,
    },
    "add": {
        "--pathspec-from-file": _PATH,
        "--pathspec-file-nul": _FLAG,
        "--dry-run": _FLAG,
        "--verbose": _FLAG,
    },
    "diff": {
        "--cached": _FLAG,
        "--staged": _FLAG,
        "--quiet": _FLAG,
        "--exit-code": _FLAG,
        "--name-status": _FLAG,
        "--numstat": _FLAG,
        "--name-only": _FLAG,
        "--raw": _FLAG,
        "--stat": _FLAG,
        "-z": _FLAG,
        "--no-color": _FLAG,
        "--diff-filter": _ATTACHED,
    },
    "commit": {
        "-F": _PATH,
        "--file": _PATH,
        "--allow-empty": _FLAG,
        "--quiet": _FLAG,
        "-q": _FLAG,
    },
}

# Options the module injects itself or whose use would undo an injected one. A caller passing one
# is refused with a clear reason; the exact-option table decides what is an abbreviation (``--text``
# is its own option, not an abbreviation of ``--textconv``).
_INJECTED: dict[str, frozenset[str]] = {
    "diff": frozenset(
        {
            "--text",
            "-a",
            "--full-index",
            "--no-renames",
            "--renames",
            "--find-renames",
            "--find-copies",
            "--break-rewrites",
            "-M",
            "-C",
            "-B",
        }
    ),
    "commit": frozenset({"-S", "--gpg-sign", "--no-gpg-sign", "-n", "--no-verify"}),
}
_INJECTED_PREFIXES: dict[str, tuple[str, ...]] = {"diff": ("-M", "-C", "-B")}
# diff output formats whose result must not be changed by forcing text (``--numstat`` reports
# binary files by their ``-`` counts) or that print no patch.
_LISTING_FORMATS = frozenset(
    {"--name-status", "--numstat", "--name-only", "--raw", "--stat", "--quiet"}
)
_DIFF_GUARDS = ("--no-ext-diff", "--ignore-submodules=all", "--no-textconv", "--no-renames")
_PATCH_FLAGS = ("--text", "--full-index")
_COMMIT_GUARDS = ("--no-gpg-sign", "--no-verify")
_PUSH_FLAGS = ("--porcelain", "--no-verify", "--no-recurse-submodules", "--no-follow-tags")

_FILTER_VARS = ("clean", "smudge", "process")


class HardenedGitError(ValueError):
    """The module refuses: an argument outside the recipe, an unsafe checkout, or a config
    listing that could not be read. Nothing ran (or, for a listing, nothing ran unblanked)."""


# ---------------------------------------------------------------------------------------------
# Binary and environment
# ---------------------------------------------------------------------------------------------


def find_git_binary(path_env: str) -> str | None:
    """The first absolute ``PATH`` entry holding an executable ``git`` (relative and empty entries
    would depend on the working directory and are skipped)."""
    for entry in path_env.split(os.pathsep):
        if not entry or not os.path.isabs(entry) or "\n" in entry or "\0" in entry:
            continue
        candidate = os.path.join(entry, "git")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _clean_abs(value: str, what: str) -> str:
    if not isinstance(value, str) or not value or not os.path.isabs(value):
        raise HardenedGitError(f"{what} must be an absolute path")
    if any(c in value for c in "\n\r\0"):
        raise HardenedGitError(f"{what} holds a control character")
    return value


def _dedupe(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(items))


def build_env(
    *,
    git_bin: str,
    home: str,
    git_dir: str | None = None,
    scheme: str | None = None,
    ssh_auth_sock: str | None = None,
    config: Sequence[tuple[str, str]] = (),
) -> dict[str, str]:
    """The complete environment of one git process. Nothing of the caller's reaches git.

    ``scheme`` is the URL scheme of a command meant to contact a remote; every other command gets
    ``GIT_ALLOW_PROTOCOL=none`` (correction 1). ``git_dir`` gives the checkout's own shallow file
    (correction 2). ``config`` rides through ``GIT_CONFIG_COUNT`` (never argv).
    """
    env = {
        "PATH": os.pathsep.join(_dedupe([os.path.dirname(git_bin), "/usr/bin", "/bin"])),
        "HOME": home,
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_EDITOR": ":",
        "GIT_ALLOW_PROTOCOL": scheme if scheme is not None else "none",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_GRAFT_FILE": "/dev/null/none",
        "GIT_SSH_VARIANT": "ssh",
        "GIT_LITERAL_PATHSPECS": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    if git_dir is not None:
        env["GIT_SHALLOW_FILE"] = os.path.join(git_dir, "shallow")
    if ssh_auth_sock is not None and scheme == "ssh":
        env["SSH_AUTH_SOCK"] = ssh_auth_sock
    if config:
        env["GIT_CONFIG_COUNT"] = str(len(config))
        for i, (key, value) in enumerate(config):
            env[f"GIT_CONFIG_KEY_{i}"] = key
            env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


# ---------------------------------------------------------------------------------------------
# Config listing: filters, extra headers, redirecting keys
# ---------------------------------------------------------------------------------------------


def parse_config_list(data: bytes | str) -> list[tuple[str, str | None]]:
    """``git config --list -z`` output: ``key\\nvalue\\0`` (a key without ``\\n`` has no value).

    Names are read byte for byte (undecodable bytes survive as surrogate escapes), so a blanking
    entry names exactly the key git printed.
    """
    raw = data.encode("utf-8", "surrogateescape") if isinstance(data, str) else data
    entries: list[tuple[str, str | None]] = []
    for record in raw.split(b"\0"):
        if not record:
            continue
        key, sep, value = os.fsdecode(record).partition("\n")
        entries.append((key, value if sep else None))
    return entries


def filter_names(entries: Iterable[tuple[str, str | None]]) -> list[str]:
    """Every driver name ``filter.<name>.<var>`` defined (case kept, may hold dots)."""
    names: dict[str, None] = {}
    for key, _ in entries:
        if key.lower().startswith("filter.") and key.count(".") >= 2:
            names.setdefault(key[len("filter.") : key.rindex(".")], None)
    return list(names)


def _is_extra_header(key: str) -> bool:
    return key.lower().startswith("http.") and key.rsplit(".", 1)[-1].lower() == "extraheader"


def extra_header_keys(entries: Iterable[tuple[str, str | None]]) -> list[str]:
    """The exact names of every ``http.*extraheader`` key (URL-scoped and wildcard included)."""
    return list(dict.fromkeys(key for key, _ in entries if _is_extra_header(key)))


def blanking_entries(entries: Iterable[tuple[str, str | None]]) -> list[tuple[str, str]]:
    """``GIT_CONFIG_COUNT`` entries that neutralize each filter driver and extra header found."""
    entries = list(entries)
    out: list[tuple[str, str]] = []
    for name in filter_names(entries):
        out.extend((f"filter.{name}.{var}", "") for var in _FILTER_VARS)
        out.append((f"filter.{name}.required", "false"))
    out.extend((key, "") for key in extra_header_keys(entries))
    return out


_REMOTE_REDIRECT_VARS = frozenset(
    {
        "uploadpack",
        "receivepack",
        "uploadarchive",
        "proxy",
        "proxyauthmethod",
        "pushurl",
        "vcs",
    }
)


def network_config_problem(entries: Iterable[tuple[str, str | None]]) -> str | None:
    """Why a repository config may not be used for a network command, or None.

    A push or listing by URL still reads ``url.*.insteadOf``, ``http.*`` (a proxy, a cookie file,
    ``sslVerify``), ``credential.*`` and ``remote.<URL>.*``; no override closes that class, so a
    config holding such a key is refused (the clean checkout's config is written by the tool).
    """
    for key, _ in entries:
        low = key.lower()
        last = low.rsplit(".", 1)[-1]
        if low.startswith("url.") and last in ("insteadof", "pushinsteadof"):
            return f"the repository config rewrites URLs ({key})"
        if low.startswith("http.") and not _is_extra_header(key):
            return f"the repository config sets an http option ({key})"
        if low.startswith("credential."):
            return f"the repository config sets a credential option ({key})"
        if low == "core.gitproxy":
            return f"the repository config sets a git proxy ({key})"
        if low.startswith("remote.") and low.count(".") >= 2 and last in _REMOTE_REDIRECT_VARS:
            return f"the repository config redirects a remote ({key})"
    return None


# ---------------------------------------------------------------------------------------------
# URLs, refs and ls-remote output
# ---------------------------------------------------------------------------------------------

_HOST = r"[A-Za-z0-9][A-Za-z0-9.-]*"
_HTTPS_RE = re.compile(
    rf"https://(?P<host>{_HOST})(?::(?P<port>[0-9]{{1,5}}))?(?:/[^\x00-\x20\x7f\\%?#]*)?"
)
_SSH_URL_RE = re.compile(
    rf"ssh://(?:[A-Za-z0-9][A-Za-z0-9._-]*@)?{_HOST}(?::[0-9]{{1,5}})?(?:/[^\x00-\x20\x7f\\%?#]*)?"
)
_SCP_RE = re.compile(
    rf"[A-Za-z0-9][A-Za-z0-9._-]*@{_HOST}:[^\x00-\x20\x7f\\%?#-][^\x00-\x20\x7f\\%?#]*"
)
_LOCAL_RE = re.compile(r"/[^\x00-\x1f\x7f\\]*")


def url_scheme(url: str) -> str:
    """``https``, ``ssh`` or ``file`` for the three accepted forms, else a refusal.

    The forms: ``https://host[:port]/path`` (no userinfo), ``ssh://[user@]host[:port]/path`` or
    ``user@host:path``, and an absolute local path (never a ``file://`` URL). A transport helper
    (``ext::``, ``fd::``), another scheme, a relative path, a leading dash, a control character,
    a percent escape and an IPv6 literal are refused.
    """
    if not isinstance(url, str) or not url or "::" in url:
        raise HardenedGitError("not an accepted remote URL")
    if _HTTPS_RE.fullmatch(url):
        return "https"
    if _SSH_URL_RE.fullmatch(url) or (_SCP_RE.fullmatch(url) and "://" not in url):
        return "ssh"
    if _LOCAL_RE.fullmatch(url):
        return "file"
    raise HardenedGitError("not an accepted remote URL (https, ssh or an absolute local path)")


_COMPONENT_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")


def _component_ok(component: str) -> bool:
    return (
        _COMPONENT_RE.fullmatch(component) is not None
        and not component.endswith(".lock")
        and not component.endswith(".")
        and ".." not in component
    )


def valid_branch_name(name: str) -> bool:
    """A conservative branch name: ASCII components of letters, digits, ``_``, ``.`` and ``-``,
    each starting with a letter, digit or ``_``. Narrower than git's rules on purpose (a name
    git would accept, such as one with non-ASCII letters, is refused here)."""
    if (
        not isinstance(name, str)
        or not name
        or len(name.encode("utf-8", "replace")) > MAX_REF_BYTES
    ):
        return False
    if name == "HEAD" or name.startswith("refs/"):
        return False
    return all(_component_ok(part) for part in name.split("/"))


def branch_ref(name: str) -> str:
    """``refs/heads/<name>``, the full ref name, or a refusal."""
    if not valid_branch_name(name):
        raise HardenedGitError(f"not an acceptable branch name: {name[:80]!r}")
    return f"refs/heads/{name}"


def push_refspec(name: str) -> str:
    """The one refspec of a push: ``HEAD:refs/heads/<name>`` (never forced, never a deletion)."""
    return f"HEAD:{branch_ref(name)}"


def _pattern_ok(pattern: str) -> bool:
    if pattern == "HEAD":
        return True
    if not isinstance(pattern, str) or not pattern.startswith("refs/"):
        return False
    rest = pattern[len("refs/") :]
    return len(pattern.encode("utf-8", "replace")) <= MAX_REF_BYTES and all(
        _component_ok(part) for part in rest.split("/")
    )


_LS_LINE_RE = re.compile(r"([0-9a-f]{40}|[0-9a-f]{64})\t(HEAD|refs/[^\x00-\x20\x7f]+)")
_SYMREF_RE = re.compile(r"ref: refs/heads/([^\t]+)\tHEAD")


def parse_ls_remote(text: str) -> list[tuple[str, str]]:
    """``(sha, refname)`` of each well-formed ``sha<TAB>refname`` line; anything else is dropped
    (the symref lines of ``--symref`` are read by :func:`default_branch`)."""
    refs: list[tuple[str, str]] = []
    for line in text.split("\n"):
        match = _LS_LINE_RE.fullmatch(line)
        if match:
            refs.append((match.group(1), match.group(2)))
    return refs


def remote_ref_sha(refs: Sequence[tuple[str, str]], ref: str) -> str | None:
    """The sha of the one line whose refname is exactly ``refs/heads/<ref>``. Absent, and a
    repeated line, both give None (other lines, such as ``refs/heads/a/refs/heads/<ref>``, are
    ignored)."""
    wanted = branch_ref(ref)
    found = [sha for sha, name in refs if name == wanted]
    return found[0] if len(found) == 1 else None


def default_branch(text: str) -> str | None:
    """The branch named by the one ``ref: refs/heads/<name><TAB>HEAD`` line of ``ls-remote
    --symref <url> HEAD``; none, several or an unacceptable name give None."""
    lines = [ln for ln in text.split("\n") if ln.startswith("ref: ") and ln.endswith("\tHEAD")]
    if len(lines) != 1:
        return None
    match = _SYMREF_RE.fullmatch(lines[0])
    if match is None or not valid_branch_name(match.group(1)):
        return None
    return match.group(1)


# ---------------------------------------------------------------------------------------------
# The runner
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class GitCommand:
    argv: list[str]
    # The environment can hold a token header: keep it out of repr and out of assertion diffs.
    env: dict[str, str] = field(repr=False, compare=False)
    cwd: str


def _check_value(sub: str, option: str, kind: str, value: str) -> None:
    if not value or value.startswith("-") or any(c in value for c in "\n\r\0"):
        raise HardenedGitError(
            f"{sub}: the value of {option} is empty, option-like or holds a newline"
        )
    if kind == _PATH and not os.path.isabs(value):
        raise HardenedGitError(f"{sub}: the value of {option} must be an absolute path")


def _parse_options(sub: str, args: Sequence[str]) -> tuple[list[str], set[str], list[str]]:
    """Check ``args`` against the exact option table.

    Returns ``(tokens, option names seen, positionals)``."""
    table = _OPTIONS[sub]
    tokens: list[str] = []
    seen: set[str] = set()
    positionals: list[str] = []
    i = 0
    while i < len(args):
        token = args[i]
        i += 1
        if not isinstance(token, str) or not token:
            raise HardenedGitError(f"{sub}: an argument is empty or not text")
        if token == "--":
            raise HardenedGitError(f"{sub}: the '--' separator is added by the module")
        if not token.startswith("-"):
            positionals.append(token)
            tokens.append(token)
            continue
        if token == "-":
            raise HardenedGitError(f"{sub}: '-' is not accepted")
        name, eq, attached = token.partition("=") if token.startswith("--") else (token, "", "")
        if name in _INJECTED.get(sub, ()) or token.startswith(_INJECTED_PREFIXES.get(sub, ("\0",))):
            raise HardenedGitError(
                f"{sub}: {name} is injected by the module or would undo an injected flag"
            )
        kind = table.get(name)
        if kind is None:
            raise HardenedGitError(f"{sub}: {token[:60]!r} is not an allowed option")
        seen.add(name)
        if kind == _FLAG:
            if eq:
                raise HardenedGitError(f"{sub}: {name} takes no value")
            tokens.append(token)
            continue
        if eq:
            _check_value(sub, name, kind, attached)
            tokens.append(token)
        elif kind == _ATTACHED or i >= len(args):
            raise HardenedGitError(f"{sub}: {name} needs a value")
        else:
            _check_value(sub, name, kind, args[i])
            tokens.extend([token, args[i]])
            i += 1
    return tokens, seen, positionals


def _identity_ok(value: str, what: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or value.startswith("-")
        or any(c in value for c in "\n\r\0<>")
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        raise HardenedGitError(
            f"the {what} is empty or holds a control character, '<', '>' or a leading dash"
        )
    return value


class HardenedGit:
    """Hardened git on one checkout (the clean throwaway, which no agent wrote)."""

    def __init__(
        self,
        gateway: Gateway,
        *,
        checkout: str | os.PathLike[str],
        home: str | os.PathLike[str],
        git_bin: str | None = None,
        identity: tuple[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        network_timeout: float = DEFAULT_NETWORK_TIMEOUT,
        uid: int | None = None,
    ) -> None:
        self._gateway = gateway
        for label, value in (("timeout", timeout), ("network_timeout", network_timeout)):
            if not isinstance(value, int | float) or not math.isfinite(value) or value <= 0:
                raise HardenedGitError(f"{label} must be a positive, finite number of seconds")
        self._timeout = float(timeout)
        self._network_timeout = float(network_timeout)
        self._home = _clean_abs(os.fspath(home), "home")
        if not os.path.isdir(self._home):
            raise HardenedGitError("home is not a directory")
        resolved = git_bin if git_bin is not None else find_git_binary(gateway.env.get("PATH", ""))
        if resolved is None:
            raise HardenedGitError("git was not found on PATH")
        self._git_bin = _clean_abs(resolved, "git_bin")
        if not (os.path.isfile(self._git_bin) and os.access(self._git_bin, os.X_OK)):
            raise HardenedGitError("git_bin is not an executable file")
        self._identity: tuple[str, str] | None = None
        if identity is not None:
            self._identity = (_identity_ok(identity[0], "name"), _identity_ok(identity[1], "email"))
        self.work_tree = _clean_abs(os.fspath(checkout), "checkout")
        self.git_dir = os.path.join(self.work_tree, ".git")
        self._check_checkout(os.geteuid() if uid is None else uid)

    # -- the checkout ---------------------------------------------------------------------------

    def _check_checkout(self, uid: int) -> None:
        for path, what in ((self.work_tree, "checkout"), (self.git_dir, ".git")):
            try:
                st = os.lstat(path)
            except OSError as exc:
                raise HardenedGitError(
                    f"cannot inspect the {what} ({type(exc).__name__})"
                ) from None
            if stat.S_ISLNK(st.st_mode):
                raise HardenedGitError(f"the {what} is a symlink")
            if not stat.S_ISDIR(st.st_mode):
                raise HardenedGitError(
                    f"the {what} is not a directory (a pointer file or special file)"
                )
            if st.st_uid != uid:
                raise HardenedGitError(f"the {what} is not owned by the current user")
        if os.path.lexists(os.path.join(self.git_dir, "commondir")):
            raise HardenedGitError(
                "the .git directory has a commondir file (a redirected admin dir)"
            )

    # -- building (pure) ------------------------------------------------------------------------

    def _assemble(
        self,
        tail: Sequence[str],
        *,
        entries: Sequence[tuple[str, str | None]],
        scheme: str | None = None,
        ssh_auth_sock: str | None = None,
        extra_config: Sequence[tuple[str, str]] = (),
        extra_overrides: Sequence[tuple[str, str]] = (),
    ) -> GitCommand:
        overrides = (
            OVERRIDES + (NETWORK_OVERRIDES if scheme is not None else ()) + tuple(extra_overrides)
        )
        argv = [self._git_bin, "--no-pager"]
        for key, value in overrides:
            argv += ["-c", f"{key}={value}"]
        argv += [f"--git-dir={self.git_dir}", f"--work-tree={self.work_tree}", *tail]
        if ssh_auth_sock is not None:
            _clean_abs(ssh_auth_sock, "ssh_auth_sock")
        env = build_env(
            git_bin=self._git_bin,
            home=self._home,
            git_dir=self.git_dir,
            scheme=scheme,
            ssh_auth_sock=ssh_auth_sock,
            config=[*blanking_entries(entries), *extra_config],
        )
        return GitCommand(argv, env, self.work_tree)

    def plan(
        self,
        subcommand: str,
        args: Sequence[str] = (),
        paths: Sequence[str] = (),
        *,
        entries: Sequence[tuple[str, str | None]],
    ) -> GitCommand:
        """The argv, environment and cwd of a local command (``entries``: the config listing)."""
        if subcommand not in _LOCAL_SUBCOMMANDS:
            raise HardenedGitError(
                f"{subcommand[:40]!r} is not a git subcommand this module runs here"
            )
        tokens, seen, positionals = _parse_options(subcommand, args)
        paths = list(paths)
        if paths and subcommand not in _WITH_PATHS:
            raise HardenedGitError(f"{subcommand} takes no paths")
        if len(paths) > MAX_PATHS:
            raise HardenedGitError(f"more than {MAX_PATHS} paths")
        for path in paths:
            problem = path_problem(path)
            if problem is not None:
                raise HardenedGitError(problem)
        injected: list[str] = []
        extra: list[tuple[str, str]] = []
        if subcommand == "diff":
            injected = list(_DIFF_GUARDS)
            if len(positionals) > 2:
                raise HardenedGitError("diff takes at most two revisions")
            if not (seen & _LISTING_FORMATS):
                injected += _PATCH_FLAGS
        elif subcommand == "commit":
            if not (seen & {"-F", "--file"}):
                raise HardenedGitError("commit needs a message file (-F)")
            if positionals:
                raise HardenedGitError("commit takes no positional arguments")
            injected = list(_COMMIT_GUARDS)
            if self._identity is not None:
                name, email = self._identity
                for who in ("user", "author", "committer"):
                    extra += [(f"{who}.name", name), (f"{who}.email", email)]
        elif subcommand == "add":
            if positionals:
                raise HardenedGitError("add takes paths only through --pathspec-from-file or paths")
        elif subcommand == "config":
            reading = seen & {"--get", "--get-all"}
            listing = seen & {"--list", "-l"}
            if bool(reading) == bool(listing):
                raise HardenedGitError("config takes exactly one of --list and --get")
            if len(positionals) != (1 if reading else 0):
                raise HardenedGitError("config --get takes one key; --list takes none")
        tail = [subcommand, *injected, *tokens]
        if paths:
            tail += ["--", *paths]
        return self._assemble(tail, entries=entries, extra_overrides=extra)

    def _network(
        self,
        entries: Sequence[tuple[str, str | None]],
        url: str,
        auth_header: str | None,
    ) -> tuple[str, list[tuple[str, str]]]:
        scheme = url_scheme(url)
        problem = network_config_problem(entries)
        if problem is not None:
            raise HardenedGitError(problem)
        config: list[tuple[str, str]] = []
        if auth_header is not None:
            if scheme != "https":
                raise HardenedGitError("a token goes only over https")
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*: [^\x00-\x1f\x7f]+", auth_header):
                raise HardenedGitError("the auth header is not 'Name: value' on one line")
            match = _HTTPS_RE.fullmatch(url)
            assert match is not None
            host, port = match.group("host"), match.group("port")
            scope = host if port in (None, "443") else f"{host}:{port}"
            config.append((f"http.https://{scope}/.extraHeader", auth_header))
        return scheme, config

    def plan_ls_remote(
        self,
        url: str,
        *,
        patterns: Sequence[str] = (),
        symref: bool = False,
        entries: Sequence[tuple[str, str | None]],
        auth_header: str | None = None,
        ssh_auth_sock: str | None = None,
    ) -> GitCommand:
        scheme, config = self._network(entries, url, auth_header)
        for pattern in patterns:
            if not _pattern_ok(pattern):
                raise HardenedGitError(f"not an exact ref to list: {str(pattern)[:80]!r}")
        tail = ["ls-remote", *(["--symref"] if symref else []), "--", url, *patterns]
        return self._assemble(
            tail, entries=entries, scheme=scheme, ssh_auth_sock=ssh_auth_sock, extra_config=config
        )

    def plan_push(
        self,
        url: str,
        head_ref: str,
        *,
        dry_run: bool = False,
        entries: Sequence[tuple[str, str | None]],
        auth_header: str | None = None,
        ssh_auth_sock: str | None = None,
    ) -> GitCommand:
        scheme, config = self._network(entries, url, auth_header)
        refspec = push_refspec(head_ref)
        tail = ["push", *_PUSH_FLAGS, *(["--dry-run"] if dry_run else []), "--", url, refspec]
        return self._assemble(
            tail, entries=entries, scheme=scheme, ssh_auth_sock=ssh_auth_sock, extra_config=config
        )

    # -- running --------------------------------------------------------------------------------

    @staticmethod
    def _cap(max_output: int | None) -> int:
        if max_output is None:
            return DEFAULT_MAX_OUTPUT
        if not isinstance(max_output, int) or isinstance(max_output, bool):
            raise HardenedGitError("max_output must be an integer")
        if not 1 <= max_output <= MAX_OUTPUT_LIMIT:
            raise HardenedGitError(f"max_output must be between 1 and {MAX_OUTPUT_LIMIT}")
        return max_output

    def _list_config(self) -> list[tuple[str, str | None]]:
        cmd = self._assemble(["config", "--list", "-z"], entries=[])
        result = self._gateway.run(
            cmd.argv,
            stdin=None,
            cwd=cmd.cwd,
            env=cmd.env,
            timeout=self._timeout,
            max_output=DEFAULT_MAX_OUTPUT,
        )
        if not result.ok:
            # Without the listing the drivers and headers cannot be blanked: never run unblanked.
            raise HardenedGitError("cannot read the repository config; nothing was run")
        # The listing runs under the override list, so it shows those entries too (command scope);
        # a repository entry with the same key and value is the same entry and harmless.
        ours = {(key.lower(), value) for key, value in OVERRIDES}
        return [
            (key, value)
            for key, value in parse_config_list(result.stdout)
            if (key.lower(), value) not in ours
        ]

    def _exec(self, cmd: GitCommand, timeout: float, max_output: int) -> Result:
        return self._gateway.run(
            cmd.argv, stdin=None, cwd=cmd.cwd, env=cmd.env, timeout=timeout, max_output=max_output
        )

    def run(
        self,
        subcommand: str,
        args: Sequence[str] = (),
        paths: Sequence[str] = (),
        *,
        max_output: int | None = None,
    ) -> Result:
        """Run a local command. ``Result.ok`` is false on a non-zero exit, a timeout and an
        output past ``max_output`` (``Result.overflow``); refusals raise
        :class:`HardenedGitError`."""
        cap = self._cap(max_output)
        cmd = self.plan(subcommand, args, paths, entries=self._list_config())
        return self._exec(cmd, self._timeout, cap)

    def ls_remote(
        self,
        url: str,
        *,
        patterns: Sequence[str] = (),
        symref: bool = False,
        auth_header: str | None = None,
        ssh_auth_sock: str | None = None,
        max_output: int | None = None,
    ) -> Result:
        """``ls-remote [--symref] -- <url> [<exact refs>]`` under the network timeout."""
        cap = self._cap(max_output)
        cmd = self.plan_ls_remote(
            url,
            patterns=patterns,
            symref=symref,
            entries=self._list_config(),
            auth_header=auth_header,
            ssh_auth_sock=ssh_auth_sock,
        )
        return self._exec(cmd, self._network_timeout, cap)

    def push(
        self,
        url: str,
        head_ref: str,
        *,
        dry_run: bool = False,
        auth_header: str | None = None,
        ssh_auth_sock: str | None = None,
        max_output: int | None = None,
    ) -> Result:
        """``push --porcelain --no-verify -- <url> HEAD:refs/heads/<head_ref>``: fast-forward
        only (no force flag exists), never to a remote name, under the network timeout."""
        cap = self._cap(max_output)
        cmd = self.plan_push(
            url,
            head_ref,
            dry_run=dry_run,
            entries=self._list_config(),
            auth_header=auth_header,
            ssh_auth_sock=ssh_auth_sock,
        )
        return self._exec(cmd, self._network_timeout, cap)

    def check_version(self) -> tuple[int, int, int]:
        """The git version; a refusal below the 2.34 floor or when it cannot be read."""
        env = build_env(git_bin=self._git_bin, home=self._home)
        result = self._gateway.run(
            [self._git_bin, "--version"],
            stdin=None,
            cwd=self._home,
            env=env,
            timeout=VERSION_TIMEOUT,
            max_output=VERSION_OUTPUT_CAP,
        )
        version = parse_version(result.stdout) if result.ok else None
        if version is None:
            raise HardenedGitError("cannot read the git version")
        if version < MIN_GIT_VERSION:
            raise HardenedGitError(f"git {'.'.join(map(str, version))} is older than 2.34")
        return version

    def check_ref_format(self, name: str) -> bool:
        """Whether git itself accepts ``refs/heads/<name>`` (it reads no repository). The module's
        own :func:`valid_branch_name` is stricter and applies first."""
        ref = branch_ref(name)
        env = build_env(git_bin=self._git_bin, home=self._home)
        result = self._gateway.run(
            [self._git_bin, "check-ref-format", ref],
            stdin=None,
            cwd=self._home,
            env=env,
            timeout=VERSION_TIMEOUT,
            max_output=VERSION_OUTPUT_CAP,
        )
        return result.ok
