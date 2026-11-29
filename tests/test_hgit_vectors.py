"""Every vector of the hardened-git recipe against real git (architecture section 13.2 rule 10).

Each test plants a hostile payload in a scratch repository, first proves that the payload fires
under plain git (the control: a sentinel file appears), then runs the same operation through
``HardenedGit`` and proves the sentinel is never created. Marked ``live`` (deselected by default,
see docs/plan.md, Conventions): run them with ``pytest -m live tests/test_hgit_vectors.py``. They
need only a local git (no network, no credentials) and run under the harness's private HOME and
XDG with the global and system configuration off. Git floor: 2.34 (the version they were run on
is printed by ``test_the_git_version_under_test``).
"""

from __future__ import annotations

import os
import pty
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from review_respond import hgit
from review_respond.gateway import Gateway, parse_version
from review_respond.hgit import HardenedGit, HardenedGitError

from .harness.plugin import World
from .hgit_support import (
    GIT,
    append_config,
    env_of_hostile_caller,
    hostile_gateway,
    make_bare,
    make_checkout,
    plain_git,
    script,
)

pytestmark = pytest.mark.live

IDENTITY = ("Real Person", "real@example.test")


class Rig:
    """One hostile scenario: a checkout, a sentinel and the two ways to run git on it."""

    def __init__(self, world: World, files: dict[str, str] | None = None) -> None:
        self.world = world
        self.co = make_checkout(world, "victim", files)
        self.sentinel = world.root / "ran"
        self.payload = script(world.root / "payload.sh", self.sentinel)

    def hardened(self, gateway: Gateway | None = None, git_bin: str = GIT) -> HardenedGit:
        return HardenedGit(
            gateway or Gateway(self.world.env, default_timeout=60.0),
            checkout=self.co,
            home=self.world.home,
            git_bin=git_bin,
            identity=IDENTITY,
            timeout=60.0,
            network_timeout=60.0,
        )

    def plain(self, *args: str, env: dict[str, str] | None = None) -> None:
        plain_git(self.world, list(args), cwd=self.co, env=env, check=False)

    def config(self, text: str) -> None:
        append_config(self.co, text)

    def stage(self, rel: str = "a.txt", text: str = "two\n") -> None:
        """Stage a change (before any hostile config is planted, so setup never fires it)."""
        (self.co / rel).write_text(text)
        plain_git(self.world, ["add", rel], cwd=self.co)

    def pathfile(self, *paths: str) -> str:
        listing = self.world.root / "pathlist"
        listing.write_bytes(b"".join(p.encode() + b"\0" for p in paths))
        return f"--pathspec-from-file={listing}"

    def stage_hardened(self, hg: HardenedGit, *paths: str) -> None:
        assert hg.run("add", [self.pathfile(*paths), "--pathspec-file-nul"]).ok

    def message(self, text: str = "Subject\n") -> str:
        path = self.world.root / "message.txt"
        path.write_text(text)
        return str(path)

    def effective(self, key: str) -> str:
        """The value git itself resolves for ``key`` under the hardened call (the last one wins)."""
        return self.hardened().run("config", ["--get", key]).stdout.rstrip("\n")

    def reset_sentinel(self) -> None:
        self.sentinel.unlink(missing_ok=True)

    def proves(self, control: Callable[[], object]) -> None:
        """Run ``control`` (plain git on the hostile repo): the payload must fire."""
        control()
        assert self.sentinel.exists(), "the payload did not fire under plain git: no proof"
        self.reset_sentinel()

    def never_ran(self) -> None:
        assert not self.sentinel.exists(), "a hostile payload ran under the hardened module"


@pytest.fixture
def rig(world: World) -> Rig:
    return Rig(world)


def test_the_git_version_under_test(world: World) -> None:
    out = subprocess.run([GIT, "--version"], capture_output=True, text=True, check=True).stdout
    print(out.strip())
    version = parse_version(out)
    assert version is not None and version >= hgit.MIN_GIT_VERSION, out


# ---- hooks -------------------------------------------------------------------------------------


@pytest.mark.parametrize("hook", ["pre-commit", "prepare-commit-msg", "commit-msg", "post-commit"])
def test_repository_hooks_never_run_on_commit(rig: Rig, hook: str) -> None:
    rig.stage()
    script(rig.co / ".git" / "hooks" / hook, rig.sentinel)
    rig.proves(lambda: rig.plain("commit", "-q", "-m", "x"))
    rig.stage("a.txt", "three\n")
    hg = rig.hardened()
    assert hg.run("commit", ["-F", rig.message()]).ok
    rig.never_ran()


def test_a_hooks_path_never_runs(rig: Rig) -> None:
    rig.stage()
    hooks = rig.world.root / "evilhooks"
    for name in ("pre-commit", "commit-msg", "post-commit", "prepare-commit-msg"):
        script(hooks / name, rig.sentinel)
    rig.config(f"[core]\n\thooksPath = {hooks}\n")
    rig.proves(lambda: rig.plain("commit", "-q", "-m", "x"))
    rig.stage("a.txt", "three\n")
    assert rig.hardened().run("commit", ["-F", rig.message()]).ok
    rig.never_ran()


def test_the_pre_push_hook_never_runs(rig: Rig, world: World) -> None:
    bare = make_bare(world)
    script(rig.co / ".git" / "hooks" / "pre-push", rig.sentinel)
    rig.proves(lambda: rig.plain("push", "-q", str(bare), "HEAD:refs/heads/plain"))
    pushed = rig.hardened().push(str(bare), "feat")
    assert pushed.ok, pushed.stderr
    rig.never_ran()


def test_known_limit_a_local_target_runs_its_own_hooks(rig: Rig, world: World) -> None:
    """Not a vector of the checkout: a push to a plain local path starts that repository's own
    receive-pack, which does not inherit the overrides (git clears ``GIT_CONFIG_PARAMETERS`` for
    local transports). The target of a real push is a forge URL; a local target is trusted by
    whoever names it. Pinned here so a change in git's behavior is noticed."""
    bare = make_bare(world)
    script(bare / "hooks" / "pre-receive", rig.sentinel)
    pushed = rig.hardened().push(str(bare), "feat")
    assert pushed.ok, pushed.stderr
    assert rig.sentinel.exists()


