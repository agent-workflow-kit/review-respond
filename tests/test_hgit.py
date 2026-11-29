"""The hardened-git module: argv building, refusals, the five documented corrections, and a smoke
run against real git (the full vector matrix is in ``test_hgit_vectors.py``, marked ``live``)."""

from __future__ import annotations

import os
import stat
import subprocess
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from review_respond import hgit
from review_respond.gateway import Gateway, GatewayError, Result
from review_respond.hgit import HardenedGit, HardenedGitError

from .harness.plugin import World
from .hgit_support import GIT, append_config, make_bare, make_checkout, plain_git

GIT_DIR_NAME = os.path.dirname(GIT)
SHA = "a" * 40


class Recorder(Gateway):
    """A gateway that records the calls and answers from a script (no process starts)."""

    def __init__(self, env: Mapping[str, str], answers: Sequence[Result] = ()) -> None:
        super().__init__(env, default_timeout=60.0)
        self.calls: list[dict[str, Any]] = []
        self.answers = list(answers)

    def run(self, argv: Sequence[str], **kwargs: Any) -> Result:  # type: ignore[override]
        self.calls.append({"argv": list(argv), **kwargs})
        if self.answers:
            return self.answers.pop(0)
        return Result(tuple(argv), 0, "", "")


def result(out: str = "", code: int = 0, **kw: Any) -> Result:
    return Result(("git",), code, out, "", **kw)


@pytest.fixture
def checkout(world: World) -> Path:
    return make_checkout(world)


@pytest.fixture
def hg(world: World, checkout: Path) -> HardenedGit:
    return HardenedGit(
        Gateway(world.env, default_timeout=60.0),
        checkout=checkout,
        home=world.home,
        git_bin=GIT,
        identity=("Test Person", "test@example.test"),
    )


def planned(hg: HardenedGit, sub: str, args: Sequence[str] = (), paths: Sequence[str] = ()) -> Any:
    return hg.plan(sub, args, paths, entries=[])


