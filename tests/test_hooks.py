# ruff: noqa: F811
"""The hook runner: pre-hook outcomes, the environment and stdin contract, timeouts, and the
at-least-once outbox delivery (docs/interface.md: Hooks). Hooks are scripts a test writes under
its private directory; the guard allows ``/bin/sh -c <plain path>``."""

from __future__ import annotations

import json
import os
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from review_respond import outbox
from review_respond.config import Config
from review_respond.gateway import Gateway
from review_respond.hooks import HookRunner, hook_env
from tests.harness import schemas
from tests.harness.plugin import World
from tests.test_rounds import Env, env, store  # noqa: F401 - fixtures

PRE_ROUND: dict[str, Any] = {
    "tool": "review-respond", "hook": "pre-round", "object_type": "pr",
    "object_id": "git.example.test/org/repo#7", "repo": "git.example.test/org/repo",
    "labels": ["pr=git.example.test/org/repo#7"], "pr": "git.example.test/org/repo#7",
    "round_number": 1, "head_sha": "a" * 40, "comment_count": 2, "trigger": "check",
    "forced": False, "reads_third_party": True,
}  # fmt: skip


@pytest.fixture
def hookdir(world: World) -> Path:
    path = world.root / "hooks"
    path.mkdir()
    return path


@pytest.fixture
def script(hookdir: Path) -> Callable[..., str]:
    def make(name: str, body: str) -> str:
        path = hookdir / f"{name}.sh"
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return str(path)

    return make


def config(**hooks: list[dict[str, Any]]) -> Config:
    return Config.model_validate({"hooks": {k.replace("_", "-"): v for k, v in hooks.items()}})


def runner(gateway: Gateway, cfg: Config, world: World) -> HookRunner:
    return HookRunner(gateway, cfg, world.env)


def cmds(*paths: str, **more: Any) -> list[dict[str, Any]]:
    return [{"cmd": p, **more} for p in paths]


# ---- the contract: stdin, environment ----------------------------------------------------------