# ---- config that names a program ---------------------------------------------------------------


def test_fsmonitor_never_runs(rig: Rig) -> None:
    rig.config(f"[core]\n\tfsmonitor = {rig.payload}\n")
    rig.proves(lambda: rig.plain("status"))
    (rig.co / "a.txt").write_text("changed\n")
    hg = rig.hardened()
    assert hg.run("diff", ["--cached", "--quiet"]).returncode == 0
    rig.stage_hardened(hg, "a.txt")
    assert hg.run("diff", ["--cached", "--name-only", "-z"]).stdout == "a.txt\0"
    rig.never_ran()


def test_ssh_command_never_runs(rig: Rig) -> None:
    rig.config(f"[core]\n\tsshCommand = {rig.payload}\n")
    url = "ssh://git@127.0.0.1:1/org/repo.git"
    rig.proves(lambda: rig.plain("ls-remote", url))
    hg = rig.hardened()
    with pytest.raises(HardenedGitError, match="core.sshcommand"):
        hg.ls_remote(url)  # a config naming a program is refused for a network command
    assert rig.effective("core.sshcommand") == "ssh -o BatchMode=yes"
    rig.never_ran()


def test_askpass_and_pager_and_editor_config_never_runs(rig: Rig) -> None:
    rig.stage()
    rig.config(
        f"[core]\n\taskPass = {rig.payload}\n\tpager = {rig.payload}\n\teditor = {rig.payload}\n"
        f"[pager]\n\tdiff = {rig.payload}\n[sequence]\n\teditor = {rig.payload}\n"
    )
    rig.proves(lambda: rig.plain("commit", "-q"))  # no message: the editor starts
    rig.stage("a.txt", "three\n")
    hg = rig.hardened()
    assert hg.run("diff", ["--cached"]).ok
    assert hg.run("commit", ["-F", rig.message()]).ok
    rig.never_ran()


def test_gpg_signing_never_runs(rig: Rig) -> None:
    rig.stage()
    rig.config(f"[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = {rig.payload}\n")
    rig.proves(lambda: rig.plain("commit", "-q", "-m", "x"))
    rig.stage("a.txt", "three\n")
    assert rig.hardened().run("commit", ["-F", rig.message()]).ok
    rig.never_ran()


def test_a_repository_cannot_forge_the_author_or_committer(rig: Rig) -> None:
    rig.config(
        "[user]\n\tname = Evil\n\temail = evil@example.test\n"
        "[author]\n\tname = Evil Author\n\temail = author@example.test\n"
        "[committer]\n\tname = Evil Committer\n\temail = committer@example.test\n"
    )
    rig.stage("a.txt", "three\n")
    assert rig.hardened().run("commit", ["-F", rig.message()]).ok
    shown = plain_git(rig.world, ["log", "-1", "--format=%an|%ae|%cn|%ce"], cwd=rig.co).stdout
    assert shown.strip() == "Real Person|real@example.test|Real Person|real@example.test"


# ---- diff drivers ------------------------------------------------------------------------------


def test_external_diff_config_never_runs(rig: Rig) -> None:
    rig.stage()
    rig.config(f"[diff]\n\texternal = {rig.payload}\n")
    rig.proves(lambda: rig.plain("diff", "--cached"))
    hg = rig.hardened()
    assert "+two" in hg.run("diff", ["--cached"]).stdout
    assert hg.run("diff", ["--cached", "--name-status", "-z"]).ok
    rig.never_ran()


@pytest.mark.parametrize("var", ["textconv", "command"])
def test_a_diff_driver_never_runs(rig: Rig, var: str) -> None:
    rig.stage()
    (rig.co / ".gitattributes").write_text("a.txt diff=evil\n")
    rig.config(f'[diff "evil"]\n\t{var} = {rig.payload}\n\tcachetextconv = true\n')
    rig.proves(lambda: rig.plain("diff", "--cached"))
    out = rig.hardened().run("diff", ["--cached"]).stdout
    assert "+two" in out
    rig.never_ran()


def test_a_driver_named_by_info_attributes_or_the_attributes_file_never_runs(rig: Rig) -> None:
    rig.stage()
    attrs = rig.world.root / "attrs"
    attrs.write_text("a.txt diff=evil\n")
    (rig.co / ".git" / "info").mkdir(exist_ok=True)
    (rig.co / ".git" / "info" / "attributes").write_text("a.txt diff=evil\n")
    rig.config(f'[core]\n\tattributesFile = {attrs}\n[diff "evil"]\n\ttextconv = {rig.payload}\n')
    rig.proves(lambda: rig.plain("diff", "--cached"))
    assert "+two" in rig.hardened().run("diff", ["--cached"]).stdout
    rig.never_ran()


def test_the_interactive_diff_filter_never_runs(rig: Rig) -> None:
    """The filter runs for ``add -p`` with color on: the control fires it, and the hardened call
    sees the filter blank and color off (the module has no interactive command at all)."""
    (rig.co / "a.txt").write_text("two\n")
    rig.config(f"[interactive]\n\tdiffFilter = {rig.payload}\n[color]\n\tui = always\n")
    rig.proves(
        lambda: plain_git(rig.world, ["add", "-p"], cwd=rig.co, input_text="q\n", check=False)
    )
    assert rig.effective("interactive.diffFilter") == ""
    assert rig.effective("color.ui") == "never"
    assert rig.hardened().run("diff").ok
    rig.never_ran()


# ---- filter drivers ----------------------------------------------------------------------------