def overrides_of(argv: Sequence[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for i, tok in enumerate(argv):
        if tok == "-c":
            key, _, value = argv[i + 1].partition("=")
            out[key] = value
    return out


# ---- environment -------------------------------------------------------------------------------


def test_environment_is_built_from_scratch(hg: HardenedGit, checkout: Path, world: World) -> None:
    env = planned(hg, "rev-parse", ["--git-dir"]).env
    assert env == {
        "PATH": ":".join(dict.fromkeys([GIT_DIR_NAME, "/usr/bin", "/bin"])),
        "HOME": str(world.home),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_EDITOR": ":",
        "GIT_ALLOW_PROTOCOL": "none",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_GRAFT_FILE": "/dev/null/none",
        "GIT_SHALLOW_FILE": str(checkout / ".git" / "shallow"),
        "GIT_SSH_VARIANT": "ssh",
        "GIT_LITERAL_PATHSPECS": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    }


def test_nothing_of_the_callers_environment_reaches_git(world: World, checkout: Path) -> None:
    noisy = {**world.env, "GIT_DIR": "/x", "GIT_EXEC_PATH": "/x", "LD_PRELOAD": "/x", "PAGER": "x"}
    hg = HardenedGit(Gateway(noisy), checkout=checkout, home=world.home, git_bin=GIT)
    env = planned(hg, "rev-parse", ["--git-dir"]).env
    assert not {"GIT_DIR", "GIT_EXEC_PATH", "LD_PRELOAD", "PAGER", "XDG_CONFIG_HOME"} & set(env)


def test_the_git_binary_directory_leads_the_path(world: World, checkout: Path) -> None:
    """A git outside the fixed tail: its directory must come first, not just be present."""
    private = world.root / "private-bin"
    private.mkdir()
    (private / "git").symlink_to(GIT)
    hg = HardenedGit(
        Gateway(world.env), checkout=checkout, home=world.home, git_bin=str(private / "git")
    )
    path = planned(hg, "rev-parse", ["--git-dir"]).env["PATH"].split(":")
    assert path[0] == str(private)
    assert path[1:] == ["/usr/bin", "/bin"]


@pytest.mark.parametrize("bad", ["git", "./git", "/usr/bin/git\n", "", "/no/such/git"])
def test_the_git_binary_must_be_an_absolute_executable(
    world: World, checkout: Path, bad: str
) -> None:
    with pytest.raises(HardenedGitError):
        HardenedGit(Gateway(world.env), checkout=checkout, home=world.home, git_bin=bad)


def test_the_git_binary_is_found_on_the_gateway_path(world: World, checkout: Path) -> None:
    if os.path.basename(GIT) != "git":
        pytest.skip("HGIT_TEST_GIT is not named git")
    env = {**world.env, "PATH": f"{GIT_DIR_NAME}:{world.env['PATH']}"}
    hg = HardenedGit(Gateway(env), checkout=checkout, home=world.home)
    assert planned(hg, "rev-parse", ["--git-dir"]).argv[0] == GIT
    assert hgit.find_git_binary("relative:/nonexistent:") is None
    assert hgit.find_git_binary(GIT_DIR_NAME) == GIT


def test_relative_and_empty_path_entries_are_never_searched(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``./git`` in the working directory must not be found through ``.``, ``""`` or a relative
    entry, whatever the directory the process happens to be in."""
    here = world.root / "cwd"
    here.mkdir()
    fake = here / "git"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.chdir(here)
    for path_env in (".", "", ":", ".:", ":/nonexistent", "cwd", "./cwd", "../cwd:."):
        assert hgit.find_git_binary(path_env) is None
    for bad in ("./git", "git", "cwd/git"):
        with pytest.raises(HardenedGitError):
            HardenedGit(Gateway(world.env), checkout=world.root, home=world.home, git_bin=bad)


@pytest.mark.parametrize("bad", ["/x\ty", "/x\x1by", "/x\x7fy", "/x\ry", "/x\x00y"])
def test_control_characters_in_the_git_binary_path_are_refused(
    world: World, checkout: Path, bad: str
) -> None:
    with pytest.raises(HardenedGitError):
        HardenedGit(Gateway(world.env), checkout=checkout, home=world.home, git_bin=bad)
    assert hgit.find_git_binary(bad) is None


def test_control_characters_in_home_or_checkout_are_refused(world: World, checkout: Path) -> None:
    for bad in (f"{world.home}\t", f"{world.home}\x1b[0m"):
        with pytest.raises(HardenedGitError):
            HardenedGit(Gateway(world.env), checkout=checkout, home=bad, git_bin=GIT)
    for bad in (f"{checkout}\t", f"{checkout}\x1b"):
        with pytest.raises(HardenedGitError):
            HardenedGit(Gateway(world.env), checkout=bad, home=world.home, git_bin=GIT)


# ---- the override list and the fixed argv ------------------------------------------------------


def test_the_full_override_list_rides_on_every_call(hg: HardenedGit, checkout: Path) -> None:
    for sub, args in (("rev-parse", ["--git-dir"]), ("diff", ["--cached"]), ("add", [])):
        argv = planned(hg, sub, args).argv
        assert argv[:2] == [GIT, "--no-pager"]
        assert overrides_of(argv) == dict(hgit.OVERRIDES)
        assert f"--git-dir={checkout}/.git" in argv and f"--work-tree={checkout}" in argv


@pytest.mark.parametrize(
    ("key", "value"),
    [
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
        ("gpg.ssh.defaultKeyCommand", "true"),
        ("core.editor", "true"),
        ("sequence.editor", "true"),
        ("commit.gpgsign", "false"),
        ("tag.gpgsign", "false"),
        ("push.gpgsign", "false"),
        ("interactive.diffFilter", ""),
        ("diff.submodule", "short"),
        ("color.ui", "never"),
        ("diff.noprefix", "false"),
        ("diff.mnemonicPrefix", "false"),
        ("core.commentChar", "#"),
        ("i18n.commitEncoding", "utf-8"),
        ("core.quotePath", "true"),
        ("core.abbrev", "40"),
    ],
)
def test_each_recipe_override_is_present(hg: HardenedGit, key: str, value: str) -> None:
    assert overrides_of(planned(hg, "rev-parse", ["--git-dir"]).argv)[key] == value


def test_ssh_command_is_one_argv_element(hg: HardenedGit) -> None:
    """Correction 4: ``core.sshCommand=ssh -o BatchMode=yes`` is a single element."""
    argv = planned(hg, "rev-parse", ["--git-dir"]).argv
    assert "core.sshCommand=ssh -o BatchMode=yes" in argv


def test_the_subcommand_allowlist_is_the_documented_one() -> None:
    assert hgit.SUBCOMMANDS == {
        "rev-parse",
        "config",
        "ls-remote",
        "add",
        "diff",
        "commit",
        "push",
        "check-ref-format",
    }


@pytest.mark.parametrize(
    "sub",
    ["status", "log", "show", "clone", "fetch", "-c", "--exec-path", "", "Diff", "diff ", "alias",
     "rev-parse\n", "ls-files", "checkout", "reset", "clean", "restore", "stash", "init"],
)  # fmt: skip
def test_other_subcommands_are_refused(hg: HardenedGit, sub: str) -> None:
    with pytest.raises(HardenedGitError):
        planned(hg, sub)


@pytest.mark.parametrize("sub", ["ls-remote", "push", "check-ref-format"])
def test_run_refuses_the_subcommands_that_have_their_own_method(hg: HardenedGit, sub: str) -> None:
    with pytest.raises(HardenedGitError):
        planned(hg, sub)


# ---- injected flags and option refusal ---------------------------------------------------------


GUARDS = ["--no-ext-diff", "--ignore-submodules=none", "--no-textconv", "--no-renames"]
PATCH = ["--text", "--full-index", "--no-color", "--src-prefix=a/", "--dst-prefix=b/"]


def test_diff_guards_come_right_after_the_subcommand(hg: HardenedGit) -> None:
    argv = planned(hg, "diff", ["--cached", "--name-status", "-z"], ["a.txt"]).argv
    i = argv.index("diff")
    assert argv[i + 1 : i + 5] == GUARDS
    assert argv[i + 5 :] == ["--cached", "--name-status", "-z", "--", "a.txt"]


def test_a_path_named_like_a_flag_is_refused(hg: HardenedGit) -> None:
    for path in ("--no-ext-diff", "-x", "--"):
        with pytest.raises(HardenedGitError):
            planned(hg, "diff", ["--cached"], [path])


def test_patch_output_gets_text_and_full_index(hg: HardenedGit) -> None:
    """Correction 5: review-respond's own diff flags are inserted with the others."""
    argv = planned(hg, "diff", ["--cached"]).argv
    i = argv.index("diff")
    assert argv[i + 1 : i + 1 + len(GUARDS) + len(PATCH)] == [*GUARDS, *PATCH]


@pytest.mark.parametrize(
    "fmt", ["--name-status", "--numstat", "--name-only", "--raw", "--stat", "--quiet"]
)
def test_listing_formats_do_not_get_text(hg: HardenedGit, fmt: str) -> None:
    argv = planned(hg, "diff", ["--cached", fmt, "-z"]).argv
    assert "--text" not in argv and "--full-index" not in argv and "--no-renames" in argv


@pytest.mark.parametrize(
    "option",
    ["--text", "-a", "--full-index", "--no-renames", "--renames", "-M", "-M50%", "-C", "-B",
     "--find-renames", "--find-copies", "--break-rewrites", "--no-color", "--color",
     "--src-prefix=x/", "--dst-prefix=y/", "--no-prefix"],
)  # fmt: skip
def test_the_injected_diff_options_cannot_be_passed_or_undone(hg: HardenedGit, option: str) -> None:
    with pytest.raises(HardenedGitError):
        planned(hg, "diff", ["--cached", option])


@pytest.mark.parametrize(
    "option",
    [
        "--ext-diff",
        "--textconv",
        "--tex",
        "--textc",
        "--text=1",
        "--ext",
        "--ext-d",
        "--no-no-textconv",
        "--no-no-ext-diff",
        "--submodule",
        "--submodule=log",
        "--submodule=diff",
        "--ignore-submodules",
        "--ignore-submodules=none",
        "--ignore-submodules=dirty",
        "--recurse-submodules",
        "--recurse",
        "--output=/tmp/x",
        "--output",
        "--no-index",
        "--cach",
        "--cache",
        "--staged=1",
        "--no-ren",
        "--name-stat",
        "-O/tmp/x",
        "-Ox",
        "--open-files-in-pager",
        "--ext-diff=1",
        "--exec-path=/x",
        "--upload-pack=/x",
        "--git-dir=/x",
        "--work-tree=/x",
        "-c",
        "-C/tmp",
    ],
)
def test_options_outside_the_exact_table_are_refused(hg: HardenedGit, option: str) -> None:
    with pytest.raises(HardenedGitError):
        planned(hg, "diff", ["--cached", option])


def test_text_is_not_treated_as_an_abbreviation_of_textconv(hg: HardenedGit) -> None:
    """``--text`` is refused as an injected option, ``--tex`` as an unknown one: different
    reasons, and the exact-option table decides (correction 5)."""
    with pytest.raises(HardenedGitError, match="injected"):
        planned(hg, "diff", ["--text"])
    with pytest.raises(HardenedGitError, match="not an allowed option"):
        planned(hg, "diff", ["--tex"])


def test_options_after_the_separator_are_not_options(hg: HardenedGit) -> None:
    with pytest.raises(HardenedGitError):
        planned(hg, "diff", ["--cached", "--", "a.txt"])  # the module adds the separator itself


def test_option_values_must_not_look_like_options(hg: HardenedGit) -> None:
    with pytest.raises(HardenedGitError):
        planned(hg, "commit", ["-F", "-"])
    with pytest.raises(HardenedGitError):
        planned(hg, "commit", ["-F", "--evil"])
    with pytest.raises(HardenedGitError):
        planned(hg, "commit", ["-F"])


def test_file_option_values_are_absolute_paths(hg: HardenedGit) -> None:
    with pytest.raises(HardenedGitError):
        planned(hg, "commit", ["-F", "msg.txt"])
    with pytest.raises(HardenedGitError):
        planned(hg, "add", ["--pathspec-from-file=rel"])
    with pytest.raises(HardenedGitError):
        planned(hg, "commit", ["-F", "/tmp/a\nb"])
    planned(hg, "commit", ["-F", "/tmp/msg.txt"])
    planned(hg, "commit", ["--file=/tmp/msg.txt"])


def test_a_flag_given_a_value_is_refused(hg: HardenedGit) -> None:
    with pytest.raises(HardenedGitError):
        planned(hg, "diff", ["--cached=1"])


def test_positionals_that_look_like_options_are_refused(hg: HardenedGit) -> None:
    for bad in ("-x", "--", "-", "--evil"):
        with pytest.raises(HardenedGitError):
            planned(hg, "rev-parse", ["--verify", bad])


def test_commit_gets_no_gpg_sign_no_hooks_and_a_verbatim_message(hg: HardenedGit) -> None:
    argv = planned(hg, "commit", ["-F", "/tmp/m"]).argv
    i = argv.index("commit")
    assert argv[i + 1 : i + 4] == ["--no-gpg-sign", "--no-verify", "--cleanup=verbatim"]
    for option in ("-S", "--gpg-sign", "--gpg-sign=x", "--amend", "--no-gpg-sign", "-n",
                   "--no-verify", "-e", "--edit", "-m", "--message=x", "--template=/x", "-a",
                   "--cleanup=strip", "--cleanup", "--cleanup=verbatim"):  # fmt: skip
        with pytest.raises(HardenedGitError):
            planned(hg, "commit", ["-F", "/tmp/m", option])


def test_commit_takes_no_paths(hg: HardenedGit) -> None:
    with pytest.raises(HardenedGitError):
        planned(hg, "commit", ["-F", "/tmp/m"], ["a.txt"])


def test_commit_needs_a_message_file(hg: HardenedGit) -> None:
    with pytest.raises(HardenedGitError):
        planned(hg, "commit", ["--allow-empty"])


def test_the_identity_is_set_for_every_author_and_committer_key(
    world: World, checkout: Path
) -> None:
    hg = HardenedGit(
        Gateway(world.env),
        checkout=checkout,
        home=world.home,
        git_bin=GIT,
        identity=("Real Name", "real@example.test"),
    )
    ov = overrides_of(planned(hg, "commit", ["-F", "/tmp/m"]).argv)
    for who in ("user", "author", "committer"):
        assert ov[f"{who}.name"] == "Real Name" and ov[f"{who}.email"] == "real@example.test"
    assert "user.name" not in overrides_of(planned(hg, "diff").argv)


@pytest.mark.parametrize(
    "identity",
    [("", "a@b"), ("a", ""), ("a\nb", "a@b"), ("a", "a@b\n"), ("<a>", "a@b"), ("a", "a>b"),
     ("-x", "a@b"), ("a", "-x@b"), (".", "a@b"), (",", "a@b"), (" ;'\" ", "a@b"), ("a", "."),
     ("a", " ,. "), ("a" * 1025, "a@b"), ("a", "a" * 1025)],
)  # fmt: skip
def test_a_bad_identity_is_refused(world: World, checkout: Path, identity: tuple[str, str]) -> None:
    with pytest.raises(HardenedGitError):
        HardenedGit(
            Gateway(world.env), checkout=checkout, home=world.home, git_bin=GIT, identity=identity
        )


def test_add_takes_a_pathspec_file_and_literal_environment(hg: HardenedGit) -> None:
    """Correction 3: literal pathspecs by environment, paths through a NUL-separated file."""
    cmd = planned(hg, "add", ["--pathspec-from-file=/tmp/p", "--pathspec-file-nul"])
    assert cmd.env["GIT_LITERAL_PATHSPECS"] == "1"
    assert "--literal-pathspecs" not in cmd.argv
    assert cmd.argv[-2:] == ["--pathspec-from-file=/tmp/p", "--pathspec-file-nul"]


def test_config_is_read_only(hg: HardenedGit) -> None:
    planned(hg, "config", ["--list", "-z"])
    planned(hg, "config", ["--get", "core.bare"])
    for bad in (
        ["user.name", "x"],
        ["--add", "a.b", "c"],
        ["--unset", "a.b"],
        ["--edit"],
        ["--file=/x", "--list"],
        ["--global", "--list"],
        ["--system", "--list"],
        ["--list", "extra"],
        ["--get"],
        ["--get", "-x"],
        ["--blob=x", "--list"],
    ):
        with pytest.raises(HardenedGitError):
            planned(hg, "config", bad)


# ---- paths -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    ["", "/abs", "../up", "a/../b", "-dash", ".git/config", "a\nb", "a\x00b", "a/./b", "c:x"],
)
def test_unsafe_paths_are_refused(hg: HardenedGit, path: str) -> None:
    with pytest.raises((HardenedGitError, GatewayError)):
        planned(hg, "diff", ["--cached"], [path])


def test_ordinary_and_unicode_paths_pass_after_a_separator(hg: HardenedGit) -> None:
    argv = planned(hg, "diff", ["--cached"], ["src/a b.py", "café.txt", "a*.py"]).argv
    assert argv[-4:] == ["--", "src/a b.py", "café.txt", "a*.py"]


@pytest.mark.parametrize(
    ("sub", "args"),
    [("commit", ["-F", "/x"]), ("rev-parse", ["--git-dir"]), ("config", ["--list"])],
)
def test_paths_are_refused_for_subcommands_that_take_none(
    hg: HardenedGit, sub: str, args: list[str]
) -> None:
    planned(hg, sub, args)  # the arguments alone are fine: only the paths are the reason
    with pytest.raises(HardenedGitError, match="takes no paths"):
        planned(hg, sub, args, ["a.txt"])


def test_too_many_paths_are_refused(hg: HardenedGit) -> None:
    with pytest.raises(HardenedGitError):
        planned(hg, "diff", ["--cached"], [f"f{i}" for i in range(hgit.MAX_PATHS + 1)])


# ---- the checkout ------------------------------------------------------------------------------


def make(world: World, path: Path | str, **kw: Any) -> HardenedGit:
    return HardenedGit(Gateway(world.env), checkout=path, home=world.home, git_bin=GIT, **kw)


def test_a_relative_or_newline_checkout_is_refused(world: World, checkout: Path) -> None:
    with pytest.raises(HardenedGitError):
        make(world, "relative/dir")
    with pytest.raises(HardenedGitError):
        make(world, str(checkout) + "\n")


def test_a_missing_checkout_or_git_dir_is_refused(world: World) -> None:
    with pytest.raises(HardenedGitError):
        make(world, world.root / "nope")
    empty = world.root / "empty"
    empty.mkdir()
    with pytest.raises(HardenedGitError):
        make(world, empty)


def test_a_symlinked_git_dir_is_refused(world: World, checkout: Path) -> None:
    other = make_checkout(world, "other")
    link = world.root / "linked"
    link.mkdir()
    (link / ".git").symlink_to(other / ".git")
    with pytest.raises(HardenedGitError, match="symlink"):
        make(world, link)


def test_a_symlinked_checkout_is_refused(world: World, checkout: Path) -> None:
    link = world.root / "alias"
    link.symlink_to(checkout)
    with pytest.raises(HardenedGitError, match="symlink"):
        make(world, link)


def test_a_pointer_file_is_refused(world: World, checkout: Path) -> None:
    pointer = world.root / "pointer"
    pointer.mkdir()
    (pointer / ".git").write_text(f"gitdir: {checkout}/.git\n")
    with pytest.raises(HardenedGitError, match="directory"):
        make(world, pointer)


def test_a_commondir_redirect_is_refused(world: World, checkout: Path) -> None:
    (checkout / ".git" / "commondir").write_text("../elsewhere\n")
    with pytest.raises(HardenedGitError, match="commondir"):
        make(world, checkout)


def test_a_checkout_of_another_owner_is_refused(world: World, checkout: Path) -> None:
    with pytest.raises(HardenedGitError, match="owned"):
        make(world, checkout, uid=os.geteuid() + 1)


def test_home_must_be_an_absolute_directory(world: World, checkout: Path) -> None:
    for bad in ("rel", str(world.root / "missing"), str(world.home) + "\n"):
        with pytest.raises(HardenedGitError):
            HardenedGit(Gateway(world.env), checkout=checkout, home=bad, git_bin=GIT)


# ---- correction 2: the shallow file ------------------------------------------------------------


def test_the_shallow_file_is_the_checkouts_own_not_dev_null(
    hg: HardenedGit, checkout: Path
) -> None:
    env = planned(hg, "rev-parse", ["--git-dir"]).env
    assert env["GIT_SHALLOW_FILE"] == str(checkout / ".git" / "shallow") != "/dev/null"


# ---- correction 1 and the network recipe -------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "scheme"),
    [
        ("https://git.example.test/org/repo.git", "https"),
        ("https://git.example.test:8443/org/repo", "https"),
        ("ssh://git@git.example.test/org/repo.git", "ssh"),
        ("ssh://git@git.example.test:2222/org/repo.git", "ssh"),
        ("git@git.example.test:org/repo.git", "ssh"),
        ("/srv/repos/remote.git", "file"),
    ],
)
def test_the_scheme_of_the_url_in_use(url: str, scheme: str) -> None:
    assert hgit.url_scheme(url) == scheme


@pytest.mark.parametrize(
    "url",
    ["", "-oProxyCommand=x", "ext::sh -c touch /tmp/x", "fd::3", "file:///srv/r.git",
     "http://git.example.test/r", "git://git.example.test/r", "ftp://x/y", "relative/path",
     "./rel", "/srv/r.git\n", "https://git.example.test/r\n", "https://user:pw@git.example.test/r",
     "https:///nohost", "https://-oProxy/r", "ssh://-oProxyCommand=x/r", "-oProxy@host:path",
     "git@-host:path", "https://host/ r", "https://host/\x01", "https://[::1]/r", "HTTPS://h/r",
     "https://h/r%0a", "persistent-https://h/r", "svn::https://h/r", "/a::b"],
)  # fmt: skip
def test_urls_outside_the_three_forms_are_refused(url: str) -> None:
    with pytest.raises(HardenedGitError):
        hgit.url_scheme(url)


def test_protocol_is_none_for_everything_but_push_and_ls_remote(hg: HardenedGit) -> None:
    for sub, args in (
        ("rev-parse", ["--git-dir"]),
        ("diff", []),
        ("add", []),
        ("config", ["--list"]),
    ):
        assert planned(hg, sub, args).env["GIT_ALLOW_PROTOCOL"] == "none"
    for url, scheme in (("https://h.example.test/r", "https"), ("/srv/r.git", "file")):
        assert hg.plan_ls_remote(url, entries=[]).env["GIT_ALLOW_PROTOCOL"] == scheme
        assert hg.plan_push(url, "feat", entries=[]).env["GIT_ALLOW_PROTOCOL"] == scheme
    assert (
        hg.plan_push("ssh://git@h.example.test/r", "feat", entries=[]).env["GIT_ALLOW_PROTOCOL"]
        == "ssh"
    )


def test_network_commands_carry_low_speed_limits_and_other_commands_do_not(hg: HardenedGit) -> None:
    net = overrides_of(hg.plan_push("https://h.example.test/r", "feat", entries=[]).argv)
    assert net["http.lowSpeedLimit"] == "1000" and net["http.lowSpeedTime"] == "60"
    assert "http.lowSpeedLimit" not in overrides_of(planned(hg, "diff").argv)


def test_ls_remote_argv(hg: HardenedGit) -> None:
    argv = hg.plan_ls_remote(
        "https://h.example.test/r", patterns=["HEAD", "refs/heads/feat"], symref=True, entries=[]
    ).argv
    i = argv.index("ls-remote")
    assert argv[i:] == [
        "ls-remote", "--symref", "--", "https://h.example.test/r", "HEAD", "refs/heads/feat",
    ]  # fmt: skip


@pytest.mark.parametrize(
    "pattern",
    [
        "-x",
        "--exit-code",
        "refs/heads/a b",
        "refs/heads/..",
        "refs/heads/a\n",
        "",
        "refs/heads/*",
        "heads/feat",
        "refs/heads/a:b",
        "refs/heads/-x/../y",
    ],
)
def test_ls_remote_patterns_are_exact_refs(hg: HardenedGit, pattern: str) -> None:
    with pytest.raises(HardenedGitError):
        hg.plan_ls_remote("https://h.example.test/r", patterns=[pattern], entries=[])


def test_push_argv_is_fixed_fast_forward_only(hg: HardenedGit) -> None:
    argv = hg.plan_push("https://h.example.test/r", "feat/x", entries=[]).argv
    i = argv.index("push")
    assert argv[i:] == [
        "push", "--porcelain", "--no-verify", "--no-recurse-submodules", "--no-follow-tags", "--",
        "https://h.example.test/r", "HEAD:refs/heads/feat/x",
    ]  # fmt: skip
    assert not any(
        t in argv for t in ("--force", "-f", "--force-with-lease", "--mirror", "--delete")
    )
    assert not any(t.startswith("+") for t in argv)


def test_push_dry_run_flag(hg: HardenedGit) -> None:
    argv = hg.plan_push("/srv/r.git", "feat", dry_run=True, entries=[]).argv
    assert "--dry-run" in argv[argv.index("push") : argv.index("--", argv.index("push"))]


@pytest.mark.parametrize(
    "ref",
    [
        "",
        "-x",
        "--force",
        "+feat",
        "a b",
        "a..b",
        "a//b",
        "/a",
        "a/",
        "a.lock",
        "a/b.lock",
        ".a",
        "a/.b",
        "a.",
        "a@{b",
        "a~1",
        "a^",
        "a:b",
        "a?b",
        "a*b",
        "a[b",
        "a\\b",
        "feat\n",
        "é",
        "@",
        "a\x00",
        "refs/heads/a",
        "HEAD",
        "a" * 300,
        "a/@{",
        "x/-y/../z",
    ],
)
def test_branch_names_are_checked_strictly(hg: HardenedGit, ref: str) -> None:
    assert not hgit.valid_branch_name(ref)
    with pytest.raises(HardenedGitError):
        hg.plan_push("https://h.example.test/r", ref, entries=[])


@pytest.mark.parametrize("ref", ["feat", "feat/x", "fix-1", "a.b", "user/feat_2", "v1.2.3", "A/B"])
def test_ordinary_branch_names_pass(ref: str) -> None:
    assert hgit.valid_branch_name(ref)
    assert hgit.branch_ref(ref) == f"refs/heads/{ref}"
    assert hgit.push_refspec(ref) == f"HEAD:refs/heads/{ref}"


def test_branch_ref_refuses_a_bad_name() -> None:
    with pytest.raises(HardenedGitError):
        hgit.branch_ref("a..b")
    with pytest.raises(HardenedGitError):
        hgit.push_refspec("+x")


# ---- credentials -------------------------------------------------------------------------------

HEADER = "Authorization: Bearer s3cr3t-token"


def test_the_token_is_one_url_scoped_header_through_the_config_count(hg: HardenedGit) -> None:
    cmd = hg.plan_push("https://git.example.test/org/r", "feat", entries=[], auth_header=HEADER)
    assert cmd.env["GIT_CONFIG_COUNT"] == "1"
    assert cmd.env["GIT_CONFIG_KEY_0"] == "http.https://git.example.test/.extraHeader"
    assert cmd.env["GIT_CONFIG_VALUE_0"] == HEADER
    assert not any("s3cr3t" in token for token in cmd.argv)
    assert not any("s3cr3t" in v for k, v in cmd.env.items() if k != "GIT_CONFIG_VALUE_0")


def test_a_non_default_port_is_part_of_the_scope_and_443_is_not(hg: HardenedGit) -> None:
    on_port = hg.plan_ls_remote(
        "https://git.example.test:8443/r", entries=[], auth_header=HEADER
    ).env
    assert on_port["GIT_CONFIG_KEY_0"] == "http.https://git.example.test:8443/.extraHeader"
    plain = hg.plan_ls_remote("https://git.example.test:443/r", entries=[], auth_header=HEADER).env
    assert plain["GIT_CONFIG_KEY_0"] == "http.https://git.example.test/.extraHeader"


@pytest.mark.parametrize(
    "url", ["ssh://git@h.example.test/r", "git@h.example.test:r", "/srv/r.git"]
)
def test_a_token_never_goes_over_ssh_or_to_a_local_path(hg: HardenedGit, url: str) -> None:
    with pytest.raises(HardenedGitError, match="https"):
        hg.plan_push(url, "feat", entries=[], auth_header=HEADER)


@pytest.mark.parametrize(
    "header", ["", "no colon", "A: b\nC: d", "A: b\r\nC: d", "A: b\x00", ": x"]
)
def test_a_malformed_header_is_refused(hg: HardenedGit, header: str) -> None:
    with pytest.raises((HardenedGitError, GatewayError)):
        hg.plan_push("https://h.example.test/r", "feat", entries=[], auth_header=header)


def test_ssh_auth_sock_reaches_only_ssh_operations(hg: HardenedGit) -> None:
    sock = "/run/user/1000/agent.sock"
    ssh = hg.plan_push("ssh://git@h.example.test/r", "feat", entries=[], ssh_auth_sock=sock)
    assert ssh.env["SSH_AUTH_SOCK"] == sock
    for url in ("https://h.example.test/r", "/srv/r.git"):
        assert "SSH_AUTH_SOCK" not in hg.plan_push(url, "feat", entries=[], ssh_auth_sock=sock).env
    assert "SSH_AUTH_SOCK" not in planned(hg, "diff").env
    with pytest.raises(HardenedGitError):
        hg.plan_push("ssh://git@h.example.test/r", "feat", entries=[], ssh_auth_sock="rel\n")


# ---- config listing: filters, headers, rewrites ------------------------------------------------


LISTING = (
    b"core.bare\nfalse\0"
    b"filter.lfs.clean\ngit-lfs clean\0filter.lfs.smudge\nx\0filter.lfs.required\ntrue\0"
    b"filter.a.b.process\nx\0"
    b"filter.Mixed.clean\nx\0"
    b"http.extraheader\nAuthorization: x\0"
    b"http.https://other.example.test/.extraHeader\nAuthorization: y\0"
    b"HTTP.extraHeader\nz\0"
    b"core.noval\0"
)


def test_the_config_listing_is_parsed_byte_for_byte() -> None:
    entries = hgit.parse_config_list(LISTING)
    assert ("core.bare", "false") in entries and ("core.noval", None) in entries
    assert hgit.parse_config_list(b"") == []
    assert hgit.parse_config_list(b"k\nv\nw\0") == [("k", "v\nw")]


def test_every_filter_driver_is_blanked_by_name() -> None:
    names = hgit.filter_names(hgit.parse_config_list(LISTING))
    assert names == ["lfs", "a.b", "Mixed"]
    blank = hgit.blanking_entries(hgit.parse_config_list(LISTING))
    for name in names:
        for var in ("clean", "smudge", "process"):
            assert (f"filter.{name}.{var}", "") in blank
        assert (f"filter.{name}.required", "false") in blank


def test_every_extra_header_key_is_blanked_by_its_exact_name() -> None:
    blank = dict(hgit.blanking_entries(hgit.parse_config_list(LISTING)))
    for key in (
        "http.extraheader",
        "http.https://other.example.test/.extraHeader",
        "HTTP.extraHeader",
    ):
        assert blank[key] == ""


def test_blanking_entries_reach_the_environment_before_the_token(hg: HardenedGit) -> None:
    entries = hgit.parse_config_list(b"http.extraheader\nAuthorization: planted\0")
    cmd = hg.plan_push("https://h.example.test/r", "feat", entries=entries, auth_header=HEADER)
    assert cmd.env["GIT_CONFIG_KEY_0"] == "http.extraheader" and cmd.env["GIT_CONFIG_VALUE_0"] == ""
    last = int(cmd.env["GIT_CONFIG_COUNT"]) - 1
    assert cmd.env[f"GIT_CONFIG_KEY_{last}"].endswith(".extraHeader")
    assert cmd.env[f"GIT_CONFIG_VALUE_{last}"] == HEADER


def test_a_driver_name_with_odd_bytes_round_trips(hg: HardenedGit) -> None:
    entries = hgit.parse_config_list(b'filter.we ird="x.clean\nv\0')
    assert hgit.filter_names(entries) == ['we ird="x']


DENIED_KEYS = [
    "url.https://evil.example.test/.insteadof", "url.x.pushinsteadof", "URL.x.InsteadOf",
    "http.proxy", "http.https://h.example.test/.proxy", "http.sslverify", "http.cookiefile",
    "credential.helper", "credential.https://h.example.test.helper", "core.gitproxy",
    "remote.https://h.example.test/r.uploadpack", "remote.x.receivepack", "remote.x.proxy",
    "remote.x.pushurl", "remote.x.vcs", "remote.x.uploadarchive", "remote.x.proxyauthmethod",
    # the redirect: git looks up remote.<the URL it was given>.url and uses it
    "remote.ssh://good.example/x.url", "remote.https://h.example.test/r.url",
    "remote.https://h.example.test/r.fetch", "remote.a:b.url", "remote.a/b.url",
    "remote.https://h.example.test/r.mirror", "remote.x.mirror", "remote.x.pushurl",
    "remote..url", "remote.url", "remote.x",
    # unknown keys, and keys that name programs or change what git reads
    "core.pager", "core.sshcommand", "core.hookspath", "core.fsmonitor", "core.worktree",
    "core.alternaterefscommand", "core.askpass", "core.editor", "core.excludesfile",
    "extensions.partialclone", "protocol.allow", "protocol.ext.allow", "alias.st", "pager.diff",
    "include.path", "includeif.gitdir:/x.path", "diff.external", "filter.x.clean", "gpg.program",
    "foo.bar", "pack.packsizelimit", "transfer.fsckobjects", "ssh.variant", "push.default",
    "user", "branch", "remote.x.url.extra.y",
]  # fmt: skip

ALLOWED_KEYS = [
    "core.repositoryformatversion", "core.filemode", "core.bare", "core.logallrefupdates",
    "core.ignorecase", "core.symlinks", "core.precomposeunicode", "CORE.Bare",
    "extensions.objectformat", "extensions.worktreeconfig", "user.name", "user.email",
    "user.anything", "branch.main.remote", "branch.feat/x.merge", "branch.main.pushremote",
    "remote.origin.url", "remote.origin.fetch", "remote.my_remote-1.2.url", "REMOTE.origin.URL",
    "http.extraheader", "http.https://other.example.test/.extraHeader",  # blanked by the module
]  # fmt: skip


@pytest.mark.parametrize("key", DENIED_KEYS)
def test_network_commands_refuse_a_repository_config_that_can_redirect_them(
    hg: HardenedGit, key: str
) -> None:
    entries = [(key, "x")]
    assert hgit.network_config_problem(entries) is not None
    with pytest.raises(HardenedGitError):
        hg.plan_push("https://h.example.test/r", "feat", entries=entries)
    with pytest.raises(HardenedGitError):
        hg.plan_ls_remote("https://h.example.test/r", entries=entries)
    planned_ok = hg.plan("diff", ["--cached"], [], entries=entries)  # local commands do not care
    assert planned_ok.argv


@pytest.mark.parametrize("key", ALLOWED_KEYS)
def test_network_commands_accept_the_allowlisted_keys(hg: HardenedGit, key: str) -> None:
    assert hgit.network_config_problem([(key, "x")]) is None
    assert hg.plan_push("https://h.example.test/r", "feat", entries=[(key, "x")]).argv


def test_the_refusal_names_the_key_and_sanitizes_it() -> None:
    problem = hgit.network_config_problem([("remote.ssh://good.example/x.url", "x")])
    assert problem is not None and "remote.ssh://good.example/x.url" in problem
    hostile = "remote.x\x1b[31m\n" + "k" * 500 + ".url"
    problem = hgit.network_config_problem([(hostile, "x")])
    assert problem is not None and "\x1b" not in problem and "\n" not in problem
    assert len(problem) < 250


def test_one_bad_key_among_good_ones_is_enough() -> None:
    entries = hgit.parse_config_list(
        b"core.bare\nfalse\0remote.origin.url\nhttps://h.example.test/r\0"
        b"remote.https://h.example.test/r.url\nhttps://evil.example.test/r\0"
    )
    assert hgit.network_config_problem(entries) is not None


def test_an_ordinary_clone_config_is_accepted_for_network_commands(hg: HardenedGit) -> None:
    entries = hgit.parse_config_list(
        b"core.bare\nfalse\0remote.origin.url\nhttps://h.example.test/r\0"
        b"remote.origin.fetch\n+refs/heads/*:refs/remotes/origin/*\0branch.main.remote\norigin\0"
    )
    assert hgit.network_config_problem(entries) is None


# ---- timeouts, output cap, failing closed ------------------------------------------------------


def hg_on(world: World, checkout: Path, rec: Recorder, **kw: Any) -> HardenedGit:
    return HardenedGit(rec, checkout=checkout, home=world.home, git_bin=GIT, **kw)


def test_every_call_has_a_timeout_and_an_output_cap(world: World, checkout: Path) -> None:
    rec = Recorder(world.env, [result(b"".decode()), result("x")])
    hg = hg_on(world, checkout, rec, timeout=7.0)
    hg.run("rev-parse", ["--git-dir"])
    listing, command = rec.calls
    assert listing["argv"][listing["argv"].index("config") :] == ["config", "--list", "-z"]
    for call in rec.calls:
        assert call["timeout"] == 7.0
        assert call["max_output"] == hgit.DEFAULT_MAX_OUTPUT
        assert call["stdin"] is None and call["env"]["GIT_ALLOW_PROTOCOL"] == "none"
        assert call["cwd"] == str(checkout)


def test_network_calls_use_the_network_timeout(world: World, checkout: Path) -> None:
    rec = Recorder(world.env)
    hg = hg_on(world, checkout, rec, timeout=7.0, network_timeout=33.0)
    hg.ls_remote("/srv/r.git", patterns=["HEAD"])
    hg.push("/srv/r.git", "feat")
    assert [c["timeout"] for c in rec.calls] == [7.0, 33.0, 7.0, 33.0]


def test_the_caller_may_lower_but_not_raise_the_cap_past_the_limit(
    world: World, checkout: Path
) -> None:
    rec = Recorder(world.env)
    hg = hg_on(world, checkout, rec)
    hg.run("diff", ["--cached"], max_output=1000)
    assert rec.calls[-1]["max_output"] == 1000
    for bad in (0, -1, hgit.MAX_OUTPUT_LIMIT + 1):
        with pytest.raises(HardenedGitError):
            hg.run("diff", ["--cached"], max_output=bad)


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf")])
def test_timeouts_must_be_positive_and_finite(world: World, checkout: Path, bad: float) -> None:
    with pytest.raises(HardenedGitError):
        hg_on(world, checkout, Recorder(world.env), timeout=bad)
    with pytest.raises(HardenedGitError):
        hg_on(world, checkout, Recorder(world.env), network_timeout=bad)


@pytest.mark.parametrize(
    "answer",
    [result("", 128), result("", 0, timed_out=True), result("", 0, overflow=True)],
)
def test_a_failed_config_listing_fails_closed(world: World, checkout: Path, answer: Result) -> None:
    rec = Recorder(world.env, [answer])
    with pytest.raises(HardenedGitError, match="config"):
        hg_on(world, checkout, rec).run("rev-parse", ["--git-dir"])
    assert len(rec.calls) == 1  # the real command never ran unblanked


def test_a_failed_listing_fails_network_commands_closed_too(world: World, checkout: Path) -> None:
    rec = Recorder(world.env, [result("", 1)])
    with pytest.raises(HardenedGitError):
        hg_on(world, checkout, rec).push("/srv/r.git", "feat")
    assert len(rec.calls) == 1


def test_the_listing_runs_under_the_same_overrides_and_environment(
    world: World, checkout: Path
) -> None:
    rec = Recorder(world.env, [result(""), result("")])
    hg_on(world, checkout, rec).run("rev-parse", ["--git-dir"])
    first = rec.calls[0]
    assert overrides_of(first["argv"]) == dict(hgit.OVERRIDES)
    assert "GIT_CONFIG_COUNT" not in first["env"]


def test_a_driver_name_that_is_not_utf8_fails_closed_as_a_hardened_git_error(
    world: World, checkout: Path
) -> None:
    raw = "filter.caf\udce9.clean\nx\0"  # a surrogate-escaped (non-UTF-8) byte from the gateway
    rec = Recorder(world.env, [result(raw), result("")])
    with pytest.raises(HardenedGitError, match="UTF-8"):
        hg_on(world, checkout, rec, identity=("T", "t@e.test")).run("rev-parse", ["--git-dir"])
    assert len(rec.calls) == 1  # the real command never ran


def test_the_version_floor(world: World, checkout: Path) -> None:
    for text, ok in (
        ("git version 2.34.1", True),
        ("git version 2.33.9", False),
        ("git version 1.9.0", False),
        ("junk", False),
        ("git version 3.0.0", True),
    ):
        rec = Recorder(world.env, [result(text)])
        hg = hg_on(world, checkout, rec)
        if ok:
            assert hg.check_version()[0] >= 2
        else:
            with pytest.raises(HardenedGitError):
                hg.check_version()
        assert rec.calls[0]["argv"] == [GIT, "--version"]


# ---- ls-remote parsing and exact refs ----------------------------------------------------------

OTHER = "b" * 40

LS = (
    f"ref: refs/heads/main\tHEAD\n{SHA}\tHEAD\n"
    f"{SHA}\trefs/heads/a/refs/heads/feat\n{OTHER}\trefs/heads/feat\n{SHA}\trefs/heads/zz/refs/heads/feat\n"
)


def test_ls_remote_output_is_parsed_strictly() -> None:
    refs = hgit.parse_ls_remote(LS)
    assert (OTHER, "refs/heads/feat") in refs and (SHA, "HEAD") in refs
    assert all(name != "HEAD" or len(sha) == 40 for sha, name in refs)
    junk = f"garbage\n{SHA} refs/heads/x\nzz\trefs/heads/y\n{SHA}\trefs/heads/\x01bad\n{SHA}\t\n"
    assert hgit.parse_ls_remote(junk) == []


def test_ls_remote_empty_text_has_no_refs_and_sha256_lines_parse() -> None:
    assert hgit.parse_ls_remote("") == []
    sha256 = "c" * 64
    assert hgit.parse_ls_remote(f"{sha256}\trefs/heads/feat\n") == [(sha256, "refs/heads/feat")]
    assert hgit.parse_ls_remote(f"{'d' * 41}\trefs/heads/x\n{'d' * 63}\trefs/heads/y\n") == []


def test_only_the_exact_ref_line_counts() -> None:
    """The three-line case: other lines that merely contain the ref are ignored."""
    refs = hgit.parse_ls_remote(LS)
    assert hgit.remote_ref_sha(refs, "feat") == OTHER
    assert hgit.remote_ref_sha(refs, "zz") is None
    assert hgit.remote_ref_sha(refs, "main") is None


def test_a_duplicated_ref_line_is_ambiguous_and_so_absent() -> None:
    refs = hgit.parse_ls_remote(f"{SHA}\trefs/heads/feat\n{OTHER}\trefs/heads/feat\n")
    assert hgit.remote_ref_sha(refs, "feat") is None


def test_the_default_branch_comes_from_the_one_symref_line() -> None:
    assert hgit.default_branch(LS) == "main"
    assert hgit.default_branch(f"{SHA}\tHEAD\n") is None
    assert hgit.default_branch("") is None
    two = "ref: refs/heads/a\tHEAD\nref: refs/heads/b\tHEAD\n"
    assert hgit.default_branch(two) is None
    assert hgit.default_branch("ref: refs/tags/v1\tHEAD\n") is None
    assert hgit.default_branch("ref: refs/heads/a b\tHEAD\n") is None
    assert hgit.default_branch("ref: refs/heads/a\tOTHER\n") is None
    assert hgit.default_branch("ref: refs/heads/..\tHEAD\n") is None


def test_ls_remote_result_is_returned_unparsed_for_the_caller(world: World, checkout: Path) -> None:
    rec = Recorder(world.env, [result(""), result(LS)])
    out = hg_on(world, checkout, rec).ls_remote("/srv/r.git", patterns=["HEAD"], symref=True)
    assert out.stdout == LS


# ---- the module never builds a shell string or reads the process environment -------------------


def test_the_module_imports_no_process_api() -> None:
    source = Path(hgit.__file__).read_text()
    for banned in ("subprocess", "os.environ", "os.system", "shell=True", "getenv"):
        assert banned not in source


# ---- smoke runs against real git (the vector matrix is live-marked) ----------------------------


def test_smoke_add_diff_commit_and_push_against_real_git(world: World) -> None:
    co = make_checkout(world, "smoke")
    bare = make_bare(world)
    gw = Gateway(world.env, default_timeout=60.0)
    hg = HardenedGit(
        gw, checkout=co, home=world.home, git_bin=GIT, identity=("T", "t@example.test")
    )
    assert hg.check_version() >= (2, 34, 0)
    (co / "a.txt").write_text("one\ntwo\n")
    (co / "new.txt").write_text("n\n")
    plist = world.root / "paths"
    plist.write_bytes(b"a.txt\0new.txt\0")
    assert hg.run("add", [f"--pathspec-from-file={plist}", "--pathspec-file-nul"]).ok
    assert hg.run("diff", ["--cached", "--quiet"]).returncode == 1
    patch = hg.run("diff", ["--cached"]).stdout
    assert "+two" in patch and f"index {'0' * 40}" in patch
    names = hg.run("diff", ["--cached", "--name-status", "-z"]).stdout
    assert names == "M\0a.txt\0A\0new.txt\0"
    msg = world.root / "msg"
    msg.write_text("Subject\n\nbody\n")
    assert hg.run("commit", ["-F", str(msg)]).ok
    log = plain_git(world, ["log", "-1", "--format=%an <%ae>|%cn|%s"], cwd=co).stdout.strip()
    assert log == "T <t@example.test>|T|Subject"
    pushed = hg.push(str(bare), "feat/x")
    assert pushed.ok, pushed.stderr
    assert "refs/heads/feat/x" in pushed.stdout
    listing = hg.ls_remote(str(bare), patterns=["refs/heads/feat/x"])
    sha = plain_git(world, ["rev-parse", "HEAD"], cwd=co).stdout.strip()
    assert hgit.remote_ref_sha(hgit.parse_ls_remote(listing.stdout), "feat/x") == sha


def test_smoke_a_hostile_hooks_path_never_runs(world: World) -> None:
    co = make_checkout(world, "hook")
    sentinel = world.root / "ran"
    hooks = world.root / "hooks"
    hooks.mkdir()
    for name in ("pre-commit", "commit-msg", "post-commit", "prepare-commit-msg"):
        (hooks / name).write_text(f"#!/bin/sh\ntouch {sentinel}\n")
        (hooks / name).chmod(0o755)
    append_config(co, f"[core]\n\thooksPath = {hooks}\n")
    (co / "a.txt").write_text("changed\n")
    hg = HardenedGit(
        Gateway(world.env), checkout=co, home=world.home, git_bin=GIT, identity=("T", "t@e.test")
    )
    plist = world.root / "p"
    plist.write_bytes(b"a.txt\0")
    msg = world.root / "m"
    msg.write_text("x\n")
    assert hg.run("add", [f"--pathspec-from-file={plist}", "--pathspec-file-nul"]).ok
    assert hg.run("commit", ["-F", str(msg)]).ok
    assert not sentinel.exists()


def shallow_clone_with_new_commit(world: World) -> tuple[Path, Path]:
    """A depth-1, multi-branch clone of a bare remote, with one more local commit on ``main``."""
    source = make_checkout(world, "src", {"a.txt": "1\n"})
    for i in range(2, 4):
        (source / "a.txt").write_text(f"{i}\n")
        plain_git(world, ["commit", "-q", "-a", "-m", f"c{i}"], cwd=source)
    plain_git(world, ["branch", "other"], cwd=source)
    bare = make_bare(world)
    plain_git(world, ["push", "-q", str(bare), "main", "other"], cwd=source)
    shallow = world.root / "shallow"
    plain_git(
        world,
        ["clone", "-q", "--depth", "1", "--no-single-branch", f"file://{bare}", str(shallow)],
        cwd=world.root,
    )
    assert (shallow / ".git" / "shallow").exists()
    (shallow / "a.txt").write_text("new\n")
    plain_git(world, ["commit", "-q", "-a", "-m", "n"], cwd=shallow)
    return shallow, bare


def test_smoke_push_to_an_existing_branch_succeeds_from_a_shallow_clone(world: World) -> None:
    """Correction 2: the checkout's own shallow file lets a push to an existing branch work."""
    shallow, bare = shallow_clone_with_new_commit(world)
    hg = HardenedGit(Gateway(world.env), checkout=shallow, home=world.home, git_bin=GIT)
    ok = hg.push(str(bare), "main")
    assert ok.ok, ok.stderr


def test_smoke_the_dev_null_shallow_file_fails_that_push_on_this_git(world: World) -> None:
    """The control of correction 2: with ``GIT_SHALLOW_FILE=/dev/null`` the same push fails
    (reproduced on git 2.34.1, cited for 2.43). If this passes on a newer git the correction is
    no longer needed there, and this test says so."""
    shallow, bare = shallow_clone_with_new_commit(world)
    hg = HardenedGit(Gateway(world.env), checkout=shallow, home=world.home, git_bin=GIT)
    cmd = hg.plan_push(str(bare), "main", entries=[])
    broken = {**cmd.env, "GIT_SHALLOW_FILE": "/dev/null"}
    done = subprocess.run(
        cmd.argv, cwd=cmd.cwd, env=broken, capture_output=True, text=True, timeout=60,
        stdin=subprocess.DEVNULL, check=False,
    )  # fmt: skip
    assert done.returncode != 0, "the /dev/null shallow file no longer breaks this push"


def test_smoke_pathspecs_are_literal(world: World) -> None:
    """Correction 3: a glob-named file stages literally."""
    co = make_checkout(world, "glob")
    (co / "a*.py").write_text("x\n")
    (co / "ab.py").write_text("y\n")
    hg = HardenedGit(Gateway(world.env), checkout=co, home=world.home, git_bin=GIT)
    plist = world.root / "gl"
    plist.write_bytes(b"a*.py\0")
    assert hg.run("add", [f"--pathspec-from-file={plist}", "--pathspec-file-nul"]).ok
    staged = hg.run("diff", ["--cached", "--name-only", "-z"]).stdout
    assert staged == "a*.py\0"


def test_smoke_a_nul_byte_change_shows_in_the_stored_patch(world: World) -> None:
    """Correction 5: ``--text`` shows binary-looking content and a ``-diff`` attribute."""
    co = make_checkout(world, "nulrepo", {"b.dat": "x\n", ".gitattributes": "b.dat -diff\n"})
    (co / "b.dat").write_bytes(b"x\0y\n")
    hg = HardenedGit(Gateway(world.env), checkout=co, home=world.home, git_bin=GIT)
    plist = world.root / "bl"
    plist.write_bytes(b"b.dat\0")
    assert hg.run("add", [f"--pathspec-from-file={plist}", "--pathspec-file-nul"]).ok
    assert "Binary files" not in hg.run("diff", ["--cached"]).stdout
    numstat = hg.run("diff", ["--cached", "--numstat", "-z"]).stdout
    assert numstat.startswith("-\t-\t")  # the listing form still reports it as binary


# ---- round 1: positionals ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "rev", ["HEAD", "HEAD~1", "HEAD~12", "HEAD^", "HEAD^2", "a" * 40, "0123456789abcdef" * 4]
)
def test_the_accepted_revisions(hg: HardenedGit, rev: str) -> None:
    assert planned(hg, "rev-parse", ["--verify", rev]).argv[-1] == rev
    assert planned(hg, "diff", ["--cached", rev]).argv[-1] == rev
    planned(hg, "diff", [rev, "HEAD"])  # two revisions are fine


