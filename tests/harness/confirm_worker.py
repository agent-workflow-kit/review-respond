"""A child process that runs one ``confirm`` (or any command) with real git and a kill switch (run
as ``python -m tests.harness.confirm_worker <spec.json>`` from the repository root, never imported).

It is the process half of ``tests/test_confirm_crash.py`` and ``tests/test_confirm_races.py``: the
same entry as the CLI (``review_respond.cli.main``) with three test-side substitutions.

- ``wtctl`` throwaway commands (``create``, ``show``, ``extract``, ``remove``) run on real
  directories and real git through ``FsWtctl``, whose state lives in a JSON file next to the
  checkouts so it survives a killed process (``locate`` and the rest still go to the scripted
  fake binary). A clean checkout is a fetch of the bare remote's ``main`` (no test moves it:
  it stays at the record's ``head_sha``), so its HEAD is that sha and its repository config holds
  only what ``git init`` writes.
- ``Cleanup.run_pr`` only appends the PR to ``cleanup.log`` (the cleanup is its own test target).
- *Points*: named places between the confirm steps where the process either kills itself with
  SIGKILL (nothing runs after it: no ``finally``, no lease release, no log flush) or pauses for
  the parent (it writes ``<name>.reached``, waits for ``<name>.continue``, bounded) so the test
  can change the world at exactly that moment (move the remote head, land a push).

The push is wrapped too: every real ``HardenedGit.push`` call is logged to ``push.log`` before it
runs, and ``push_mode`` can turn it into a timeout that landed (``timeout_landed``) or one that
sent nothing (``timeout_lost``).

Spec keys: ``argv``, ``world_root``, ``round_id``, ``round_root``, ``bare``, ``base_branch``,
``points`` (a list of ``{"name", "act": "kill"|"pause", "nth"}``), ``push_mode``, ``go`` (a file to
wait for before starting), ``lease_wait``.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from review_respond import confirm as confirm_mod
from review_respond import confirmdiff, confirmpush, confirmreply, hgit
from review_respond.gateway import Result
from tests.harness import guard, schemas
from tests.harness.localwtctl import LocalWtctl, _error, _result
from tests.harness.throwaways import record as wt_record
from tests.harness.throwaways import removed as removed_doc
from tests.hgit_support import plain_git

ROUND_TW = "wt-throwaa2"
WAIT_SECONDS = 60.0

# point name -> (object holding the attribute, attribute, "before" or "after" the call)
POINTS: dict[str, tuple[Any, str, str]] = {
    "after_live": (confirm_mod, "_live_reads", "after"),
    "after_prepush": (confirm_mod, "_pre_push", "after"),
    "after_diffstage": (confirmdiff.DiffStage, "run", "after"),
    "after_rebuild": (confirm_mod, "rebuild", "after"),
    "after_commit": (confirm_mod, "commit_clean", "after"),
    "after_pushing": (confirmpush, "_to_pushing", "after"),
    "before_push": (hgit.HardenedGit, "push", "before"),
    "after_push": (hgit.HardenedGit, "push", "after"),
    "after_pushed": (confirmpush, "record_pushed", "after"),
    "after_reply_sent": (confirmreply, "_post", "after"),
    "after_reply_stored": (confirmreply, "_store_outcome", "after"),
    "before_resolve": (confirmreply, "_resolve_batch", "before"),
    "after_resolve": (confirmreply, "_resolve_batch", "after"),
    "before_cleanup": (confirmreply, "cleanup_pr", "before"),
    "before_finish": (confirmreply, "_finish", "before"),
    "after_finish": (confirmreply, "_finish", "after"),
}


# names the point also patches in another module (``confirm`` imports ``record_pushed`` too, and
# its landed path pending -> pushed calls that name)
ALSO: dict[str, list[tuple[Any, str]]] = {"after_pushed": [(confirm_mod, "record_pushed")]}


# ---- the filesystem-backed wtctl -------------------------------------------------------------


class FsWtctl(LocalWtctl):
    """``LocalWtctl`` with its bookkeeping in ``index.json`` and clean checkouts that are fetches
    of the bare remote (so HEAD is the record's ``head_sha``)."""

    round_id: str = ""
    round_path: str = ""
    bare: str = ""
    branch: str = ""
    index: Path

    def _load(self) -> None:
        data = json.loads(self.index.read_text()) if self.index.exists() else {"n": 0, "clean": {}}
        self._n = int(data["n"])
        self.clean_paths = {k: Path(v) for k, v in data["clean"].items()}

    def _save(self) -> None:
        data = {"n": self._n, "clean": {k: str(v) for k, v in self.clean_paths.items()}}
        tmp = self.index.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.index)

    def create_throwaway(self, **kw: Any) -> Result:  # type: ignore[override]
        self._load()
        labels = kw["labels"]
        self._n += 1
        n = self._n
        b32 = "abcdefghijklmnopqrstuvwxyz234567"
        wt = f"wt-cleana{b32[(n - 1) // 6 % 32]}{'234567'[(n - 1) % 6]}"
        path = self.world.root / "tw" / f"clean{n}"
        path.mkdir(parents=True)
        path.chmod(0o700)
        plain_git(self.world, ["init", "-q", "-b", "main", "."], cwd=path)
        plain_git(self.world, ["fetch", "-q", self.bare, "refs/heads/main"], cwd=path)
        plain_git(self.world, ["checkout", "-q", "-b", "main", "FETCH_HEAD"], cwd=path)
        self.clean_paths[wt] = path
        self._save()
        record = wt_record(
            wt, None, base_dir=str(path.parent), path=str(path), ref=kw["ref"], source="remote",
            labels=sorted(f"{k}={v}" for k, v in labels),
        )  # fmt: skip
        doc = {
            "record": record, "branch_action": None, "bootstrap": None, "reused": False,
            "warnings": [], "dry_run": False,
        }  # fmt: skip
        schemas.validate("wtctl/cli/create.json", doc)
        return _result(doc)

    def remove(self, selector: str, *, actor: str | None = None, timeout: Any = None) -> Result:
        self._load()
        if selector == ROUND_TW:  # a wrong removal of the round throwaway makes ``show`` fail
            shutil.rmtree(self.round_path, ignore_errors=True)
            doc = removed_doc(selector, None)
            schemas.validate("wtctl/cli/remove.json", doc)
            return _result(doc)
        path = self.clean_paths.get(selector)
        if path is None:
            return _error("not_found", 10, "no such record")
        shutil.rmtree(path, ignore_errors=True)
        del self.clean_paths[selector]
        self._save()
        doc = removed_doc(selector, None)
        schemas.validate("wtctl/cli/remove.json", doc)
        return _result(doc)

    def extract(self, selector: str, **kw: Any) -> Result:  # type: ignore[override]
        self._load()
        self.sources[ROUND_TW] = Path(self.round_path)
        return super().extract(selector, **kw)

    def show(self, selector: str, *, timeout: Any = None) -> Result:
        self._load()
        if selector == ROUND_TW:
            if not Path(self.round_path).exists():
                return _error("not_found", 10, "gone")
            doc = wt_record(ROUND_TW, self.round_id, path=self.round_path)
        elif selector in self.clean_paths:
            doc = wt_record(
                selector, self.round_id, role="clean", path=str(self.clean_paths[selector])
            )
        else:
            return _error("not_found", 10, "no such record")
        schemas.validate("wtctl/cli/show.json", doc)
        return _result(doc)