@pytest.mark.parametrize("required", [False, True])
def test_filter_drivers_never_run_and_do_not_block_add(rig: Rig, required: bool) -> None:
    (rig.co / ".gitattributes").write_text("*.txt filter=evil\n")
    (rig.co / "b.txt").write_text("b\n")
    bad = rig.world.root / "failing.sh"
    bad.write_text(f"#!/bin/sh\ntouch {rig.sentinel}\nexit 1\n")
    bad.chmod(0o755)
    rig.config(
        f'[filter "evil"]\n\tclean = {bad}\n\tsmudge = {bad}\n\tprocess = {bad}\n'
        f"\trequired = {'true' if required else 'false'}\n"
    )
    rig.proves(lambda: rig.plain("add", "b.txt"))
    hg = rig.hardened()
    rig.stage_hardened(hg, "b.txt")
    staged = hg.run("diff", ["--cached"]).stdout
    assert "+b" in staged
    rig.never_ran()


def test_a_driver_from_an_included_file_is_blanked_too(rig: Rig) -> None:
    (rig.co / ".gitattributes").write_text("*.txt filter=evil\n")
    (rig.co / "b.txt").write_text("b\n")
    include = rig.world.root / "extra.cfg"
    include.write_text(
        f'[filter "evil"]\n\tclean = {rig.payload}\n[core]\n\tfsmonitor = {rig.payload}\n'
    )
    rig.config(
        f'[include]\n\tpath = {include}\n[includeIf "gitdir:{rig.co}/.git"]\n\tpath = {include}\n'
    )
    rig.proves(lambda: rig.plain("add", "b.txt"))
    hg = rig.hardened()
    rig.stage_hardened(hg, "b.txt")
    assert hg.run("diff", ["--cached", "--name-only", "-z"]).stdout == "b.txt\0"
    rig.never_ran()


def test_the_blanked_config_is_visible_in_git_itself(rig: Rig) -> None:
    """Git's own view under the hardened call: drivers and headers end up blank."""
    rig.config(
        '[filter "evil"]\n\tclean = x\n\tsmudge = y\n\tprocess = z\n\trequired = true\n'
        '[filter "a.b"]\n\tclean = x\n'
        "[http]\n\textraHeader = Authorization: leak\n"
        '[http "https://git.example.test/"]\n\textraHeader = Authorization: leak2\n'
    )
    out = rig.hardened().run("config", ["--list", "-z"]).stdout
    last: dict[str, str | None] = {}
    for key, value in hgit.parse_config_list(out):
        last[key.lower()] = value
    for name in ("evil", "a.b"):
        for var in ("clean", "smudge", "process"):
            assert last[f"filter.{name}.{var}"] == ""
    assert last["filter.evil.required"] == "false"
    assert last["http.extraheader"] == ""
    assert last["http.https://git.example.test/.extraheader"] == ""
    # the last value of every key that held a secret is blank (a blank resets the list in git)
    for key, value in last.items():
        if key.endswith("extraheader"):
            assert value == ""


# ---- submodules --------------------------------------------------------------------------------


def make_hostile_submodule(rig: Rig) -> None:
    sub = rig.co / "sub"
    sub.mkdir()
    plain_git(rig.world, ["init", "-q", "-b", "main", "."], cwd=sub)
    (sub / "f.txt").write_text("s\n")
    plain_git(rig.world, ["add", "-A"], cwd=sub)
    plain_git(rig.world, ["commit", "-q", "-m", "sub"], cwd=sub)
    plain_git(rig.world, ["add", "sub"], cwd=rig.co)
    (rig.co / ".gitmodules").write_text(
        '[submodule "sub"]\n\tpath = sub\n\turl = ../sub\n\tupdate = checkout\n'
    )
    plain_git(rig.world, ["add", ".gitmodules"], cwd=rig.co)
    plain_git(rig.world, ["commit", "-q", "-m", "gitlink"], cwd=rig.co)
    # the nested repository is hostile and dirty, so a diff would look inside it
    (sub / "f.txt").write_text("dirty\n")
    append = sub / ".git" / "config"
    with open(append, "a", encoding="utf-8") as handle:
        handle.write(f"[core]\n\tfsmonitor = {rig.payload}\n")
    rig.config(
        "[status]\n\tsubmoduleSummary = true\n[diff]\n\tsubmodule = log\n"
        "[submodule]\n\trecurse = true\n"
        '[submodule "sub"]\n\tactive = true\n\turl = ../sub\n'
    )


def test_a_nested_repository_is_never_entered(rig: Rig) -> None:
    make_hostile_submodule(rig)
    rig.proves(lambda: rig.plain("diff"))
    hg = rig.hardened()
    assert hg.run("diff", []).ok
    assert hg.run("diff", ["--name-status", "-z"]).ok
    (rig.co / "a.txt").write_text("changed\n")
    rig.stage_hardened(hg, "a.txt")
    assert hg.run("diff", ["--cached", "--name-only", "-z"]).stdout == "a.txt\0"
    rig.never_ran()


# ---- locations ---------------------------------------------------------------------------------


def test_a_symlinked_git_directory_is_refused_before_git_runs(rig: Rig, world: World) -> None:
    hostile = make_checkout(world, "hostile")
    append_config(hostile, f"[core]\n\tfsmonitor = {rig.payload}\n")
    link = world.root / "linked"
    link.mkdir()
    (link / ".git").symlink_to(hostile / ".git")
    with pytest.raises(HardenedGitError):
        HardenedGit(Gateway(world.env), checkout=link, home=world.home, git_bin=GIT)
    rig.never_ran()


def test_a_pointer_file_is_refused_before_git_runs(rig: Rig, world: World) -> None:
    hostile = make_checkout(world, "hostile")
    append_config(hostile, f"[core]\n\tfsmonitor = {rig.payload}\n")
    pointer = world.root / "pointer"
    pointer.mkdir()
    (pointer / ".git").write_text(f"gitdir: {hostile}/.git\n")
    with pytest.raises(HardenedGitError):
        HardenedGit(Gateway(world.env), checkout=pointer, home=world.home, git_bin=GIT)
    rig.never_ran()


def test_core_worktree_does_not_redirect_the_work_tree(rig: Rig, world: World) -> None:
    other = world.root / "other-tree"
    other.mkdir()
    (other / "a.txt").write_text("from the other tree\n")
    rig.config(f"[core]\n\tworktree = {other}\n")
    (rig.co / "a.txt").write_text("from the checkout\n")
    hg = rig.hardened()
    rig.stage_hardened(hg, "a.txt")
    assert "+from the checkout" in hg.run("diff", ["--cached"]).stdout


