"""The commit identity (docs/interface.md: Commit): ``git.user_*`` over the global git config
file, parsed directly (no includes, no git process)."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from review_respond.errors import CliError
from review_respond.gitident import global_identity, parse_git_config, resolve_identity

UID = os.geteuid()


def cfg(name: str | None = None, email: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(user_name=name, user_email=email)


def home_with(tmp_path: Path, text: str, *, xdg: str | None = None) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / ".gitconfig").write_text(text)
    (home / ".gitconfig").chmod(0o644)
    env = {"HOME": str(home)}
    if xdg is not None:
        conf = tmp_path / "xdg" / "git"
        conf.mkdir(parents=True, exist_ok=True)
        (conf / "config").write_text(xdg)
        (conf / "config").chmod(0o644)
        env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
    return env


# ---- the parser ---------------------------------------------------------------------------


def test_the_parser_reads_user_name_and_email() -> None:
    text = "[user]\n\tname = Ann Example\n\temail = ann@example.test\n[core]\n\tx = y\n"
    assert parse_git_config(text) == {"user.name": "Ann Example", "user.email": "ann@example.test"}


def test_sections_and_keys_are_case_insensitive_and_the_last_value_wins() -> None:
    text = "[USER]\nNAME = One\n[user]\nName = Two\n"
    assert parse_git_config(text) == {"user.name": "Two"}


def test_subsections_are_not_the_user_section() -> None:
    assert parse_git_config('[user "x"]\nname = No\n') == {}
    assert parse_git_config("[user.x]\nname = No\n") == {}


def test_quotes_escapes_comments_and_continuations() -> None:
    text = (
        "[user]\n"
        '  name = "Ann \\"A\\" Example" ; trailing comment\n'
        "  email = a@\\\nexample.test # more\n"
    )
    assert parse_git_config(text) == {
        "user.name": 'Ann "A" Example',
        "user.email": "a@example.test",
    }


def test_a_hash_inside_quotes_is_kept() -> None:
    assert parse_git_config('[user]\nname = "A # B"\n') == {"user.name": "A # B"}


def test_includes_are_never_followed(tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.write_text("[user]\nname = Included\n")
    text = f'[include]\n\tpath = {other}\n[includeIf "gitdir:/"]\n\tpath = {other}\n'
    assert parse_git_config(text) == {}


@pytest.mark.parametrize(
    "text",
    ["[user\nname = x\n", "name = x\n", "[user]\nname = \"unterminated\n", "[user]\n= x\n",
     "[user]\nname = a\\qb\n"],
)  # fmt: skip
def test_a_malformed_file_is_refused_whole(text: str) -> None:
    assert parse_git_config(text) is None


def test_a_key_without_a_value_is_unset_for_identity() -> None:
    assert parse_git_config("[user]\nname\nemail = a@b.test\n") == {
        "user.name": None,
        "user.email": "a@b.test",
    }
    assert parse_git_config("[user]\nname = Ann\nname\n") == {"user.name": None}  # last wins


def test_a_valueless_key_overrides_an_earlier_value_and_is_not_usable(tmp_path: Path) -> None:
    env = home_with(tmp_path, "[user]\nname = Ann\nname\nemail = a@e.test\n")
    assert global_identity(env, uid=UID) == {"user.name": None, "user.email": "a@e.test"}
    with pytest.raises(CliError) as err:
        resolve_identity(cfg(), env, uid=UID)
    assert err.value.code == "identity_missing"
    assert resolve_identity(cfg("Cfg", None), env, uid=UID) == ("Cfg", "a@e.test")


def test_a_valueless_key_in_the_home_file_unsets_the_xdg_value(tmp_path: Path) -> None:
    env = home_with(tmp_path, "[user]\nname\n", xdg="[user]\nname = Xdg\nemail = x@e.test\n")
    with pytest.raises(CliError):
        resolve_identity(cfg(), env, uid=UID)


def test_a_leading_utf8_bom_is_skipped(tmp_path: Path) -> None:
    text = "\ufeff[user]\n\tname = Ann\n\temail = a@e.test\n"
    assert parse_git_config(text) == {"user.name": "Ann", "user.email": "a@e.test"}
    env = home_with(tmp_path, "")
    (tmp_path / "home" / ".gitconfig").write_bytes(text.encode("utf-8"))
    assert resolve_identity(cfg(), env, uid=UID) == ("Ann", "a@e.test")
    assert parse_git_config("[user]\n\ufeffname = x\n") is None  # only at the start


# ---- files -------------------------------------------------------------------------------


def test_the_home_file_beats_the_xdg_file_and_each_key_is_taken_alone(tmp_path: Path) -> None:
    env = home_with(
        tmp_path, "[user]\nname = Home\n", xdg="[user]\nname = Xdg\nemail = x@example.test\n"
    )
    assert global_identity(env, uid=UID) == {"user.name": "Home", "user.email": "x@example.test"}


def test_the_default_xdg_location_is_dot_config(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".config" / "git").mkdir(parents=True)
    (home / ".config" / "git" / "config").write_text("[user]\nname = D\nemail = d@e.test\n")
    (home / ".config" / "git" / "config").chmod(0o644)
    assert global_identity({"HOME": str(home)}, uid=UID)["user.name"] == "D"


def test_a_relative_xdg_value_is_ignored(tmp_path: Path) -> None:
    env = home_with(tmp_path, "[user]\nname = H\n")
    env["XDG_CONFIG_HOME"] = "relative"
    assert global_identity(env, uid=UID) == {"user.name": "H"}


def test_a_file_owned_by_another_user_is_ignored(tmp_path: Path) -> None:
    env = home_with(tmp_path, "[user]\nname = H\n")
    assert global_identity(env, uid=UID + 1) == {}


def test_a_world_writable_file_is_ignored(tmp_path: Path) -> None:
    env = home_with(tmp_path, "[user]\nname = H\n")
    (Path(env["HOME"]) / ".gitconfig").chmod(0o666)
    assert global_identity(env, uid=UID) == {}


def test_an_oversized_file_is_ignored(tmp_path: Path) -> None:
    env = home_with(tmp_path, "[user]\nname = H\n" + "# pad\n" * 300_000)
    assert global_identity(env, uid=UID) == {}


def test_a_fifo_or_directory_is_ignored_without_blocking(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    os.mkfifo(home / ".gitconfig")
    assert global_identity({"HOME": str(home)}, uid=UID) == {}
    (home / ".gitconfig").unlink()
    (home / ".gitconfig").mkdir()
    assert global_identity({"HOME": str(home)}, uid=UID) == {}


def test_a_symlinked_dotfile_is_followed(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    real = tmp_path / "dotfiles"
    real.write_text("[user]\nname = Linked\n")
    real.chmod(0o644)
    (home / ".gitconfig").symlink_to(real)
    assert global_identity({"HOME": str(home)}, uid=UID) == {"user.name": "Linked"}


# ---- resolution --------------------------------------------------------------------------


def test_the_config_keys_win_over_the_global_file(tmp_path: Path) -> None:
    env = home_with(tmp_path, "[user]\nname = Glob\nemail = g@example.test\n")
    assert resolve_identity(cfg("Conf", "c@example.test"), env, uid=UID) == (
        "Conf",
        "c@example.test",
    )


def test_each_missing_key_falls_back_alone(tmp_path: Path) -> None:
    env = home_with(tmp_path, "[user]\nname = Glob\nemail = g@example.test\n")
    assert resolve_identity(cfg("Conf", None), env, uid=UID) == ("Conf", "g@example.test")
    assert resolve_identity(cfg(None, "c@example.test"), env, uid=UID) == (
        "Glob",
        "c@example.test",
    )


@pytest.mark.parametrize("text", ["", "[user]\nname = Only\n", "[user]\nemail = o@e.test\n"])
def test_a_missing_name_or_email_is_identity_missing(tmp_path: Path, text: str) -> None:
    env = home_with(tmp_path, text)
    with pytest.raises(CliError) as err:
        resolve_identity(cfg(), env, uid=UID)
    assert err.value.code == "identity_missing" and err.value.exit_code == 12


@pytest.mark.parametrize(
    ("name", "email"),
    [
        ("A<b", "a@e.test"),
        ("A", "a@e.test>"),
        ("-A", "a@e.test"),
        ("A\nB", "a@e.test"),
        ("A", "a\0@e.test"),
        ("  ", "a@e.test"),
        (".", "a@e.test"),  # git trims it to nothing and dies
        (",", "a@e.test"),
        (" . ; ' ", "a@e.test"),
        ("A", "."),  # an empty email commit
        ("A", " ,;. "),
        ("A" * 1025, "a@e.test"),
        ("A", "a" * 1020 + "@e.test"),
    ],
)
def test_an_identity_git_would_not_take_is_identity_missing(
    tmp_path: Path, name: str, email: str
) -> None:
    env = home_with(tmp_path, "")
    with pytest.raises(CliError) as err:
        resolve_identity(cfg(name, email), env, uid=UID)
    assert err.value.code == "identity_missing"


def test_an_identity_at_the_length_cap_and_with_inner_crud_is_taken(tmp_path: Path) -> None:
    env = home_with(tmp_path, "")
    assert resolve_identity(cfg("A" * 1024, "a@e.test"), env, uid=UID)[0] == "A" * 1024
    assert resolve_identity(cfg("Dr. A, B", "a@e.test"), env, uid=UID)[0] == "Dr. A, B"