class Hybrid:
    """The throwaway commands go to ``FsWtctl``, everything else to the real (scripted) wtctl."""

    LOCAL = frozenset({"create_throwaway", "remove", "extract", "show"})

    def __init__(self, local: FsWtctl, real: Any) -> None:
        self._local, self._real = local, real

    def __getattr__(self, name: str) -> Any:
        return getattr(self._local if name in self.LOCAL else self._real, name)


# ---- points ------------------------------------------------------------------------------------


GUARD: Any = None  # the child's GuardState, set by main
VIOLATIONS_FILE = "guard-violations.txt"
VIOLATIONS_EXIT = 70


def flush_violations() -> bool:
    """Write the child's guard violations where the test can read them (product code may have
    swallowed the exception); true when there are any."""
    if GUARD is None or not GUARD.violations:
        return False
    out = Path(GUARD.home_root) / "worker" / VIOLATIONS_FILE
    out.write_text("\n".join(GUARD.violations) + "\n")
    return True


def wait_for(path: Path) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while not path.exists():
        if time.monotonic() > deadline:
            raise SystemExit(f"never got {path.name}")
        time.sleep(0.01)


def install_points(spec: dict[str, Any], base: Path) -> None:
    for point in spec.get("points", []):
        name, act, nth = point["name"], point["act"], int(point.get("nth", 1))
        owner, attr, when = POINTS[name]
        targets = [(owner, attr), *ALSO.get(name, [])]
        seen = {"n": 0}

        def fire(
            name: str = name, act: str = act, nth: int = nth, seen: dict[str, int] = seen
        ) -> None:
            seen["n"] += 1
            if seen["n"] != nth:
                return
            flush_violations()  # a kill or a pause may be the last thing this child does
            if act == "kill":
                os.kill(os.getpid(), signal.SIGKILL)
                time.sleep(60)  # never reached: SIGKILL cannot be caught
            (base / f"{name}.reached").write_text("1")
            wait_for(base / f"{name}.continue")

        def wrap(real: Any, when: str = when, fire: Any = fire) -> Any:
            def wrapper(*a: Any, **kw: Any) -> Any:
                if when == "before":
                    fire()
                out = real(*a, **kw)
                if when == "after":
                    fire()
                return out

            return wrapper

        for target, name_ in targets:
            setattr(target, name_, wrap(getattr(target, name_)))