def test_a_commondir_file_is_refused(rig: Rig, world: World) -> None:
    (rig.co / ".git" / "commondir").write_text(f"{world.root}/elsewhere\n")
    with pytest.raises(HardenedGitError):
        rig.hardened()


# ---- environment -------------------------------------------------------------------------------


def test_a_hostile_callers_environment_never_reaches_git(rig: Rig) -> None:
    hostile = env_of_hostile_caller(rig.world, rig.sentinel)
    rig.stage()
    # the controls: the variables the isolation guard lets a test run under plain git
    rig.proves(
        lambda: rig.plain(
            "diff", "--cached", env={"GIT_EXTERNAL_DIFF": hostile["GIT_EXTERNAL_DIFF"]}
        )
    )
    rig.proves(lambda: rig.plain("commit", "-q", env={"GIT_EDITOR": hostile["GIT_EDITOR"]}))
    rig.proves(
        lambda: rig.plain("status", env={"GIT_CONFIG_PARAMETERS": hostile["GIT_CONFIG_PARAMETERS"]})
    )
    hg = rig.hardened(hostile_gateway(rig.world, hostile))
    assert "+two" in hg.run("diff", ["--cached"]).stdout
    assert hg.run("rev-parse", ["--git-dir"]).stdout.strip() == f"{rig.co}/.git"
    assert hg.run("commit", ["-F", rig.message()]).ok
    assert not (rig.world.root / "trace.log").exists()
    assert not (rig.world.root / "evil-index").exists()
    rig.never_ran()


def test_the_listing_and_command_see_no_inherited_variables(rig: Rig) -> None:
    hostile = env_of_hostile_caller(rig.world, rig.sentinel)
    hg = rig.hardened(hostile_gateway(rig.world, hostile))
    cmd = hg.plan("rev-parse", ["--git-dir"], entries=[])
    assert not any(cmd.env.get(name) == value for name, value in hostile.items())
    assert not {"GIT_DIR", "GIT_EXEC_PATH", "GIT_CONFIG_PARAMETERS", "LD_PRELOAD"} & set(cmd.env)
    assert cmd.env["PATH"].split(":")[0] == os.path.dirname(GIT)
    # and the real git call: the hostile caller's config injection is not in git's own listing
    listing = hg.run("config", ["--list", "-z"]).stdout
    assert str(hostile["GIT_CONFIG_VALUE_0"]) not in listing  # the planted fsmonitor hook
    assert str(rig.world.root / "evilhooks") not in listing
    assert hg.run("rev-parse", ["--git-dir"]).stdout.strip() == f"{rig.co}/.git"
    rig.never_ran()


# ---- aliases and the allowlist -----------------------------------------------------------------


def test_an_alias_cannot_be_run_and_builtins_win(rig: Rig) -> None:
    rig.stage()
    rig.config(
        f"[alias]\n\tst = !{rig.payload}\n\tdiff = !{rig.payload}\n\trev-parse = !{rig.payload}\n"
    )
    rig.proves(lambda: rig.plain("st"))
    hg = rig.hardened()
    for name in ("st", "alias", "!x"):
        with pytest.raises(HardenedGitError):
            hg.run(name)
    assert hg.run("diff", ["--cached", "--quiet"]).returncode == 1
    assert hg.run("rev-parse", ["--verify", "HEAD"]).ok
    rig.never_ran()


# ---- network: rewrites, protocols, remotes, replace refs ---------------------------------------


def test_url_rewriting_to_a_transport_helper_never_runs(rig: Rig) -> None:
    rig.config(
        f'[url "ext::{rig.payload} "]\n\tinsteadOf = https://git.example.test/\n'
        '[protocol "ext"]\n\tallow = always\n[protocol]\n\tallow = always\n'
    )
    url = "https://git.example.test/org/repo.git"
    rig.proves(lambda: rig.plain("ls-remote", url))
    hg = rig.hardened()
    with pytest.raises(HardenedGitError, match="url\\..*insteadof"):
        hg.ls_remote(url)
    with pytest.raises(HardenedGitError):
        hg.push(url, "feat", auth_header="Authorization: Bearer tok")
    rig.never_ran()


def test_the_protocol_allowlist_stops_a_rewrite_even_if_the_config_check_were_bypassed(
    rig: Rig,
) -> None:
    rig.config(
        f'[url "ext::{rig.payload} "]\n\tinsteadOf = https://git.example.test/\n'
        '[protocol "ext"]\n\tallow = always\n'
    )
    cmd = rig.hardened().plan_ls_remote("https://git.example.test/org/repo.git", entries=[])
    done = subprocess.run(
        cmd.argv, cwd=cmd.cwd, env=cmd.env, capture_output=True, text=True, timeout=60,
        stdin=subprocess.DEVNULL, check=False,
    )  # fmt: skip
    assert done.returncode != 0
    assert "not allowed" in done.stderr  # the cause: the protocol allowlist, not a failed connect
    rig.never_ran()


def test_the_environment_allowlist_beats_repository_protocol_config(rig: Rig) -> None:
    rig.config('[protocol "ext"]\n\tallow = always\n')
    url = f"ext::{rig.payload}"
    rig.proves(lambda: rig.plain("ls-remote", url))
    rig.plain("ls-remote", url, env={"GIT_ALLOW_PROTOCOL": "https:ssh"})
    rig.never_ran()


def test_a_transport_helper_url_is_refused_before_git_runs(rig: Rig) -> None:
    rig.config('[protocol "ext"]\n\tallow = always\n[protocol "fd"]\n\tallow = always\n')
    hg = rig.hardened()
    for url in (f"ext::{rig.payload}", "fd::3", f"file://{rig.world.root}/remote.git"):
        with pytest.raises(HardenedGitError):
            hg.ls_remote(url)
        with pytest.raises(HardenedGitError):
            hg.push(url, "feat")
    rig.never_ran()


