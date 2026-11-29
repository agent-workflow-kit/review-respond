"""A child process that runs the cleanup or ends a round (run as a script, never imported), for
the race tests of tests/test_cleanup_race.py.

Protocol like ``lineage_worker``: ``READY`` once the state is open; it then waits for the ``go``
file; then ``RESULT <detail>`` or ``FAILED <code>``. Arguments: state directory, go file, the
action and its argument. Actions: ``pr <pr>`` (take the PR's lease without waiting and run the
cleanup: ``RESULT skipped`` when it is held, else ``RESULT removed=<ids>``), ``global`` (the pass
lease), ``finish <round id>`` (end the round ``failed`` under its round lease).
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from review_respond.cleanup import Cleanup
from review_respond.errors import CliError
from review_respond.gateway import Gateway
from review_respond.rounds import Rounds
from review_respond.store import (
    Store,
    open_state_dir,
    pass_lease_key,
    pr_digest,
    pr_lease_key,
    round_lease_key,
)


def wait_for(path: Path, seconds: float = 20.0) -> None:
    deadline = time.monotonic() + seconds
    while not path.exists():
        if time.monotonic() > deadline:
            raise SystemExit("go file never appeared")
        time.sleep(0.005)


def say(text: str) -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def main(argv: list[str]) -> int:
    state_dir, go, action = Path(argv[0]), Path(argv[1]), argv[2]
    args = argv[3:]
    store = Store.open(open_state_dir(state_dir), write=True, close_state=True)
    say("READY")
    wait_for(go)
    try:
        cleaner = Cleanup(store, Gateway(dict(os.environ)).wtctl)
        if action == "pr":
            lease = store.try_acquire(pr_lease_key(pr_digest(args[0])), heartbeat=None)
            if lease is None:
                say("RESULT skipped")
            else:
                report = cleaner.run_pr(lease, args[0])
                lease.release()
                say("RESULT removed=" + ",".join(report.removed))
        elif action == "global":
            lease = store.try_acquire(pass_lease_key(), heartbeat=None)
            if lease is None:
                say("RESULT skipped")
            else:
                report = cleaner.run_global(lease)
                lease.release()
                say(f"RESULT swept={len(report.swept)}")
        elif action == "finish":
            lease = store.try_acquire(round_lease_key(args[0]), heartbeat=None)
            if lease is None:
                say("FAILED no_lease")
            else:
                Rounds(lease).to_failed(args[0], "agent_failed", counted=True)
                lease.release()
                say("RESULT finished")
        else:
            say(f"FAILED unknown_action {action}")
    except CliError as error:
        say(f"FAILED {error.code}")
    store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
