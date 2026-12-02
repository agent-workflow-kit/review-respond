# Waking `check` from pr-watch events

Status: **live (not run)**. The recipe is written against pr-watch's documented interface (0.34.x: `docs/interface.md`, the Hooks and Config sections, and `schemas/hooks/`) and review-respond's own interface. The wake script below needs `jq` and is tested here against a stub and hostile payloads; nothing was run against a real pr-watch, a real forgectl or a real forge. The live checks are in [Live checks](#live-checks).

This is documentation only. review-respond never imports, calls or detects pr-watch (and never reads its config): it only offers `check --pr`, which anything may run. The wiring lives in pr-watch's config and in one small script you own.

## What it gives you

`check` is the periodic pass that reads comments and starts rounds ([interface: check](interface.md#check)). Cron runs it every 5 minutes. pr-watch can tell you sooner that a PR changed, and a hook can run `review-respond check --quiet --pr <ref>` for just that PR.

- The wake-up is a hint. A round starts only after the PR's eligible comments have been quiet for `settle` (5 minutes by default), so the first wake-up after a comment usually reports the PR as waiting and starts nothing. A later wake-up, or the cron pass, starts the round. Keep the cron block: it is the driver, and this recipe only makes detection earlier.
- Hooks are at-most-once and capped (pr-watch: `hooks.max_per_poll` 50, `max_per_pr_per_poll` 10; the `on-closed` and `on-merged` hooks are exempt from both caps), and a killed `poll` loses its hooks. Cron is also the fallback for every event this recipe misses.
- `check --pr` takes the same pass lease as `check`. A wake-up that arrives while a pass runs exits 0 with `already_running: true` and does nothing; the next pass covers it. Concurrent hook runs are therefore safe, and so is a hook running at the same moment as cron.
- `check` never waits for a round and posts nothing by itself. A reply you confirm later is a new comment event on the PR; comments posted by `pr-comment` (they carry its marker) are never eligible whatever `respond_to_own_comments_prefix` is set to, so review-respond's own replies cannot start a loop.

## Which events

| pr-watch hook | Why it wakes `check --pr` |
|---|---|
| `on-comment`, `on-review_comment` | a new comment: the input of a round |
| `on-review` | a submitted review; only matters when [review bodies](../README.md#review-bodies) are on (inline comments arrive as `review_comment`) |
| `on-pushed` | the head moved; `check` compares it with a pending record's head (`post-attention` `remote_moved`) |
| `on-reopened` | a closed PR is open again |
| `on-closed`, `on-merged` | `check` ends the PR's pending records and stops its rounds |

Not wired, on purpose: `on-ci` (`check` does not read CI state, so the wake-up would change nothing), and the approval, review-request, draft, mergeability, rename, retarget and reachability events.

## pr-watch side

Watch your own open PRs on every host forgectl is logged in to (add `--host <host>` to narrow the watch; `check --pr` does not read `hosts_to_check`):

```sh
pr-watch watch add --mine --open --owner review-respond
```

Then, in pr-watch's config (`~/.config/pr-watch/config.yaml` or a `config.d/` drop-in; each `cmd` is a static string run by `sh -c`, with the event JSON on stdin and no template substitution):

```yaml
hooks:
  on-comment: [{cmd: "/path/to/wake-review-respond", timeout: 120, async: true}]
  on-review_comment: [{cmd: "/path/to/wake-review-respond", timeout: 120, async: true}]
  on-review: [{cmd: "/path/to/wake-review-respond", timeout: 120, async: true}]
  on-pushed: [{cmd: "/path/to/wake-review-respond", timeout: 120, async: true}]
  on-reopened: [{cmd: "/path/to/wake-review-respond", timeout: 120, async: true}]
  on-closed: [{cmd: "/path/to/wake-review-respond", timeout: 120, async: true}]
  on-merged: [{cmd: "/path/to/wake-review-respond", timeout: 120, async: true}]
```

Use a path of your own for the script. The timeout is 120 s because `check --pr` reads the host (`forgectl show`, then the comments); pr-watch's default is 30 s.

## The script

pr-watch gives a hook a cleaned environment (no tokens unless listed in `hooks.env_allow`, only absolute `PATH` entries) and a private working directory, and discards its output. The script therefore sets what cron would set. Fill in the three placeholders: the absolute path of `review-respond`, the absolute path of `jq` (the script needs it and looks it up nowhere else), and the `PATH=` directories of your cron block (absolute directories only, no empty entry) (`review-respond cron install --dry-run` prints the block it would write, and reads, never writes, your crontab).

```sh
#!/bin/sh
# wake-review-respond: a pr-watch hook. stdin is the pr-watch event as JSON.
# Same environment as the cron entry: uncomment this and use the value of cron.env_file, if any.
# It is read before `set -eu`, as in cron, and the hook stops when the file is missing.
# . '/path/from/cron.env_file'
set -eu
# Set after the env file, so that it cannot change them.
RR='/absolute/path/to/review-respond'
JQ='/absolute/path/to/jq'
PATH='/directories/from/your/cron/block'
export PATH
# Export XDG_CONFIG_HOME and XDG_STATE_HOME in the env file when your cron line sets them.
[ -f "$JQ" ] && [ -x "$JQ" ] || exit 127
pr=$("$JQ" -er '.pr | strings' 2>/dev/null) || exit 0
case $pr in
  '' | -* | *[!A-Za-z0-9.:/#_-]*) exit 0 ;;
esac
[ "${#pr}" -le 2048 ] || exit 0
exec "$RR" check --quiet --pr "$pr"
```

How it stays safe:

- Only the PR reference reaches argv, and only after two checks: the character filter above, then review-respond's own parser, which accepts only `host/project#N` or an https PR URL and exits 2 for anything else. The reference starts with a host, never with `-`, and is passed quoted as one word. The script never builds a shell command from payload text.
- Everything else in the payload is untrusted host text (`author.login`, paths, check names) or ids you do not need. It is never read, and it never goes to argv or the environment. A payload that is not JSON, has no `pr`, or has a `pr` that is not a string makes the script exit 0 without running anything, as does a reference longer than 2048 characters (the parser's own limit). A missing, non-executable or non-file (for example a directory) `jq` is different: the script exits 127, so a broken install shows in pr-watch's `hook_run` log instead of passing as a quiet no-op. pr-watch discards the output, so only the exit code is logged.
- Hook exit codes are ignored by pr-watch and the script runs no write command; `check` itself changes only review-respond's own state.
- A PR you do not own (pr-watch can watch others') is reported by `check --pr` as `refused` (`not_yours`) with exit 0; a fork PR gets no round.

## Environment and credentials

forgectl holds the credentials. If it finds them in its own config or the host CLI's login, nothing more is needed. If it reads them from environment variables, the hook does not see them, and `check --pr` fails (exit 12). Either source the same env file as cron (the commented line at the top of the script), or list the variable names in pr-watch's `hooks.env_allow` (pr-watch warns about names containing `TOKEN`, `SECRET` or `KEY`, by design). The env file runs as code inside the hook: it must be owned by you, not group-writable and not other-writable. Keep `HOME` as is: review-respond finds its config and state through `HOME` and `XDG_*`.

## Not verified

- The whole chain against a real pr-watch, forgectl and forge: a comment on a PR, `pr-watch poll`, the hook, `check --pr` (see [Live checks](#live-checks)).
- That `jq` and the other tools of the script are found on your machine; set `JQ` and `PATH` by hand.
- That the cleaned hook environment is enough for your forgectl authentication. It follows pr-watch's documented rules; it was not observed.
- The event payload shape beyond what pr-watch's documentation and schemas say (`pr` is the canonical `host/path#N`). The script reads only `.pr`; the tests use hand-written payloads.
- GitLab, macOS and the cron coexistence beyond the lease rules above.
- Timing: how often a wake-up arrives before `settle` has passed, and how often one is dropped by the caps.

## Live checks

Not run. They need a throwaway repository you own, one open PR of yours, a second account that can comment (listed in your review-respond `reviewers`), forgectl logged in for the host, and the script and hooks above installed. Never use a work repository, and never your real crontab: install nothing with `cron install` for this check, run `check` by hand where noted. Set `HOME` and `XDG_*` to a private directory for review-respond and pr-watch (then log in forgectl there too); with no cron entry installed there, every `check_pass` comes from a hook or from a hand run.

| ID | Steps | Expected |
|---|---|---|
| W-1 | `pr-watch watch add <pr> --owner review-respond`, `pr-watch poll`. The second account posts a comment. `pr-watch poll`. Then `review-respond export --since 10m`. | pr-watch logs a `hook_run` for `on-comment` with exit 0. review-respond's log has a `check_pass` whose `started_at` to `finished_at` falls inside the hook's run, ending at or before the `hook_run` time (`hook_run` is logged when the hook finishes and records its `duration_ms`; a `check_pass` carries no PR; with cron not installed, only the hook can have written it); `review-respond list` shows the PR `waiting`, with no round yet. |
| W-2 | The second account posts three comments quickly. `pr-watch poll`. | Three `hook_run` records. The `check_pass` records of the same minute may show `already_running: true` (a per-pass boolean on each `check_pass` record, not a count and not tied to a PR; attributable to the hooks only because cron is not installed); count those records. No error, no second round. |
| W-3 | Wait past `settle`, then `pr-watch poll` after one more comment, or run `review-respond check --pr <pr>` by hand. | A round starts for the PR (`started_round`). |
| W-4 | Close the PR. `pr-watch poll`. | The `on-closed` hook runs; a pending record of the PR ends and `review-respond list` shows the PR closed. |
| W-5 | Remove the token from the env file and the script's sourcing, with forgectl authenticated only by an environment variable. `pr-watch poll` after a comment. | `check --pr` fails (exit 12) and pr-watch logs the hook as run; with the variable restored (env file or `hooks.env_allow`) it works. This shows the credential rule above. |

Results (fill in; open an issue for a failure, and do not edit an expectation to match what you saw):

| ID | Date | Versions | Result |
|---|---|---|---|
| W-1 to W-5 | not run | | |
