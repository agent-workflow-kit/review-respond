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

import subprocess
from collections.abc import Callable

import pytest

from review_respond import hgit
from review_respond.gateway import Gateway
from review_respond.hgit import HardenedGit, HardenedGitError

from .harness.plugin import World
from .hgit_support import (
    append_config,
    env_of_hostile_caller,
    hostile_gateway,
    make_bare,
    make_checkout,
    plain_git,
    script,
)

pytestmark = pytest.mark.live

GIT = "/usr/bin/git"
IDENTITY = ("Real Person", "real@example.test")


class Rig:
    """One hostile scenario: a checkout, a sentinel and the two ways to run git on it."""

    def __init__(self, world: World, files: dict[str, str] | None = None) -> None:
        self.world = world
        self.co = make_checkout(world, "victim", files)
        self.sentinel = world.root / "ran"
        self.payload = script(world.root / "payload.sh", self.sentinel)

    def hardened(self, gateway: Gateway | None = None) -> HardenedGit:
        return HardenedGit(
            gateway or Gateway(self.world.env, default_timeout=60.0),
            checkout=self.co,
            home=self.world.home,
            git_bin=GIT,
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

    def reset_sentinel(self) -> None:
        self.sentinel.unlink(missing_ok=True)

    def proves(self, control: Callable[[], None]) -> None:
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
    assert hgit.parse_ls_remote("") == [] and "git version" in out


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
    result = rig.hardened().ls_remote(url)
    assert not result.ok  # nothing listens on port 1; the point is what did not run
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
    rig.stage()
    rig.config(f"[interactive]\n\tdiffFilter = {rig.payload}\n")
    assert rig.hardened().run("diff", ["--cached"]).ok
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
            if f"filter.{name}.{var}" in last:
                assert last[f"filter.{name}.{var}"] == ""
    assert last["filter.evil.required"] == "false"
    assert last["http.extraheader"] == ""
    assert last["http.https://git.example.test/.extraheader"] == ""
    assert "leak" not in out.split("\0")[-2] if "leak" in out else True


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
    assert cmd.env["PATH"] == "/usr/bin:/bin"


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
    with pytest.raises(HardenedGitError, match="rewrites URLs"):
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
    with pytest.raises(HardenedGitError, match="redirects a remote"):
        rig.hardened().push(str(bare), "feat")
    with pytest.raises(HardenedGitError):
        rig.hardened().ls_remote(str(bare))
    rig.never_ran()


def test_a_planted_extra_header_is_blanked_in_a_network_command(rig: Rig, world: World) -> None:
    """The planted header is neutralized; only the module's own token header would be sent."""
    bare = make_bare(world)
    rig.config("[http]\n\textraHeader = Authorization: planted\n")
    hg = rig.hardened()
    cmd = hg.plan_push(
        str(bare),
        "feat",
        entries=hgit.parse_config_list(b"http.extraheader\nAuthorization: planted\0"),
    )
    assert cmd.env["GIT_CONFIG_KEY_0"] == "http.extraheader" and cmd.env["GIT_CONFIG_VALUE_0"] == ""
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
    """The shallow file is the checkout's own (correction 2): nothing outside it can plant one."""
    cmd = rig.hardened().plan("rev-parse", ["--git-dir"], entries=[])
    assert cmd.env["GIT_SHALLOW_FILE"] == f"{rig.co}/.git/shallow"


# ---- the two corrections against real git ------------------------------------------------------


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
        done = bad.run("add", [f"--pathspec-from-file={listing}", "--pathspec-file-nul"])
        assert not done.ok  # a magic pathspec names no file: literal matching finds none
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