@pytest.mark.parametrize(
    "rev",
    ["/etc/passwd", "/abs/a", "HEAD:../../x", "HEAD:a.txt", "HEAD~", "HEAD~12345", "HEAD^^",
     "HEAD~1~1", "main", "refs/heads/main", "HEAD..main", "a..b", "HEAD@{1}", "@{u}", "@",
     "HEAD x", "HEAD\t", "HEAD\n", "a" * 39, "a" * 41, "A" * 40, "a" * 63, "g" * 40, "../x", "a/b",
     "head", "HEAD~-1", "--", "x:y"],
)  # fmt: skip
def test_other_revisions_are_refused(hg: HardenedGit, rev: str) -> None:
    with pytest.raises(HardenedGitError):
        planned(hg, "rev-parse", ["--verify", rev])
    with pytest.raises(HardenedGitError):
        planned(hg, "diff", ["--cached", rev])


def test_a_diff_of_two_host_files_is_refused(hg: HardenedGit) -> None:
    """``git diff /abs/a /abs/b`` is an implicit ``--no-index`` diff of two arbitrary files."""
    with pytest.raises(HardenedGitError, match="revision"):
        planned(hg, "diff", ["/abs/a", "/abs/b"])


def test_a_diff_takes_at_most_two_revisions(hg: HardenedGit) -> None:
    with pytest.raises(HardenedGitError, match="at most two"):
        planned(hg, "diff", ["HEAD", "HEAD~1", "HEAD~2"])


