"""Per-host credentials for ``ls-remote`` and ``push`` (docs/interface.md: Push): the one
URL-scoped header of the hardened-git module, from ``hosts.<host>.token_env`` or ``token_command``,
and ``SSH_AUTH_SOCK`` for ssh. A token is never in argv, never in a message."""

from __future__ import annotations

import base64
from types import SimpleNamespace
from typing import Any

import pytest

from review_respond.config import HostCredential
from review_respond.errors import CliError
from review_respond.gateway import GatewayError, Result
from review_respond.pushcreds import Auth, Credentials

TOKEN = "s3cret-token-value"
BASIC = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
HTTPS = "https://git.example.test/org/repo.git"


class FakeGateway:
    def __init__(self, out: str = TOKEN + "\n", code: int = 0, raises: bool = False) -> None:
        self.env = {"PATH": "/usr/bin"}
        self.out, self.code, self.raises = out, code, raises
        self.calls: list[dict[str, Any]] = []

    def run(self, argv: Any, **kw: Any) -> Result:
        self.calls.append({"argv": list(argv), **kw})
        if self.raises:
            raise GatewayError("cannot start")
        return Result(tuple(argv), self.code, self.out, "boom " + TOKEN, None)


def creds(gateway: Any, hosts: dict[str, HostCredential], environ: dict[str, str]) -> Credentials:
    return Credentials(gateway, hosts, environ)


def test_a_token_env_is_one_basic_header_scoped_to_the_url() -> None:
    c = creds(FakeGateway(), {"git.example.test": HostCredential(token_env="GT")}, {"GT": TOKEN})
    auth = c.for_url(HTTPS)
    assert auth.header == f"Authorization: Basic {BASIC}"
    assert TOKEN in auth.secrets and BASIC in auth.secrets
    assert auth.ssh_auth_sock is None


def test_the_host_matches_without_case_and_port() -> None:
    c = creds(FakeGateway(), {"Git.Example.Test": HostCredential(token_env="GT")}, {"GT": TOKEN})
    assert c.for_url("https://git.example.test:8443/o/r").header is not None


def test_an_unconfigured_host_has_no_header() -> None:
    c = creds(FakeGateway(), {"other.test": HostCredential(token_env="GT")}, {"GT": TOKEN})
    assert c.for_url(HTTPS) == Auth()


def test_a_configured_host_whose_token_is_missing_or_unusable_fails_closed() -> None:
    hosts = {"git.example.test": HostCredential(token_env="GT")}
    for value in ("", "has\nnewline", "a" * 5000, "ctl\x07x"):
        with pytest.raises(CliError) as err:
            creds(FakeGateway(), hosts, {"GT": value}).for_url(HTTPS)
        assert err.value.code == "push_failed" and "ctl" not in err.value.message
    with pytest.raises(CliError) as err:
        creds(FakeGateway(), hosts, {}).for_url(HTTPS)
    assert err.value.code == "push_failed"


def test_a_token_command_runs_without_a_shell_and_is_read_from_stdout() -> None:
    gw = FakeGateway()
    hosts = {"git.example.test": HostCredential(token_command=["/bin/helper", "get", "a b"])}
    c = creds(gw, hosts, {})
    assert c.for_url(HTTPS).header == f"Authorization: Basic {BASIC}"
    assert gw.calls[0]["argv"] == ["/bin/helper", "get", "a b"]
    assert gw.calls[0].get("stdin") is None
    assert gw.calls[0]["timeout"] and gw.calls[0]["max_output"]
    c.for_url(HTTPS)
    assert len(gw.calls) == 1  # asked once per host


@pytest.mark.parametrize(
    "gateway",
    [
        FakeGateway(code=1),
        FakeGateway(out=""),
        FakeGateway(out="a\nb\n"),
        FakeGateway(raises=True),
    ],
)
def test_a_failing_token_command_is_push_failed_and_names_no_token(gateway: Any) -> None:
    hosts = {"git.example.test": HostCredential(token_command=["/bin/helper"])}
    with pytest.raises(CliError) as err:
        creds(gateway, hosts, {}).for_url(HTTPS)
    assert err.value.code == "push_failed"
    assert TOKEN not in err.value.message and TOKEN not in str(err.value.lower)


def test_a_timed_out_token_command_is_push_failed() -> None:
    gw = FakeGateway()
    gw.run = lambda argv, **kw: Result(tuple(argv), -9, "", "", None, timed_out=True)  # type: ignore[method-assign]
    hosts = {"git.example.test": HostCredential(token_command=["/bin/helper"])}
    with pytest.raises(CliError) as err:
        creds(gw, hosts, {}).for_url(HTTPS)
    assert err.value.code == "push_failed"


