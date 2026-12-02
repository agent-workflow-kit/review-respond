"""The rig of the confirm crash and race suites (``tests/test_confirm_crash.py``,
``tests/test_confirm_races.py``): a real local bare remote, a real stored diff and record, and
real child processes (``tests/harness/confirm_worker.py``) that can be killed at named points.

Nothing here reaches a forge or a remote: the remote is a bare repository under the test's private
directory, the siblings are the scripted fakes (scripted for any number of calls, and re-scripted
between runs to say what the forge shows at that moment)."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from review_respond.artifact import Reply
from review_respond.handled import body_digest
from review_respond.pending import Record, get_record
from tests.harness import builders
from tests.harness.agents import original, show_doc
from tests.harness.plugin import World
from tests.hgit_support import plain_git
from tests.test_check import AGENT, PR7, sql
from tests.test_confirm import REPO_ID, deliver, key_of, reply_doc
from tests.test_confirm_diff import make_rig
from tests.test_record_commands import C2
from tests.test_rounds_cli import C1, Harness

ROOT = Path(__file__).resolve().parent.parent
BRANCH = "feat/x"
BODIES = {C1: "Rename.", C2: "Rename too."}


def make_bare(world: World) -> tuple[Path, str]:
    """A bare repository with ``main`` and ``feat/x`` at one commit that holds the file the round
    changed; returns it and that commit's sha (the record's ``head_sha``)."""
    work = world.root / "work"
    work.mkdir()
    plain_git(world, ["init", "-q", "-b", "main", "."], cwd=work)
    (work / "src").mkdir()
    (work / "src" / "app.py").write_text("x = 1\n")
    plain_git(world, ["add", "."], cwd=work)
    plain_git(world, ["commit", "-q", "-m", "base"], cwd=work)
    bare = world.root / "remote.git"
    plain_git(world, ["init", "-q", "--bare", "-b", "main", str(bare)], cwd=world.root)
    plain_git(world, ["push", "-q", str(bare), "main", f"main:{BRANCH}"], cwd=work)
    sha = plain_git(world, ["rev-parse", "HEAD"], cwd=work).stdout.strip()
    return bare, sha


@dataclass
class Run:
    code: int | None
    doc: dict[str, Any]
    err: str


@dataclass
class Crashing:
    world: World
    h: Harness
    rid: str
    bare: Path
    s0: str
    config: Path
    round_root: Path
    round_id: str
    runs: int = 0
    # the files a child's stdout and stderr go to (never pipes: output cannot block the child)
    outputs: dict[int, tuple[Path, Path]] = field(default_factory=dict)
    # what the forge shows: set by ``script`` for the next run
    deleted: set[str] = field(default_factory=set)
    resolved: set[str] = field(default_factory=set)
    compare: dict[tuple[str, str], str] = field(default_factory=dict)
    resolving: bool = False  # ``resolve_after_confirm``: ``pr-comment resolve`` is scripted
    # review bodies the forge shows (id -> body); empty: ``forgectl reviews`` is not scripted
    reviews: dict[str, str] = field(default_factory=dict)
    reviews_deleted: set[str] = field(default_factory=set)

    # -- the world the next run sees ------------------------------------------------------------

    def remote_ref(self, ref: str = BRANCH) -> str | None:
        out = plain_git(
            self.world,
            ["rev-parse", "--verify", "-q", f"refs/heads/{ref}"],
            cwd=self.bare,
            check=False,
        ).stdout.strip()
        return out or None

    def script(self, *, head: str | None = None) -> None:
        """Re-script every sibling answer for the next run (the forge's head is the bare's)."""
        fakes = self.world.fakes
        fakes._save({"entries": []})
        head = head or self.remote_ref() or self.s0
        fakes.script(
            "forgectl", "show", json=builders.forgectl_show(pr=PR7, head_sha=head, head_ref=BRANCH),
            match={"positionals": {"pr": PR7}}, times=None,
        )  # fmt: skip
        threads = []
        for n, (cid, body) in enumerate(BODIES.items(), start=1):
            if cid in self.deleted:
                continue
            threads.append(
                builders.thread(f"gh:rt:t{n}", [builders.comment(cid, body)],
                                resolved=cid in self.resolved)
            )  # fmt: skip
        fakes.script(
            "forgectl", "comments", json=builders.forgectl_comments(threads, pr=PR7, head_sha=head),
            match={"positionals": {"pr": PR7}}, times=None,
        )  # fmt: skip
        for (a, b), status in self.compare.items():
            fakes.script(
                "forgectl", "compare",
                json={"pr": PR7, "from_sha": a, "to_sha": b, "status": status, "diff": None},
                match={"positionals": {"pr": PR7}, "flags": {"--from": a, "--to": b}}, times=None,
            )  # fmt: skip
        if self.resolving:
            fakes.script("pr-comment", "resolve", json=_resolved(["gh:rt:t1", "gh:rt:t2"]),
                         times=None)  # fmt: skip
        fakes.script("wtctl", "locate", json=_locate(self.bare), times=None)
        fakes.script(
            "agent-spawn", "show", json=show_doc(original(AGENT, PR7, status="parked")),
            times=None,
        )  # fmt: skip
        for cid in BODIES:
            fakes.script(
                "pr-comment", "reply", json=reply_doc(cid, key_of(self.rid, cid)),
                match={"positionals": {"pr": PR7}, "flags": {"--to": cid}}, times=None,
            )  # fmt: skip
        if self.reviews:
            shown = [
                builders.review(rid_, body, state="commented")
                for rid_, body in self.reviews.items()
                if rid_ not in self.reviews_deleted
            ]
            fakes.script(
                "forgectl", "reviews", json=builders.forgectl_reviews(shown, pr=PR7, head_sha=head),
                match={"positionals": {"pr": PR7}}, times=None,
            )  # fmt: skip
            for rid_ in self.reviews:  # a reply to a review body is a general comment
                fakes.script(
                    "pr-comment", "reply",
                    json=reply_doc(rid_, key_of(self.rid, rid_), threaded=False),
                    match={"positionals": {"pr": PR7}, "flags": {"--to": rid_}}, times=None,
                )  # fmt: skip

    # -- processes ------------------------------------------------------------------------------

    def start(
        self, *argv: str, points: list[dict[str, Any]] | None = None, push_mode: str | None = None,
        go: Path | None = None, lease_wait: float = 30.0,
    ) -> subprocess.Popen[bytes]:  # fmt: skip
        self.runs += 1
        spec = {
            "argv": [*(argv or ("confirm", self.rid, "--actor", "human:tester", "--yes")),
                     "--json", "--config", str(self.config)],
            "world_root": str(self.world.root), "round_id": self.round_id,
            "round_root": str(self.round_root), "bare": str(self.bare), "base_branch": BRANCH,
            "points": points or [], "push_mode": push_mode, "go": str(go) if go else None,
            "lease_wait": lease_wait,
        }  # fmt: skip
        path = self.world.root / f"spec{self.runs}.json"
        path.write_text(json.dumps(spec))
        io = self.world.root / "io"
        io.mkdir(exist_ok=True)
        out_path, err_path = io / f"out{self.runs}.txt", io / f"err{self.runs}.txt"
        with out_path.open("wb") as out_file, err_path.open("wb") as err_file:
            proc = subprocess.Popen(
                [sys.executable, "-m", "tests.harness.confirm_worker", str(path)],
                cwd=ROOT, env=self.world.env, stdin=subprocess.DEVNULL, stdout=out_file,
                stderr=err_file, start_new_session=True,
            )  # fmt: skip
        self.outputs[proc.pid] = (out_path, err_path)
        self.world.procs.record(proc.pid)
        return proc

    def finish(self, proc: subprocess.Popen[bytes]) -> Run:
        proc.wait(timeout=180)
        out_path, err_path = self.outputs[proc.pid]
        text = out_path.read_text().strip()
        err = err_path.read_text()
        flagged = self.world.root / "worker" / "guard-violations.txt"
        assert not flagged.exists(), f"the child's isolation guard fired:\n{flagged.read_text()}"
        return Run(proc.returncode, json.loads(text) if text.startswith("{") else {}, err)

    def run(self, *argv: str, **kw: Any) -> Run:
        return self.finish(self.start(*argv, **kw))

    def kill_at(self, point: str, nth: int = 1, **kw: Any) -> Run:
        got = self.run(points=[{"name": point, "act": "kill", "nth": nth}], **kw)
        assert got.code == -9, (point, got)  # SIGKILL: the point was reached and nothing ran after
        return got

    def pause_at(self, point: str, nth: int = 1, **kw: Any) -> subprocess.Popen[bytes]:
        return self.start(points=[{"name": point, "act": "pause", "nth": nth}], **kw)

    def wait_reached(self, point: str) -> None:
        mark = self.world.root / "worker" / f"{point}.reached"
        deadline = time.monotonic() + 60
        while not mark.exists():
            assert time.monotonic() < deadline, f"{point} never reached"
            time.sleep(0.02)

    def go_on(self, point: str) -> None:
        (self.world.root / "worker" / f"{point}.continue").write_text("1")

    # -- reading what happened ------------------------------------------------------------------

    def rec(self) -> Record:
        found = get_record(self.h.store.conn, self.rid)
        assert found is not None
        return found

    def pushes(self) -> int:
        log = self.world.root / "worker" / "push.log"
        return len(log.read_text().split()) if log.exists() else 0

    def ahead(self) -> int:
        """Commits the branch has beyond the base commit."""
        out = plain_git(
            self.world, ["rev-list", "--count", f"{self.s0}..refs/heads/{BRANCH}"], cwd=self.bare
        ).stdout
        return int(out)

    def reply_calls(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for call in self.world.fakes.calls("pr-comment", "reply"):
            to = str(call.flags["--to"])
            counts[to] = counts.get(to, 0) + 1
        return counts

    def reply_keys(self) -> dict[str, list[str]]:
        """The ``--dedupe-key`` of each ``pr-comment reply`` call, per comment, in call order."""
        keys: dict[str, list[str]] = {}
        for call in self.world.fakes.calls("pr-comment", "reply"):
            keys.setdefault(str(call.flags["--to"]), []).append(str(call.flags["--dedupe-key"]))
        return keys

    def reply_status(self) -> dict[str, tuple[str, str | None]]:
        return {r.comment_id: (r.status, r.status_reason) for r in self.rec().replies}

    def resolve_calls(self) -> int:
        return len(self.world.fakes.calls("pr-comment", "resolve"))

    def cleanups(self) -> list[str]:
        log = self.world.root / "worker" / "cleanup.log"
        return log.read_text().split() if log.exists() else []

    def clean_dirs(self) -> list[str]:
        base = self.world.root / "tw"
        return sorted(p.name for p in base.glob("clean*"))

    def confirm_decisions(self) -> list[dict[str, Any]]:
        from tests.test_record_commands import audit_lines

        return [a for a in audit_lines(self.world) if a["action"] == "confirm"]

    def foreign_commit(self, name: str = "other") -> str:
        """Someone else pushes a commit onto the branch (a head that moves)."""
        work = self.world.root / name
        if not work.exists():
            plain_git(self.world, ["clone", "-q", str(self.bare), str(work)], cwd=self.world.root)
            plain_git(self.world, ["checkout", "-q", BRANCH], cwd=work)
        (work / "other.txt").write_text(f"{time.monotonic()}\n")
        plain_git(self.world, ["add", "."], cwd=work)
        plain_git(self.world, ["commit", "-q", "-m", "someone else"], cwd=work)
        plain_git(self.world, ["push", "-q", str(self.bare), f"HEAD:refs/heads/{BRANCH}"], cwd=work)
        return plain_git(self.world, ["rev-parse", "HEAD"], cwd=work).stdout.strip()


def _locate(bare: Path) -> dict[str, Any]:
    return {
        "repo": REPO_ID,
        "clone_path": "/work/clone",
        "common_dir": "/work/clone/.git",
        "source": "config",
        "fetch_url": str(bare),
        "default_branch": "main",
    }


def _resolved(threads: list[str]) -> dict[str, Any]:
    return {
        "pr": PR7, "action": "resolve", "dry_run": False,
        "threads": [
            {"thread_id": t, "resolved": True, "changed": True, "error": None} for t in threads
        ],
    }  # fmt: skip


def seed_review(
    world: World, review_id: str, body: str, *, state: str = "commented", pr: str = PR7
) -> None:
    """A delivered review body: a ``kind: review`` comment row (``thread_id`` is the empty string,
    as the handled set stores it) whose delivered and handled hashes are those of ``body``."""
    digest = body_digest(body)
    sql(
        world,
        "INSERT INTO comments (pr, comment_id, thread_id, author_id, author_login, created_at,"
        " host_updated_at, body_sha256, body_file, body_bytes, first_seen_at, body_seen_at, state,"
        " handled_sha256, delivered_sha256, eligible, thread_resolved, kind, review_state)"
        " VALUES (?, ?, '', 'a', 'reviewer-one', '2999-01-01T00:00:00Z', '2999-01-01T00:00:00Z',"
        " ?, NULL, 1, 1, 1, 'handled', ?, ?, 1, 0, 'review', ?)",
        pr, review_id, digest, digest, digest, state,
    )  # fmt: skip


def build(
    world: World,
    gateway: Any,
    seeded: Harness,
    config: Path,
    *,
    review: tuple[str, str] | None = None,
) -> Crashing:
    """``review=(id, body)``: the record's second reply targets that review body (instead of C2)
    and the forge shows it."""
    bare, s0 = make_bare(world)
    replies: tuple[Reply, ...] = (Reply(C1, "Reply one."), Reply(C2, "Reply two."))
    if review is not None:
        seed_review(world, *review)
        replies = (Reply(C1, "Reply one."), Reply(review[0], "Reply two."))
    rig = make_rig(world, gateway, seeded, head_sha=s0, replies=replies)
    deliver(world, BODIES)
    crashing = Crashing(world, seeded, rig.rid, bare, s0, config, rig.root, rig.record.round)
    if review is not None:
        crashing.reviews = {review[0]: review[1]}
    return crashing