def test_the_payload_is_on_stdin_and_the_environment_is_documented(
    gateway: Gateway, world: World, script: Callable[..., str], hookdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    world.env["SECRET_TOKEN"] = "s3cret"
    world.env["REVIEW_RESPOND_SETTLE"] = "1s"
    world.env["REVIEW_RESPOND_HOOK"] = "forged"
    out = hookdir / "seen"
    hook = script("h", f'cat > "{out}.json"; env > "{out}.env"; echo "$#" > "{out}.argc"')
    cfg = Config.model_validate(
        {
            "hosts": {"git.example.test": {"token_env": "SECRET_TOKEN"}},
            "hooks": {"pre-round": [{"cmd": hook}]},
        }
    )
    result = runner(gateway, cfg, world).run_pre("pre-round", PRE_ROUND)
    assert result.verdict == "continue"
    assert json.loads((hookdir / "seen.json").read_text()) == PRE_ROUND
    schemas.validate("review-respond/hooks/pre-round.json", PRE_ROUND)
    seen = dict(
        line.split("=", 1)
        for line in (hookdir / "seen.env").read_text().splitlines()
        if "=" in line
    )
    assert seen["REVIEW_RESPOND_HOOK"] == "pre-round"
    assert seen["REVIEW_RESPOND_ID"] == PRE_ROUND["object_id"]
    assert seen["REVIEW_RESPOND_OBJECT_TYPE"] == "pr"
    assert "SECRET_TOKEN" not in seen  # a configured token_env is never passed on
    assert "REVIEW_RESPOND_SETTLE" not in seen
    assert (hookdir / "seen.argc").read_text().strip() == "0"  # nothing on the command line


def test_hook_env_replaces_the_hook_variables_and_drops_the_tokens() -> None:
    env = hook_env(
        {"PATH": "/bin", "T": "x", "REVIEW_RESPOND_ID": "old"}, {"T"},
        hook="post-pending", object_id="rp-aaaaaaaa", object_type="pending",
    )  # fmt: skip
    assert env == {
        "PATH": "/bin", "REVIEW_RESPOND_HOOK": "post-pending",
        "REVIEW_RESPOND_ID": "rp-aaaaaaaa", "REVIEW_RESPOND_OBJECT_TYPE": "pending",
    }  # fmt: skip


def test_a_command_that_starts_with_a_dash_is_still_a_command(
    gateway: Gateway, world: World
) -> None:
    cfg = config(pre_round=[{"cmd": "-x"}])
    assert runner(gateway, cfg, world).run_pre("pre-round", PRE_ROUND).verdict == "veto"  # 127


# ---- the outcomes of a pre hook ----------------------------------------------------------------


def test_no_hook_continues(gateway: Gateway, world: World) -> None:
    assert runner(gateway, config(), world).run_pre("pre-round", PRE_ROUND).proceeds


def test_exit_zero_continues_and_runs_every_hook(
    gateway: Gateway, world: World, script: Callable[..., str], hookdir: Path
) -> None:
    a = script("a", f'echo a >> "{hookdir}/order"')
    b = script("b", f'echo b >> "{hookdir}/order"')
    result = runner(gateway, config(pre_round=cmds(a, b)), world).run_pre("pre-round", PRE_ROUND)
    assert result.proceeds and (hookdir / "order").read_text().split() == ["a", "b"]


def test_exit_13_escalates_after_running_the_rest(
    gateway: Gateway, world: World, script: Callable[..., str], hookdir: Path
) -> None:
    a = script("a", "exit 13")
    b = script("b", f'echo b >> "{hookdir}/order"')
    result = runner(gateway, config(pre_round=cmds(a, b)), world).run_pre("pre-round", PRE_ROUND)
    assert result.verdict == "escalate" and result.escalated and not result.proceeds
    assert (hookdir / "order").read_text().split() == ["b"]
    error = result.error()
    assert error is not None and (error.code, error.exit_code) == ("escalated", 13)


def test_override_escalation_turns_an_escalation_into_a_continue(
    gateway: Gateway, world: World, script: Callable[..., str]
) -> None:
    cfg = config(pre_round=cmds(script("a", "exit 13")))
    result = runner(gateway, cfg, world).run_pre("pre-round", PRE_ROUND, override_escalation=True)
    assert result.verdict == "continue" and result.escalated and result.error() is None


@pytest.mark.parametrize("code", [1, 2, 11, 127, 255])
def test_any_other_exit_vetoes_and_the_later_hooks_do_not_run(
    gateway: Gateway, world: World, script: Callable[..., str], hookdir: Path, code: int
) -> None:
    a = script("a", f"echo 'no: bad news' >&2; exit {code}")
    b = script("b", f'echo b >> "{hookdir}/order"')
    result = runner(gateway, config(pre_round=cmds(a, b)), world).run_pre("pre-round", PRE_ROUND)
    assert result.verdict == "veto" and not (hookdir / "order").exists()
    error = result.error()
    assert error is not None and (error.code, error.exit_code) == ("vetoed", 11)
    if code != 127:
        assert "bad news" in error.message


def test_a_veto_beats_an_escalation_even_with_the_override(
    gateway: Gateway, world: World, script: Callable[..., str]
) -> None:
    cfg = config(pre_round=cmds(script("a", "exit 13"), script("b", "exit 1")))
    result = runner(gateway, cfg, world).run_pre("pre-round", PRE_ROUND, override_escalation=True)
    assert result.verdict == "veto"


def test_a_signal_death_vetoes(gateway: Gateway, world: World, script: Callable[..., str]) -> None:
    cfg = config(pre_round=cmds(script("a", "kill -9 $$")))
    assert runner(gateway, cfg, world).run_pre("pre-round", PRE_ROUND).verdict == "veto"


def test_a_timeout_vetoes_and_stops_the_whole_group(
    gateway: Gateway, world: World, script: Callable[..., str], hookdir: Path
) -> None:
    pidfile = hookdir / "child.pid"
    hook = script("slow", f'sleep 60 &\necho $! > "{pidfile}"\nwait')
    cfg = config(pre_round=cmds(hook, timeout=1))
    result = runner(gateway, cfg, world).run_pre("pre-round", PRE_ROUND)
    assert result.verdict == "veto" and result.reason == "timed out"
    child = int(pidfile.read_text())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail("the hook's child outlived the timeout")


def test_a_flood_of_output_vetoes(
    gateway: Gateway, world: World, script: Callable[..., str]
) -> None:
    cfg = config(pre_round=cmds(script("flood", "head -c 5000000 /dev/zero | tr '\\0' x")))
    result = runner(gateway, cfg, world).run_pre("pre-round", PRE_ROUND)
    assert result.verdict == "veto" and result.reason == "printed too much"


def test_the_reason_is_sanitized_and_cut(
    gateway: Gateway, world: World, script: Callable[..., str]
) -> None:
    cfg = config(
        pre_round=cmds(script("a", "printf '\\033[31mred\\033[0m %.0s' $(seq 1 2000) >&2; exit 1"))
    )
    result = runner(gateway, cfg, world).run_pre("pre-round", PRE_ROUND)
    assert result.reason is not None and "\x1b" not in result.reason and len(result.reason) <= 512


def test_decision_ids_are_collected_from_stdout(
    gateway: Gateway, world: World, script: Callable[..., str]
) -> None:
    a = script("a", """echo '{"decision_id": "gate:1"}'""")
    b = script("b", """echo '{"decision_id": ["gate:2", "gate:1"]}'""")
    c = script("c", "echo not json")
    d = script("d", """echo '{"decision_id": ["gate:3", "bad id!"]}'""")
    cfg = config(pre_round=cmds(a, b, c, d))
    result = runner(gateway, cfg, world).run_pre("pre-round", PRE_ROUND)
    assert result.decision_ids == ("gate:1", "gate:2", "gate:3")  # only the invalid one is dropped


def test_a_veto_keeps_the_decision_ids_it_printed(
    gateway: Gateway, world: World, script: Callable[..., str]
) -> None:
    cfg = config(pre_round=cmds(script("a", """echo '{"decision_id": "gate:9"}'; exit 1""")))
    result = runner(gateway, cfg, world).run_pre("pre-round", PRE_ROUND)
    error = result.error()
    assert result.decision_ids == ("gate:9",)
    assert error is not None and error.details == {"decision_ids": ["gate:9"]}


# ---- delivery --------------------------------------------------------------------------------


def queue(env: Env, reason: str = "round_limit", **kw: Any) -> str:
    base: dict[str, Any] = {
        "object_type": "pr", "object_id": env.pr, "reason": reason, "details": {"rounds": 1},
        "now": 1.0,
    }  # fmt: skip
    base.update(kw)
    with env.store.transaction() as conn:
        found = outbox.queue_attention(conn, **base)
    assert found is not None
    return found


def state(env: Env) -> list[tuple[Any, ...]]:
    return env.store.conn.execute(
        "SELECT event_id, delivered_at IS NOT NULL, attempts, next_attempt_at FROM outbox"
        " ORDER BY seq"
    ).fetchall()


def deliver(env: Env, gateway: Gateway, cfg: Config, world: World, now: float = 100.0) -> Any:
    assert env.lease is not None
    return runner(gateway, cfg, world).deliver(env.lease, now=now)


def test_events_are_delivered_in_order_with_their_stored_payload(
    env: Env, gateway: Gateway, world: World, script: Callable[..., str], hookdir: Path
) -> None:
    first, second = queue(env), queue(env)
    hook = script("post", f'cat >> "{hookdir}/got"; echo >> "{hookdir}/got"')
    report = deliver(env, gateway, config(post_attention=cmds(hook)), world)
    assert report.delivered == 2 and report.events == [first, second]
    got = [json.loads(line) for line in (hookdir / "got").read_text().splitlines() if line]
    assert [g["event_id"] for g in got] == [first, second]
    assert [g["dedupe_key"].rsplit(".", 1)[1] for g in got] == ["0", "1"]
    for doc in got:
        schemas.validate("review-respond/hooks/post-attention.json", doc)
    assert all(row[1] for row in state(env))
    assert deliver(env, gateway, config(post_attention=cmds(hook)), world).delivered == 0


def test_with_no_hook_configured_the_event_counts_as_delivered(
    env: Env, gateway: Gateway, world: World
) -> None:
    queue(env)
    assert deliver(env, gateway, config(), world).delivered == 1
    assert all(row[1] for row in state(env))


def test_a_failing_hook_is_retried_with_the_same_event_and_never_raises(
    env: Env, gateway: Gateway, world: World, script: Callable[..., str], hookdir: Path
) -> None:
    event = queue(env)
    flag = hookdir / "fail"
    flag.write_text("x")
    hook = script("post", f'cat > "{hookdir}/got.$$"; [ ! -e "{flag}" ]')
    cfg = config(post_attention=cmds(hook))
    report = deliver(env, gateway, cfg, world, now=100.0)
    assert (report.delivered, report.failed) == (0, 1)
    ((eid, delivered, attempts, next_at),) = state(env)
    assert (eid, delivered, attempts) == (event, 0, 1) and next_at > 100.0
    # in backoff: not tried again yet
    assert deliver(env, gateway, cfg, world, now=100.5).held == 1
    flag.unlink()
    assert deliver(env, gateway, cfg, world, now=next_at + 1).delivered == 1
    docs = [json.loads(p.read_text()) for p in sorted(hookdir.glob("got.*"))]
    assert [d["event_id"] for d in docs] == [event, event]  # at least once, same key
    assert docs[0]["dedupe_key"] == docs[1]["dedupe_key"]


def test_a_stuck_event_holds_back_only_its_own_object(
    env: Env, gateway: Gateway, world: World, script: Callable[..., str]
) -> None:
    from tests.test_pending import record

    queue(env)
    queue(env)  # the same object, later
    record(env)  # a post-pending event of another object
    cfg = config(
        post_attention=cmds(script("bad", "cat > /dev/null; exit 1")),
        post_pending=cmds(script("ok", "cat > /dev/null")),
    )
    report = deliver(env, gateway, cfg, world)
    assert (report.delivered, report.failed, report.held) == (1, 1, 1)
    flags = {
        row[1]
        for row in env.store.conn.execute("SELECT hook, delivered_at IS NOT NULL FROM outbox")
    }
    assert flags == {0, 1}


def test_a_crash_between_the_send_and_the_mark_redelivers_the_same_event(
    env: Env, gateway: Gateway, world: World, script: Callable[..., str], hookdir: Path
) -> None:
    event = queue(env)
    hook = script("post", f'cat > "{hookdir}/got.$$"')
    cfg = config(post_attention=cmds(hook))
    run = runner(gateway, cfg, world)
    (row,) = env.store.conn.execute(
        "SELECT hook, object_type, object_id, payload FROM outbox"
    ).fetchall()
    sent = {"hook": row[0], "object_type": row[1], "object_id": row[2], "payload": row[3]}
    assert run._send(cfg.hooks.post_attention[0], sent)  # the hook ran; the mark never happened
    assert not state(env)[0][1]
    assert run.deliver(env.lease, now=5.0).delivered == 1  # type: ignore[arg-type]
    docs = [json.loads(p.read_text()) for p in hookdir.glob("got.*")]
    assert len(docs) == 2 and {d["event_id"] for d in docs} == {event}
    assert len({d["dedupe_key"] for d in docs}) == 1


def test_every_command_runs_and_one_failure_retries_the_event(
    env: Env, gateway: Gateway, world: World, script: Callable[..., str], hookdir: Path
) -> None:
    queue(env)
    bad = script("bad", "cat >/dev/null; exit 1")
    good = script("good", f'cat > /dev/null; echo ran >> "{hookdir}/good"')
    report = deliver(env, gateway, config(post_attention=cmds(bad, good)), world)
    assert report.failed == 1 and (hookdir / "good").read_text() == "ran\n"


def test_a_post_hook_that_times_out_is_a_failed_delivery(
    env: Env, gateway: Gateway, world: World, script: Callable[..., str]
) -> None:
    queue(env)
    hook = script("slow", "sleep 30")
    report = deliver(env, gateway, config(post_attention=cmds(hook, timeout=1)), world)
    assert report.failed == 1 and not state(env)[0][1]


def test_an_async_hook_is_started_and_the_event_is_delivered(
    env: Env, gateway: Gateway, world: World, script: Callable[..., str], hookdir: Path
) -> None:
    event = queue(env)
    hook = script("post", f'cat > "{hookdir}/async.json"')
    cfg = config(post_attention=cmds(hook, **{"async": True}))
    assert deliver(env, gateway, cfg, world).delivered == 1
    deadline = time.monotonic() + 15
    target = hookdir / "async.json"
    while time.monotonic() < deadline and not (target.exists() and target.stat().st_size):
        time.sleep(0.05)
    assert json.loads(target.read_text())["event_id"] == event


def test_an_async_hook_is_stopped_by_its_watchdog_at_the_timeout(
    env: Env, gateway: Gateway, world: World, script: Callable[..., str], hookdir: Path
) -> None:
    queue(env)
    pidfile = hookdir / "async.pid"
    hook = script("slow", f'echo $$ > "{pidfile}"; exec sleep 60')
    cfg = config(post_attention=cmds(hook, timeout=1, **{"async": True}))
    assert deliver(env, gateway, cfg, world).delivered == 1
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not pidfile.exists():
        time.sleep(0.05)
    child = int(pidfile.read_text())
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    pytest.fail("the async hook outlived its timeout")


# ---- the watchdog of an async hook ------------------------------------------------------------


def _wait_pid(path: Path, seconds: float = 15) -> int:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return int(path.read_text())
        time.sleep(0.05)
    pytest.fail(f"{path.name} was never written")


def _gone(pid: int, seconds: float = 15) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.1)
    return False


