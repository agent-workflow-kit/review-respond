"""``confirm`` step 7 and ``resume_pushing`` (docs/interface.md: Confirm order, Push) on real
hardened git against a local bare repository, with scripted fakes for the cases a real remote
cannot be made to produce (a timeout, a push that fails but landed, an unreadable remote)."""

# ruff: noqa: F811
from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from review_respond import confirmpush
from review_respond.audit import AuditLog, JsonlFile
from review_respond.cleanup import Cleanup
from review_respond.confirmdiff import Rebuilt
from review_respond.confirmpush import PushCtx
from review_respond.errors import CliError
from review_respond.gateway import Gateway, GatewayError, Result
from review_respond.hgit import HardenedGit
from review_respond.pending import Record, get_record
from review_respond.pushcreds import Credentials
from tests.harness import builders
from tests.harness.plugin import World
from tests.hgit_support import plain_git
from tests.test_check import PR7, agent_spawn, sql  # noqa: F401  (autouse)
from tests.test_confirm_commit import do_commit, prepare
from tests.test_confirm_diff import Rig, make_rig, rig  # noqa: F401
from tests.test_record_commands import audit_lines
from tests.test_rounds_cli import Harness, config, seeded, state  # noqa: F401

DECISION = "11111111-2222-3333-4444-555555555555"


class FakeForgectl:
    def __init__(self) -> None:
        self.state = "open"
        self.head_sha = "f" * 40
        self.head_ref = "feat/x"
        self.show_fails = False
        self.compare_status: dict[tuple[str, str], str] = {}
        self.compares: list[tuple[str, str]] = []

    def show(self, pr: str) -> Result:
        if self.show_fails:
            return Result(("forgectl",), 12, "", "", {"error": {"code": "network_error"}})
        doc = builders.forgectl_show(
            pr=pr, head_sha=self.head_sha, head_ref=self.head_ref, state=self.state
        )
        return Result(("forgectl",), 0, "", "", doc)

    def compare(self, pr: str, from_sha: str, to_sha: str, *, no_diff: bool = True) -> Result:
        self.compares.append((from_sha, to_sha))
        status = self.compare_status.get((from_sha, to_sha), "diverged")
        doc = {"pr": pr, "from_sha": from_sha, "to_sha": to_sha, "status": status}
        return Result(("forgectl",), 0, "", "", doc)


@dataclass
class Env:
    rig: Rig
    world: World
    built: Rebuilt
    record: Record
    sha: str
    bare: Path
    url: str
    px: PushCtx
    forge: FakeForgectl
    base: str


def bare_ref(env_or_world: Any, bare: Path, ref: str) -> str | None:
    world = env_or_world.world if isinstance(env_or_world, Env) else env_or_world
    out = plain_git(world, ["rev-parse", "--verify", "-q", ref], cwd=bare, check=False).stdout
    return out.strip() or None


def make_env(world: World, gateway: Gateway, seeded: Harness, *, commit: bool = True) -> Env:
    r = make_rig(world, gateway, seeded)
    built, record = prepare(r)
    base = record.head_sha
    bare = world.root / "remote.git"
    plain_git(world, ["init", "-q", "--bare", "-b", "main", str(bare)], cwd=world.root)
    plain_git(
        world,
        ["push", "-q", str(bare), "HEAD:refs/heads/main", f"HEAD:refs/heads/{record.head_ref}"],
        cwd=Path(built.clean_root),
    )
    sha = do_commit(r, built, record) if commit else ""
    forge = FakeForgectl()
    forge.head_sha = base
    forge.head_ref = record.head_ref
    shim = SimpleNamespace(
        wtctl=r.wtctl,
        forgectl=forge,
        agent_spawn=r.gateway.agent_spawn,
        env=r.gateway.env,
        run=r.gateway.run,
    )
    px = PushCtx(
        gateway=shim,  # type: ignore[arg-type]
        state=seeded.store.source,  # type: ignore[arg-type]
        lease=r.lease(),
        credentials=Credentials(shim, {}, {}),  # type: ignore[arg-type]
        audit=AuditLog(JsonlFile(seeded.store.source, "audit.jsonl"), actor="human:tester"),  # type: ignore[arg-type]
        cleaner=Cleanup(seeded.store, r.wtctl),  # type: ignore[arg-type]
        config_dir=str(world.root / "config"),
    )
    return Env(r, world, built, record, sha, bare, str(bare), px, forge, base)


@pytest.fixture
def env(world: World, gateway: Gateway, seeded: Harness) -> Env:
    return make_env(world, gateway, seeded)


def row(env: Env) -> Record:
    found = get_record(env.rig.h.store.conn, env.rig.rid)
    assert found is not None
    return found


def push(env: Env, **over: Any) -> str:
    kw: dict[str, Any] = {
        "sha": env.sha,
        "clean_root": env.built.clean_root,
        "url": env.url,
    }
    return confirmpush.push_new(env.px, over.pop("record", env.record), **{**kw, **over})