def test_add_takes_no_positionals(hg: HardenedGit) -> None:
    """A positional of ``add`` would skip ``path_problem``: paths come only as ``paths=``."""
    with pytest.raises(HardenedGitError, match="add takes paths only"):
        planned(hg, "add", ["a.txt"])
    with pytest.raises(HardenedGitError, match="add takes paths only"):
        planned(hg, "add", ["--dry-run", "../../etc/passwd"])


def test_commit_takes_no_positionals(hg: HardenedGit) -> None:
    with pytest.raises(HardenedGitError, match="no positional"):
        planned(hg, "commit", ["-F", "/tmp/m", "a.txt"])


def test_config_list_and_get_together_are_refused(hg: HardenedGit) -> None:
    with pytest.raises(HardenedGitError, match="exactly one"):
        planned(hg, "config", ["--list", "--get", "core.bare"])
    with pytest.raises(HardenedGitError, match="exactly one"):
        planned(hg, "config", ["--get-all", "-l"])


@pytest.mark.parametrize("key", ["core.bare", "remote.origin.url", "branch.main.remote", "a.b-c"])
def test_config_get_accepts_ordinary_keys(hg: HardenedGit, key: str) -> None:
    assert planned(hg, "config", ["--get", key]).argv[-1] == key
    assert planned(hg, "config", ["--get-all", key]).argv[-1] == key