def _async_cfg(hook: str) -> Config:
    return config(post_attention=cmds(hook, timeout=1, **{"async": True}))


def test_the_watchdog_kills_the_group_even_when_the_leader_exits_on_the_term(
    env: Env, gateway: Gateway, world: World, script: Callable[..., str], hookdir: Path
) -> None:
    queue(env)
    pidfile = hookdir / "member.pid"
    # the member ignores SIGTERM; the leader dies of it within the grace period
    hook = script("trap", f"( trap '' TERM; sleep 60 & echo $! > \"{pidfile}\"; wait ) &\nsleep 60")
    assert deliver(env, gateway, _async_cfg(hook), world).delivered == 1
    member = _wait_pid(pidfile)
    try:
        assert _gone(member), "a member that ignores SIGTERM outlived the watchdog"
    finally:
        _kill_recorded(member)


def test_the_watchdog_stops_members_that_outlive_the_leader(
    env: Env, gateway: Gateway, world: World, script: Callable[..., str], hookdir: Path
) -> None:
    queue(env)
    pidfile = hookdir / "orphan.pid"
    hook = script("orphan", f'sleep 60 &\necho $! > "{pidfile}"\nexit 0')
    assert deliver(env, gateway, _async_cfg(hook), world).delivered == 1
    member = _wait_pid(pidfile)
    try:
        assert _gone(member), "a member that outlived the leader was never stopped"
    finally:
        _kill_recorded(member)