def attention(env: Env) -> list[tuple[Any, ...]]:
    return sql(
        env.world,
        "SELECT reason, object_id FROM outbox WHERE hook = 'post-attention'"
        " AND reason = 'push_failed' ORDER BY seq",
    )


def attention_of(env: Env, reason: str) -> list[dict[str, Any]]:
    rows = sql(
        env.world,
        "SELECT payload FROM outbox WHERE hook = 'post-attention' AND reason = ? ORDER BY seq",
        reason,
    )
    return [json.loads(r[0])["details"] for r in rows]


def audit_push(env: Env) -> list[dict[str, Any]]:
    return [a for a in audit_lines(env.world) if a["action"] == "push"]


# ---- scripted git ----------------------------------------------------------------------------


class FakeGit:
    """The slice of ``HardenedGit`` the push step uses, scripted."""

    def __init__(
        self, head: str, remote: list[Any], pushes: list[Any], on_push: Any = None
    ) -> None:
        self.head, self.remote, self.pushes, self.on_push = (
            head,
            list(remote),
            list(pushes),
            on_push,
        )
        self.calls: list[tuple[str, Any]] = []

    def run(self, sub: str, args: Any = (), paths: Any = (), *, max_output: Any = None) -> Result:
        self.calls.append((sub, list(args)))
        assert sub == "rev-parse"
        return Result(("git",), 0, self.head + "\n", "", None)

    def ls_remote(self, url: str, *, patterns: Any = (), symref: bool = False, **kw: Any) -> Result:
        self.calls.append(("ls-remote", {"url": url, "patterns": list(patterns), **kw}))
        item = self.remote.pop(0)
        if isinstance(item, Result):
            return item
        text = "" if item is None else f"{item}\t{patterns[0]}\n"
        return Result(("git",), 0, text, "", None)

    def push(self, url: str, head_ref: str, **kw: Any) -> Result:
        self.calls.append(("push", {"url": url, "ref": head_ref, **kw}))
        if self.on_push is not None:
            self.on_push()
        item = self.pushes.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def use_fake(monkeypatch: pytest.MonkeyPatch, fake: FakeGit) -> FakeGit:
    monkeypatch.setattr(confirmpush, "open_git", lambda gateway, root, home: fake)
    return fake


OK = Result(("git",), 0, "", "", None)
TIMED_OUT = Result(("git",), -9, "", "", None, timed_out=True)
OVERFLOW = Result(("git",), -9, "", "", None, overflow=True)
SIGNALLED = Result(("git",), -11, "", "", None)
# every way a push is cut short: the remote, not the result, decides what happened
CUT_SHORT = pytest.mark.parametrize(
    "cut", [TIMED_OUT, OVERFLOW, SIGNALLED], ids=["timed_out", "overflow", "signalled"]
)
# the shape of real ``git push --porcelain``: the reason on stdout, the host's lines and git's own
# ``error:``/``hint:`` lines on stderr
REJECTED = Result(
    ("git",),
    1,
    "To /remote.git\n!\tHEAD:refs/heads/feat/x\t[remote rejected] (hook declined)\nDone\n",
    "remote: hook said no\nerror: failed to push some refs to '/remote.git'\nhint: Updates were"
    " rejected\n",
    None,
)
NETDOWN = Result(("git",), 128, "", "fatal: unable to access", None)


# ---- push: the fresh path ----------------------------------------------------------------------


def test_the_push_lands_exactly_the_commit_on_exactly_the_head_ref(env: Env) -> None:
    assert push(env) == env.sha
    assert bare_ref(env, env.bare, f"refs/heads/{env.record.head_ref}") == env.sha
    assert bare_ref(env, env.bare, "refs/heads/main") == env.base  # nothing else moved
    refs = plain_git(env.world, ["for-each-ref", "--format=%(refname)"], cwd=env.bare).stdout
    assert sorted(refs.split()) == ["refs/heads/feat/x", "refs/heads/main"]


def test_the_record_goes_pending_pushing_pushed_with_the_sha_persisted_first(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Record] = []
    fake = FakeGit(env.sha, [env.base, env.base], [OK], on_push=lambda: seen.append(row(env)))
    use_fake(monkeypatch, fake)
    assert push(env) == env.sha
    (during,) = seen
    assert during.state == "pushing" and during.commit_shas == (env.sha,)
    assert during.push_started_at is not None and during.commit_sha is None
    after = row(env)
    assert after.state == "pushed" and after.commit_sha == env.sha
    assert after.commit_shas == (env.sha,)
    assert after.clean_throwaway_id == env.built.clean_id  # kept for Cleanup
    assert env.built.clean_id not in env.rig.wtctl.removed_ids


