"""Per-host credentials for ``ls-remote`` and ``push`` (docs/interface.md: Push).

An ``https`` remote gets the host's token as the one URL-scoped header of the hardened-git module
(``HardenedGit.ls_remote``/``push`` put it in ``GIT_CONFIG_*`` of the git process's environment,
never in argv): ``Authorization: Basic base64("x-access-token:<token>")``, the form GitHub and
GitLab accept for a personal or app token. The token comes from ``hosts.<host>.token_env`` (read
from the process environment: the sibling gateway never passes it on) or, when that is not set in
the config, from ``hosts.<host>.token_command`` (an argv list run without a shell, one line of
stdout, a short timeout and a small output cap, asked once per host and run). An ``ssh`` remote
uses ``SSH_AUTH_SOCK`` only; a local path has no credentials.

A host that is configured but whose token is missing, empty or unusable fails closed with
``push_failed`` (an anonymous attempt could not succeed and would hide the cause). No message names
a token; ``Auth.scrub`` removes every secret from a text a remote or a helper produced.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final
from urllib.parse import urlsplit

from . import hgit
from .config import ConfigError, HostCredential
from .errors import CliError
from .gateway import GatewayError

TOKEN_COMMAND_TIMEOUT: Final = 30.0
MAX_TOKEN_BYTES: Final = 4096
BASIC_USER: Final = "x-access-token"
REDACTED: Final = "<redacted>"


@dataclass(frozen=True)
class Auth:
    """What a network git call gets: the header (https), the agent socket (ssh) and the secrets to
    scrub from any text that came back. The repr shows neither the header nor a secret."""

    header: str | None = field(default=None, repr=False)
    ssh_auth_sock: str | None = None
    secrets: tuple[str, ...] = field(default=(), repr=False)

    def scrub(self, text: str) -> str:
        for secret in self.secrets:
            if secret:
                text = text.replace(secret, REDACTED)
        return text


def _bare_host(name: str) -> str:
    """A configured host key without its ``:port``, case folded."""
    head, sep, tail = name.rpartition(":")
    return (head if sep and tail.isdigit() else name).casefold()


def _failed(why: str) -> CliError:
    return CliError("push_failed", f"credentials unavailable: {why}")


def _usable(token: str) -> bool:
    return (
        bool(token)
        and len(token.encode("utf-8", "replace")) <= MAX_TOKEN_BYTES
        and all(32 < ord(c) < 127 for c in token)
    )


class Credentials:
    def __init__(
        self, gateway: Any, hosts: Mapping[str, HostCredential], environ: Mapping[str, str]
    ) -> None:
        self._gateway = gateway
        # keyed by hostname: a ``host:port`` key loses its port (the port is ignored); two keys
        # that reduce to one hostname must carry the same credentials, else the config is invalid
        self._hosts: dict[str, HostCredential] = {}
        first: dict[str, str] = {}
        for name in sorted(hosts, key=str.casefold):
            bare = _bare_host(name)
            known = self._hosts.get(bare)
            if known is None:
                self._hosts[bare] = hosts[name]
                first[bare] = name
            elif known != hosts[name]:
                raise ConfigError(
                    None, f"hosts.{name}",
                    f"has other credentials than hosts.{first[bare]}, "
                    "which names the same host (the port is ignored)",
                ).to_cli_error()  # fmt: skip
        self._environ = environ
        self._cache: dict[str, str] = {}

    def for_url(self, url: str) -> Auth:
        try:
            scheme = hgit.url_scheme(url)
        except hgit.HardenedGitError as exc:
            raise CliError("push_failed", f"the remote URL is refused: {str(exc)[:120]}") from None
        if scheme == "ssh":
            return Auth(ssh_auth_sock=self._environ.get("SSH_AUTH_SOCK") or None)
        if scheme != "https":
            return Auth()
        # a fully qualified name with its root dot is the same host
        host = (urlsplit(url).hostname or "").casefold().removesuffix(".")
        cred = self._hosts.get(host)
        if cred is None or (cred.token_env is None and cred.token_command is None):
            return Auth()
        token = self._cache.get(host)
        if token is None:
            token = self._token(cred)
            self._cache[host] = token
        basic = base64.b64encode(f"{BASIC_USER}:{token}".encode()).decode("ascii")
        return Auth(header=f"Authorization: Basic {basic}", secrets=(token, basic))

    def _token(self, cred: HostCredential) -> str:
        if cred.token_env is not None:
            token = self._environ.get(cred.token_env, "")
            if not _usable(token):
                raise _failed("the token variable is unset, empty or unusable")
            return token
        assert cred.token_command is not None
        try:
            result = self._gateway.run(
                cred.token_command, timeout=TOKEN_COMMAND_TIMEOUT, max_output=MAX_TOKEN_BYTES + 2
            )
        except GatewayError:
            raise _failed("the token command could not run") from None
        if not result.ok:
            why = "timed out" if result.timed_out else f"exit {result.returncode}"
            raise _failed(f"the token command failed ({why})")
        token = result.stdout.rstrip("\r\n")
        if not _usable(token):
            raise _failed("the token command gave no usable single-line token")
        return token