def _kill_recorded(pid: int) -> None:
    import signal

    try:
        os.kill(pid, signal.SIGKILL)  # only the pid this test recorded
    except ProcessLookupError:
        pass


# ---- the environment --------------------------------------------------------------------------


class Warnings:
    def __init__(self) -> None:
        self.codes: list[tuple[str, str | None]] = []

    def emit(self, event: str, fields: Any, *, level: str = "info") -> bool:
        return True

    def warning(self, code: str, *, key: str | None = None, **_: Any) -> bool:
        self.codes.append((code, key))
        return True


def test_an_undecodable_variable_is_dropped_with_a_warning_and_hooks_still_run(
    gateway: Gateway, world: World, script: Callable[..., str]
) -> None:
    log = Warnings()
    environ = {**world.env, "BAD_VALUE": "x\udcffy", "BAD\udcffNAME": "v", "GOOD": "1"}
    cfg = config(pre_round=cmds(script("ok", "exit 0")))
    run = HookRunner(gateway, cfg, environ, log=log)
    assert run.run_pre("pre-round", PRE_ROUND).verdict == "continue"
    assert run.run_pre("pre-round", PRE_ROUND).verdict == "continue"
    assert log.codes == [("hook_env_skipped", "BAD_VALUE"), ("hook_env_skipped", None)]  # once each