def test_the_push_url_ref_and_credentials_are_what_the_step_computed(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = use_fake(monkeypatch, FakeGit(env.sha, [env.base], [OK]))
    push(env)
    kinds = [c[0] for c in fake.calls]
    assert kinds == ["rev-parse", "ls-remote", "push"]
    ls = fake.calls[1][1]
    assert ls["url"] == env.url and ls["patterns"] == [f"refs/heads/{env.record.head_ref}"]
    assert fake.calls[2][1]["url"] == env.url and fake.calls[2][1]["ref"] == env.record.head_ref


def test_the_credentials_reach_both_network_calls_and_nothing_else(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth = confirmpush.Auth(header="Authorization: Basic QQ==", secrets=("QQ==",))
    env.px.credentials = SimpleNamespace(for_url=lambda url: auth)  # type: ignore[assignment]
    fake = use_fake(monkeypatch, FakeGit(env.sha, [env.base], [OK]))
    push(env)
    network = [c[1] for c in fake.calls if c[0] in ("ls-remote", "push")]
    assert [n["auth_header"] for n in network] == ["Authorization: Basic QQ=="] * 2
    local = [c for c in fake.calls if c[0] == "rev-parse"]
    assert all("Basic" not in repr(c) for c in local)
    assert "QQ==" not in json.dumps(audit_lines(env.world))


def test_a_moved_head_is_refused_before_anything_is_pushed(env: Env) -> None:
    other = Path(env.built.clean_root).parent / "other"
    plain_git(env.world, ["clone", "-q", env.url, str(other)], cwd=env.world.root)
    (other / "x.txt").write_text("someone else\n")
    plain_git(env.world, ["add", "."], cwd=other)
    plain_git(env.world, ["commit", "-q", "-m", "other"], cwd=other)
    plain_git(
        env.world, ["push", "-q", "origin", f"HEAD:refs/heads/{env.record.head_ref}"], cwd=other
    )
    moved = bare_ref(env, env.bare, f"refs/heads/{env.record.head_ref}")
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "refused" and err.value.reason == "remote_moved"
    assert bare_ref(env, env.bare, f"refs/heads/{env.record.head_ref}") == moved
    after = row(env)
    assert after.state == "pending" and after.commit_shas == (env.sha,)
    assert after.clean_throwaway_id is None  # the checkout was discarded
    assert env.built.clean_id in env.rig.wtctl.removed_ids
    (out,) = [a for a in audit_push(env) if a["phase"] == "outcome"]
    assert out["result"]["status"] == "refused" and out["result"]["reason"] == "remote_moved"
    # the head found is noted in the same step as the return to pending (as step 2 does)
    assert after.moved_head == moved
    assert attention_of(env, "remote_moved") == [{"pending_id": env.record.id, "head_sha": moved}]


def test_a_missing_ref_is_remote_moved_with_ref_missing(env: Env) -> None:
    plain_git(env.world, ["update-ref", "-d", f"refs/heads/{env.record.head_ref}"], cwd=env.bare)
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.reason == "remote_moved" and (err.value.details or {}).get("ref_missing")
    assert row(env).state == "pending" and row(env).moved_head is None  # no head to note


def test_a_host_rejection_is_push_failed_and_queues_attention(env: Env) -> None:
    hook = env.bare / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'declined by policy' >&2\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "push_failed" and "declined by policy" in err.value.message
    assert bare_ref(env, env.bare, f"refs/heads/{env.record.head_ref}") == env.base
    after = row(env)
    assert after.state == "pending" and after.commit_shas == (env.sha,)
    assert attention(env) == [("push_failed", env.record.id)]
    (details,) = attention_of(env, "push_failed")
    assert details["comment_count"] == 0  # failed replies, not all of them
    assert env.built.clean_id in env.rig.wtctl.removed_ids
    (out,) = [a for a in audit_push(env) if a["phase"] == "outcome"]
    assert out["result"]["status"] == "failed" and out["result"]["exit_code"] == 12


def test_a_host_message_is_sanitized_and_a_secret_in_it_is_scrubbed(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "tok-123456"
    env.px.credentials = SimpleNamespace(  # type: ignore[assignment]
        for_url=lambda url: confirmpush.Auth(header="H: v", secrets=(secret,))
    )
    bad = Result(("git",), 1, "", f"remote: \x1b[31mdenied {secret}\x1b[0m\n", None)
    use_fake(monkeypatch, FakeGit(env.sha, [env.base, env.base], [bad]))
    with pytest.raises(CliError) as err:
        push(env)
    assert secret not in err.value.message and "\x1b" not in err.value.message


def test_a_push_that_failed_but_landed_is_recorded_pushed(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_fake(monkeypatch, FakeGit(env.sha, [env.base, env.sha], [REJECTED]))
    assert push(env) == env.sha
    assert row(env).state == "pushed" and row(env).commit_sha == env.sha


def test_a_push_that_failed_after_the_remote_moved_is_remote_moved(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_fake(monkeypatch, FakeGit(env.sha, [env.base, "9" * 40], [REJECTED]))
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.reason == "remote_moved" and row(env).state == "pending"
    assert row(env).moved_head == "9" * 40
    assert [a["head_sha"] for a in attention_of(env, "remote_moved")] == ["9" * 40]


@CUT_SHORT
def test_a_cut_short_push_is_outcome_unknown_and_the_record_stays_pushing(
    env: Env, monkeypatch: pytest.MonkeyPatch, cut: Result
) -> None:
    use_fake(monkeypatch, FakeGit(env.sha, [env.base, env.base], [cut]))
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "outcome_unknown"
    after = row(env)
    assert after.state == "pushing" and after.commit_shas == (env.sha,)
    assert after.clean_throwaway_id == env.built.clean_id  # kept for resume_pushing
    assert env.built.clean_id not in env.rig.wtctl.removed_ids
    (out,) = [a for a in audit_push(env) if a["phase"] == "outcome"]
    assert out["result"]["status"] == "failed"


@CUT_SHORT
def test_a_cut_short_push_that_landed_is_recorded_pushed_by_the_reread(
    env: Env, monkeypatch: pytest.MonkeyPatch, cut: Result
) -> None:
    use_fake(monkeypatch, FakeGit(env.sha, [env.base, env.sha], [cut]))
    assert push(env) == env.sha
    assert row(env).state == "pushed" and row(env).commit_sha == env.sha


@CUT_SHORT
def test_a_cut_short_push_after_the_remote_moved_stays_pushing_for_the_resume_to_settle(
    env: Env, monkeypatch: pytest.MonkeyPatch, cut: Result
) -> None:
    # interface.md (Push): when nothing of ours landed the record stays pushing and the command
    # exits 12 outcome_unknown, also when the re-read finds another head (resume_pushing, on the
    # next confirm, is what returns the record to pending with remote_moved)
    use_fake(monkeypatch, FakeGit(env.sha, [env.base, "9" * 40], [cut]))
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "outcome_unknown" and err.value.exit_code == 12
    assert row(env).state == "pushing" and row(env).moved_head is None
    assert attention_of(env, "remote_moved") == []
    (out,) = [a for a in audit_push(env) if a["phase"] == "outcome"]
    assert out["result"]["status"] == "failed"
    assert out["result"]["lower_code"] == "outcome_unknown"


@CUT_SHORT
def test_a_cut_short_push_with_an_unreadable_remote_is_outcome_unknown(
    env: Env, monkeypatch: pytest.MonkeyPatch, cut: Result
) -> None:
    use_fake(monkeypatch, FakeGit(env.sha, [env.base, NETDOWN], [cut]))
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "outcome_unknown" and row(env).state == "pushing"
    (out,) = [a for a in audit_push(env) if a["phase"] == "outcome"]
    assert out["result"]["status"] == "failed"


def test_a_failed_push_whose_reread_fails_is_outcome_unknown(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_fake(monkeypatch, FakeGit(env.sha, [env.base, NETDOWN], [REJECTED]))
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "outcome_unknown" and row(env).state == "pushing"


def test_a_failed_read_before_the_push_pushes_nothing_and_returns_to_pending(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = use_fake(monkeypatch, FakeGit(env.sha, [NETDOWN], []))
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "push_failed" and "push" not in [c[0] for c in fake.calls]
    assert row(env).state == "pending" and attention(env) == [("push_failed", env.record.id)]
    assert row(env).clean_throwaway_id is None
    assert env.built.clean_id in env.rig.wtctl.removed_ids


def test_the_audit_attempt_is_written_before_the_push_and_carries_the_decision_ids(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    sql(
        env.world,
        "UPDATE records SET decision_ids = ? WHERE id = ?",
        json.dumps([DECISION]),
        env.record.id,
    )
    seen: list[int] = []
    fake = FakeGit(env.sha, [env.base], [OK], on_push=lambda: seen.append(len(audit_push(env))))
    use_fake(monkeypatch, fake)
    push(env, record=dataclasses.replace(env.record, decision_ids=(DECISION,)))
    assert seen == [1]  # the attempted record exists when the push runs
    attempted, outcome = audit_push(env)
    assert attempted["phase"] == "attempted" and outcome["phase"] == "outcome"
    assert attempted["attempt_id"] == outcome["attempt_id"]
    assert attempted["decision_id"] == DECISION and outcome["decision_id"] == DECISION
    inputs = attempted["inputs"]
    assert inputs["head_sha"] == env.base and inputs["commit_sha"] == env.sha
    assert inputs["pending_id"] == env.record.id and inputs["diff_sha256"] == env.record.diff_sha256
    assert outcome["result"]["status"] == "ok" and outcome["result"]["commit_sha"] == env.sha


def test_an_audit_refusal_after_the_push_landed_says_so_and_names_the_commit(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*a: Any, **k: Any) -> None:
        raise ValueError("decision ids are refused")

    monkeypatch.setattr(env.px.audit, "outcome", refuse)
    use_fake(monkeypatch, FakeGit(env.sha, [env.base], [OK]))
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "internal"
    assert "push landed" in err.value.message and "pushed" in err.value.message
    assert env.sha[:12] in err.value.message and "do not retry" in err.value.message.lower()
    assert row(env).state == "pushed"


def test_a_failed_attempted_append_pushes_nothing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: Any, **k: Any) -> str:
        raise CliError("internal", "audit append failed")

    monkeypatch.setattr(env.px.audit, "attempted", boom)
    fake = use_fake(monkeypatch, FakeGit(env.sha, [env.base], [OK]))
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "internal" and "push" not in [c[0] for c in fake.calls]
    after = row(env)
    assert after.state == "pushing" and after.commit_shas == (env.sha,)  # resume_pushing decides


def test_a_checkout_whose_head_is_not_the_commit_is_never_pushed(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = use_fake(monkeypatch, FakeGit("a" * 40, [env.base], [OK]))
    with pytest.raises(CliError):
        push(env)
    assert "push" not in [c[0] for c in fake.calls]


def test_a_head_ref_the_module_refuses_fails_without_a_push(env: Env) -> None:
    bad = dataclasses.replace(env.record, head_ref="feat/é")
    with pytest.raises(CliError) as err:
        push(env, record=bad)
    assert err.value.code == "push_failed"
    assert bare_ref(env, env.bare, f"refs/heads/{env.record.head_ref}") == env.base


def test_a_second_call_on_a_pushed_record_does_not_push_again(env: Env) -> None:
    push(env)
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "internal"
    assert bare_ref(env, env.bare, f"refs/heads/{env.record.head_ref}") == env.sha


# ---- resume_pushing ----------------------------------------------------------------------------


def go_pushing(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave the record ``pushing`` with the commit persisted and the checkout kept (a push that
    timed out)."""
    with monkeypatch.context() as m:
        use_fake(m, FakeGit(env.sha, [env.base, env.base], [TIMED_OUT]))
        with pytest.raises(CliError) as err:
            push(env)
    assert err.value.code == "outcome_unknown"
    assert row(env).state == "pushing"


def resume(env: Env, **over: Any) -> str:
    return confirmpush.resume_pushing(env.px, over.pop("record", row(env)), url=env.url, **over)


def with_head(env: Env, record: Record) -> Record:
    return dataclasses.replace(record, head_sha=env.base)


def test_resume_recognizes_a_push_that_landed_and_never_pushes_again(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    go_pushing(env, monkeypatch)
    plain_git(
        env.world,
        ["push", "-q", env.url, f"HEAD:refs/heads/{env.record.head_ref}"],
        cwd=Path(env.built.clean_root),
    )
    fake = use_fake(monkeypatch, FakeGit(env.sha, [env.sha], []))
    assert resume(env, record=with_head(env, row(env))) == env.sha
    assert "push" not in [c[0] for c in fake.calls]
    assert row(env).state == "pushed" and row(env).commit_sha == env.sha


def test_resume_recognizes_a_landed_commit_behind_a_later_head_by_compare(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    go_pushing(env, monkeypatch)
    later = "7" * 40
    env.forge.compare_status[(env.sha, later)] = "ahead"
    fake = use_fake(monkeypatch, FakeGit(env.sha, [later], []))
    assert resume(env, record=with_head(env, row(env))) == env.sha
    assert "push" not in [c[0] for c in fake.calls] and row(env).state == "pushed"


def test_resume_pushes_the_kept_commit_when_nothing_landed(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    go_pushing(env, monkeypatch)
    assert resume(env, record=with_head(env, row(env))) == env.sha
    assert bare_ref(env, env.bare, f"refs/heads/{env.record.head_ref}") == env.sha
    after = row(env)
    assert after.state == "pushed" and after.commit_sha == env.sha
    assert after.commit_shas == (env.sha,)  # no second sha: no rebuild
    attempts = [a["phase"] for a in audit_push(env)]
    assert attempts == ["attempted", "outcome", "attempted", "outcome"]


def test_resume_with_the_checkout_gone_returns_to_pending_without_rebuilding(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    go_pushing(env, monkeypatch)
    env.rig.wtctl.show_exit = 10
    with pytest.raises(CliError) as err:
        resume(env, record=with_head(env, row(env)))
    assert err.value.reason == "remote_moved" and (err.value.details or {}).get("cause") == "retry"
    after = row(env)
    assert after.state == "pending" and after.commit_shas == (env.sha,)
    assert bare_ref(env, env.bare, f"refs/heads/{env.record.head_ref}") == env.base


def test_resume_with_a_checkout_at_another_commit_is_not_pushed(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    go_pushing(env, monkeypatch)
    use_fake_head = use_fake(monkeypatch, FakeGit("a" * 40, [env.base], []))
    with pytest.raises(CliError) as err:
        resume(env, record=with_head(env, row(env)))
    assert (err.value.details or {}).get("cause") == "retry"
    assert "push" not in [c[0] for c in use_fake_head.calls] and row(env).state == "pending"


def test_resume_with_the_ref_gone_or_a_diverged_head_returns_to_pending(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    go_pushing(env, monkeypatch)
    use_fake(monkeypatch, FakeGit(env.sha, [None], []))
    with pytest.raises(CliError) as err:
        resume(env, record=with_head(env, row(env)))
    assert (err.value.details or {}).get("ref_missing") and row(env).state == "pending"


def test_resume_with_a_diverged_head_is_remote_moved(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    go_pushing(env, monkeypatch)
    use_fake(monkeypatch, FakeGit(env.sha, ["9" * 40], []))
    with pytest.raises(CliError) as err:
        resume(env, record=with_head(env, row(env)))
    assert err.value.reason == "remote_moved" and row(env).state == "pending"


@pytest.mark.parametrize(
    ("change", "reason"),
    [("closed", "pr_closed"), ("merged", "pr_closed"), ("ref", "remote_moved")],
)
def test_resume_repeats_the_live_reads_before_it_pushes(
    env: Env, monkeypatch: pytest.MonkeyPatch, change: str, reason: str
) -> None:
    go_pushing(env, monkeypatch)
    if change == "ref":
        env.forge.head_ref = "feat/other"
    else:
        env.forge.state = change
    fake = use_fake(monkeypatch, FakeGit(env.sha, [env.base], []))
    with pytest.raises(CliError) as err:
        resume(env, record=with_head(env, row(env)))
    assert err.value.reason == reason and "push" not in [c[0] for c in fake.calls]
    assert row(env).state == "pending"  # the next check closes a closed PR


def test_resume_refuses_the_default_branch_and_a_fork(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    go_pushing(env, monkeypatch)
    monkeypatch.setattr(confirmpush, "default_branch", lambda *a, **k: env.record.head_ref)
    use_fake(monkeypatch, FakeGit(env.sha, [env.base], []))
    with pytest.raises(CliError) as err:
        resume(env, record=with_head(env, row(env)))
    assert (err.value.details or {}).get("reason") == "default_branch"
    assert row(env).state == "pending"


def test_a_failed_live_read_leaves_the_record_pushing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    go_pushing(env, monkeypatch)
    env.forge.show_fails = True
    use_fake(monkeypatch, FakeGit(env.sha, [env.base], []))
    with pytest.raises(CliError) as err:
        resume(env, record=with_head(env, row(env)))
    assert err.value.code == "lower_failed" and row(env).state == "pushing"


def test_a_failed_remote_read_leaves_the_record_pushing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    go_pushing(env, monkeypatch)
    use_fake(monkeypatch, FakeGit(env.sha, [NETDOWN], []))
    with pytest.raises(CliError) as err:
        resume(env, record=with_head(env, row(env)))
    assert err.value.code == "push_failed" and row(env).state == "pushing"
    assert env.built.clean_id not in env.rig.wtctl.removed_ids


@CUT_SHORT
def test_resume_of_a_cut_short_push_stays_pushing(
    env: Env, monkeypatch: pytest.MonkeyPatch, cut: Result
) -> None:
    go_pushing(env, monkeypatch)
    use_fake(monkeypatch, FakeGit(env.sha, [env.base, env.base], [cut]))
    with pytest.raises(CliError) as err:
        resume(env, record=with_head(env, row(env)))
    assert err.value.code == "outcome_unknown" and row(env).state == "pushing"


def test_a_record_that_is_not_pushing_cannot_be_resumed(env: Env) -> None:
    with pytest.raises(CliError) as err:
        resume(env, record=env.record)
    assert err.value.code == "internal"


# ---- review round 1 ----------------------------------------------------------------------------


@pytest.mark.parametrize("boom", [OSError("read failed"), GatewayError("on_spawn failed")])
def test_a_push_that_failed_after_it_may_have_started_is_never_unsent(
    env: Env, monkeypatch: pytest.MonkeyPatch, boom: BaseException
) -> None:
    # the remote advanced while the call was cut short: the record is pushed, never pending
    use_fake(monkeypatch, FakeGit(env.sha, [env.base, env.sha], [boom]))
    assert push(env) == env.sha
    assert row(env).state == "pushed"


@pytest.mark.parametrize("boom", [OSError("read failed"), GatewayError("on_spawn failed")])
def test_a_push_cut_short_with_the_remote_unchanged_stays_pushing(
    env: Env, monkeypatch: pytest.MonkeyPatch, boom: BaseException
) -> None:
    use_fake(monkeypatch, FakeGit(env.sha, [env.base, env.base], [boom]))
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "outcome_unknown"
    assert row(env).state == "pushing" and not attention(env)
    assert env.built.clean_id not in env.rig.wtctl.removed_ids


def test_a_spawn_failure_sent_nothing_and_returns_to_pending(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_respond.gateway import SpawnError

    use_fake(monkeypatch, FakeGit(env.sha, [env.base], [SpawnError("no git")]))
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "push_failed" and row(env).state == "pending"


def ids(n: int) -> tuple[str, ...]:
    return tuple(f"{i:08d}-2222-3333-4444-555555555555" for i in range(n))


def test_more_decision_ids_than_the_schema_holds_do_not_wedge_the_push(env: Env) -> None:
    # 16 stored ids plus one more of the command: capped, the push goes through
    env.px.audit = AuditLog(
        JsonlFile(env.rig.h.store.source, "audit.jsonl"),  # type: ignore[arg-type]
        actor="human:tester",
        decision_ids=[DECISION],
    )
    push(env, record=dataclasses.replace(env.record, decision_ids=ids(16)))
    assert row(env).state == "pushed"
    attempted, outcome = audit_push(env)
    assert len(attempted["decision_id"]) == 16 and len(outcome["decision_id"]) == 16


def test_a_duplicate_decision_id_is_counted_once(env: Env) -> None:
    env.px.audit = AuditLog(
        JsonlFile(env.rig.h.store.source, "audit.jsonl"),  # type: ignore[arg-type]
        actor="human:tester",
        decision_ids=[ids(1)[0]],
    )
    push(env, record=dataclasses.replace(env.record, decision_ids=ids(16)))
    attempted, _ = audit_push(env)
    assert attempted["decision_id"] == list(ids(16))


def test_an_audit_value_error_becomes_a_cli_error_and_the_record_stays_pushing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*a: Any, **k: Any) -> str:
        raise ValueError("value does not fit")

    monkeypatch.setattr(env.px.audit, "attempted", refuse)
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "internal" and row(env).state == "pushing"


def test_a_credential_failure_after_the_record_went_pushing_returns_to_pending(
    env: Env,
) -> None:
    def fail(url: str) -> Any:
        raise CliError("push_failed", "credentials unavailable: the token variable is unset")

    env.px.credentials = SimpleNamespace(for_url=fail)  # type: ignore[assignment]
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "push_failed"
    after = row(env)
    assert after.state == "pending" and after.clean_throwaway_id is None
    assert env.built.clean_id in env.rig.wtctl.removed_ids
    assert attention(env) == [("push_failed", env.record.id)]


def test_a_failed_landed_compare_after_a_failed_push_leaves_the_record_pushing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        env.forge,
        "compare",
        lambda *a, **k: Result(("forgectl",), 12, "", "", {"error": {"code": "network_error"}}),
    )
    use_fake(monkeypatch, FakeGit(env.sha, [env.base, "7" * 40], [REJECTED]))
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "lower_failed" and row(env).state == "pushing"
    (out,) = [a for a in audit_push(env) if a["phase"] == "outcome"]
    assert out["result"]["lower_code"] == "lower_failed"


def test_a_push_the_hardened_git_refuses_at_push_time_is_unsent(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the read passes, then the checkout's config turns unacceptable: the module refuses the push
    real = HardenedGit(env.px.gateway, checkout=env.built.clean_root, home=str(env.px.state.path))

    class Lenient:
        def run(self, *a: Any, **k: Any) -> Result:
            return real.run(*a, **k)

        def ls_remote(self, url: str, **kw: Any) -> Result:
            plain_git(
                env.world,
                ["config", "url.https://elsewhere.invalid/.insteadOf", "x"],
                cwd=Path(env.built.clean_root),
            )
            return Result(("git",), 0, f"{env.base}\trefs/heads/{env.record.head_ref}\n", "", None)

        def push(self, *a: Any, **k: Any) -> Result:
            return real.push(*a, **k)

    monkeypatch.setattr(confirmpush, "open_git", lambda gateway, root, home: Lenient())
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "push_failed" and "not sent" in err.value.message
    assert row(env).state == "pending"
    assert bare_ref(env, env.bare, f"refs/heads/{env.record.head_ref}") == env.base


def test_a_rejection_reason_is_built_from_the_porcelain_stdout_and_the_remote_lines(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_fake(monkeypatch, FakeGit(env.sha, [env.base, env.base], [REJECTED]))
    with pytest.raises(CliError) as err:
        push(env)
    message = err.value.message
    assert "[remote rejected] (hook declined)" in message and "remote: hook said no" in message
    assert "hint:" not in message and "failed to push" not in message
    assert "/remote.git" not in message  # the ``To`` line is not a reason


@pytest.mark.parametrize(
    "stdout",
    [
        "not a ref line\n",
        f"{'a' * 40}\trefs/heads/feat/x\n{'b' * 40}\trefs/heads/feat/x\n",
        f"{'a' * 40}\trefs/heads/feat/x\ngarbage\n",
    ],
)
def test_an_unusable_ls_remote_answer_is_push_failed_not_a_missing_ref(
    env: Env, monkeypatch: pytest.MonkeyPatch, stdout: str
) -> None:
    use_fake(monkeypatch, FakeGit(env.sha, [Result(("git",), 0, stdout, "", None)], []))
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "push_failed" and "not usable" in err.value.message


def test_other_wellformed_lines_without_the_ref_are_still_an_absent_ref(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = Result(("git",), 0, f"{'a' * 40}\trefs/heads/a/refs/heads/feat/x\n", "", None)
    use_fake(monkeypatch, FakeGit(env.sha, [other], []))
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.reason == "remote_moved" and (err.value.details or {}).get("ref_missing")


# ---- the PR lease before the network ---------------------------------------------------------


def test_a_lease_lost_before_the_push_sends_nothing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = use_fake(monkeypatch, FakeGit(env.sha, [env.base], [OK]))

    def steal(*a: Any, **k: Any) -> str:
        env.px.lease.release()
        return "A" * 22

    monkeypatch.setattr(env.px.audit, "attempted", steal)
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "lease_lost" and "push" not in [c[0] for c in fake.calls]
    assert row(env).state == "pushing"


def test_a_lease_lost_during_the_push_is_resumed_by_the_new_holder_without_a_second_push(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = use_fake(
        monkeypatch,
        FakeGit(env.sha, [env.base, env.sha], [OK], on_push=lambda: env.px.lease.release()),
    )
    with pytest.raises(CliError) as err:
        push(env)
    assert err.value.code == "lease_lost" and row(env).state == "pushing"
    new = env.rig.lease()
    try:
        px = dataclasses.replace(env.px, lease=new)
        assert confirmpush.resume_pushing(px, row(env), url=env.url) == env.sha
    finally:
        new.release()
    assert row(env).state == "pushed"
    assert [c[0] for c in fake.calls].count("push") == 1


# ---- a push-time move is noted --------------------------------------------------------------


def test_resume_notes_the_moved_head_with_the_return_to_pending(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    go_pushing(env, monkeypatch)
    use_fake(monkeypatch, FakeGit(env.sha, ["9" * 40], []))
    with pytest.raises(CliError):
        resume(env, record=with_head(env, row(env)))
    assert row(env).moved_head == "9" * 40
    assert [a["head_sha"] for a in attention_of(env, "remote_moved")] == ["9" * 40]


# ---- resume: audit outcomes and a refused checkout ------------------------------------------


def resume_outcomes(env: Env) -> list[dict[str, Any]]:
    return [a for a in audit_push(env) if a["phase"] == "outcome"]


def test_resume_records_a_push_found_landed_as_an_ok_outcome(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    go_pushing(env, monkeypatch)
    use_fake(monkeypatch, FakeGit(env.sha, [env.sha], []))
    resume(env, record=with_head(env, row(env)))
    last = resume_outcomes(env)[-1]
    assert last["result"] == {"status": "ok", "exit_code": 0, "commit_sha": env.sha}
    assert row(env).state == "pushed"  # the state change precedes the record


@pytest.mark.parametrize("case", ["gone", "ref_missing", "diverged"])
def test_resume_records_a_return_to_pending_as_a_refused_outcome(
    env: Env, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    go_pushing(env, monkeypatch)
    if case == "gone":
        env.rig.wtctl.show_exit = 10
    use_fake(
        monkeypatch,
        FakeGit(env.sha, [{"gone": env.base, "ref_missing": None}.get(case, "9" * 40)], []),
    )
    with pytest.raises(CliError):
        resume(env, record=with_head(env, row(env)))
    last = resume_outcomes(env)[-1]
    assert last["result"]["status"] == "refused" and last["result"]["reason"] == "remote_moved"
    assert last["result"]["exit_code"] == 20 and row(env).state == "pending"


def test_resume_records_a_live_read_refusal_as_a_refused_outcome(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    go_pushing(env, monkeypatch)
    env.forge.state = "closed"
    use_fake(monkeypatch, FakeGit(env.sha, [env.base], []))
    with pytest.raises(CliError):
        resume(env, record=with_head(env, row(env)))
    last = resume_outcomes(env)[-1]
    assert last["result"]["status"] == "refused" and last["result"]["reason"] == "pr_closed"
    assert last["phase"] == "outcome" and last["inputs"]["commit_sha"] == env.sha


def test_resume_with_a_checkout_the_hardened_git_refuses_returns_to_pending(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    go_pushing(env, monkeypatch)
    plain_git(
        env.world,
        ["config", "url.https://elsewhere.invalid/.insteadOf", "https://origin.invalid/"],
        cwd=Path(env.built.clean_root),
    )
    with pytest.raises(CliError) as err:
        resume(env, record=with_head(env, row(env)))
    assert err.value.reason == "remote_moved" and (err.value.details or {}).get("cause") == "retry"
    assert row(env).state == "pending"
    assert bare_ref(env, env.bare, f"refs/heads/{env.record.head_ref}") == env.base