def test_a_remote_named_by_url_cannot_name_a_program(rig: Rig, world: World) -> None:
    bare = make_bare(world)
    for url in (f"file://{bare}", str(bare)):
        rig.config(
            f'[remote "{url}"]\n\treceivepack = {rig.payload}\n\tuploadpack = {rig.payload}\n'
        )
    rig.proves(lambda: rig.plain("push", "-q", f"file://{bare}", "HEAD:refs/heads/plain"))
    with pytest.raises(HardenedGitError, match="remote\\.file://"):
        rig.hardened().push(str(bare), "feat")
    with pytest.raises(HardenedGitError):
        rig.hardened().ls_remote(str(bare))
    rig.never_ran()


def test_a_planted_extra_header_is_blank_in_gits_effective_config(rig: Rig, world: World) -> None:
    """A push over a local path sends no header at all, so the claim proven here is what git
    resolves: the planted header is the earlier value and the module's blank is the last one (a
    blank resets the list), for the bare key and for a URL-scoped one."""
    bare = make_bare(world)
    rig.config(
        "[http]\n\textraHeader = Authorization: planted\n"
        '[http "https://git.example.test/"]\n\textraHeader = Authorization: scoped\n'
    )
    hg = rig.hardened()
    entries = hgit.parse_config_list(hg.run("config", ["--list", "-z"]).stdout)
    plain = [v for k, v in entries if k == "http.extraheader"]
    scoped = [v for k, v in entries if k == "http.https://git.example.test/.extraheader"]
    assert plain == ["Authorization: planted", ""]
    assert scoped == ["Authorization: scoped", ""]
    assert hg.push(str(bare), "feat").ok


def test_replace_refs_and_grafts_cannot_forge_ancestry(rig: Rig) -> None:
    git = lambda *a: plain_git(rig.world, list(a), cwd=rig.co).stdout.strip()  # noqa: E731
    base = git("rev-parse", "HEAD")
    for text in ("two", "three"):
        (rig.co / "a.txt").write_text(f"{text}\n")
        git("commit", "-q", "-a", "-m", text)
    c2, c3 = git("rev-parse", "HEAD~1"), git("rev-parse", "HEAD")
    tree = git("rev-parse", "HEAD^{tree}")
    root = git("commit-tree", tree, "-m", "forged root")
    evil = git("commit-tree", tree, "-p", root, "-m", "evil")
    git("replace", c2, evil)
    hg = rig.hardened()
    assert git("rev-parse", "HEAD~2") == root  # plain git follows the replacement
    assert hg.run("rev-parse", ["--verify", "HEAD~2"]).stdout.strip() == base
    git("replace", "-d", c2)
    graft = rig.co / ".git" / "info" / "grafts"
    graft.write_text(f"{c3} {root}\n")
    assert git("rev-parse", "HEAD~1") in (root, c2)  # a git that still reads grafts
    assert hg.run("rev-parse", ["--verify", "HEAD~1"]).stdout.strip() == c2


def test_a_planted_shallow_file_in_the_checkout_is_the_checkouts_own(rig: Rig) -> None:
    """The shallow file is the checkout's own (correction 2): git reads it, and a shallow file a
    caller's environment names is not read."""
    head = plain_git(rig.world, ["rev-parse", "HEAD"], cwd=rig.co).stdout.strip()
    outside = rig.world.root / "outside-shallow"
    outside.write_text(f"{head}\n")
    hostile = {"GIT_SHALLOW_FILE": str(outside)}
    shallow_q = ["rev-parse", "--is-shallow-repository"]
    control = plain_git(rig.world, shallow_q, cwd=rig.co, env=hostile).stdout.strip()
    assert control == "true", "the control: git reads a shallow file named by the environment"
    hg = rig.hardened(hostile_gateway(rig.world, hostile))
    assert hg.run("rev-parse", ["--is-shallow-repository"]).stdout.strip() == "false"
    (rig.co / ".git" / "shallow").write_text(f"{head}\n")  # the checkout's own file is read
    assert hg.run("rev-parse", ["--is-shallow-repository"]).stdout.strip() == "true"


# ---- the five corrections against real git ------------------------------------------------------


def test_correction_1_a_push_over_protocol_none_fails_and_over_its_scheme_works(
    rig: Rig, world: World
) -> None:
    bare = make_bare(world)
    hg = rig.hardened()
    cmd = hg.plan_push(str(bare), "feat", entries=[])
    assert cmd.env["GIT_ALLOW_PROTOCOL"] == "file"
    blocked = {**cmd.env, "GIT_ALLOW_PROTOCOL": "none"}
    done = subprocess.run(
        cmd.argv, cwd=cmd.cwd, env=blocked, capture_output=True, text=True, timeout=60,
        stdin=subprocess.DEVNULL, check=False,
    )  # fmt: skip
    assert done.returncode != 0 and "not allowed" in done.stderr
    assert hg.push(str(bare), "feat").ok
    listing = hg.ls_remote(str(bare), patterns=["refs/heads/feat"])
    assert hgit.remote_ref_sha(hgit.parse_ls_remote(listing.stdout), "feat") is not None


def test_correction_3_literal_pathspecs_stage_only_the_named_file(rig: Rig) -> None:
    (rig.co / "a*.py").write_text("x\n")
    (rig.co / "ab.py").write_text("y\n")
    (rig.co / "[x].py").write_text("z\n")
    (rig.co / "x.py").write_text("w\n")
    hg = rig.hardened()
    rig.stage_hardened(hg, "a*.py", "[x].py")
    assert hg.run("diff", ["--cached", "--name-only", "-z"]).stdout == "[x].py\0a*.py\0"
    for pathspec in (":(glob)*.py", ":/", ":!a*.py"):
        bad = rig.hardened()
        listing = rig.world.root / "magic"
        listing.write_bytes(pathspec.encode() + b"\0")
        with pytest.raises(HardenedGitError):  # a magic pathspec is refused by the path rules
            bad.run("add", [f"--pathspec-from-file={listing}", "--pathspec-file-nul"])
    assert hg.run("diff", ["--cached", "--name-only", "-z"]).stdout == "[x].py\0a*.py\0"