def test_hook_env_leaves_out_entries_that_are_not_text() -> None:
    skipped: list[str] = []
    env = hook_env(
        {"A": "1", "B": "\udc80", "C\udc80": "v", "D": "a\x00b", "E=F": "v", "": "v"}, set(),
        hook="post-pending", object_id="rp-aaaaaaaa", object_type="pending", on_skip=skipped.append,
    )  # fmt: skip
    assert set(env) == {
        "A",
        "REVIEW_RESPOND_HOOK",
        "REVIEW_RESPOND_ID",
        "REVIEW_RESPOND_OBJECT_TYPE",
    }
    assert len(skipped) == 5


# ---- decision ids ------------------------------------------------------------------------------


def _ids_hook(script: Callable[..., str], hookdir: Path, name: str, ids: list[str]) -> str:
    doc = hookdir / f"{name}.out"
    doc.write_text(json.dumps({"decision_id": ids}))
    return script(name, f'cat "{doc}"')


def test_the_aggregate_of_decision_ids_is_capped_at_sixteen_with_a_warning(
    gateway: Gateway, world: World, script: Callable[..., str], hookdir: Path
) -> None:
    a = _ids_hook(script, hookdir, "a", [f"a:{i}" for i in range(16)])
    b = _ids_hook(script, hookdir, "b", [f"b:{i}" for i in range(16)])
    log = Warnings()
    run = HookRunner(gateway, config(pre_round=cmds(a, b)), world.env, log=log)
    result = run.run_pre("pre-round", PRE_ROUND)
    assert result.decision_ids == tuple(f"a:{i}" for i in range(16))
    assert ("decision_ids_truncated", "pre-round") in log.codes