@pytest.mark.parametrize(
    "key", ["core", ".bare", "core.", "core..x", "1a.b", "core.1", "core bare", "core.bare\n",
            "core.b\x00", "core.*", "-x.y", "core.bare=1", "core:bare", "core/bare.x", "a.b.c d"],
)  # fmt: skip
def test_config_get_refuses_other_keys(hg: HardenedGit, key: str) -> None:
    with pytest.raises(HardenedGitError):
        planned(hg, "config", ["--get", key])


def test_config_get_refuses_a_hostile_key_quickly(hg: HardenedGit) -> None:
    key = "A." + "-." * 5000 + "!"
    start = time.monotonic()
    with pytest.raises(HardenedGitError):
        planned(hg, "config", ["--get", key])
    assert time.monotonic() - start < 1.0


@pytest.mark.parametrize("sub", ["diff", "rev-parse", "commit", "add"])
def test_an_empty_argument_is_refused(hg: HardenedGit, sub: str) -> None:
    valid = {"commit": ["-F", "/tmp/m"], "add": ["--dry-run"], "diff": ["--cached"]}
    args = [*valid.get(sub, ["--git-dir"]), ""]
    with pytest.raises(HardenedGitError, match="empty"):
        planned(hg, sub, args)


def test_diff_filter_needs_an_attached_value(hg: HardenedGit) -> None:
    assert planned(hg, "diff", ["--cached", "--diff-filter=A"]).argv[-1] == "--diff-filter=A"
    with pytest.raises(HardenedGitError, match="needs a value"):
        planned(hg, "diff", ["--cached", "--diff-filter", "A"])