def test_correction_5_a_nul_byte_and_a_no_diff_attribute_show_in_the_patch(rig: Rig) -> None:
    (rig.co / ".gitattributes").write_text("n.dat -diff\nb.dat binary\n")
    (rig.co / "n.dat").write_bytes(b"line\0with nul\n")
    (rig.co / "b.dat").write_bytes(b"\x00\x01\x02 bin\n")
    hg = rig.hardened()
    rig.stage_hardened(hg, "n.dat", "b.dat", ".gitattributes")
    plain_patch = plain_git(rig.world, ["diff", "--cached"], cwd=rig.co).stdout
    assert "Binary files" in plain_patch
    patch = hg.run("diff", ["--cached"]).stdout
    assert "Binary files" not in patch and "with nul" in patch
    assert f"index {'0' * 40}.." in patch  # full index lines
    numstat = hg.run("diff", ["--cached", "--numstat", "-z"]).stdout
    assert "-\t-\tn.dat" in numstat  # the listing form still reports binary files


def test_correction_5_renames_are_never_detected(rig: Rig) -> None:
    (rig.co / "a.txt").rename(rig.co / "renamed.txt")
    hg = rig.hardened()
    rig.stage_hardened(hg, "a.txt", "renamed.txt")
    status = hg.run("diff", ["--cached", "--name-status", "-z"]).stdout
    assert status == "D\0a.txt\0A\0renamed.txt\0"
    assert plain_git(
        rig.world, ["diff", "--cached", "--name-status", "-M"], cwd=rig.co
    ).stdout.startswith("R")


# ---- bounds ------------------------------------------------------------------------------------


def test_output_is_bounded_through_the_gateway_cap(rig: Rig) -> None:
    (rig.co / "big.txt").write_text("x" * 50_000 + "\n")
    hg = rig.hardened()
    rig.stage_hardened(hg, "big.txt")
    capped = hg.run("diff", ["--cached"], max_output=1000)
    assert capped.overflow and not capped.ok
    assert len(capped.stdout.encode()) <= 1000
    assert hg.run("diff", ["--cached"]).ok


def test_the_git_version_floor_holds(rig: Rig) -> None:
    assert rig.hardened().check_version() >= hgit.MIN_GIT_VERSION
    assert rig.hardened().check_ref_format("feat/x") is True
    assert rig.hardened().check_ref_format("a" * 10) is True


# ---- round 1: remote.<URL>.url redirect, and a fake ssh to see what would be contacted ---------


def fake_ssh(world: World) -> tuple[Path, Path]:
    """A directory with ``git`` (a symlink to the git under test) and an ``ssh`` that logs its
    argv and fails. Passing ``<dir>/git`` as ``git_bin`` puts the directory first on the module's
    PATH, so the ``ssh`` that ``core.sshCommand`` names is this one. No network is involved."""
    directory = world.root / "fake-ssh-bin"
    directory.mkdir()
    (directory / "git").symlink_to(GIT)
    log = world.root / "ssh.log"
    ssh = directory / "ssh"
    ssh.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" >> {log}\nprintf -- "--call--\\n" >> {log}\nexit 1\n'
    )
    ssh.chmod(0o755)
    return directory, log


def plain_with(world: World, directory: Path) -> dict[str, str]:
    return {"PATH": f"{directory}:{world.env['PATH']}"}


def test_a_remote_named_by_url_cannot_redirect_a_push_or_a_listing(rig: Rig, world: World) -> None:
    """git looks up ``remote.<the URL it was given>.url`` and uses it: a config that holds one
    redirects the call. Plain git reaches the redirect host; the module refuses before any
    transport starts."""
    directory, log = fake_ssh(world)
    rig.config('[remote "ssh://good.example/x"]\n\turl = ssh://redirect.example/x\n')
    rig.plain("ls-remote", "ssh://good.example/x", env=plain_with(world, directory))
    assert "redirect.example" in log.read_text() and "good.example" not in log.read_text()
    log.unlink()
    hg = rig.hardened(git_bin=str(directory / "git"))
    with pytest.raises(HardenedGitError, match="remote.ssh://good.example/x.url"):
        hg.ls_remote("ssh://good.example/x")
    with pytest.raises(HardenedGitError, match="remote.ssh://good.example/x.url"):
        hg.push("ssh://good.example/x", "feat")
    assert not log.exists(), "a transport started although the config was refused"


def test_the_ssh_command_is_batch_mode_and_runs_our_ssh(rig: Rig, world: World) -> None:
    directory, log = fake_ssh(world)
    url = "ssh://git@good.example:2222/org/repo.git"
    rig.plain("ls-remote", url, env=plain_with(world, directory))
    assert "BatchMode=yes" not in log.read_text()  # the control: plain git does not set it
    log.unlink()
    result = rig.hardened(git_bin=str(directory / "git")).ls_remote(url)
    assert not result.ok
    args = log.read_text().splitlines()
    assert args[: args.index("-p")] == ["-o", "BatchMode=yes"] or "BatchMode=yes" in args
    assert "git@good.example" in args and "2222" in args


def test_a_git_proxy_command_never_runs(rig: Rig) -> None:
    rig.config(f"[core]\n\tgitProxy = {rig.payload}\n")
    rig.proves(lambda: rig.plain("ls-remote", "git://127.0.0.1:9/x"))
    hg = rig.hardened()
    with pytest.raises(HardenedGitError):
        hg.ls_remote("git://127.0.0.1:9/x")
    with pytest.raises(HardenedGitError, match="core.gitproxy"):
        hg.ls_remote("https://git.example.test/org/repo.git")
    rig.never_ran()


def test_http_proxy_and_credential_config_refuse_a_network_command(rig: Rig) -> None:
    rig.config(
        "[http]\n\tproxy = http://127.0.0.1:9\n\tfollowRedirects = true\n"
        "[credential]\n\thelper = !true\n"
    )
    hg = rig.hardened()
    with pytest.raises(HardenedGitError, match="http.proxy|credential.helper"):
        hg.ls_remote("https://git.example.test/org/repo.git")
    # and the effective values are ours for the commands that do run
    assert rig.effective("http.followredirects") == "false"
    assert rig.effective("credential.helper") == ""