def test_ssh_uses_the_agent_socket_and_never_a_header() -> None:
    hosts = {"git.example.test": HostCredential(token_env="GT")}
    c = creds(FakeGateway(), hosts, {"GT": TOKEN, "SSH_AUTH_SOCK": "/run/agent.sock"})
    for url in ("ssh://git@git.example.test/o/r", "git@git.example.test:o/r"):
        auth = c.for_url(url)
        assert auth.header is None and auth.ssh_auth_sock == "/run/agent.sock"
    assert creds(FakeGateway(), {}, {}).for_url("ssh://git@h.test/o/r") == Auth()


def test_a_local_path_has_no_credentials() -> None:
    hosts = {"git.example.test": HostCredential(token_env="GT")}
    assert creds(FakeGateway(), hosts, {"GT": TOKEN}).for_url("/srv/repo.git") == Auth()


def test_a_refused_url_is_push_failed() -> None:
    with pytest.raises(CliError) as err:
        creds(FakeGateway(), {}, {}).for_url("ext::sh -c evil")
    assert err.value.code == "push_failed"


def test_scrub_removes_every_secret_from_a_text() -> None:
    auth = Auth(header="H", secrets=(TOKEN, BASIC))
    text = f"fatal: {TOKEN} and {BASIC} and again {TOKEN}"
    assert TOKEN not in auth.scrub(text) and BASIC not in auth.scrub(text)
    assert Auth().scrub("plain") == "plain"


def test_the_auth_repr_never_shows_a_secret() -> None:
    auth = Auth(header=f"Authorization: Basic {BASIC}", secrets=(TOKEN, BASIC))
    assert TOKEN not in repr(auth) and BASIC not in repr(auth)


def test_the_gateway_namespace_is_all_that_is_used() -> None:
    gw = SimpleNamespace(env={}, run=lambda argv, **kw: Result(tuple(argv), 0, TOKEN, "", None))
    hosts = {"git.example.test": HostCredential(token_command=["/bin/h"])}
    assert creds(gw, hosts, {}).for_url(HTTPS).header is not None


def test_a_host_key_with_a_port_matches_the_url_with_and_without_one() -> None:
    c = creds(
        FakeGateway(), {"git.example.test:8443": HostCredential(token_env="GT")}, {"GT": TOKEN}
    )
    assert c.for_url("https://git.example.test:8443/o/r").header is not None
    assert c.for_url("https://git.example.test/o/r").header is not None


def test_two_keys_that_reduce_to_one_host_with_different_credentials_are_refused() -> None:
    hosts = {
        "git.example.test:9000": HostCredential(token_env="B"),
        "git.example.test:8443": HostCredential(token_env="A"),
    }
    with pytest.raises(CliError) as err:
        creds(FakeGateway(), hosts, {"A": TOKEN, "B": "other-token-value"})
    assert err.value.code == "config_invalid" and "hosts" in err.value.message
    assert "other-token-value" not in err.value.message


def test_two_keys_that_reduce_to_one_host_with_the_same_credentials_are_fine() -> None:
    hosts = {
        "git.example.test:9000": HostCredential(token_env="A"),
        "git.example.test": HostCredential(token_env="A"),
    }
    c = creds(FakeGateway(), hosts, {"A": TOKEN})
    assert c.for_url(HTTPS).header == f"Authorization: Basic {BASIC}"


def test_a_trailing_dot_host_still_gets_the_configured_token() -> None:
    c = creds(FakeGateway(), {"git.example.test": HostCredential(token_env="GT")}, {"GT": TOKEN})
    assert c.for_url("https://git.example.test./org/repo.git").header is not None


def test_a_default_branch_read_error_is_scrubbed_before_it_is_cut(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from review_respond import confirmlive
    from review_respond.hgit import HardenedGitError

    class Refusing:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        def check_version(self) -> None:
            raise HardenedGitError("x" * 195 + TOKEN + " tail")

    monkeypatch.setattr(confirmlive, "HardenedGit", Refusing)
    auth = Auth(header="H: v", secrets=(TOKEN,))
    with pytest.raises(CliError) as err:
        confirmlive.default_branch(None, tmp_path, HTTPS, auth)  # type: ignore[arg-type]
    assert TOKEN[:6] not in err.value.message