def test_one_hook_with_more_than_sixteen_ids_keeps_the_first_sixteen(
    gateway: Gateway, world: World, script: Callable[..., str], hookdir: Path
) -> None:
    a = _ids_hook(script, hookdir, "a", [f"a:{i}" for i in range(20)])
    result = runner(gateway, config(pre_round=cmds(a)), world).run_pre("pre-round", PRE_ROUND)
    assert result.decision_ids == tuple(f"a:{i}" for i in range(16))


def test_an_invalid_id_in_a_list_drops_only_itself(
    gateway: Gateway, world: World, script: Callable[..., str], hookdir: Path
) -> None:
    a = _ids_hook(script, hookdir, "a", ["gate:1", "bad id!", "gate:2"])
    log = Warnings()
    run = HookRunner(gateway, config(pre_round=cmds(a)), world.env, log=log)
    assert run.run_pre("pre-round", PRE_ROUND).decision_ids == ("gate:1", "gate:2")
    assert log.codes == [("decision_id_dropped", "pre-round")]  # never the value


# ---- delivery backoff and order ---------------------------------------------------------------


def _fail_cfg(script: Callable[..., str]) -> Config:
    return config(post_attention=cmds(script("bad", "cat > /dev/null; exit 1")))


def test_the_backoff_doubles_from_sixty_seconds_to_the_cap(
    env: Env, gateway: Gateway, world: World, script: Callable[..., str]
) -> None:
    queue(env)
    cfg = _fail_cfg(script)
    now = 100.0
    waits: list[float] = []
    for _ in range(3):
        assert deliver(env, gateway, cfg, world, now=now).failed == 1
        next_at = state(env)[0][3]
        waits.append(next_at - now)
        now = next_at
    assert waits == [60.0, 120.0, 240.0]
    with env.store.transaction() as conn:
        conn.execute("UPDATE outbox SET attempts = 10")
    assert deliver(env, gateway, cfg, world, now=1e6).failed == 1
    assert state(env)[0][3] - 1e6 == 3600.0


def test_a_huge_attempt_count_neither_overflows_nor_wedges_delivery(
    env: Env, gateway: Gateway, world: World, script: Callable[..., str]
) -> None:
    from tests.test_pending import record

    queue(env)
    record(env)  # another object, delivered by the same pass
    with env.store.transaction() as conn:
        conn.execute("UPDATE outbox SET attempts = 2000 WHERE hook = 'post-attention'")
    cfg = config(post_attention=cmds(script("bad", "cat > /dev/null; exit 1")))
    report = deliver(env, gateway, cfg, world, now=100.0)
    assert (report.failed, report.delivered) == (1, 1)
    assert [r[3] for r in state(env) if r[2] == 2001] == [3700.0]


def test_a_row_that_is_not_due_holds_back_the_later_rows_of_its_object(
    env: Env, gateway: Gateway, world: World, script: Callable[..., str]
) -> None:
    queue(env)
    cfg = _fail_cfg(script)
    assert deliver(env, gateway, cfg, world, now=100.0).failed == 1
    queue(env)  # the same object, later
    report = deliver(env, gateway, config(), world, now=101.0)  # a hook that would succeed
    assert (report.delivered, report.held) == (0, 2)
    assert not any(row[1] for row in state(env))