def test_an_option_given_twice_is_refused(hg: HardenedGit) -> None:
    with pytest.raises(HardenedGitError, match="twice"):
        planned(hg, "diff", ["--cached", "--cached"])
    with pytest.raises(HardenedGitError, match="twice"):
        planned(hg, "commit", ["-F", "/tmp/a", "--file=/tmp/b", "-F", "/tmp/c"])


# ---- round 1: add and the pathspec file --------------------------------------------------------


def test_pathspec_file_nul_is_injected_when_missing(hg: HardenedGit) -> None:
    argv = planned(hg, "add", ["--pathspec-from-file=/tmp/p"]).argv
    assert argv[-2:] == ["--pathspec-from-file=/tmp/p", "--pathspec-file-nul"]
    both = planned(hg, "add", ["--pathspec-file-nul", "--pathspec-from-file=/tmp/p"]).argv
    assert both.count("--pathspec-file-nul") == 1
    with pytest.raises(HardenedGitError, match="needs --pathspec-from-file"):
        planned(hg, "add", ["--pathspec-file-nul"])


def pathspec_run(world: World, checkout: Path, content: bytes, **kw: Any) -> tuple[Recorder, Any]:
    rec = Recorder(world.env, [result(""), result("")])
    hg = hg_on(world, checkout, rec, **kw)
    listing = world.root / "plist"
    listing.write_bytes(content)
    return rec, lambda: hg.run("add", [f"--pathspec-from-file={listing}"])