def test_core_alternate_refs_command_never_runs(rig: Rig, world: World) -> None:
    """``fetch`` runs it for the repository's alternates; the module has no fetch, and the
    effective value is ``true``, which prints nothing."""
    other = make_bare(world, "other.git")
    plain_git(world, ["push", "-q", str(other), "main"], cwd=rig.co)
    fetcher = make_checkout(world, "fetcher")
    (fetcher / ".git" / "objects" / "info").mkdir(exist_ok=True)
    (fetcher / ".git" / "objects" / "info" / "alternates").write_text(f"{other}/objects\n")
    append_config(fetcher, f"[core]\n\talternateRefsCommand = {rig.payload}\n")
    rig.proves(
        lambda: plain_git(world, ["fetch", "-q", str(rig.co), "main"], cwd=fetcher, check=False)
    )
    hg = HardenedGit(
        Gateway(world.env), checkout=fetcher, home=world.home, git_bin=GIT, identity=IDENTITY
    )
    assert hg.run("config", ["--get", "core.alternaterefscommand"]).stdout.strip() == "true"
    with pytest.raises(HardenedGitError, match="core.alternaterefscommand"):
        hg.ls_remote(str(rig.co), patterns=["HEAD"])
    rig.never_ran()


def test_the_commit_graph_and_replace_refs_are_switched_off_in_gits_view(rig: Rig) -> None:
    rig.config(
        "[core]\n\tcommitGraph = true\n\tuseReplaceRefs = true\n[gc]\n\twriteCommitGraph = true\n"
    )
    assert (
        plain_git(rig.world, ["config", "--get", "core.commitgraph"], cwd=rig.co).stdout.strip()
        == "true"
    )
    assert rig.effective("core.commitgraph") == "false"
    assert rig.effective("core.usereplacerefs") == "false"


def test_gc_and_maintenance_do_not_fire_after_a_commit(rig: Rig) -> None:
    """``gc.auto=1`` with loose objects in ``objects/17`` makes the commit pack the repository;
    the module's ``gc.auto=0`` and ``maintenance.auto=false`` stop it."""
    import hashlib

    found = 0
    i = 0
    while found < 3:
        data = f"blob{i}\n".encode()
        i += 1
        if hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest().startswith("17"):
            subprocess.run(
                [GIT, "hash-object", "-w", "--stdin"], input=data, cwd=rig.co, env=rig.world.env,
                check=True, capture_output=True,
            )  # fmt: skip
            found += 1
    rig.config("[gc]\n\tauto = 1\n\tautoDetach = false\n[maintenance]\n\tauto = true\n")
    pack_dir = rig.co / ".git" / "objects" / "pack"
    assert not list(pack_dir.glob("*.pack"))
    (rig.co / "a.txt").write_text("three\n")
    plain_git(rig.world, ["commit", "-q", "-a", "-m", "x"], cwd=rig.co)
    assert list(pack_dir.glob("*.pack")), "the control: plain git packs after the commit"
    packs = {p.name for p in pack_dir.glob("*.pack")}
    rig.stage("a.txt", "four\n")
    assert rig.hardened().run("commit", ["-F", rig.message()]).ok
    assert {p.name for p in pack_dir.glob("*.pack")} == packs, "gc ran after a hardened commit"
    assert rig.effective("gc.auto") == "0" and rig.effective("maintenance.auto") == "false"


@pytest.mark.parametrize("key", ["pager.diff", "core.pager"])
def test_a_pager_never_starts_even_on_a_terminal(rig: Rig, key: str) -> None:
    """Plain git starts the configured pager when stdout is a terminal; run the module's own argv
    under a pty and it does not."""
    rig.stage()
    section, var = key.split(".")
    rig.config(f"[{section}]\n\t{var} = {rig.payload}\n")

    def under_pty(argv: list[str], env: dict[str, str]) -> None:
        master, slave = pty.openpty()
        try:
            subprocess.run(
                argv, cwd=rig.co, env=env, stdin=subprocess.DEVNULL, stdout=slave, stderr=slave,
                timeout=60, check=False,
            )  # fmt: skip
        finally:
            os.close(slave)
            os.close(master)

    rig.proves(lambda: under_pty([GIT, "diff", "--cached"], {**rig.world.env}))
    cmd = rig.hardened().plan("diff", ["--cached"], entries=[])
    under_pty(cmd.argv, cmd.env)
    rig.never_ran()


# ---- round 1: color, prefixes, abbreviation, message cleanup, encoding -------------------------

NOISY = (
    "[color]\n\tui = always\n[diff]\n\tnoprefix = true\n\tmnemonicPrefix = true\n"
    '[core]\n\tabbrev = 4\n\tcommentChar = ";"\n\tquotePath = false\n'
    "[commit]\n\tcleanup = strip\n[i18n]\n\tcommitEncoding = ISO-8859-1\n"
)


def test_repository_config_cannot_change_the_stored_patch(rig: Rig) -> None:
    (rig.co / "a.txt").write_text("two\n")
    (rig.co / "café.txt").write_text("x\n")
    plain_git(rig.world, ["add", "-A"], cwd=rig.co)
    flags = ["--no-ext-diff", "--no-textconv", "--no-renames", "--text", "--full-index"]
    baseline = plain_git(rig.world, ["diff", "--cached", *flags], cwd=rig.co).stdout
    raw_baseline = plain_git(
        rig.world, ["-c", "core.abbrev=40", "diff", "--cached", "--raw", "--no-renames"], cwd=rig.co
    ).stdout
    assert "--- a/a.txt" in baseline and "\x1b[" not in baseline
    rig.config(NOISY)
    hostile = plain_git(rig.world, ["diff", "--cached", *flags], cwd=rig.co).stdout
    assert hostile != baseline and "\x1b[" in hostile  # the control: the config changes plain git
    hg = rig.hardened()
    assert hg.run("diff", ["--cached"]).stdout == baseline
    raw = hg.run("diff", ["--cached", "--raw"]).stdout
    assert raw == raw_baseline
    names = hg.run("diff", ["--cached", "--name-only"]).stdout
    assert '"caf\\303\\251.txt"' in names  # core.quotePath=false would print the raw bytes
    assert plain_git(rig.world, ["diff", "--cached", "--raw"], cwd=rig.co).stdout != raw_baseline
    assert (
        "café.txt" in plain_git(rig.world, ["diff", "--cached", "--name-only"], cwd=rig.co).stdout
    )  # the control for quotePath