def test_a_backlog_of_rows_in_backoff_never_hides_other_objects(
    env: Env, gateway: Gateway, world: World
) -> None:
    from tests.test_pending import record

    for _ in range(150):
        queue(env)
    with env.store.transaction() as conn:
        conn.execute("UPDATE outbox SET next_attempt_at = 1e9, attempts = 1")
    record(env)  # object B, a due row after all of A's
    report = deliver(env, gateway, config(), world, now=100.0)
    assert (report.delivered, report.held) == (1, 150)
    assert [r[1] for r in state(env)].count(1) == 1


# ---- pre hooks that cannot run or end badly ----------------------------------------------------


class BrokenGateway:
    def __init__(self) -> None:
        self.calls = 0

    def run_hook(self, *_: Any, **__: Any) -> Any:
        from review_respond.gateway import GatewayError

        self.calls += 1
        raise GatewayError("cannot start")


def test_a_pre_hook_that_cannot_start_vetoes_and_the_later_hooks_do_not_run(
    world: World, script: Callable[..., str]
) -> None:
    fake = BrokenGateway()
    cfg = config(pre_round=cmds(script("a", "exit 0"), script("b", "exit 0")))
    result = HookRunner(fake, cfg, world.env).run_pre("pre-round", PRE_ROUND)  # type: ignore[arg-type]
    assert result.verdict == "veto" and fake.calls == 1


def test_an_exit_13_after_a_timeout_is_still_a_veto_even_with_the_override(
    gateway: Gateway, world: World, script: Callable[..., str]
) -> None:
    hook = script("slow13", "trap 'exit 13' TERM\nsleep 30")
    cfg = config(pre_round=cmds(hook, timeout=1))
    result = runner(gateway, cfg, world).run_pre("pre-round", PRE_ROUND, override_escalation=True)
    assert result.verdict == "veto" and result.reason == "timed out" and not result.escalated


def test_a_flood_then_exit_13_is_still_a_veto_even_with_the_override(
    gateway: Gateway, world: World, script: Callable[..., str]
) -> None:
    hook = script("flood13", "head -c 5000000 /dev/zero | tr '\\0' x\nexit 13")
    cfg = config(pre_round=cmds(hook))
    result = runner(gateway, cfg, world).run_pre("pre-round", PRE_ROUND, override_escalation=True)
    assert result.verdict == "veto" and result.reason == "printed too much"


# ---- the watchdog without os.waitid (macOS) ---------------------------------------------------


def _run_fallback_watchdog(limit: float, command: str) -> int:
    import subprocess
    import sys

    from review_respond.gateway import _HOOK_WATCHDOG

    source = "import os\ndel os.waitid\n" + _HOOK_WATCHDOG
    done = subprocess.run(
        [sys.executable, "-I", "-c", source, repr(limit), command], timeout=30, check=False
    )
    return done.returncode


def test_the_fallback_watchdog_exits_with_the_status_of_an_early_leader_and_spares_members(
    script: Callable[..., str], hookdir: Path
) -> None:
    pidfile = hookdir / "kept.pid"
    hook = script("early", f'sleep 60 &\necho $! > "{pidfile}"\nexit 3')
    member = 0
    try:
        assert _run_fallback_watchdog(20, hook) == 3
        member = _wait_pid(pidfile)
        os.kill(member, 0)  # no group was signalled: the member is still alive
    finally:
        if member:
            _kill_recorded(member)


def test_the_fallback_watchdog_stops_a_leader_that_ignores_the_term(hookdir: Path) -> None:
    pidfile = hookdir / "stubborn.pid"
    # the watchdog runs the command as the leader itself, so ``$$`` is the leader's pid
    hook = f"trap '' TERM; echo $$ > \"{pidfile}\"; while :; do sleep 1; done"
    leader = 0
    try:
        assert _run_fallback_watchdog(1, hook) == 124
        leader = _wait_pid(pidfile)
        assert _gone(leader), "the leader outlived the watchdog"
    finally:
        if leader:
            _kill_recorded(leader)