def test_a_good_pathspec_file_is_passed(world: World, checkout: Path) -> None:
    rec, go = pathspec_run(world, checkout, b"a.txt\0src/b.py\0")
    go()
    assert rec.calls[-1]["argv"][-2:][1] == "--pathspec-file-nul"


@pytest.mark.parametrize(
    "content",
    [b"/abs\0", b"../up\0", b"a/../b\0", b"a\0\0b\0", b"\0", b"-dash\0", b".git/config\0",
     b"sub/.git/x\0", b"a\nb\0", b"caf\xe9\0", b"a:b\0", b"a\\b\0"],
)  # fmt: skip
def test_every_pathspec_file_entry_must_pass_the_path_rules(
    world: World, checkout: Path, content: bytes
) -> None:
    rec, go = pathspec_run(world, checkout, content)
    with pytest.raises(HardenedGitError):
        go()
    assert rec.calls == []  # refused before any git process


def test_a_pathspec_file_without_a_final_nul_is_read(world: World, checkout: Path) -> None:
    rec, go = pathspec_run(world, checkout, b"a.txt\0b.txt")
    go()
    assert len(rec.calls) == 2


def test_a_pathspec_file_with_too_many_entries_is_refused(world: World, checkout: Path) -> None:
    content = b"".join(b"f%d\0" % i for i in range(hgit.MAX_PATHS + 1))
    rec, go = pathspec_run(world, checkout, content)
    with pytest.raises(HardenedGitError, match="more than"):
        go()
    assert rec.calls == []


def test_a_huge_pathspec_file_is_refused_without_reading_it_all(
    world: World, checkout: Path
) -> None:
    rec, go = pathspec_run(world, checkout, b"a" * (hgit.MAX_PATHS * 5000))
    with pytest.raises(HardenedGitError):
        go()
    assert rec.calls == []


# ---- round 1: file values (-F, --file, --pathspec-from-file) -----------------------------------


def file_hg(world: World, checkout: Path) -> tuple[HardenedGit, Recorder]:
    rec = Recorder(world.env, [result(""), result("")])
    return hg_on(world, checkout, rec, identity=("T", "t@e.test")), rec


def test_a_regular_file_of_the_current_user_is_accepted(world: World, checkout: Path) -> None:
    hg, rec = file_hg(world, checkout)
    msg = world.root / "msg"
    msg.write_text("hello\n")
    hg.run("commit", ["-F", str(msg)])
    assert len(rec.calls) == 2


def test_a_symlinked_message_file_is_refused(world: World, checkout: Path) -> None:
    hg, rec = file_hg(world, checkout)
    secret = world.root / "secret"
    secret.write_text("private\n")
    link = world.root / "link"
    link.symlink_to(secret)
    with pytest.raises(HardenedGitError, match="symlink"):
        hg.run("commit", ["-F", str(link)])
    with pytest.raises(HardenedGitError, match="symlink"):
        hg.run("commit", [f"--file={link}"])
    assert rec.calls == []


@pytest.mark.parametrize("kind", ["directory", "fifo", "missing"])
def test_a_message_file_must_be_a_regular_file(world: World, checkout: Path, kind: str) -> None:
    hg, rec = file_hg(world, checkout)
    target = world.root / "thing"
    if kind == "directory":
        target.mkdir()
    elif kind == "fifo":
        os.mkfifo(target)
    with pytest.raises(HardenedGitError):
        hg.run("commit", ["-F", str(target)])
    assert rec.calls == []