def test_repository_config_cannot_change_the_committed_message(rig: Rig) -> None:
    message = "Subject\n\n# a line that looks like a comment\n; and another\n\nlast line\n"
    rig.config(NOISY)
    control = plain_git(
        rig.world, ["commit", "--allow-empty", "-q", "-F", rig.message(message)], cwd=rig.co
    )
    assert control.returncode == 0
    stripped = plain_git(rig.world, ["log", "-1", "--format=%B"], cwd=rig.co).stdout
    assert "; and another" not in stripped, "the control: cleanup=strip drops the comment line"
    encoding = plain_git(rig.world, ["cat-file", "commit", "HEAD"], cwd=rig.co).stdout
    assert "encoding ISO-8859-1" in encoding, "the control: the encoding header is added"
    assert rig.hardened().run("commit", ["--allow-empty", "-F", rig.message(message)]).ok
    body = plain_git(rig.world, ["cat-file", "commit", "HEAD"], cwd=rig.co).stdout
    assert "encoding" not in body.split("\n\n", 1)[0]
    assert body.split("\n\n", 1)[1] == message


# ---- round 1: --text is not --textconv ---------------------------------------------------------


def test_text_shows_binary_content_and_textconv_is_never_used(rig: Rig) -> None:
    (rig.co / ".gitattributes").write_text("b.dat diff=evil\n")
    (rig.co / "b.dat").write_bytes(b"line\0with nul\n")
    rig.config(f'[diff "evil"]\n\ttextconv = {rig.payload}\n')
    plain_git(rig.world, ["add", "-A"], cwd=rig.co)
    # the controls: plain git runs the converter, and without --text a NUL file is "Binary"
    rig.proves(lambda: plain_git(rig.world, ["diff", "--cached"], cwd=rig.co))
    no_text = plain_git(rig.world, ["diff", "--cached", "--no-textconv"], cwd=rig.co).stdout
    assert "Binary files" in no_text
    patch = rig.hardened().run("diff", ["--cached"]).stdout
    assert "with nul" in patch and "Binary files" not in patch
    rig.never_ran()


@pytest.mark.parametrize("option", ["--tex", "--textc", "--textconv", "--text=1", "--no-textconv"])
def test_textconv_spellings_are_refused_before_git_runs(rig: Rig, option: str) -> None:
    (rig.co / ".gitattributes").write_text("a.txt diff=evil\n")
    rig.config(f'[diff "evil"]\n\ttextconv = {rig.payload}\n')
    rig.stage()
    with pytest.raises(HardenedGitError):
        rig.hardened().run("diff", ["--cached", option])
    rig.never_ran()


# ---- round 1: a round's planted state cannot reach the clean checkout --------------------------


def test_what_a_round_planted_never_reaches_the_clean_checkout(rig: Rig, world: World) -> None:
    """Acceptance criterion 4: the round throwaway (``rig.co``) is hostile in every way an agent
    can make it; only the listed files are copied into a fresh clean checkout, and staging,
    diffing and committing there through the module fires nothing and carries nothing over."""
    hooks = world.root / "round-hooks"
    for name in ("pre-commit", "commit-msg", "post-commit", "prepare-commit-msg"):
        script(hooks / name, rig.sentinel)
        script(rig.co / ".git" / "hooks" / name, rig.sentinel)
    (rig.co / ".gitattributes").write_text("*.txt filter=evil diff=evil\n")
    (rig.co / ".git" / "info").mkdir(exist_ok=True)
    (rig.co / ".git" / "info" / "attributes").write_text("*.txt filter=evil\n")
    rig.config(
        f"[core]\n\tfsmonitor = {rig.payload}\n\thooksPath = {hooks}\n"
        f'[filter "evil"]\n\tclean = {rig.payload}\n\tsmudge = {rig.payload}\n'
        f'[diff "evil"]\n\ttextconv = {rig.payload}\n'
    )
    (rig.co / "a.txt").write_text("changed in the round\n")
    (rig.co / "new.txt").write_text("new in the round\n")
    rig.proves(lambda: rig.plain("add", "-A"))
    rig.proves(lambda: rig.plain("commit", "--allow-empty", "-q", "-m", "x"))
    clean = make_checkout(world, "clean")
    for name in ("a.txt", "new.txt"):  # the listed files only
        shutil.copyfile(rig.co / name, clean / name)
    hg = HardenedGit(
        Gateway(world.env), checkout=clean, home=world.home, git_bin=GIT, identity=IDENTITY
    )
    listing = world.root / "clean-list"
    listing.write_bytes(b"a.txt\0new.txt\0")
    assert hg.run("add", [f"--pathspec-from-file={listing}"]).ok
    assert "+changed in the round" in hg.run("diff", ["--cached"]).stdout
    assert hg.run("commit", ["-F", rig.message("From the clean checkout\n")]).ok
    rig.never_ran()
    config = (clean / ".git" / "config").read_text()
    for planted in ("fsmonitor", "hooksPath", "evil", "textconv"):
        assert planted not in config
    hook_names = {p.name for p in (clean / ".git" / "hooks").iterdir()}
    assert all(name.endswith(".sample") for name in hook_names)
    assert not (clean / ".gitattributes").exists()
    assert not (clean / ".git" / "info" / "attributes").exists()
    tree = plain_git(world, ["ls-tree", "-r", "--name-only", "HEAD"], cwd=clean).stdout.split()
    assert sorted(tree) == ["a.txt", "new.txt"]