def install_push_log(spec: dict[str, Any], base: Path) -> None:
    mode = spec.get("push_mode")
    real = hgit.HardenedGit.push

    def push(self: Any, *a: Any, **kw: Any) -> Any:
        with (base / "push.log").open("a") as log:
            log.write(f"{os.getpid()}\n")
        if mode == "timeout_lost":
            return Result(("git",), -9, "", "", None, timed_out=True)
        out = real(self, *a, **kw)
        if mode == "timeout_landed":
            return Result(("git",), -9, "", "", None, timed_out=True)
        return out

    hgit.HardenedGit.push = push  # type: ignore[method-assign]


# ---- main --------------------------------------------------------------------------------------


def main(argv: list[str]) -> int:
    spec = json.loads(Path(argv[0]).read_text())
    base = Path(spec["world_root"]) / "worker"
    base.mkdir(exist_ok=True)
    world = SimpleNamespace(root=Path(spec["world_root"]), env=dict(os.environ))
    global GUARD
    GUARD = guard.activate([world.root / "bin"], world.root)  # exec-guarded like the test
    fs = FsWtctl(world)  # type: ignore[arg-type]
    fs.round_id, fs.round_path = spec["round_id"], spec["round_root"]
    fs.bare, fs.branch = spec["bare"], spec["base_branch"]
    fs.index = Path(spec["world_root"]) / "tw" / "index.json"

    real_gateway = confirm_mod._gateway

    def gateway(ctx: Any) -> Any:
        gw = real_gateway(ctx)
        gw.wtctl = Hybrid(fs, gw.wtctl)  # type: ignore[assignment]  # pyright: ignore[reportAttributeAccessIssue]
        return gw

    confirm_mod._gateway = gateway  # type: ignore[assignment]

    def run_pr(self: Any, lease: Any, pr: str) -> None:
        with (base / "cleanup.log").open("a") as log:
            log.write(f"{pr}\n")

    confirm_mod.Cleanup.run_pr = run_pr  # type: ignore[method-assign]
    confirm_mod.PR_LEASE_WAIT = float(spec.get("lease_wait", 30.0))
    install_push_log(spec, base)  # innermost: a point before the push runs before the log line
    install_points(spec, base)
    if spec.get("go"):
        wait_for(Path(spec["go"]))
    from review_respond.cli import main as cli_main

    code = cli_main(spec["argv"])
    if flush_violations():
        return code or VIOLATIONS_EXIT
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