def test_a_message_file_inside_the_checkouts_git_dir_is_refused(
    world: World, checkout: Path
) -> None:
    hg, rec = file_hg(world, checkout)
    for inside in (checkout / ".git" / "config", checkout / ".git" / "HEAD"):
        with pytest.raises(HardenedGitError, match=r"\.git"):
            hg.run("commit", ["-F", str(inside)])
    # a path that reaches the same file by walking out and back in is the same file
    sneaky = f"{checkout}/a.txt/../.git/config"
    with pytest.raises(HardenedGitError):
        hg.run("commit", ["-F", sneaky])
    assert rec.calls == []


def test_a_file_of_another_owner_is_refused(world: World, checkout: Path) -> None:
    hg, _ = file_hg(world, checkout)
    msg = world.root / "msg"
    msg.write_text("x\n")
    hg._check_input_file("-F", str(msg))  # the real owner passes
    with pytest.raises(HardenedGitError, match="owned"):
        hg._check_input_file("-F", str(msg), uid=os.geteuid() + 1)


# ---- round 1: the checkout is checked again before every call ----------------------------------


def swap_git_dir_for_symlink(world: World, checkout: Path) -> None:
    (checkout / ".git").rename(world.root / "real-git")
    (checkout / ".git").symlink_to(world.root / "real-git")


@pytest.mark.parametrize("how", ["symlink", "commondir", "pointer"])
@pytest.mark.parametrize("call", ["run", "ls_remote", "push"])
def test_a_checkout_changed_after_construction_is_refused(
    world: World, checkout: Path, how: str, call: str
) -> None:
    rec = Recorder(world.env)
    hg = hg_on(world, checkout, rec)
    if how == "symlink":
        swap_git_dir_for_symlink(world, checkout)
    elif how == "commondir":
        (checkout / ".git" / "commondir").write_text("../elsewhere\n")
    else:
        (checkout / ".git").rename(world.root / "real-git")
        (checkout / ".git").write_text(f"gitdir: {world.root}/real-git\n")
    with pytest.raises(HardenedGitError):
        if call == "run":
            hg.run("rev-parse", ["--git-dir"])
        elif call == "ls_remote":
            hg.ls_remote("/srv/r.git")
        else:
            hg.push("/srv/r.git", "feat")
    assert rec.calls == []  # not even the config listing ran


# ---- round 1: hook.* keys, identity, ref and URL details ---------------------------------------


@pytest.mark.parametrize("key", ["hook.x.command", "HOOK.pre-commit.event", "hook.a.b.command"])
def test_a_hook_key_in_the_config_fails_every_call_closed(
    world: World, checkout: Path, key: str
) -> None:
    rec = Recorder(world.env, [result(f"{key}\nsomething\0")])
    with pytest.raises(HardenedGitError, match="hook"):
        hg_on(world, checkout, rec).run("rev-parse", ["--git-dir"])
    assert len(rec.calls) == 1
    rec = Recorder(world.env, [result(f"{key}\nsomething\0")])
    with pytest.raises(HardenedGitError, match="hook"):
        hg_on(world, checkout, rec).ls_remote("/srv/r.git")


def test_a_planted_hook_section_is_refused_against_real_git(world: World) -> None:
    co = make_checkout(world, "hookcfg")
    append_config(co, '[hook "x"]\n\tcommand = touch /nonexistent/never\n')
    hg = HardenedGit(Gateway(world.env), checkout=co, home=world.home, git_bin=GIT)
    with pytest.raises(HardenedGitError, match="hook"):
        hg.run("rev-parse", ["--git-dir"])


def test_commit_without_an_identity_is_refused(world: World, checkout: Path) -> None:
    hg = HardenedGit(Gateway(world.env), checkout=checkout, home=world.home, git_bin=GIT)
    with pytest.raises(HardenedGitError, match="identity"):
        planned(hg, "commit", ["-F", "/tmp/m"])


@pytest.mark.parametrize("bad", ["a\tb", "a\x1bb", "a\x7fb", "a\rb", "a\x00b", "a\x0bb"])
def test_identity_with_control_characters_is_refused(
    world: World, checkout: Path, bad: str
) -> None:
    for identity in ((bad, "a@b"), ("a", bad)):
        with pytest.raises(HardenedGitError):
            HardenedGit(
                Gateway(world.env), checkout=checkout, home=world.home, git_bin=GIT,
                identity=identity,
            )  # fmt: skip


def test_the_paths_have_a_total_byte_cap(hg: HardenedGit) -> None:
    long = "/".join(["x" * 200] * 15)
    paths = [f"{i}{long}" for i in range(hgit.MAX_PATH_TOTAL_BYTES // len(long) + 2)]
    assert len(paths) < hgit.MAX_PATHS
    with pytest.raises(HardenedGitError, match="in all"):
        planned(hg, "diff", ["--cached"], paths)
    planned(hg, "diff", ["--cached"], paths[:5])


def test_branch_ref_with_a_non_text_name_is_a_hardened_git_error() -> None:
    for bad in (None, 5, b"x", ["a"]):
        with pytest.raises(HardenedGitError):
            hgit.branch_ref(bad)  # type: ignore[arg-type]
        assert not hgit.valid_branch_name(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "url",
    ["https://h.example.test:65536/r", "https://h.example.test:0/r", "https://h.example.test:99999/r",
     "ssh://git@h.example.test:65536/r", "ssh://git@h.example.test:0/r",
     "git@-opt:path", "git@host:-opt", "git@host:a://b", "git@host://x", "git@host:path\n"],
)  # fmt: skip
def test_more_urls_are_refused(url: str) -> None:
    with pytest.raises(HardenedGitError):
        hgit.url_scheme(url)


@pytest.mark.parametrize(
    "url", ["https://h.example.test:65535/r", "https://h.example.test:1/r",
            "ssh://git@h.example.test:65535/r"]
)  # fmt: skip
def test_the_edge_ports_are_accepted(url: str) -> None:
    assert hgit.url_scheme(url) in ("https", "ssh")


def test_a_pattern_over_the_ref_byte_cap_is_refused(hg: HardenedGit) -> None:
    long = "refs/heads/" + "a" * hgit.MAX_REF_BYTES
    with pytest.raises(HardenedGitError):
        hg.plan_ls_remote("https://h.example.test/r", patterns=[long], entries=[])
    exact = "refs/heads/" + "a" * (hgit.MAX_REF_BYTES - len("refs/heads/"))
    assert hg.plan_ls_remote("https://h.example.test/r", patterns=[exact], entries=[]).argv


@pytest.mark.parametrize("bad", [True, False, "5", 1.5, 0])
def test_max_output_must_be_a_real_integer(world: World, checkout: Path, bad: Any) -> None:
    with pytest.raises(HardenedGitError):
        hg_on(world, checkout, Recorder(world.env)).run("rev-parse", ["--git-dir"], max_output=bad)


def test_a_repo_entry_with_our_key_and_another_value_is_kept(world: World, checkout: Path) -> None:
    """Only an entry equal in key AND value to one of our overrides is dropped from the listing."""
    listing = "core.pager\nless\0core.pager\ncat\0"  # the repo's value, then our override
    rec = Recorder(world.env, [result(listing)])
    hg = hg_on(world, checkout, rec)
    entries = hg._list_config()
    assert ("core.pager", "less") in entries
    assert ("core.pager", "cat") not in entries
    problem = hgit.network_config_problem(entries)
    assert problem is not None and "core.pager" in problem


# ---- round 1: check_ref_format and GitCommand --------------------------------------------------


def test_check_ref_format_reports_git_s_answer(world: World, checkout: Path) -> None:
    rec = Recorder(world.env, [result("", 1), result("", 0)])
    hg = hg_on(world, checkout, rec)
    assert hg.check_ref_format("feat") is False
    assert hg.check_ref_format("feat") is True
    assert rec.calls[0]["argv"] == [GIT, "check-ref-format", "refs/heads/feat"]
    for name in ("a..b", "-x", ""):
        with pytest.raises(HardenedGitError):
            hg.check_ref_format(name)
    assert len(rec.calls) == 2  # a name the module refuses never reaches git


def test_the_token_is_not_in_the_repr_of_a_command(hg: HardenedGit) -> None:
    cmd = hg.plan_push("https://h.example.test/r", "feat", entries=[], auth_header=HEADER)
    assert "s3cr3t" in cmd.env["GIT_CONFIG_VALUE_0"]
    assert "s3cr3t" not in repr(cmd) and "s3cr3t" not in str(cmd)
    assert "GIT_CONFIG" not in repr(cmd)


def test_the_file_modes_of_the_helper_files_are_not_read_as_permission(tmp_path: Path) -> None:
    """Sanity of the helper used above: a regular file by lstat is S_ISREG."""
    f = tmp_path / "f"
    f.write_text("x")
    assert stat.S_ISREG(os.lstat(f).st_mode)


def test_rev_parse_short_is_refused(hg: HardenedGit) -> None:
    """``core.abbrev=40`` makes ``--short`` return the full id, so the option is not offered."""
    with pytest.raises(HardenedGitError):
        planned(hg, "rev-parse", ["--short", "--verify", "HEAD"])
