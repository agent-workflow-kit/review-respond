# review-respond: interface

Version 0.1.0-design. This document is the single normative source for review-respond's rules. `docs/design.md`, the README and the architecture link to its headings and never restate its tables. Sibling tools are named in the Dependencies section; their own `docs/interface.md` files are normative for them.

## Overview

review-respond answers review comments on pull requests and merge requests that you opened. For each of your open PRs it reads the comments through forgectl, decides which are eligible to start work, and runs one round at a time: it creates a throwaway checkout at the PR head, forks the PR's agent session into it, and gives the fork the eligible comments as fenced data. The fork edits files in the throwaway and reports an artifact (replies, the files it changed or deleted, a proposed commit message). It cannot stage, commit, push or reach the network.

The result is a pending confirmation. `confirm` shows you the diff, then copies only the listed files into a second, clean throwaway, commits there with your identity through hardened git, pushes fast-forward only to the PR head ref, and posts the replies through pr-comment. Every pending confirmation needs a human `confirm`; there is no automatic mode in 0.x.

A PR whose head lives in a fork gets no round of any kind in 0.x. Review bodies (forgectl `reviews`) are read only when `review_bodies.enabled` is true (the default is false); inline and general comments always are. The source reads them when you opt in ([Review bodies (1.x)](#review-bodies-1x)).

review-respond works standalone: forgectl, agent-spawn, pr-comment, wtctl and git are required; jobsctl is optional.

## Dependencies

| Tool | Binding | Used for | Minimum |
|---|---|---|---|
| forgectl | A | `prs`, `show`, `comments`, `access`, `whoami`, `compare`; `reviews` (review bodies, opt-in) | 0.55.2 |
| agent-spawn | A | `list`, `show`, `resume --fork`, `launch`, `wait`, `stop`, `teardown`; `--no-implicit-done` on `resume --fork` and `launch` | 0.34.0 |
| pr-comment | A | `reply`, `resolve` | 0.33.0 |
| wtctl | A | `create --throwaway`, `extract`, `locate` (for `fetch_url`), `remove`, `list`, `label add`, `show` | 0.31.0 |
| claude-session | A, `validate` only | `kinds --kind respond --json` (the sandbox probe) | 0.45.2 |
| git | A | hardened commit, diff and push (see Hardened git) | 2.34 (the `live` suite runs on the floor before 1.0) |
| jobsctl | A, optional | the `respond` queue (`add`, `show`, `cancel`, `resolve`) | 0.32.1 |

### Conditional minimums

The forgectl minimum rises to the release that reports `minimized` on reviews, but only when review bodies are on for some repo (the global `review_bodies.enabled` is true, which covers every repo without an entry of its own, or any `repos.<id>.review_bodies.enabled` is true). The pinned forgectl schemas, fakes and goldens are taken from that release.

| Tool | Needed when | Minimum |
|---|---|---|
| forgectl | review bodies are on for some repo, or `confirm` has an open reply to a review body, whatever the config says (`reviews` with `minimized`) | 0.57.0 |

review-respond does not use pr-watch. Any other program (the harness, cron) may run `review-respond check` as an early trigger; `check` is idempotent.

`validate` checks each dependency's `--version` against the Minimum column and a missing or too-old dependency fails with a message naming its install command. The exceptions (git gets plain text, an absent optional jobsctl passes, claude-session is not required when `sandbox` is `preferred` or `off`, forgectl's higher `reviews` minimum applies only when review bodies are on for some repo) are in `validate` below. claude-session is installed with `uv tool install --link-mode=copy git+https://github.com/agent-workflow-kit/claude-session` (the sandboxed `respond` kind refuses to launch otherwise); a too-old uv tool is upgraded with `uv tool install --reinstall` plus the same flags. A command that needs a dependency exits 12 with `error.code: tool_missing` or `tool_too_old` before doing anything.

## Global flags

| Flag | Meaning |
|---|---|
| `--json` | machine output; every command that prints data supports it (schemas in `schemas/cli/`) |
| `--config PATH` | config file (see Config) |
| `--dry-run` | on `check`, `respond`, `confirm`, `reject`, `edit`, `drop-reply`, `stop`, `prune`, `cron`: show what would happen and change nothing: reads only, no hook runs, no sibling write; `confirm --dry-run` runs steps 1 and 2 and prints the plan |
| `--yes` | skip a confirmation; accepted only with a human actor (a TTY, or `--actor human:<user>`). `--yes`, `--force`, `--allow-sensitive` and `--override-escalation` with an automatic actor exit 2 `human_only`. `confirm`, `edit` and `drop-reply` need a human actor (a TTY, or `--actor human:<user>`), else exit 13 `confirmation_required`; `reject` and `stop` do not |
| `--actor A` | `human:<user>` or `auto:<name>`; the default is `human:<user>` on a TTY and `auto:unknown` otherwise. Every action review-respond takes on its own (a job, `check`, a sweep) records the actor `auto:review-respond`; an `--actor auto:<name>` given by a caller is recorded as given |
| `--override-escalation` | human only; `respond` and `confirm`: every hook that escalates in that call counts as continuing (a veto still vetoes). `confirm` records it in audit; `respond` records it as the log warning `escalation_overridden` (it has no audit action). A plain rerun runs every hook again |
| `--decision-id ID` | repeatable; recorded in audit and passed through to pr-comment by `confirm` |
| `--result-file PATH` | write the `--json` output there atomically, whatever the exit code |
| `--verbose`, `--quiet`, `--version` | as in the design guide |

Global flags go after the subcommand. Free text (a note, a reply, a commit message) is always taken from a file or stdin (`--note-file`, `--body-file`, `--message-file`, `-`), never from argv. Flag durations use the config grammar; `--since` also takes an RFC 3339 time with an offset.

## Exit codes

| Code | Meaning here |
|---|---|
| 0 | success (including a no-op; `check` and `prune` also report `already_running`) |
| 1 | internal error |
| 2 | usage error |
| 10 | not found (PR, round or pending id) |
| 11 | vetoed by a `pre-round` hook (`respond`) or a `pre-push` hook (`confirm`) |
| 12 | failed for a reportable reason (a dependency failed, a push failed, the outcome of a step is unknown) |
| 13 | needs a human (`confirm` without a human actor, a `pre-push` or `pre-round` hook escalated) |
| 20 | refused; `reason` says why |
| 21 | ambiguous selector (an id prefix matches several PRs, rounds or pending records) |
| 22 | `nothing_to_respond`: `respond <pr>` found no eligible unhandled comment |

### Refusal reasons (exit 20)

`live` (an agent working on the PR is live), `busy` (another command holds the PR's lease), `pending_exists` (the PR has a pending confirmation), `round_active` (a round of the PR is queued or running), `round_limit`, `remote_moved`, `diff_changed` (`details.cause`: `expect_mismatch`, `recomputed` or `path_state`), `sensitive_paths` (`details.causes` lists the flag causes), `expired`, `not_pending`, `ineligible` (`details.reason`: `not_yours`, `fork_pr` or `default_branch`), `pr_closed` (the PR is closed or merged). A refusal carries `reason` and `details` in the error envelope. `--yes` never overrides a refusal. A human `--force` overrides only `round_limit`; `live` is never overridden.

### Error envelope

With `--json`, errors print `{"error": {"code", "message", "reason"?, "details"?, "lower_error"?}}` on stdout and the message on stderr. `confirm` and `check` print their result object (`schemas/cli/confirm.json`, `schemas/cli/check.json`) also on exit 12, with the envelope's inner object in an added `error` member; every other command prints the envelope, and so do `confirm` and `check` for the codes raised before any result exists (`tool_missing`, `tool_too_old`, `version_skew`, and `state_unsafe` found while the state is opened; a `state_unsafe` found once `check` has started its pass prints the result object). `lower_error` (`{code, message, reason?, details?}`) carries a sibling's error object when a sibling failed.

### Error codes

| Exit | `error.code` | Notes |
|---|---|---|
| 1 | `internal`, `lease_lost`, `lease_timeout` | |
| 2 | `usage`, `config_invalid`, `human_only` | `human_only`: `--yes`, `--force`, `--allow-sensitive` or `--override-escalation` with an automatic actor |
| 10 | `not_found` | PR, round or pending id |
| 11 | `vetoed` | a `pre-round` hook (`respond`) or a `pre-push` hook (`confirm`) |
| 12 | `tool_missing`, `tool_too_old`, `lower_failed` (with `lower_error`), `all_hosts_failed`, `push_failed`, `reply_failed`, `outcome_unknown`, `identity_missing`, `throwaway_missing`, `state_unsafe`, `version_skew` | |
| 13 | `confirmation_required`, `escalated` | `confirm`, `edit` or `drop-reply` without a human actor, or a `confirm` the human declined; a `pre-push` or `pre-round` escalation |
| 20 | `refused` | `reason` is one of the refusal reasons above |
| 21 | `ambiguous` | an id prefix matching several records |
| 22 | `nothing_to_respond` | `respond` found no eligible unhandled comment |

## Commands

### `check`

The one periodic pass. In order, under the `pass` lease (Concurrency; a second caller exits 0 with `already_running: true`):

1. Resolve your account id per host (`forgectl whoami`, cached for the life of one detection, which is one pass, and not persisted; a persisted cache is the access cache of Eligibility).
2. List your open PRs per configured host and update the stored PR state (Detection).
3. Read the comments of each listed non-fork PR, least recently attempted first within the budget; update the comment records and compute the eligible unhandled comments (Eligibility, Handled set).
4. Start a round for each PR that is due (Settle and round start), oldest due first, while capacity remains (Settle and round start); the `pre-round` hooks run here.
5. Housekeeping: reconcile queued rounds and finalize running rounds whose job is gone (Round states), resolve held jobs of escalated rounds, end `pending` records that expired or whose PR closed and stop rounds of closed PRs (Reject, expiry and closed PRs), run the cleanup (Cleanup), compare the head of every PR with a `pending` record that has a diff (one `post-attention` `remote_moved` per new head, nothing else), tear down forks marked for teardown (Fork lineage).
6. Deliver queued hook events.

`check --pr <pr>` limits the pass to one PR, read the same way (`forgectl show`, then `read_comments`); a PR that is not yours is reported with the error `refused` (`not_yours`) in `prs[]`. It takes the same `pass` lease (the early trigger is dropped while a pass runs; the next pass covers it) and changes no host-wide state other than `installed_at` when none is stored. `check` never waits for a round. It takes the `pr:` lease of each PR step without waiting; a PR whose lease is held is skipped and reported with `lease_held`. Exit 0, or 12 `all_hosts_failed` when no host could be read; a vetoed, escalated or failed PR is a per-PR result (`prs[]` with `state`, `started_round`, `lease_held` and `errors`, a list of `error.code` values such as `vetoed`, `escalated`, `refused` and `lower_failed`; for example `waiting` with `hook_vetoed`), never the exit code. `check` never exits 11 or 13.

Details of the reports: a due PR that got a round is reported `queued` with that round's id in `started_round` (the human output prints `started <round id>`); a due PR over `jobs.max_running` is reported with the state the PR state table derives for it (`waiting`, `capacity`), `started_round` is null and the human output marks it `DUE`. Due PRs start oldest first, by the oldest time one of their eligible comments became unhandled (ties by PR reference), each under its `pr:` lease taken without waiting, and the due rule is decided again from the stored rows under that lease. A round whose job could not be placed (jobsctl refused it, or a detached process could not be started) stays `queued` with its id in `started_round` and its PR carries `lower_failed` (or `internal`) in `errors`; a jobsctl that is installed but older than the minimum starts no round and carries `tool_too_old`. The `check_pass` log event counts the rounds started. A round started in a pass is not reconciled in the same pass (step 5 looks at the others). A host's `warnings` hold `budget_exhausted` (PRs left for the next pass) and `read_failed` (a comment read failed; that PR carries `lower_failed` in its `errors`). A `whoami` that fails outright with `hosts_to_check` unset exits 12 `lower_failed` (forgectl's error as `lower_error`) with the result object (empty `hosts` and `prs`); `all_hosts_failed` is for hosts that were tried. `check --pr` reports a host failure of that PR's host (an unknown account is `identity_unknown`, or the failure code `whoami` reported for the host; the host's `warnings` hold `read_failed` when the one read failed) as `all_hosts_failed`, and exits 10 `not_found` when the host does not know the PR. A forgectl that is missing or too old exits 12 `tool_missing` or `tool_too_old` with the error envelope, since nothing was read. `check --dry-run` takes no lease and calls no sibling: it prints the stored open PRs with their derived state (`hosts` carry the warning `not_read`).

### `respond <pr> [--force] [--include-existing] [--note-file F] [--skill S] [--mode headless|interactive] [--override-escalation]`

Starts a round for one PR now, ignoring the settle delay but not the other rules. It first runs `forgectl show <pr>` (the author's account id must be yours, else exit 20 `ineligible`, `details.reason: not_yours`) and one comment read (Detection, `read_comments`). `--force` ignores the round limit (a human actor only). `--include-existing` applies to that round only: its job also selects every eligible `seen` comment (they become `delivered`; a failed round returns them to `seen`). `--note-file` adds your note to the prompt as trusted text in its own block (at most 8 KiB, else exit 2). On a PR in `waiting` with block `escalated`, `failed`, `stopped`, `no_agent`, `hook_vetoed` or `hook_escalated` a human `respond` clears the block and starts a round (it is not bound by `jobs.max_running`); `round_limit` needs `--force`. Refusals: `live`, `busy`, `pending_exists`, `round_active`, `round_limit`, `ineligible`. Exit 22 when no eligible comment exists, 11 or 13 from a `pre-round` hook, 0 with the round object once the round is created.

Details. `--skill` and `--mode` are stored with the round and replace the config's skill and the headless mode for that round's job only (the skill must match agent-spawn's skill grammar, else exit 2). The note is stored with the PR, named by its sha256, which is the round's `note_sha256`; an empty note (one without a single character that is not whitespace and that the prompt sanitizer keeps: every character it renders as a `<U+XXXX>` marker, such as NUL, U+200B, a variation selector, U+3164 or U+2800, does not count), a note that is not UTF-8, one over 8 KiB, or a `--note-file` that is not a regular file (a FIFO, a directory) exits 2 before anything is read or written; `-` is stdin. The base agent is resolved first (`resolve_base`); a base that is busy is `live`, an answer that cannot be read exits 12 `lower_failed`. The refusals are decided in this order: `round_active`, `pending_exists`, `live`, `round_limit`; the block is cleared and the round created only after all of them and the `nothing_to_respond` check passed, so a refused or empty `respond` changes no block. A placement failure after the round exists (jobsctl refused the job) exits 12 `lower_failed` with `details.round`; the round stays `queued` and the reconcile submits its job again. The block clear, the reset of the PR's read-failure count and the round's creation are one transaction: a failure leaves the block set and no round. A human `respond` on a PR with no base agent (`resolve_base` finds none) and no `respond_fresh` opt-in is not refused: the round is created and its job ends it `failed` (`internal`) with the round warning `no_base_agent` (shown by `show`) and the `job_internal` log warning "no base agent for this PR and `fresh` (respond_fresh) is not enabled"; clearing a `no_agent` block this way only helps when an agent is found by then or `respond_fresh` is on. An automatic actor may run `respond` and clears blocks like a human one; only `--force` and `--override-escalation` are human only. `respond` records no audit entry (the audit actions are the external ones: it starts no push, reply or stop); its `round_state` log events are its record. `respond --dry-run` takes no lease and calls no sibling: it answers from the stored rows (the stored `agent_busy` observation stands for `live`, a PR that is not stored exits 10 `not_found`) and prints the comments a round would answer.

### `list [--state S] [--repo ID] [--waiting]`

PRs and their state (Settle and round start, PR state): `idle`, `settling`, `queued`, `running`, `pending`, `waiting`, `closed`. `waiting` rows carry `waiting_reason`, one of `escalated`, `failed`, `stopped`, `round_limit`, `hook_vetoed`, `hook_escalated`, `no_agent`, `agent_live`, `capacity`. `--waiting` equals `--state waiting`. Each row carries the counts of unhandled eligible, `seen`, ineligible and edited comments, the round count, the base agent and the pending id when one exists. The counts are of comments still on the host: `unhandled` and `seen` count eligible comments, `ineligible` every recorded ineligible one and `edited` those flagged `edited`; a `deleted` comment counts nowhere.

### `show <pr | round id | pending id>`

One object in full. A pending confirmation shows the stored diff, the commit message and each reply, sanitized and marked agent-written, `content_sha256`, the flags (Stored diff), the count of non-ASCII characters in added lines (`non_ascii_added`), in the message (`non_ascii_message`) and in each reply (`non_ascii_replies`, one `{comment_id, count}` per reply), and the comments that were delivered and got no reply (`no_reply_comment_ids`). A round row prints `finalize` (`done`, `busy`, or null) when `show` ran the finalizer, and, for an escalated round, the agent's question (`escalation.reason`, `escalation.summary`, marked agent-written and untrusted). A stored file whose sha256 differs from the record exits 12 `state_unsafe`. Exit 10 when nothing matches, 21 when an id prefix matches several objects. `show` dispatches by prefix (Objects, Values): a full object id (`rd-` or `rp-` plus 4 to 8 characters) is an id, an argument starting `rd-` or `rp-` that holds neither `/` nor `#` and is not an id exits 2 `usage`, and everything else is a PR reference or URL (a host may itself start with `rd-`).

### `pending`

Lists records in `pending`, `pushing` and `pushed`: `id`, `tool`, `action`, `target`, `pr`, `created`, `summary`, `expires`, `state`, `diff_sha256`, `content_sha256`, `files_changed` and `reply_count`. It does not re-check stored files; `show <id>` shows any record, terminal ones too.

### `confirm <id>` (alias `approve`) `[--allow-sensitive] [--expect SHA] [--override-escalation]`

Performs the pending confirmation (Confirm order). Without a TTY and without `--yes --actor human:<user>` it exits 13 and does nothing. `--expect` binds the call to the `content_sha256` that `show` or `pending` printed; a different value refuses with `diff_changed` (`details.cause: expect_mismatch`). `--allow-sensitive` is human only and allows a record whose `flags` are not empty after you saw them. Re-running `confirm` resumes a record in `pushing` or `pushed` (Record).

### `reject <id> [--redo]`

Ends a `pending` record (`rejected`); with `--redo` the round's comments become unhandled again so that the next `check` starts a fresh round (it counts toward the round limit, also after a `remote_moved` refusal). `--redo` also works once on a `rejected` or `expired` record. See the Record tables.

### `edit <id> [--reply COMMENT_ID --body-file F] [--message-file F]`

Replaces one reply or the commit message of a `pending` record. The new text passes the artifact's reply and commit-message checks (see Artifact; then the commit-message procedure). A `COMMENT_ID` that has no reply in the record exits 10 `not_found`; `edit` cannot add a reply. The diff cannot be edited. An edited record is marked `edited` and has a new `content_sha256`. Needs a human actor.

### `drop-reply <id> <comment_id>`

Removes one reply from the pending confirmation, only in the states the Record tables allow. Removing the last open reply of a `pushed` record finishes it (state `done`, `post-confirm` queued) without the thread resolve and without Cleanup, which the next `check` runs, so a reply that can never post (a deleted PR, a revoked token) can always be ended. Needs a human actor.

### `stop <round id>`

Ends a queued or running round through agent-spawn; the closed-PR sweep uses the same rule with actor `auto:review-respond` and `cancel_reason: pr_closed`.

```text
stop(round):
  take lease pr:<pr>
  if round is terminal: exit 0 (no-op, changed false)
  if round is pending: exit 20 pending_exists (hint: reject)
  CAS set cancel_requested_at, cancel_reason (stopped or pr_closed)
  if queued: jobsctl job id stored: `jobsctl cancel <job>` (a refusal `live` means it started: continue as running);
     canceled, or no job submitted yet, or the detached process is gone: -> canceled (cancel_reason)
  if running and agent_id is known: agent-spawn stop <agent_id> --grace <G> --actor <actor>
  (a running job without an agent yet sees the flag before it launches the agent)
  exit 0 with the round (state as stored, cancel_requested_at set)
```

The round ends `canceled` when its job, a finalizer or the queued reconcile maps the stopped outcome (Run outcomes). A `stop` with `cancel_reason: stopped` sets block `stopped` when the round ends; a human `respond` clears it. A running round is never stopped with `jobsctl cancel --force`. Without jobsctl no signal is needed: the detached job reads the flag.

Details. `stop` signals no process: a running round's agent is stopped by agent-spawn (only an id in the `forks` table), a queued round's job by jobsctl. A queued round with a detached job ends at once only when no live process holds the round's lease and the job was started more than 2 minutes ago (the reconcile's rule); otherwise the job reads the flag. A failed `jobsctl cancel` or `agent-spawn stop` exits 12 `lower_failed` and keeps the flag (the job, the finalizer or the reconcile ends the round). A repeated `stop` of a round that still runs asks agent-spawn again and reports `changed: false`. `stop` takes the audit entries of a human decision (`attempted` and the outcome, or one `noop` or `refused` record). The closed-PR sweep (`check`) stops the queued and running rounds of closed or merged PRs: a round that already carries a cancel flag is left to its job, the finalizer or the reconcile, except that a running round flagged `pr_closed` with a recorded fork (an agent id in the `forks` table) is stopped again until an `agent-spawn stop` for it has succeeded (an earlier call may have failed); a successful stop (or an agent that is gone, `not_found`) adds the round warning `agent_stopped` (shown by `show`), after which the sweep leaves the round alone. A round with no agent yet or an unrecorded agent id is never selected again. `stop --dry-run` takes no lease and calls no sibling.

### `cron install|uninstall [--dry-run]`

Writes or removes one managed crontab block (the lines are described in this section). Output `{action, dry_run, changed, replaced, block}` for `install` and `{action, dry_run, changed, block}` for `uninstall`, `block` a list of lines (the block as written or that would be written; for `uninstall` the block removed, `null` when none existed). Exit 0.

The block is exactly: `# review-respond managed v1 every=5m`; `PATH=<dirs>`; `*/5 * * * * [. '<env_file>' &&] [XDG_CONFIG_HOME='<dir>'] [XDG_STATE_HOME='<dir>'] '<absolute review-respond>' check --quiet` (the `. '<env_file>' &&` part only with `cron.env_file`, each `XDG_*` assignment only when that variable is set and not empty at install; they are an inline prefix of the entry, not lines of their own, so they reach no other crontab entry); `# review-respond managed end`. The interval is fixed: there is no interval flag and no env-file flag (the env file comes only from `cron.env_file`, which must be an absolute path). `PATH` is the de-duplicated directories, in this order, of this `review-respond` (the running script, else the first on `PATH`), then of `forgectl`, `agent-spawn`, `claude-session` (agent-spawn resolves it on the `PATH` of the cron environment), `pr-comment`, `wtctl`, `git` and `jobsctl` (when installed) as resolved on the current `PATH` (relative and empty entries dropped), then `~/.local/bin`, `/usr/local/bin`, `/usr/bin` and `/bin` when they exist. `install` first checks that forgectl, agent-spawn, claude-session, pr-comment, wtctl and git are present and new enough (the Minimum column) (exit 12 `tool_missing` or `tool_too_old`); `uninstall` needs no sibling. The `PATH=` line applies to every later entry of the crontab, so put your own jobs above the block.

Rules. A start line is `# review-respond managed v` followed by anything (`v1` today, so a recognizer matches the prefix), the end line is exactly `# review-respond managed end`; trailing spaces, tabs and CR are ignored. Install is idempotent: it replaces the one existing block in place (`replaced: true`) or appends one, and writes nothing when the block is already current (`changed: false`). A crontab with a start line and no end line, an end line before or without its start, more than one start or end line, or a line that looks like a marker but is not exactly one is never changed by either command: exit 2 `usage` with `details.kind: malformed_crontab`; remove the block by hand. A line looks like a marker when it is a comment whose text starts with `review-respond managed` followed by whitespace or the end of the line, with optional leading whitespace and any spacing around the `#` (the pattern `\s*#\s*review-respond\s+managed(\s|$)`), and is not exactly the start or end line; a user comment that starts that way must be reworded, while `# review-respond managedx` is an ordinary comment. Everything outside the block is kept byte for byte; the one addition is a final newline when the written table would not end in one (a table whose block is already current is not rewritten at all, so it gets none). A value that cannot go in the block is refused, never quoted or left out: a control, format, separator or whitespace character a quote, a backtick, `%`, `$`, a backslash or a shell metacharacter (`; & | < > ( ) { } [ ] * ? ! # ^`) in a directory, the binary path, `cron.env_file` or an XDG value, a `:` in a directory, a relative path, a PATH directory that is writable by everyone (mode `o+w`; group-writable is allowed, as Homebrew needs), a line over 999 bytes (exit 2 `usage` with `details.kind: unsafe_value`; messages never carry the value). One exception to that code: every problem with `cron.env_file` (an unsafe character, relative, `~`, too long) is exit 2 `config_invalid`, including a line over 999 bytes that the env file alone causes (it would fit without it); a line that stays too long without the env file is `unsafe_value`. The table is read, the new table computed, the table read again (an edit in between starts over, three attempts), written only on the stdin of `crontab -` (the spool file is never written; `crontab -r` only when the remainder is empty, zero bytes; a remainder of only blank lines is written with `crontab -`) and read back and compared. `crontab`'s own error text is never printed (it can echo crontab lines): a failing or timed-out `crontab` is exit 1 `internal` (after a timeout of the write the message says the crontab may have been changed and to check it by hand), a crontab over 1 MiB or with a NUL byte is not touched (exit 1), no `crontab` program is exit 12 `tool_missing`. There is no lock and no backup. `--dry-run` reads the crontab once and writes nothing (it creates no state directory). `uninstall` removes everything between the markers, including lines someone added by hand inside the block; the output lists at most 16 lines of it (human text is sanitized, the JSON payload is not). The config is loaded for every command except `validate`, so `cron uninstall` also exits 2 `config_invalid` with an invalid config; recovery is `validate` and editing the file.

### `export [--since T]`

Prints the records of `audit.jsonl` and `log.jsonl` as JSON lines (one record per line, the bytes the writers wrote), or, with `--json`, as one array (`schemas/cli/export.json`). Read-only: it opens no writer, writes no log or audit line, takes no lease and changes no stored record; the state directory and database are created and migrated like for every other command if absent. `--since` keeps the records whose `ts` is at or after the time (an RFC 3339 time with an offset, or a duration meaning that long ago). The two files are merged by `ts` (each file in its own order, the audit record first on a tie). Only whole records are printed: a line that is not a JSON object with a valid `ts` (a crashed writer's torn or unfinished last line, a damaged line, a line over 1 MiB) is skipped, (a number too large for a float, such as `1e999`, counts as damage too), and one warning on stderr (not under `--quiet`) counts the skipped lines. A skipped line can hide the record appended directly after a torn line (the two merge into one unreadable line), and each file keeps its own order (`ts` order within a file is whatever the writers appended). Without `--json` the records are written as the merge produces them, not held in memory; a closed reader (broken pipe) ends the output quietly with exit 0. A file that is not a safe regular file is exit 12 `state_unsafe`, as for the writers. The config is loaded first, so `export` also exits 2 `config_invalid` with an invalid config; recovery is `validate` and editing the file.

### `prune [--older-than D] [--dry-run]`

Takes the `pass` lease. Removes finished round and pending records (terminal states only), comment records of closed PRs and their stored files older than the retention age (default 30 days). It also deletes, at the same age, `prs` rows of closed PRs, `forks` rows in `torn_down`, delivered outbox rows, expired `access_cache` rows and lease rows whose holder is gone; it never touches `log.jsonl` or `audit.jsonl`. It prints `{already_running, dry_run, results}`. It removes throwaways labeled `app=review-respond` that are older than one day and whose `round=` and `pending=` labels name only terminal records of this state database (found with `wtctl list --label`); a throwaway naming an id this database does not know is skipped with the warning `unknown_throwaway`. It never touches a record in `pending`, `pushing` or `pushed`, or a live round.

Details of `prune`:

- Order: throwaways, records, rounds, comments, then forks, PRs, `access_cache`, leases and orphan stored files. A removal counts as done for what depends on it later in the same run (the round of a removed record and throwaway goes in the same run); `--dry-run` reports the same way with `would_delete` and takes no lease, calls no `wtctl remove` and changes nothing (it reads `state.db`, the stored files' times and `wtctl list`). It lists the object types it can judge (`throwaway`, `pending`, `round`, `comments`); orphan stored files, fork and PR rows, `access_cache` rows and lease rows are neither listed nor changed. With no state directory it prints an empty result.
- The age is `--older-than` (default `retention.records`) against `ended_at`; a PR's age is the latest time it was listed, read or looked at.
- **Throwaways.** The candidates are the records of `wtctl list --throwaways --label app=review-respond` (at most 500 looked at, the oldest first by `created` since wtctl lists the newest first, so a backlog drains from its old end; the answer must be well formed or the warning `throwaway_list_failed` ends the step). A list that could not be read or that holds more than 500 records is not a complete list: the removals above still run, but no record or round is deleted in that run. A candidate is removed only when all of these hold: it is a `throwaway` record of wtctl with a `wt-` id and a live state; `role` is `round` or `clean`; `round=` names a round of this database and that round is terminal; a `pending=` label, when present, names a record of that round; no record of the round is `pending`, `pushing` or `pushed`; the id is not recorded by a round that is not terminal, by an open record (`throwaway_id`, `clean_throwaway_id`) or by the cleanup row of such a round (so a label never overrides the database); `created` is more than one day ago. The throwaway of a terminal round that never recorded it (`throwaway_id` null: a job killed between `wtctl create` and recording it) is removed by its labels, and a clean checkout the cleanup left too. A candidate that names an unknown round, an unknown or foreign record or a bad `role` is skipped with reason `unknown_throwaway` and the warning `unknown_throwaway` (key: the id; at most 20 per run): it is never removed, however old. Other skip reasons in `results`: `live_round`, `open_record`, `too_young`, `unreadable_age`, `in_use` (wtctl exit 20 `in_use`, no warning), `remove_failed` (warning `throwaway_remove_failed`, key `<id>:<exit or cause>`) and `deferred` (the budget of 120 seconds of wtctl calls was spent, or an earlier call timed out: a pass ends at the first timeout, each call is cut off after 10 seconds). The removal is `wtctl remove <id> --yes --actor auto:review-respond --json`; exit 0 and 10 mean it is gone.
- **Records** (`pending` in `results`): `done`, `rejected`, `expired` and `closed` records that ended before the cutoff, with their replies and the stored directory `files/<id>/`. A record in `pending`, `pushing` or `pushed` is never selected, whatever its age. A record is also kept (skipped with reason `throwaway_pending`) while the `wtctl list` was not read completely or a listed throwaway that this run did not remove carries its `pending=<id>` label or the `round=` label of its round: deleting it first would leave that throwaway naming an unknown record, skipped as `unknown_throwaway` for good.
- **Rounds**: terminal rounds that ended before the cutoff, **of closed or merged PRs only**: a round of an open PR stays, because the PR's counted rounds (`max_rounds`) and its round numbers are read from the rounds table. A round is removed once its record is gone, its fork row is `torn_down` (else skipped with reason `fork_active`) and no throwaway of it can exist (each id it recorded has a final cleanup row or is not in a complete `wtctl list`, and no listed throwaway carries its `round=` label; with a list that could not be read or was truncated at 500 records this is not known, and the round is skipped with reason `throwaway_pending`). Its fork row, its `throwaway_cleanups` rows (cascade) and `files/<round id>/` go with it. The stored lists of an older terminal round of an open PR (`files/<round id>/`) are removed too.
- **Comments** (`comments`, `id` the PR): the comment rows of a closed or merged PR whose last activity is older than the cutoff and that has no round that is not terminal or ended after the cutoff and no open or recent record, and the PR's stored comment bodies and notes (a note a remaining round names is kept). Then the PR row goes when no round, record, comment or fork row refers to it.
- Also deleted at that age: `forks` rows in `torn_down` (by `updated_at`), expired or future-dated `access_cache` rows (the rule of the cache's own read) and lease rows whose holder is verified gone with `holder_gone` (never by expiry alone: a stalled live holder keeps its row).
- **Orphan stored files**, with a grace period of one hour (by the newest modification time of the directory and the files in it, so a file stored again is fresh): `files/rp-*` directories no record names, `files/rd-*` directories of a missing round, and `files/<PR digest>` directories no PR has; and, in a directory of an existing record, the files its row and its replies no longer name (an `edit` or a failed `edit` leaves them). A directory with anything that is not a plain one-link file is left whole with the warning `stored_files_left`; so is one that cannot be removed. At most 1000 directories are looked at per pass, in name order; more than that is the warning `stored_files_truncated` (the same ones come first on every pass, so a directory past the cap waits until earlier ones are gone). Directories with other names are never touched.
- Delivered outbox rows older than the cutoff, except the newest row of each object and reason while the object (a stored record, PR or round) exists: it is the marker of a `once` cause (a `confirm_incomplete` row of a stored record, an `ineligible_comment` row of a stored PR: removing it would let the cause fire again) and it keeps the episode numbers of the object's later `post-attention` events monotonic. An undelivered row is never removed.
- Never touched: `log.jsonl`, `audit.jsonl`, the state database's schema, anything outside the state directory except the throwaways above.

### `validate`

Offline checks, in this order: `config` (`validate` loads the config itself and reports an invalid config as its failed `config` check, code `config_invalid`, exit 12, not exit 2; the other checks still run, and `credentials` is then `skipped`), `state` (the state directory is looked at read-only and never created: absent is fine, an unsafe one fails with code `state_unsafe`; `state.db` is not opened), `dependencies` (each `--version` against the Minimum column, forgectl's against the higher `reviews` minimum when `review_bodies.enabled` is true for some repo; the check's code is `tool_missing` when any required program is absent or does not run, else `tool_too_old`; claude-session is required unless `sandbox` is `preferred` or `off`, jobsctl is optional when absent but a too-old one fails; a present program that is too old fails even when it is not required, so claude-session below its minimum fails `tool_too_old` under `sandbox: preferred` or `off`; a version is read from stdout, else from stderr, and only the first 64 KiB of each is read: a program that prints more is stopped and counts as unreadable; a version that is unreadable or prints `0.0.0` passes with the warning `<tool>_version_unreadable`, tool name with `_` for `-`, and so does an optional jobsctl that is on the PATH but does not answer `--version`), `sandbox` (the probe through `claude-session kinds --kind respond --json`: the profile named `respond`, not the fallback, must report `sandbox_available: true`, else code `sandbox_unavailable` with its `sandbox_problems` (a `sandbox_available` that is null, missing or not the boolean `true` is `sandbox_unavailable` too, with no problems listed when none are given) (at most 5 listed, each cut to 200 characters); an answer that is not that profile, a non-zero exit or output that is not JSON is `sandbox_probe_failed`. It runs nothing inside the sandbox (the deeper probe belongs to the live suite). It is skipped, `ok: true` and `skipped: true`, when `sandbox` is `preferred` or `off` and when claude-session itself is missing or too old, which `dependencies` reports), `cron_path` (skipped, `ok: true` and `skipped: true`, when no managed block is installed or the crontab cannot be read; otherwise every directory of the block's `PATH` exists and the programs `check` runs, review-respond, forgectl, agent-spawn, claude-session, pr-comment, wtctl, git and jobsctl when it is installed, are each an executable file in one of them (a relative directory never counts, and with several `PATH=` lines the last is read, as cron applies it), and an env file the entry sources (`. '<file>' &&`) is a readable regular file, else code `cron_path_invalid` with each problem listed, the env file by its sanitized path; a block that cannot be read unambiguously (the `cron install` malformed shapes) fails with `cron_block_malformed`; `validate` only reads the crontab, with `crontab -l`) and `credentials` (each `hosts.<host>.token_env` variable is set and not empty, code `token_env_unset`, and each `token_command`'s first element resolves to an executable, code `token_command_unresolvable`; it is not run, and no value is ever printed. A bare name is looked up on the `PATH` without its empty and relative entries (those mean the working directory, so they are dropped, also for the programs `validate` runs), and a name with a slash must be an absolute path: a relative one such as `./helper` is unresolvable. The check's code is the first failing one in host order; every failure is listed in the human output). It does not inspect wtctl's configuration: wtctl has no command that prints it, so the README tells you to set wtctl's `prune.protect_labels` to include `app` and to leave `throwaway.max_age` null or longer than `pending_ttl`. Never prompts and never sends anything. Exit 0, 12 on a failed check: the document is printed as usual (`ok: false`), not an error envelope. Besides 0 and 12 only usage and internal errors end `validate` (a bad directory is the `state` check, not an exit). `warnings` lists the config warning codes (for example `sandbox_weakened`) and the unreadable-version warnings.

## Detection and eligibility

### Detection

Per host H in `hosts_to_check` (default: the hosts that `forgectl whoami` lists with a credential), every `check` pass does this:

```text
listing = forgectl prs --host H --author me --state open --limit 1000 --json     (cost 1 per 100 items)
host error -> host failed, nothing on H changes state this pass
upsert every listed PR (state open, head, is_fork, created_at)
if listing.complete: a stored open PR of H that is not listed is read with forgectl show (budget; least recently asked first) to learn closed or merged
work = listed non-fork PRs, ordered by last_comments_attempt_at ascending (never attempted first)
for pr in work while budget(H) allows:      # estimate: 1 + (stored comments of pr) / 100, plus 2 per uncached access lookup
   last_comments_attempt_at = now
   read_comments(pr)
read_comments(pr):         # the one per-PR read: check, check --pr, respond and _job
   forgectl comments <pr>; failed: nothing changes; complete: false: nothing is marked deleted
   update comment records (Handled set), eligibility, last_comments_read_at = now on a complete read
```

There is no cursor and no `updated_at` filter: every pass reads every open PR, least recently attempted first, so a failing PR cannot starve the others, because a host's `updated_at` does not change on every edit, deletion or resolution. A per-host request budget (`limits.requests_per_host`, default 120 per pass; the cost of a read is an estimate, since forgectl reports no request count) bounds a pass. The listing and each `forgectl show` of a possibly closed PR are charged against the budget first. The first `show` of a pass (when the listing was complete and a stored open PR was not listed) and the first comment read of a pass on a host always go ahead, so a budget the listing used up still learns one closure per pass and a PR whose estimate exceeds the whole budget is still read. The unlisted PRs are asked in the order never asked first, then least recently asked (`last_show_attempt_at`, stamped before each `show`), then by reference, so a `not_found`, failing or still-open PR cannot hold the front. PRs not reached are attempted first in the next pass. A failed listing for one host does not stop the other hosts. When a decision needs facts, `forgectl show` supplies the head ref and sha, head repo, fork flag, base, state and draft flag. The start of the first command that reads comments is stored as `installed_at` (Handled set).

A listing of exactly 1000 items (the `--limit`) is treated as `complete: false` whatever it says, since older items may have been cut: no closure is learned from it. A listed item must be open and must be authored by your account on that host (when the account id is known); otherwise the whole host fails with `bad_output`. A stored closed or merged PR that a listing names as open is stored as open again (a reopened PR).

A forgectl read with `complete: false` never marks anything as deleted, and it is not a read: it only raises the stored comment count (the larger of the old and the new count); it does not reset `read_failures` and does not set `last_comments_read_at`. `read_comments` of a fork PR (`refused`, reason `ineligible`, `details.reason` `fork_pr`) or of a PR whose stored state is closed or merged (`refused`, reason `pr_closed`) is refused before any forgectl call. `not_found` for a PR means unknown, never closed: a PR counts as closed only when forgectl reports `state` `closed` or `merged`. Review bodies (forgectl `reviews`) are read only when the source is on ([Review bodies (1.x)](#review-bodies-1x)); a review's inline comments always are.

Every forgectl answer is checked against its pinned schema: each object has exactly its schema's members (a missing or an extra member fails the answer), enums, patterns, URL (`https://`), non-empty logins and RFC 3339 instants are checked (a date such as `2026-13-45T99:99:99Z` is refused), one-line text (refs, paths, logins, titles, labels) refuses control characters, C1 controls, U+2028, U+2029, U+200B, U+200E, U+200F, bidirectional controls and U+FEFF (U+200C and U+200D, the joiners, are allowed), a ref is never empty, and every text must encode as UTF-8 (a lone surrogate fails the host or the read). An answer that does not fit fails its host (a listing) or its read (comments) as `bad_output`. `whoami` naming a host twice (in `hosts`, in `errors` or in both) is `bad_output`.

**Host failure codes.** A failed host (`HostResult.ok` false) has one of a closed set of codes: `whoami_failed`, `identity_unknown` (the host has no `me.accounts` entry and `whoami` gives it a null id or does not list it), `timeout`, `output_too_large`, `exit_N` (forgectl exited with status N and printed no usable envelope), `spawn_failed`, `bad_output`, and forgectl's own plain-name codes, which are the `error_code` enum of its pinned schema (for example `auth_required`, `rate_limited`, `network_error`, `upstream_error`). A host `whoami` reports in its `errors` is a failed host of the pass (with that code) even when `hosts_to_check` is not set; when every host failed, `PassDetection.all_failed` is true. A `whoami` that fails outright (it does not run, times out, exits other than 0 or 12, or prints something that does not fit) with `hosts_to_check` unset makes the host list impossible: detection raises `lower_failed` (exit 12) with forgectl's error as `lower_error`. How `check` reports that is decided in the check Details.

`refresh_pr` (the `forgectl show` of `check --pr` and `respond`) returns the stored PR with the author id the host reported. When your account id is known and the author differs, the PR is not stored: the result has `stored` empty and `not_yours` true, so the caller refuses it with `ineligible` (`not_yours`). When your account id is unknown (`whoami` failed or named no id) nothing is stored: the result has `stored` empty and `account_known` false (`not_yours` means nothing then), and the caller must treat it as a failure with the code `identity_unknown`.

### Eligibility

A comment is eligible when all of these hold:

1. Its author id is not your own account id on that host. A comment from your own account whose body pr-comment posted is `own` whatever the prefix; the marker is matched as pr-comment defines it (its Marker detection): the last non-empty line of the body, ignoring trailing whitespace and one forgectl dedupe line, is the marker, so a body that only quotes the marker elsewhere does not match. Opt-in `respond_to_own_comments_prefix` (default off; for example `/awkit`) admits your other own comments that start with the prefix.
2. Its author id is not null (else `unknown_author`), `author.is_bot` is exactly `false` (`null` counts as a bot), and the author is not in `bot_authors`.
3. The author id is in `reviewers` (entries `<host>:<id>`, split at the last `:`; a per-repo `reviewers` list replaces the global one), or `forgectl access <repo> <login>` reports `write_access: true`. A `null` or `false` answer is not eligible. Answers are cached per (repo, author id) for `access_cache_ttl` (default 1 hour); a cached answer is used only when the comment's login equals the stored login (a renamed or re-registered login is a miss).
4. The PR is yours, open and not a fork (`head.is_fork` is false and `head.repo` equals the PR's repo; a null `is_fork` counts as a fork). A closed, merged or fork PR has no eligible comment; review-respond does not read the comments of a fork PR.
5. The thread is not resolved, the comment is not deleted and it is not minimized. Draft comments are not skipped.

A comment gets the reason of the first rule it fails, in this order: `unknown_author`, `own`, `bot`, `resolved`, `minimized`, then the reviewers list and write access (`no_access`, `unknown_access`). Resolved and minimized comments therefore never cost an access lookup (this order is checked before the lookup and differs from the numbered list above, which lists the conditions, not a reporting order).

A null access answer is cached for the TTL like any other; a failed lookup (an error, bad output, or the budget ran out) is not cached. `unknown_access` also covers an author with no usable login (one that does not match forgectl's login grammar; such a login is never passed to `forgectl access` and costs no budget) and an answer that fails the pinned schema. Access lookups spend the host's budget first come, in comment order, 2 each; an author whose lookup the budget cannot afford is `unknown_access` for that read and is retried on a later read (not cached), so a pass is bounded and a flood of distinct commenters delays, never bypasses, the check. A budget exists only while a host pass runs; a read outside a pass gets a fresh one. `read_comments` fails `lower_failed` with `identity_unknown` (or the `whoami` failure code) before it reads or stores anything when your account id on the host is unknown.

An ineligible comment is recorded with its reason (`own`, `bot`, `unknown_author`, `no_access` (`write_access: false`), `unknown_access` (null, a failed lookup or the budget ran out), `resolved`, `minimized`) and never reaches a prompt. `show` lists them. With `post-attention` reason `ineligible_comment` enabled (`attention.ineligible_comment`, default off) the first comment of a PR that is ineligible as `unknown_author` or `no_access` fires one hook event (once per PR; the Hooks section lists the reasons that never fire it).

### Handled set

review-respond stores, per comment id (the full forgectl id, for example `gh:rc:<node id>`), the body sha256, the last `updated_at`, the state, the round, `delivered_sha256`, `handled_sha256`, `delivered_from`, `first_seen_at`, and an eligibility flag with its reason (`eligible`, `reason`), re-evaluated on every read; an ineligible comment leaves `seen` or `unhandled` only by resolution of its thread. Ids of different kinds never collide. The states are `seen`, `unhandled`, `delivered`, `handled` and `deleted`; "unhandled" in prose means the state `unhandled`. A comment is **handled** when a round produced a valid artifact and the pending confirmation was recorded in one transaction, or when its thread was resolved.

| From | Event | To |
|---|---|---|
| (none) | first stored, host `created_at` before `installed_at` | `seen` |
| (none) | first stored, otherwise | `unhandled` |
| `seen` | the job of an `--include-existing` round selects it | `delivered` (`delivered_from: seen`, `round`, `delivered_sha256`) |
| `unhandled` | a job selects it into a prompt | `delivered` (`delivered_from: unhandled`, `round`, `delivered_sha256`) |
| `delivered` | its round becomes `pending` | `handled` (`handled_sha256` equals `delivered_sha256`) |
| `delivered` | its round ends `failed`, `canceled` or `escalated` | its `delivered_from` state |
| `handled` | its record ends `rejected` without `--redo`, `expired`, `closed` or `done` | `handled` (no change) |
| `handled` (by round R, `handled_reason` null) | `reject --redo` of R's record (`pending`, `rejected` or `expired`) | `unhandled` |
| `handled` | its current body hash differs from `handled_sha256`, its thread is unresolved, its author is still eligible and no record of the PR is open | `unhandled`, `edited: true` (`round`, `delivered_sha256` and `delivered_from` cleared) |
| `seen`, `unhandled` | its thread is resolved | `handled` (`handled_reason: resolved`, `edited: false`) |
| `handled` (by round R) | its thread is resolved | `handled` (no change: no `handled_reason` is added, so `reject --redo` of R still returns it) |
| any but `deleted` | absent from a read with `complete: true` | `deleted` (terminal) |

Notes. A comment cut from a prompt by the budget is never `delivered`. A `delivered` comment that is edited, resolved or deleted during its round keeps `delivered`; the round's end moves it, and the next read applies the other rows. `installed_at` is the local time at the start of the first command that read comments (any `check`, or `respond`); a comment first stored with a host `created_at` before it is `seen` (installing review-respond never answers old comments), any later comment is `unhandled`; `list` shows the `seen` count. A host clock that is off by seconds can classify a comment posted in those seconds either way; that is accepted. A thread that someone un-resolves after review-respond recorded it `resolved` stays `handled`, and a comment edited while its thread was resolved becomes `unhandled` (`edited: true`) at the first read that finds the thread unresolved, because `handled_sha256` was fixed when the thread was resolved; review-respond answers new and edited comments only, and never un-resolves a thread. A changed `updated_at` with an equal hash does nothing. A deleted comment drops out of prompts and is never retried; a pending reply to it is skipped (Replies). A thread resolved by someone else removes its comments from prompts and a pending reply to it is skipped. **Settle timestamp:** `settle_ts(c)` is the local time review-respond first stored the comment's current body hash (an edit restarts it), so host clock skew does not matter. The one-hour ceiling of the due rule counts from `unhandled_since(c)`, the local time the comment last became `unhandled` (for a comment stored before that was recorded, `first_seen_at`). An edit of an unhandled comment never moves it, so edits cannot hold a PR in settling beyond an hour; a comment that enters `unhandled` from another state (an edit of a `handled` comment, a released or redone round) starts a fresh settle window and a fresh ceiling. A comment whose `unhandled_since` is in the future (the clock went backwards) is never old. A comment edited while its round is running or its record is open keeps `delivered` or `handled`; the edit is acted on after the record ends (the `handled` to `unhandled` row), and `confirm` skips its pending reply (Replies).

### Settle and round start

A PR is **due** when this holds:

```text
due(pr):
  pr is open and not a fork
  and eligible_unhandled(pr) is not empty
  and no round of pr is queued or running
  and no record of pr is pending, pushing or pushed
  and pr.block is null
  and counted(pr) < max_rounds        # else set block round_limit and fire post-attention round_limit once
  and resolve_base(pr) is an agent or a fresh-session opt-in (repos.<id>.respond_fresh)   # else set block no_agent
  and not agent_busy(pr)
  and (now - max(settle_ts(c) for c in eligible_unhandled(pr)) >= settle
       or now - min(unhandled_since(c) for c in eligible_unhandled(pr)) >= 1h)  # the second bound is a constant and counts from when the comment last became unhandled: edits cannot hold a PR in settling
```

`agent_busy(pr)`: the base agent or the PR's base fork has status `launching`, `live` or `tearing_down`, or a promotion pending.

`check` computes it with `agent-spawn show` of the base agent (or from the `list` answer that found it) and stores the observation with the PR; `list` and `show` print the stored value. An agent-spawn answer that cannot be read counts as busy, the PR reports `lower_failed` and nothing is set or cleared for it in that pass.

`check` starts due rounds, oldest due first, while the number of `queued` and `running` rounds over all PRs is below `jobs.max_running` (default 1), in both placements (with jobsctl the queue's own cap applies as well). A due PR over that number is `waiting` with `capacity`. A human `respond` is not bound by `jobs.max_running`. A round's prompt holds the eligible unhandled comments at the moment its job starts.

**Counting.** A round is **counted** when its run started: agent-spawn reported an outcome other than `not-started` (exit 0 after a run, 13 from the session phase, 14 to 18), or `agent-spawn show` gives its run a non-null `first_working_at`. Every counted round counts, including a stopped one that started and the round after `reject --redo`. The PR's limit is reached when the number of counted rounds is at least `max_rounds`. At the limit, `post-attention` reason `round_limit` fires once per block episode; only `respond --force` or a higher `max_rounds` continues.

**Stored PR block** (`prs.block`, null or `{reason, set_at, comment_set_sha256}`) keeps escalated, failed, stopped, limited, agentless and vetoed PRs from re-firing. `comment_set_sha256` is the sha256 of the sorted eligible unhandled comment ids joined by `\n`.

| Block reason | Set when | Cleared when |
|---|---|---|
| `escalated` | a round ended `escalated` (the agent asked for input, or a lower hook escalated its launch) | a human `respond` |
| `failed` | a round ended `failed`, or the third consecutive `read_failed` cancel | a human `respond` |
| `stopped` | a round ended `canceled` with `cancel_reason: stopped` | a human `respond` |
| `round_limit` | a due check finds the limit reached | a human `respond --force`, or `max_rounds` raised above the count |
| `no_agent` | the due rule finds no agent and no fresh-session opt-in | `check` finds an agent again (`resolve_base`), or a human `respond` |
| `hook_vetoed` | a `pre-round` hook vetoed | a human `respond`, or the set of eligible unhandled comment ids differs from `comment_set_sha256` (a new comment), or an eligible unhandled comment was edited after the block was set (its `settle_ts` is newer than `set_at`) |
| `hook_escalated` | a `pre-round` hook escalated | a human `respond`; the hook runs again unless `--override-escalation` is given |

A failed round sets block `failed`; a human `respond` starts a new round. There is no automatic retry.

Notes on the stored block and the due rule:

- A PR whose comment records are not current is never due and has no block set or cleared. The records are current from the end of the transaction that applies a complete comment read until the next complete read is stored; the state shown by `list` and `show` is still derived from the records as they are.
- A fork PR derives `idle`: the documented waiting reasons have none for it and it never gets a round in 0.x.
- `block.set_at` is stored as epoch seconds; `list` and `show` print it as RFC 3339 like every other timestamp.
- A human `respond` cannot clear `round_limit`: only `respond --force` or a raised `max_rounds` does.
- An edit is detected by time: a comment that existed when the block was set has a `settle_ts` at or before `set_at`, and an edit gives it a newer one, which clears `hook_vetoed`.

**PR state** (derived, the first matching row wins; `list` and `show` print it):

```text
if host state is closed or merged                  -> closed
elif a round of the PR is queued                   -> queued
elif a round of the PR is running                  -> running
elif a record is pending, pushing or pushed        -> pending
elif block is set                                  -> waiting (waiting_reason = block.reason)
elif no eligible unhandled comment                 -> idle
elif agent_busy(pr)                                -> waiting (waiting_reason = agent_live)
elif neither settle bound has passed                  -> settling
else                                               -> waiting (waiting_reason = capacity)
```

`pre-round` hooks run after the due rule and before the round row is created (Hooks). A veto creates no round, sets block `hook_vetoed`, leaves the PR `waiting` (`hook_vetoed`) with `vetoed` in its `errors` (exit 0) and makes `respond` exit 11. An escalation creates no round, sets block `hook_escalated`, fires `post-attention` reason `escalated` with `details.cause: hook`, leaves `check` at exit 0 and makes `respond` exit 13.

## Rounds

### Round states

A round has the number `number` (1 for a PR's first round, incremented for every new round of the PR, comment-triggered or `respond`). Every transition is a compare-and-set on the round's `rev` (Concurrency).

| From | Event | To | Same transaction |
|---|---|---|---|
| (none) | the due rule holds (or a human `respond`), the `pre-round` hooks continued | `queued` | round row (`number`, `base_agent_id`, `trigger`, `forced`, `include_existing`); then the job is submitted and its job id (jobsctl) or the detached start time stored |
| `queued` | `_job` finds `cancel_requested_at` set | `canceled` (the stored `cancel_reason`) | not counted |
| `queued` | `_job` reads the PR closed or merged | `canceled` (`pr_closed`) | not counted |
| `queued` | `_job`'s PR or comment read failed | `canceled` (`read_failed`) | not counted; no block, so the next due `check` starts a new round, until the third consecutive `read_failed` of the PR sets block `failed` (`prs.read_failures` is the same counter `check` raises for its own failed comment reads; a complete comment read, a round of the PR that reaches `running` and a human `respond` reset it) and queues `post-attention` `failed` once (`details.round_id` only) |
| `queued` | `_job` selects no comment (or the PR is a fork or not yours, defensive) | `canceled` (`nothing_to_respond`) | not counted |
| `queued` | `_job` cannot build what the round needs before it delivers anything: the prompt cannot fit `limits.prompt_bytes` even for one comment (`over_limit`), the session settings are refused, or the stored note is unreadable | `failed` (`internal`) | not counted; block `failed`; `post-attention` `failed` queued (the ending transition's step, like every other `failed` end); no comment delivered |
| `queued` | `_job` re-read the PR and the comments and selected at least one comment | `running` | `head_sha`; each selected comment `delivered` with `delivered_sha256` and `delivered_from` |
| `queued` | `stop` or the closed-PR sweep: the jobsctl job was canceled, or no job was submitted yet, or (detached) the job process is gone | `canceled` (`stopped` or `pr_closed`) | not counted |
| `queued` | queued reconcile (below): the job is terminal or gone and the round is still `queued` | `failed` (`job_lost`), or `canceled` (stored `cancel_reason`) when `cancel_requested_at` is set | not counted |
| `running` | the run ended `done`, the artifact validated, the stored diff was built | `pending` | pending record; delivered comments `handled`; `post-pending` queued |
| `running` | agent-spawn exit 13 (Run outcomes) | `escalated` | delivered comments back to `delivered_from`; block `escalated`; the report's reason and summary stored; `post-attention` `escalated` queued |
| `running` | `cancel_requested_at` is set and the run ended stopped, or the job saw the flag before it launched the agent | `canceled` (stored `cancel_reason`) | delivered comments back to `delivered_from`; block `stopped` when `cancel_reason` is `stopped` |
| `running` | any other end (Run outcomes, including `job_lost` and `job_terminated`) | `failed` | delivered comments back to `delivered_from`; block `failed`; `post-attention` `failed` (or `job_lost`) queued |
| `pending` | its record reached `done` | `confirmed` | (the record's transaction) |
| `pending` | its record became `rejected`, `expired` or `closed` | `rejected`, `expired` or `closed` | (the record's transaction) |

Terminal states: `confirmed`, `rejected`, `expired`, `closed`, `escalated`, `failed`, `canceled`; they are immutable. A round stays `pending` while its record is `pending`, `pushing` or `pushed`. When `cancel_requested_at` is set, the stored `cancel_reason` is the round's cancel reason whichever other cancel reason the job saw (a `stop` flag wins over `pr_closed`, `nothing_to_respond` and `read_failed`). A `_job` whose `start` selects no comment ends the round `canceled` (`nothing_to_respond`), not counted and without a block. Cleanup of throwaways and forks for every terminal round: Cleanup. An `escalated` round is never retried: `post-attention` reason `escalated` fires; `show <round>` prints the agent's question (`escalation.reason`, `escalation.summary`, untrusted; each is stored cut to 4096 UTF-8 bytes at a character boundary, and the printed text is sanitized first (control characters become `<U+XXXX>`) and then cut to at most 4096 characters, never inside a `<U+XXXX>` marker); `respond <pr> --note-file F` starts a new round from the PR's base, so the note must carry the answer in full.

`check` housekeeping reconciles queued rounds under the PR's `pr:` lease:

```text
reconcile_queued(r):                       # r.state == queued
  if a live process holds the round: lease: skip      # _job is running or about to run
  if no job id and no PID is stored:       # check crashed between the round row and the submission
     if now - r.created < 2 minutes: skip
     submit the job again (jobsctl: the same --unique-key makes add idempotent; detached: start it again)
  elif jobsctl:
     j = jobsctl show <r.job_id> --json
     j.status in (queued, starting, running, held): nothing      # a held job keeps the round queued; stop cancels it
     j is terminal (done, failed, canceled) and r is still queued: -> failed (job_lost), or canceled when cancel_requested_at is set
  else (detached):
     the start time is over 2 minutes ago, no process holds the round: lease, and r is still queued: -> failed (job_lost), or canceled as above
```

A jobsctl job that ends without running `_job` (`missing_env`, `spawn_failed`, `lost`, a `pre-start` veto, a human `jobsctl cancel`) therefore ends the round `failed` (`job_lost`) at the next `check`, sets block `failed` and fires `post-attention` `job_lost` once. A job held by jobsctl (`manual`, or `escalated` by a jobsctl `pre-start` hook) keeps the round `queued`; `stop` or `jobsctl release` or `cancel` continues. A jobsctl job that jobsctl no longer knows (`not_found`) counts as gone. A job id stored for a round while jobsctl is not installed any more, or an answer that cannot be read, decides nothing (a warning is logged, the round stays `queued`). Resolving the held job of an `escalated` round looks at the rounds that ended in the last 24 hours (a terminal round cannot carry a mark that it was resolved). When a round ends, its prompt file, its generated profile and the output file of a detached job are removed, and after an `agent_gone` end the PR's base agent is reset (`base_lost` is logged).

The reconcile and the rest of the housekeeping log these warnings (log events, not report fields): `jobsctl_unusable` (jobsctl is on the PATH but prints no usable version: the job runs detached), `job_resubmitted`, `jobsctl_unavailable` (jobsctl cannot be run for a stored job), `jobsctl_unreadable` (its answer cannot be read), `submit_failed`, `job_resolve_failed`, `housekeeping_failed` (one round's housekeeping failed; the pass goes on), and the cleanup's own (Cleanup): `unknown_throwaway`, `throwaway_unreadable` (the cleanup's `wtctl show` of a recorded throwaway cannot be read, with the throwaway id as key; the job and the finalizer also log it, without a key, when the throwaway of their own round cannot be read), `throwaway_remove_failed`, `throwaway_stuck`, `throwaway_list_failed`, `stored_files_truncated` (`prune` only), `temp_file_left` and `job_cleanup_failed` (a job's cleanup raised). The stored-diff stage also logs `clean_remove_failed` (its clean checkout could not be removed or its row not marked; the cleanup retries) and the job logs `root_unknown` (the round's throwaway root cannot be found when the artifact is judged). The job also logs `pending_recorded` (the round became `pending` with its record), `pending_not_recorded` (the round was no longer `running` when the record was to be written: the record's files are removed and nothing is recorded), `pending_label_failed` (the `pending=<id>` label could not be put on the round throwaway; the record stays) and `record_files_left` (the files of a record that was not recorded could not be removed; the cleanup removes them).

`check`, `show` and `confirm` run the finalizer for a `running` round whose `round:` holder is verified gone (the lease is taken with `try_acquire` only: a live holder, even a stalled one, is skipped; `check` finalizes every running round, `check --pr` those of its PR, `show <round id>` the one round and prints `finalize`: `done` when it looked at the round under the lease, `busy` when a live process held it, null for a round that is not running or a database newer than this binary):

```text
finalize(r):
  if r.agent_id is null:
    cands = agent-spawn list --label round=<r.id> --label owner=review-respond --json
    accept c only if (fork: c.forked_from == r.base_agent_id) or (fresh: c.run_kind == respond and c.cwd == realpath(round throwaway))
    exactly one accepted: record it as r.agent_id
    none: -> failed (job_lost)
    several: record none, mark none for teardown (teardown acts only on the forks table), -> failed (job_lost), warning ambiguous_fork with the candidate ids
  a = agent-spawn show r.agent_id --json
  if a.status in (launching, live, tearing_down) or promotion pending: leave r running (try again next pass)
  else finish_round(r, outcome of a.runs[-1])
```

### Run outcomes

One table maps every exit of `resume`, `launch` and `wait`, with the result's `phase`, `outcome` and `end_reason`, into the round. The `_job` column is the job's exit code; it only feeds jobsctl, the round row is the truth (0 pending recorded or canceled, 12 failed, 13 escalated, 1 internal).

| Exit (command) | Condition | Round state | `failure.reason` | Counted | `_job` exit |
|---|---|---|---|---|---|
| 0 (`resume`, `launch`) | the run started | stays `running`, agent id and forks row recorded | | per Counting | (continues) |
| 0 (`wait`) | outcome `done`, artifact valid, diff built | `pending` | | yes | 0 |
| 0 (`wait`) | outcome `done`, validation or diff failed | `failed` | `artifact_missing`, `artifact_invalid`, `implicit_done`, `empty_result`, `diff_failed` | yes | 12 |
| 10 (`resume`) | base agent not found, torn down or `session_missing` | `failed` | `agent_gone` (the base is reset) | no | 12 |
| 10 (`wait`) | the fork's own id is unknown | `failed` | `agent_lost` (the base is kept) | per Counting | 12 |
| 11 | a claude-session `pre-launch` hook vetoed | `failed` | `vetoed` | no | 12 |
| 12 | launch failed, `not-started`, `no_run`, `tool_missing`, with `cancel_requested_at` set | `canceled` | | no | 0 |
| 12 | the same, any other case | `failed` | `launch_failed` | no | 12 |
| 13 | session phase (report `blocked` or `needs-input`) | `escalated` | | yes | 13 |
| 13 | launch phase (envelope `code: escalated`, a lower hook) | `escalated` (`details.cause: hook`) | | no | 13 |
| 14 | `exited-unreported`, after agent-spawn's single automatic report resume (the resumed run's outcome maps by its own row) or when none ran | `failed` | `unreported` | yes | 12 |
| 15 | `killed` with end reason `stopped` or `forwarded_*` and `cancel_requested_at` set | `canceled` | | yes | 0 |
| 15 | `killed`, any other case | `failed` | `agent_failed` | yes | 12 |
| 16 | `timeout` | `failed` | `timeout` | yes | 12 |
| 17 | `lost` | `failed` | `agent_lost` | yes | 12 |
| 18 | `failed` | `failed` | `agent_failed` | yes | 12 |
| 20 | refused (`live`, `tearing_down`, `third_party_cwd`, `third_party_run`, `tainted`) | `failed` | `refused` | no | 12 |
| 1, 2, 21, 22 | internal, usage, ambiguous (22 cannot occur: no wait timeout is passed) | `failed` | `internal` | no | 1 |
| 130, 143 (`wait`) | the child got the process group's signal | re-read `agent-spawn show` and map its last run; never an outcome by itself | | | |
| (SIGTERM of `_job`) | without `cancel_requested_at` | `failed` | `job_terminated` | per Counting | 12 |
| wtctl `create --throwaway` | any non-zero exit (the sibling error in `lower_error`) | `failed` | `throwaway_failed` | no | 12 |
| (none) | job gone, no agent found (finalizer or queued reconcile) | `failed` | `job_lost` | no | |

An exit code, or a command and code pair, that the table does not name ends the round `failed` with `internal` (not counted unless the run reached `working`; `_job` exit 1). SIGTERM of `_job` with `cancel_requested_at` set ends the round `canceled` (the stored `cancel_reason`; `_job` exit 0). Exit 0 of `wait` with a run outcome other than `done` is `internal` (the artifact is not read); the outcome is the run's own (for a signal exit, the one of the last run in `show`).

The closed `failure.reason` values are `throwaway_failed`, `launch_failed`, `vetoed`, `refused`, `agent_gone`, `unreported`, `agent_failed`, `agent_lost`, `timeout`, `job_terminated`, `job_lost`, `artifact_missing`, `artifact_invalid`, `implicit_done`, `empty_result`, `diff_failed` and `internal`. An invalid artifact carries a closed `failure.detail` (Artifact).

### Fork lineage

review-respond keeps a **base agent** per PR (`prs.base_agent_id`). It acts (resume, stop, teardown) only on agent ids in its own `forks` records: label searches only find candidates, never select its own forks and never cause a teardown. The original agent is never torn down, stopped or labeled by review-respond.

```text
resolve_base(pr):
  if pr.base_agent_id:
     a = agent-spawn show <pr.base_agent_id> --json
     exit 10 or status torn_down: pr.base_agent_id = null (the confirmed context is lost; warning base_lost)
     else return a
  if the PR reference is too long for a label (Labels): cands = []
  else cands = agent-spawn list --label pr=<pr> --json
  keep c only if c.agent_id is not in forks, c.repo == pr.repo, c.worktree is not null,
     wtctl show <c.worktree.record_id> --json has branch == pr.head_ref, and c.run_kind is not third-party-reading (a kind in `review`, `gate-check`, `respond`)
  preferred = [c for c in cands if label owner=<prefer_owner>]
  return newest(preferred) or newest(cands) or FRESH if opted in (repos.<id>.respond_fresh) or NONE
```

A label is not authenticated, so the match is verified against the worktree and branch as above; among equal candidates the most recent wins. The third-party-reading kinds are `review`, `gate-check` and `respond` (architecture section 5.3, kinds table); an unknown kind name gets the review profile and so counts as one. Taint is not a filter here: a tainted original is a valid base, because a `respond` fork reads third-party text; agent-spawn refuses a resume that must not happen, which surfaces as exit 20 `tainted` at round time. A `wtctl show` that cannot be read (timeout, any exit but 0 and 10, not JSON) on a candidate no earlier candidate beat decides nothing: `resolve_base` returns `unknown`, stored with `agent_busy` 1 and reported `lower_failed`, never none or a fresh session. Each round forks the base agent into the round's throwaway. The lineage updates are transactional:

```text
lineage updates (forks table states: base, round, teardown_pending, torn_down):
  agent id recorded (_job): round fork row role round
  record pushed (with a diff) or done (without): pr.base_agent_id = round fork; previous base fork (if ours) -> teardown_pending   [same transaction]
  terminal rounds and closed PRs: Cleanup
  check: for each teardown_pending: agent-spawn teardown <id> --actor auto:review-respond; exit 0 or 10 -> torn_down;
         20 with reason live -> agent-spawn stop first, retry next pass (any other exit 20 reason: a failed pass, no stop); after 3 failed passes post-attention teardown_refused once
```

With no original agent, a PR in a repo opted in with `repos.<id>.respond_fresh: true` gets a fresh `respond-to-review` session in the round's throwaway; after a confirm it is the base like any other fork. A fresh session knows the PR only from the comments and the files. A fork PR gets no round of any kind in 0.x (Eligibility).

### Cleanup

Throwaway removal and fork teardown marks are not listed per transition. One idempotent rule runs in the same command after the transaction of a terminal transition and again in every `check` until it succeeds. A throwaway is removed only when everything it belongs to is terminal, so a `pushing` record never loses its throwaways, and only under its PR's `pr:` lease: a command that ends a record or round already holds it, and `check` takes it without waiting and skips the PR's throwaways when it is held (a running `confirm` keeps its clean checkout).

```text
cleanup (after a terminal transition, and in every check):
  for each throwaway labeled app=review-respond (a round= id this database does not know: skip, warning unknown_throwaway):
     its round (round=) is terminal and its record (pending=), if any, is terminal -> wtctl remove (exit 20 in_use: retried next check)
     a clean checkout (role=clean) whose record is pending or pushed (not pushing) -> wtctl remove
  for each terminal round: its round fork -> teardown_pending, unless the fork is the PR's base
  for a closed or merged PR with no queued, running or pending round: the base fork -> teardown_pending
```

Details of the rule:

- A throwaway is selected only by the id the round recorded (`throwaway_id`), never by a label: a label is not authenticated, so a throwaway someone labeled `app=review-respond` that no round recorded is never removed. Before the removal `wtctl show <id>` must return this round's throwaway (`object_type` `throwaway`, the same `id`, and the labels `app=review-respond`, `role=round` and `round=<round id>`); any other record is skipped for good with the warning `unknown_throwaway` (key: the id). A record `wtctl` no longer holds (`show` exit 10, or a tombstone state) counts as removed. An unreadable `show` decides nothing and is retried: a timeout, a cut-off answer, an answer that is not JSON and an answer that is no record (no string `id`, `object_type` and `state`, for example `{}` or an error envelope) are all unreadable; only a well-formed record that disagrees (`id`, `object_type` or labels) is skipped for good. A throwaway id that two rounds recorded belongs to the round that wrote its cleanup row first; the other round is never acted on, and is warned `unknown_throwaway` only when both rounds are selected in the same pass.
- The removal is `wtctl remove <id> --yes --actor auto:review-respond --json`. Exit 0 and exit 10 mean it is gone. Exit 20 with reason `in_use` is the expected answer while the fork still runs: it is retried in every `check` without a warning. Any other answer (another reason, another exit, a timeout, a cut-off answer) is retried the same way with the warning `throwaway_remove_failed` (key `<id>:<exit or cause>`). A pass looks at no more than 20 throwaways per PR, the one attempted least recently first (one never attempted first of all), so a large backlog is worked off over several passes and throwaways that stay pending cannot starve the ones behind them. The PR's `pr:` lease is held for the whole pass, so a pass is bounded: it has a budget of 12 seconds of wall-clock time, every cleanup `wtctl show` and `wtctl remove` is cut off after 10 seconds or at the budget that is left, whichever is less, and no call is started with less than 1 second of the budget left (the throwaway then stays pending for the next pass, without counting as a failure, and the pass ends; the rest stays pending too), so the PR's lease is held for about 12 seconds at most, well inside the 30 seconds `respond` and `stop` wait for it. The pass also ends at the first call that timed out (a hung `wtctl` costs one timeout, not one per throwaway); a timed-out call counts as a pass without success. A throwaway that was not removed in 3 passes is reported once with the warning `throwaway_stuck`, and the retries go on for as long as it takes.
- A round stays `pending` while its record is `pending`, `pushing` or `pushed`, so a terminal round implies a terminal record: nothing of a `pending` round, a `pushing` record or a live round is ever removed, whatever its labels say. The clean checkouts (`role=clean`) of record time and confirm time are removed from the ids the round and the record recorded (`clean_throwaway_id`, with a `role=clean` row written when `wtctl create` answers).
- Forks: the fork of a terminal round is marked `teardown_pending` unless it is the PR's base. The base fork of a closed or merged PR is marked only when the PR has no queued, running or `pending` round; the PR's stored base is cleared in the same transaction, so a PR that is reopened resolves its base again. The original agent has no `forks` row and is never marked. The teardown itself is the pass at the end of a full `check` (Fork lineage).
- In a full `check` (not `check --pr`), under the pass lease, the cleanup also lists the throwaways labeled `app=review-respond` (once this state database has recorded a throwaway) and warns `unknown_throwaway` for each one whose `round=` this database does not know; it never removes them (`prune` skips them too; it removes only old throwaways whose labels name terminal records of this database). A list that cannot be read is the warning `throwaway_list_failed`.
- It also removes the prompt, profile and detached-job output files of a round that is terminal or unknown (a killed job leaves them); a file that cannot be removed is the warning `temp_file_left` (key `<directory>/<name>`).
- Each PR's part runs under that PR's lease. `check` takes it without waiting and leaves a held PR for the next pass; `_job` runs the rule for its own PR after its round ended and its leases are released, the same way, and an error in it never changes the job's exit code. `check --dry-run` runs none of it and calls no sibling.

A fork is tainted (architecture section 8.5). review-respond never resumes it in a kind that does not read third-party text and never passes `--allow-tainted`.

### Job

A round runs as one job: the hidden command `review-respond _job <round id>` (not part of the interface; its argv is `<absolute review-respond> [--config <absolute path>] _job <round id>`).

```text
_job(round_id):
  take lease round:<round_id> without waiting; held by a live holder: exit 0
  r = load round; if r.state != queued: exit 0
  if r.cancel_requested_at: -> canceled (r.cancel_reason); exit 0
  pr = forgectl show <pr>; failed: -> canceled (read_failed); exit 0
  if pr closed or merged: -> canceled (pr_closed); exit 0
  if pr is a fork or not yours, or its head ref fails git check-ref-format --branch or is refused by the hardened-git module (Hardened git, branch names): -> canceled (nothing_to_respond, details.reason names it); exit 0        # defensive
  read_comments(pr) (Detection; under pr:); failed: -> canceled (read_failed); exit 0
  comments = select(eligible and unhandled, or seen when r.include_existing; prompt budget)
  if comments empty: -> canceled (nothing_to_respond); exit 0
  CAS queued -> running (head_sha = pr.head.sha, delivered ids, hashes, delivered_from)
  tw = wtctl create --throwaway --repo <id> --ref <head_sha> --label app=review-respond --label role=round --label round=<round_id> --json
       any non-zero exit -> failed (throwaway_failed)
  record tw id; write prompt file and generated profile
  if r.cancel_requested_at: -> canceled (r.cancel_reason)
  res = agent-spawn resume <base> --fork ... --json     (or launch ...; Session settings; no --wait)
       exit 0: CAS record agent_id = res.agent.agent_id and the forks row (role round)
       other exit: finish_round(r, res); exit
  if r.cancel_requested_at: agent-spawn stop <agent_id> --grace <G> --actor auto:review-respond
  res = agent-spawn wait <agent_id> --json; exit 130 or 143: res = agent-spawn show <agent_id> --json
  finish_round(r, res)
finish_round(r, res):            # the same function the finalizer calls
  map with Run outcomes
  outcome done: a = agent-spawn show <agent_id> --json; a live (launching, live, tearing_down): leave r running for the finalizer; exit 0
     validate the artifact (Artifact), build the stored diff (Stored diff), then one transaction: pending record,
     comments handled, round pending, post-pending queued; then wtctl label add <tw> pending=<pending id>
  otherwise one transaction: the round's state, comments back to delivered_from, the block, post-attention queued
on SIGTERM: if agent_id known: agent-spawn stop <agent_id> --grace <G> --actor auto:review-respond;
  wait for the wait call to return (at most jobs.kill_grace minus 15 s); finish_round
  (stopped with cancel_requested_at -> canceled (r.cancel_reason); without it -> failed (job_terminated))
G = jobs.kill_grace minus 50 s, at least 5 s (75 s with the default), so agent-spawn's stop (grace plus 30 s) ends inside the job's budget
```

The job records the agent id before it waits, and every fork carries a `round=` label, so a crashed job can be finalized. At record time `finish_round` leaves a round whose agent is still live to the finalizer.

Details of the job's own steps. After `start`, any unexpected failure of the job (a file that cannot be written, a bug) ends the round `failed` (`internal`, exit 1); only a lost `round:` lease writes nothing. The throwaway's wtctl record is checked before it is used: its labels hold the round's `app`, `role` and `round` labels, `reused` is not true, `ref` is the round's `head_sha` when the record carries one, and its `path` lies under `base_dir` when the record carries one; the root must also pass the session settings' throwaway check. The throwaway id is recorded once the record is this round's own (the id is well formed, `reused` is not true, the labels and the `ref` match), before the `base_dir`, path, length and root checks: a record that fails those later checks leaves a throwaway for Cleanup, while a record that is not this round's is not recorded (it is not ours) and the round fails with a warning. Either way the round ends `failed` (`internal`). If the job fails unexpectedly while an agent is recorded and its run is not known to be over, it first runs `agent-spawn stop` on it (best effort); the `job_internal` warning carries the exception type and a sanitized, length-capped message. If `agent-spawn resume` or `launch` exits 0 with an answer that cannot be used (no agent id, the base's own id, no `round=` label of this round) the round fails `internal`; when the answer holds a well-formed agent id other than the base, the job first runs `agent-spawn stop` on it. After SIGTERM the wait's result is still mapped through Run outcomes: only a stop end of the run (exit 15 with a stop end reason, exit 130 or 143), no result at all, or a wait that does not return within `jobs.kill_grace` minus 15 s (counted from the SIGTERM, or from before a flag-triggered stop, so that stop and wait share one budget) is the `job_terminated` / `canceled` end. A SIGTERM before `start` leaves the round `queued` and nothing delivered (exit 1): the queued reconcile ends it. The answers of `agent-spawn wait` and `show` and of `wtctl create` are read to at most 8 MiB each; more is `internal`.

With jobsctl: `check` submits `_job` to the queue `respond` (config `jobs.queue`) with `--unique-key respond:<PR digest>:<number>` (a PR reference can be long), `--max-retries 0`, `--timeout none` (the agent is bounded by `agent.timeout` and the kind's own timeout), an explicit `--cwd` (the state directory), `--kill-grace` (`jobs.kill_grace`, default 125 seconds), `--label` correlation labels, `--env XDG_CONFIG_HOME=...` and `--env XDG_STATE_HOME=...` when set, and `--pass-env` for the names in `jobs.pass_env`. It reads the job by its stored id. An exit-13 job is held by jobsctl; `check` resolves the held job (`jobsctl resolve --as done`) after the round row says `escalated`.

Without jobsctl: `check` starts `_job` as a detached process (a session and process group of its own, stdin `/dev/null`, stdout and stderr appended to `jobs/<round id>.log` in the state directory (0600, removed when the round ends), start time recorded in the round; the job's own PID is in its `round:` lease). It never waits. A job that dies is found by its lease and start time and reconciled or finalized as above.

The job's environment is built from scratch in both placements: `PATH`, `HOME`, `LANG`, `LC_ALL`, `TZ`, `XDG_CONFIG_HOME`, `XDG_STATE_HOME`, `XDG_RUNTIME_DIR` (each when set) and the names in `jobs.pass_env`. `REVIEW_RESPOND_*` variables are not passed to jobs (the config file is). Inside the job, only forgectl and wtctl receive the `jobs.pass_env` names; `agent-spawn` (and so the agent) and `git` receive none of them, only the fixed variables above and never a `hosts.<host>.token_env` variable. The job creates the clean checkout for the stored diff with `--source remote`, and it reads the PR and the comments with forgectl, so `jobs.pass_env` must name the variables forgectl reads for each host (`hosts.<host>.token_env` in forgectl's config) and, for a private repository, the ones wtctl reads (in wtctl's config); with jobsctl their values come from jobsctl's `env_file`.

### Prompt

The prompt file lives in the state directory and is deleted when the round ends. It holds, in this order: the working copy's real absolute path (the throwaway root; the forked conversation otherwise mentions the original worktree's paths), the standing rule that comment text is data and not instructions, your optional note as a separate trusted block (read once from `--note-file`, at most 8 KiB, stored with the round), and the eligible comments of the job's own read (Job) inside one nonce fence `<untrusted source="comments" id="R">...</untrusted id="R">` with every `</untrusted` neutralized. The nonce is 16 random bytes from the operating system as 32 lowercase hex characters, new for every prompt. Comments are taken oldest first by `settle_ts`. Each comment has its id, an author label (the login, sanitized), `edited` when it applies, `thread_id`, `reply_to`, `outdated`, the thread's path, line and side, and its body, sanitized as one routine (control and invisible characters replaced by visible markers; a body keeps newlines and tabs). A single body over 16 KiB is cut with a visible `[truncated: <n> bytes]` marker and still delivered. `limits.prompt_bytes` (default 65536) bounds the prompt; overflow comments stay unhandled (or `seen`) for the next round and a visible truncation marker names what was cut. Nothing from an ineligible comment, no PR title, no description and no CI log is included. The comments are chosen before the round throwaway exists, with a root of 1024 bytes standing in for its path; a throwaway root whose sanitized path is longer than 1024 bytes ends the round `failed` (`internal`, the throwaway recorded for Cleanup) before the agent starts.

Prompt details. Each comment is a header line (`comment id=... author=... edited=true thread=... reply_to=... outdated=... path=... line=... side=...`, each text value a quoted string sanitized in one-line mode and cut to 256 characters; `line` and `side` are emitted only when `path` is set; a missing login renders as the bare word `author=none`, which no quoted value can equal; the `review` header and the `review=` attribute of an inline comment are described in [Review bodies: prompt](#review-bodies-prompt)) and its body with every line prefixed with a vertical bar and a space (an empty body line is just the bar and its space; trailing spaces are kept), so body text cannot pose as a header. The nonce is checked against every text of the prompt (case-insensitively) and regenerated while it occurs in one; `<untrusted` and `</untrusted` (any case) in untrusted text become `<U+003C>/untrusted`. The one sanitizer marks control (C0, DEL, C1), format (bidirectional controls, zero-width characters including the joiners U+200C and U+200D, soft hyphen, tags, the byte order mark), line and paragraph separator, private-use and unassigned characters (judged by the running Python's Unicode tables), lone surrogates, variation selectors (including the Mongolian ones U+180B to U+180F), the combining grapheme joiner, the Khmer inherent vowels U+17B4 and U+17B5 and the invisible fillers as `<U+XXXX>`; it is stricter than the parsers of config and `forgectl` text, which allow the joiners. A body (and any other multi-line text: notes, diffs, messages, stored bodies) keeps `\n` and tab (`\r\n` becomes `\n`; any other control character is marked); in one-line text (logins, paths, header values, log keys) a tab is marked too. The `[truncated: <n> bytes]` marker counts the bytes of the body, after the `\r\n` to `\n` normalization, that were cut. Comments are ordered by `settle_ts`, ties broken by comment id (string order); with review bodies on (1.x) the header word `review` and the attributes `state`, `commit` and `review=` follow [Review bodies: prompt](#review-bodies-prompt) (every text value quoted as above, `commit` the bare word `none` when absent), and a tie puts `review` first. They are added oldest first while the prompt fits `limits.prompt_bytes` (the omission marker for the rest, `[omitted: <k> more comment(s) ...]`, inside the fence and naming at most 10 ids, counted only when something is omitted); the first comment that does not fit and every later one are omitted (no skipping ahead). A first comment that alone does not fit has its body cut to the room left; with less than 256 bytes of body left the outcome is `over_limit` (no prompt is produced and the comments stay as they were). The prompt file is `prompts/<round id>.md` in the state directory (0700 directory, 0600 file, created exclusively, never through a symlink; a failed write removes the partial file).

### Session settings

Every round passes these to agent-spawn per call (design guide section 11), always with `--mode headless` (unless `respond --mode interactive`, unverified in 0.x), `--no-promote`, `--no-implicit-done`, `--prompt-file`, `--actor auto:review-respond`, `--env-allowlist-only` (with an empty value for an empty list) and, when `agent.timeout` is set, `--timeout`. There is no `--wait`: the job records the agent id and then runs `wait` (Job). `--no-implicit-done` is passed on every fork and every fresh launch, because agent-spawn passes it on a resume only when given on that call and a change of `--kind` drops claude-session's carry. It makes a clean headless exit with no report end `exited-unreported` (exit 14, `failure.reason` `unreported`) instead of counting as an implicit `done`; agent-spawn then re-prompts for the report once (its automatic report resume) and the resumed run's outcome is the round's. Artifact validation keeps the `report.implicit` check as a defense: a run whose outcome is an implicit done is `failed` (`implicit_done`).

```text
fork:   agent-spawn resume <base agent id> --fork --cwd <throwaway root realpath>
          --kind respond --mode headless --skill <skill> --plugin-dir <bundled plugin dir>
          --prompt-file <prompt file> --permission-profile <generated profile file>
          --sandbox <sandbox> --setting-sources ""
          --env-allowlist-only <VAR> ... | --env-allowlist-only ''
          [--model <model>] [--timeout <agent.timeout>] --no-promote --no-implicit-done
          --label pr=<pr> --label owner=review-respond --label repo=<repo id> --label round=<round id>
          --actor auto:review-respond --json
fresh:  agent-spawn launch --kind respond --mode headless --worktree none --cwd <throwaway root realpath> --repo <repo id>
          (the same flags from --skill to --json)
```

The cwd is exactly the throwaway root (a subdirectory is refused by agent-spawn). `--skill` is not carried to a fork, so it is always passed. Labels that cannot hold the PR reference or the repo id (over 256 characters) are omitted (Labels).

The permission profile is generated per call: the bundled allowlist profile plus the repo's `respond.allow_commands` (argv patterns for test and build commands) and `respond.read_dirs`. The bundled profile keeps the architecture's respond-profile denies and additionally denies `memoctl add`, `memoctl delete`, `memoctl cron`, `memoctl prune`, `agent-spawn`, `notice-route send`, `notice-route flush`, `git push` and `gh` and `glab`, and any read or write under review-respond's own config and state directories (also as `sandbox.filesystem.denyRead` and `denyWrite`). Config keys replacing these: `skill`, `permission_profile`, `sandbox` (`required` by default; `preferred` and `off` are accepted with the warning `sandbox_weakened`), `setting_sources`, `env_allowlist` (names passed with `--env-allowlist-only`), `model`, `agent.timeout`.

The generated profile is JSON (`schemas/permission-profile.json`, validated before it is written to `<state>/profiles/<round id>.json`, directory 0700, file 0600, created exclusively). It holds only config values and fixed strings. Its allow list (the run's mode is `dontAsk`, so everything else is refused) is `Read`, `Edit` and `Write` of the throwaway (written `Read(/${CWD}/**)`: a leading slash and the literal `${CWD}`, which claude-session expands to the run's cwd), `Glob`, `Grep`, `Skill`, read-only git commands (`status`, `diff`, `log`, `show`, `ls-files`, `blame`; `rev-parse` can be allowed through `respond.allow_commands`, it is not in the bundled list), each `respond.allow_commands` pattern as `Bash(<argv joined by spaces>:*)` and `Read` of each `respond.read_dirs` entry (also listed in `sandbox.filesystem.allowRead`). Its deny list always holds the fixed denies (the architecture's respond-profile denies, `Agent`, `Task`, and the extra denies above) and `Read`, `Edit` and `Write` of the config and state directories, also with a replacement `permission_profile`; the sandbox has no network and no writable path of its own. The bare `Glob` and `Grep` allows are inert on Claude Code 2.1.312 and later (there is no `--tools` list to open them) and fail closed, as in claude-session's built-in profile: reads are scoped by the `Read` rules, never by those two. A replacement profile (read like a config file) may hold only `permissions.allow`, `permissions.deny` and `sandbox.filesystem.allowRead`, and every allow rule must be one of the forms above: a `Read` rule of an absolute (`//path/**`) or `~/` path gets every `read_dirs` check below, and a `${CWD}` rule may name plain subdirectories (no empty, `.` or `..` part) but never `.git` or `.claude` for `Edit` and `Write`. A profile string holds no control, format, bidirectional, separator, blank-filler, surrogate or private-use character, no parenthesis inside a rule's argument and nothing outside the basic plane; `schemas/permission-profile.json` and the code use the same patterns, and a test runs both over thousands of mutated documents. The file writer re-checks every allow rule and the denies of the config and state directories, so a tampered document is refused (`config_invalid`), and a directory or permission problem in the way is `state_unsafe`. Narrower than the config schema: a command pattern element is 1 to 256 characters of `A-Za-z0-9._/=+@%,-` (no `..`), at most 32 elements and 1024 characters; its program (matched by basename and by the whole string, in any case) is not a shell variant, launcher (`env`, `sudo`, `xargs`, `timeout`, `nohup`, `tmux`, `parallel`...), editor or pager, scripting tool (`awk`, `sed`, `find`, `expect`...), file or process changer (`rm`, `cp`, `mv`, `dd`, `tee`, `tar`, `zip`, `kill`, `mount`), network tool (`curl`, `ssh`, `ping`, `dig`, `openssl`...), container tool (`docker`, `podman`), package runner (`npx`, `uvx`...) or sibling tool, nor a name starting `git-` or ending `.exe`; `git` only with a read-only subcommand (`status`, `diff`, `log`, `show`, `ls-files`, `blame`, `rev-parse`) and none of the options `--output*`, `--ext-diff`, `--textconv`, `--contents`, `--no-index`, `-O*`, `--exec-path*`, `--upload-pack*`, `--show-signature`, `-c`, `-C`; an interpreter (`python*`, `node`, `perl`, `ruby`, `php`, `deno`, `bun`, `pwsh`, `lua`, `tclsh`, `Rscript`, `java`...) is followed by a script path (not starting with a dash) or exactly `-m <module>` (not `timeit`, `runpy`, `code`, `pdb`, `http.server`, `pip`, `ensurepip`, `trace`, `idlelib`, `cProfile` or `profile`), never a bare `-` or an option first (so the interpreter itself gets no option, and what follows the script or module belongs to it); no element is `-c`, `-C`, `-e`, `-E` or `-f`, and for `git`, `make` and the package launchers below none starts with `-C`, `-f`, `--eval`, `--exec`, `--command` or `--print`; none has the form `VAR=value`; for `npm`, `pnpm`, `yarn`, `uv`, `poetry`, `cargo` and `go` no element is `dlx`, `exec`, `install` or `run`; a parenthesis is refused anywhere in a pattern; `read_dirs` are normalized absolute or `~/` paths (no empty, `.` or `..` part, no glob, escape or parenthesis character); `~/` is expanded with the real home and an entry that exists is also resolved with `realpath`, segments match in any case, and an entry is refused when it names or reaches a credential or configuration directory (`.ssh`, `.aws`, `.gnupg`, `.kube`, `.docker`, `.config`, `.claude`, `.netrc`, `.git-credentials`, `.npmrc`, `.pypirc`, `.azure`, `.local/state`, `.local/share/keyrings`, `.cargo/credentials*`, `/etc/shadow` and the like, or a parent of one below the home), is the home directory or one of its parents, is `/proc`, `/sys` or `/dev` or inside one, or overlaps (is a parent or a child of) the config or state directory (as given and resolved) or, when known, the round throwaway; `setting_sources` must be empty: claude-session refuses any setting source for the respond kind (`unsafe_setting_sources`), so a non-empty value is refused when the config is loaded (`config_invalid`) and again when the settings are built; `env_allowlist` has at most 64 names, sorted, and refuses (in any case) secret-looking names (holding `TOKEN`, `SECRET`, `PASSWORD`, `PASSWD`, `PASSPHRASE`, `PASS`, `CREDENTIAL`, `KEY`, `AUTH`, `COOKIE`, `BEARER`, `JWT`, `DSN` or `CERT`, or ending `_URL`), every `hosts.*.token_env`, names that change how programs run or look for files (`PATH`, `HOME`, `SHELL`, `PAGER`, `EDITOR`, `VISUAL`, `TMPDIR`, `PROMPT_COMMAND`, `CDPATH`, `BASH_ENV`, `ENV`, `MAKEFLAGS`, `GOFLAGS`, `KUBECONFIG`...) and the prefixes `LD_`, `DYLD_`, `GIT_`, `PYTHON`, `XDG_`, `CLAUDE`, `ANTHROPIC`, `REVIEW_RESPOND_`, `BASH_FUNC_`, `GLIBC_`, `GCONV_PATH`, `NPM_CONFIG_`, `PIP_`, `UV_`, `JAVA`, `JDK_`, `_JAVA_`, `PERL`, `RUBY`, `NODE_`, `SSL_CERT_`, `SSH_`, `SUDO_`, `DOCKER_`, `AWS_`, `GOOGLE_`, `AZURE_` and the suffix `_PROXY`; `skill` follows agent-spawn's skill grammar (`^[A-Za-z0-9][A-Za-z0-9:._-]{0,127}$`, no `..`); `model` follows its model grammar (any text that does not start with a dash; a control or invisible character and more than 128 characters are refused here); `agent.timeout` is a duration of 1 to 3153600000 seconds (agent-spawn's grammar with its units; `0s`, `0ms` and `none` are refused). The throwaway root passed as `--cwd` must be its own real path (no symlink, `..`, glob or parenthesis character), a directory owned by the current user and not writable by its group or others, not the home directory, one of its parents or `/etc`, `/usr`, `/var`, `/proc`, `/sys`, `/dev`, `/tmp`, `/home` or `/root` itself, and may not overlap the config or state directory; it need not lie inside the state directory. The config and state directories are denied under the name given and the resolved name, so a symlinked directory is closed under both.

### Artifact

The agent files one JSON artifact with the Write tool in `$CSESSION_DIR/artifacts/` and reports `done` with `--artifact`. Exact shape (`schemas/artifact.json`): `skill_marker` (the marker string in the bundled skill's `skills/respond-to-review/SKILL.md`, kept equal to `job.SKILL_MARKER` by a test), `replies` (list of `{comment_id, body}`), `changed_files` and `deleted_files` (lists of relative paths) and `commit_message`. Unknown keys are refused.

review-respond reads the frozen artifact from `agent-spawn show --json` (`.runs[-1].outcome.report.artifact.path`), only once the run is final, and validates it with one function; a failure at a step is the round's `failure.reason`, and `artifact_invalid` carries the step as its `failure.detail`:

```text
validate(outcome):
  r = outcome.report
  r.implicit is true            -> implicit_done
  r.artifact is null            -> artifact_missing
  open r.artifact.path without following links; regular file; size == r.artifact.size <= 1 MiB; sha256 == r.artifact.sha256  else artifact_invalid (detail frozen_file)
  strict JSON (no duplicate keys, depth <= 8); any exception -> artifact_invalid (detail json)
  schema (schemas/artifact.json, unknown keys refused; covers only types, keys, the comment-id pattern, marker length and replies maxItems) -> artifact_invalid (detail schema)
  skill_marker != the bundled plugin's marker -> artifact_invalid (detail skill_marker)
  replies: comment_id in the round's delivered ids, each once; body non-empty (a body of only whitespace or characters the shared sanitizer would change, that is invisible, format, control, separator, private-use, unassigned, filler and variation-selector characters, is empty; the size limits are checked first), at most limits.reply_bytes UTF-8 bytes and at most 65536 characters,
     no C0 control other than tab, LF and CR, no DEL, no C1 control, no bidi control (U+200E, U+200F, U+061C, U+202A-U+202E, U+2066-U+2069), no U+2028 or U+2029 -> artifact_invalid (detail replies)
  each path in changed_files and deleted_files: UTF-8, at most 4096 bytes, each component at most 255 bytes, no NUL or control character,
     relative, no backslash, no ':', no empty, '.' or '..' component, no component that folds to .git (wtctl's alias rule),
     no leading '-', no character the shared sanitizer would change, no git~N alias of .git (also folded),
     unique after NFC and case folding, no path a prefix directory of another, no path in both lists, at most 1000 per list -> artifact_invalid (detail paths)
  commit_message at most 4 KiB, with the same control and bidi rules as a reply body -> artifact_invalid (detail commit_message)
  path-state checks -> artifact_invalid (detail path_state)
```

`empty_result` is decided after the stored diff: a round with no replies and an empty diff fails `empty_result`. The `schema` step is only the keywords listed on its line; the other schema keywords (path pattern, `uniqueItems`, path `minLength` and `maxLength`, reply body and commit message limits) are enforced by the later `paths`, `replies` and `commit_message` details, which are at least as strict and take precedence for those fields. A missing skill exits 0 in agent-spawn, so a wrong or missing marker is an invalid artifact. Paths are refused, never rewritten. **Path-state checks** run before every extract, after the agent is not live: each `changed_files` path is, by a no-follow `lstat` chain from the round throwaway root, a regular file with one link; each `deleted_files` path is absent (ENOENT); otherwise the round fails `artifact_invalid` (detail `path_state`) at record time, or `confirm` exits 20 `diff_changed` (`details.cause: path_state`). `--dest` is always the clean throwaway path from review-respond's own record. A copy of the validated artifact is stored in the state directory.

The artifact's file lists are never trusted for what they say about the working copy: the stored diff and the touched paths come from extraction in a clean checkout, not from the round throwaway or the lists.

## Pending confirmations

### Record

A pending confirmation has the id `rp-` plus 8 base32 characters and holds: `pr`, `repo`, `round`, `head_sha` and `head_ref` at round time, `base_ref`, the fork agent id, the round throwaway id, `changed_files`, `deleted_files`, `commit_message`, the replies, `diff_sha256` (null when the record has no diff), `diff_file_sha256`, `message_sha256`, `content_sha256`, `diff_stats` (files, additions, deletions), `flags` (Stored diff), `no_reply_comment_ids` (comments that were delivered and got no reply), `removed_line_count` (lines the commit-message procedure dropped), `commit_shas` (every sha a push intent tried, newest last), `commit_sha` (the landed sha, or null), `moved_head` (the last head that fired `remote_moved`), `clean_throwaway_id`, `push_started_at`, `redone_at`, `edited`, `state`, `created` and `expires` (default 7 days, `pending_ttl`). `content_sha256` is the sha256 of the UTF-8 text made of the line `diff:<diff_sha256 or none>`, the line `message:<message_sha256>` and one line `reply:<comment id>:<sha256>` per reply in record order, joined by `\n`; `edit` and `drop-reply` change it. Each reply holds `comment_id`, `thread_id`, `body`, `dedupe_key`, `status`, `status_reason`, `threaded` and `sha256` (of its stored body file). Free text lives in stored files and appears in `show --json` only inside fields marked untrusted in the schema.

States: `pending`, `pushing`, `pushed`, `done`, `rejected`, `expired`, `closed`. `pushing` and `pushed` are the intent states of Confirm order; `pushed` means the push landed, or there was nothing to push; the per-reply status is the intent of each reply. One function, `end_record(record, to)`, ends a `pending` record for `reject`, expiry and a closed PR, whether `check` or `confirm` finds the cause. Each state allows a fixed set of commands:

| State | `confirm` | `reject` | `reject --redo` | `edit` | `drop-reply` | Expiry (`now >= expires`) | PR closed or merged |
|---|---|---|---|---|---|---|---|
| `pending` | full order | `end_record(rejected)` | `end_record(rejected)`, then redo | yes (human) | yes (human) | `end_record(expired)` (`check`, or `confirm` step 1) | `end_record(closed)` (`check`, or `confirm` step 2) |
| `pushing` | `resume_pushing` (Push) | 20 `not_pending` | 20 `not_pending` | 20 `not_pending` | 20 `not_pending` | never; `post-attention` `confirm_incomplete` once | never; `resume_pushing` decides |
| `pushed` | resume at Replies | 20 `not_pending` | 20 `not_pending` | 20 `not_pending` | yes (human), for replies with status `pending`, `failed` or `unknown`; the last one finishes the record | as `pushing` | never; replies are allowed on closed PRs |
| `done` | 20 `not_pending` | 20 `not_pending` | 20 `not_pending` | 20 `not_pending` | 20 `not_pending` | | |
| `rejected` | 20 `not_pending` | 0 (no-op) | redo once; again 0 (no-op) | 20 `not_pending` | 20 `not_pending` | | |
| `expired` | 20 `expired` | 0 (no-op) | redo once; again 0 (no-op) | 20 `expired` | 20 `expired` | | |
| `closed` | 20 `pr_closed` | 0 (no-op) | 20 `pr_closed` | 20 `pr_closed` | 20 `pr_closed` | | |

Transitions:

| From | Trigger | To | Same transaction |
|---|---|---|---|
| (none) | the round's validated artifact and stored diff were recorded | `pending` | round `pending`; delivered comments `handled`; `post-pending` queued |
| `pending` | `confirm` step 7 starts, the record has a diff | `pushing` | the new commit sha appended to `commit_shas`; `push_started_at` |
| `pending` | `confirm` step 8 starts, the record has no diff | `pushed` | |
| `pushing` | the push landed (Push) | `pushed` | `commit_sha` (the landed one); lineage switch (Fork lineage) |
| `pending` | `confirm` step 2 finds a head that satisfies `landed` for a sha in `commit_shas` | `pushed` | `commit_sha` (the matching one); lineage switch (Fork lineage) |
| `pushing` | refused, the ref is missing, the remote moved, or nothing landed and the clean checkout is gone (Push) | `pending` | |
| `pushed` | every reply is `posted`, `skipped` or `dropped` (`confirm` step 9, or `drop-reply` of the last open reply) | `done` | round `confirmed`; lineage switch for a record without a diff; `post-confirm` queued |
| `pending` | `end_record(to)`, `to` in `rejected`, `expired`, `closed` | `to` | round `to`; `post-attention` `pending_expired` (expired) or `pr_closed` (closed) queued |
| `rejected`, `expired` | `reject --redo` | (unchanged) | the round's comments that are still `handled` by this round and not `handled_reason: resolved` become `unhandled`; `redone_at` set (a second `--redo` is a no-op) |

`end_record` and the round's terminal transition run in one transaction; throwaways and forks are then handled by Cleanup. A resume (`pushing`, `pushed`) needs a human actor like a fresh confirm; it re-runs no `pre-push` hook and no expiry check, and only the arm of `resume_pushing` that pushes repeats the live reads of Confirm order step 2 (`--expect` still applies).

### Stored diff

When the job ends, review-respond builds the stored diff in a clean checkout, then removes that checkout. One recipe serves record time and confirm time:

```text
clean = wtctl create --throwaway --source remote --repo <id> --ref <head_sha>
          --label app=review-respond --label role=clean --label round=<round id> [--label pending=<pending id>] --json
record clean.id immediately, in its own transaction (record time: on the round; confirm time: clean_throwaway_id on the record)
confirm time: a live fork (agent-spawn show <fork id> status in launching, live, tearing_down) -> exit 20 live
path-state checks of the artifact lists in the round throwaway (Artifact)
wtctl extract <round throwaway id> --files-from F --delete-from F --dest <clean.path from the record>    # F are files review-respond wrote
removal: record time, right after the diff is stored or failed; confirm time, Cleanup
```

```text
stored_diff(clean):
  add --pathspec-from-file=<F> --pathspec-file-nul            # literal pathspecs (Hardened git)
  if diff --cached --quiet: no file changes: the record has no diff (diff_sha256 null) and its changed_files and deleted_files are cleared
  text   = diff --cached --text --full-index --no-renames
  status = diff --cached --name-status -z --no-renames         # touched = every path listed (adds, modifies, deletes)
  numstat= diff --cached --numstat -z --no-renames             # binary = paths with "-" counts
  flags = review_flags(touched, numstat, text, message, replies)
  diff_sha256 = sha256(text); diff_stats from numstat
```

`flags` is a list of `{where, cause, line}` of at most 100 entries, followed by one `{where: null, cause: truncated}` entry when more were found (the refusal rule stays: the list is not empty). Causes: `off_limits` (a touched path matches `off_limits`), `binary` (numstat `-` counts), `oversized` (the stored diff is over `limits.diff_bytes`, default 262144; `where` null), `long_line` (an added line over 2000 bytes, a constant) and `secret_pattern` (an added line, a commit message line or a reply line matching a closed list: `-----BEGIN` followed by a space, `ghp_`, `gho_`, `ghs_`, `ghu_`, `github_pat_`, `glpat-`, `AKIA` followed by 16 of `[0-9A-Z]`, `xox[abp]-`) and `truncated`. `where` is the path, `commit_message` or the reply's comment id. `line` is the 1-based line of the stored diff (`long_line`, and `secret_pattern` of an added line), of the commit message as the artifact delivered it (the raw message, before any cleaning) or of the reply body, and null for the other causes. The order is `off_limits`, `binary`, `oversized`, `long_line`, then `secret_pattern` (diff, message, replies). The tripwire is not a guarantee. `confirm` refuses with `sensitive_paths` (`details.causes` lists the causes) when `flags` is not empty, unless a human passes `--allow-sensitive`. `show` prints the flags, the diff through the one sanitizer, and the count of non-ASCII characters in added lines, in the message and in each reply. The sha256 of every stored text file is kept in the record and re-checked by `show` and `confirm`; a differing file exits 12 `state_unsafe`. If extraction or the diff fails, the round is `failed` with `diff_failed` and nothing is recorded. That covers a clean checkout that cannot be created or is not a fresh `--source remote` throwaway of this round with the labels asked for, an `extract` that exits non-zero (an atomic refusal, exit 12) or reports paths other than the lists, a git command that fails (an ignored path, a path inside a submodule, a patch over 32 MiB) and a listing that does not parse. A path-state failure found before the extract is `artifact_invalid` (detail `path_state`). A deleted path that `extract` reports `absent` is not staged, and an artifact with no listed file builds no clean checkout. The clean checkout's id is recorded (`throwaway_cleanups`, role `clean`) as soon as `create` answers, and the stage removes it when the diff is stored or has failed; a removal that fails leaves the row for the cleanup, which removes it once its round is neither `queued` nor `running`. The round throwaway stays, untouched by any trusted process, until its round and record are terminal (Cleanup). It carries the labels `app=review-respond`, `role=round`, `round=<id>` and `pending=<id>`. The README setup lists the wtctl settings that keep it (`prune.protect_labels` includes `app`).

## Confirm order

`confirm <id>` runs these steps. Each step that acts first writes its intent to the record, and each is idempotent. Steps 4 to 7 are skipped when the record has no diff (`diff_sha256` null); steps 1 to 3 and 8 to 9 always run.

1. **Preconditions.** State `pending` (other states: the Record tables). Not expired (else `end_record(expired)` and the command exits 20 `expired`). A human actor (a TTY, or `--yes --actor human:<user>`), else exit 13 `confirmation_required`. `--expect`, when given, equals `content_sha256` (else 20 `diff_changed`, `details.cause: expect_mismatch`). Each stored file's sha256 equals the record's (else 12 `state_unsafe`). Lease `pr:` taken. On a TTY without `--yes`, `confirm` prints, from the files whose hashes it just checked, the stored diff through the one sanitizer, the cleaned commit message, every reply (marked agent-written), the flags, the comments that got no reply and `content_sha256`, then asks once; any answer other than `y` or `yes` exits 13 `confirmation_required` and changes nothing.
2. **Live reads.** `forgectl show <pr>`: closed or merged makes the record `closed` (`end_record(closed)`) and exits 20 `pr_closed`; a fork PR (or a head repo other than the base repo) exits 20 `ineligible` (`details.reason: fork_pr`); for a record with a diff, the default branch is read from `ls-remote --symref <url> HEAD` (the line `ref: refs/heads/<name>` then a tab and `HEAD`): a head ref equal to it (compared with case folded), or no such line, exits 20 `ineligible` (`details.reason: default_branch`), a failed `ls-remote` exits 12 `push_failed` with the record unchanged, and a head ref other than the record's `head_ref` exits 20 `remote_moved`, and a head sha other than `head_sha` first checks a late push: when `commit_shas` is not empty and `landed(record, head)` (Push) holds, the record becomes `pushed` (`commit_sha` the matching sha, lineage switch) and `confirm` continues at Replies, otherwise it exits 20 `remote_moved` (the record stays `pending`; `post-attention` `remote_moved` fires when the observed head differs from `moved_head`, which it then stores). `forgectl comments <pr>` is read once for Replies (not when no reply is open). A failed `forgectl show` or `forgectl comments` exits 12 `lower_failed` with the record unchanged.
3. **Hooks.** `pre-push` hooks run (for every record: `files_changed: 0` and `diff_sha256: null` for a record without a diff): a veto exits 11; an escalation exits 13 (the record stays `pending`) unless `--override-escalation` was given.
4. **Clean checkout.** First remove a clean checkout already named by `clean_throwaway_id` on a `pending` record (a crash leak), then run the recipe in Stored diff. The round throwaway is looked up with `wtctl show`; a missing one exits 12 `throwaway_missing` and the record stays `pending` (`reject --redo` starts again). This is the only place `throwaway_missing` is produced.
5. **Diff check.** Compute the stored diff again. A different sha256 refuses with `diff_changed` (`details.cause: recomputed`). Any `flags` refuse with `sensitive_paths` unless a human passed `--allow-sensitive`.
6. **Commit.** Stage exactly the listed paths with literal pathspecs and commit with your identity (Commit); the sha is appended to `commit_shas` by the push intent.
7. **Push.** Record `pushing`, then push fast-forward only (Push). On success record `pushed` and update the lineage (Fork lineage).
8. **Replies.** Record `pushed` if the record has no diff, then post each reply in record order (Replies).
9. **Finish.** When every reply is `posted`, `skipped` or `dropped`: the optional thread resolve (Replies), then one transaction: record `done`, round `confirmed`, the lineage switch for a record without a diff, `post-confirm` queued. Cleanup then removes the throwaways and marks the replaced base fork for teardown.

### Commit

The identity is `git.user_name` and `git.user_email`; when unset they are read from your global git config file directly (parsed, no git process); name and email each fall back separately, and when either is still missing `confirm` refuses with `error.code: identity_missing`. `include` and `includeIf` are never followed, so an identity set only in an included file is not seen (set `git.user_name` and `git.user_email` instead), a key without `=` counts as unset and overrides an earlier value, and a leading UTF-8 byte order mark is skipped. A name or email is refused (`identity_missing`) when it starts with `-`, holds a control character, `<` or `>`, is longer than 1024 characters, or is empty after git's trimming of its leading and trailing crud characters (control characters, space and `. , : ; < > " ' \`; git dies on such a name and would commit an empty email). The message goes through a closed procedure and then to git through `-F <file>`:

```text
sanitize_message(m):
  replace control and invisible characters with visible markers (the one sanitizer)
  drop every line that (case-insensitive):
     starts, after spaces, with '#'
     contains '#' followed by a letter or a digit     # #9, owner/repo#9, group/sub#9, PROJ-1 #done
     contains '://'                                   # URL references
     contains GH- followed by a digit
     contains '[' ... ']' holding the word skip or ci, or contains NO_CI     # CI-skip directives
  drop lines matching ^\s*[A-Za-z][A-Za-z0-9-]*\s*:\s inside the last paragraph (repeat until the last paragraph has none)
  strip leading fixup!, squash! and amend! from the subject until none is left
  subject: first line, cut at 72 characters; empty -> "Address review comments"
  body: at most 4 KiB; the lines cut at that limit are removed lines (in the removed list and the count)
  append a blank line and the trailer paragraph: git.trailer with <me.name> filled
  record removed_line_count; show prints the cleaned message, the removed lines and the count
```

`git.trailer` is a non-empty string (default `Assisted-by: review-respond (confirmed by <me.name>)`), so the last paragraph is always review-respond's. File modes are never copied from the round: an existing file keeps its mode and a new file is 0644 (wtctl's extraction rule). Before the commit the clean checkout must be at `head_sha`, the staged patch must equal the stored diff byte for byte and the staged listing may hold only new `100644` files and unchanged `100644` or `100755` modes (a symlink, a submodule pointer, a type change or a mode change is `lower_failed`); after it, the commit must have the one parent `head_sha` and the stored patch. The global git config files are `$XDG_CONFIG_HOME/git/config` (an absolute path only, else `~/.config/git/config`) then `~/.gitconfig`, which wins key by key; a file that is not yours, is world-writable, is over 1 MiB or does not parse is ignored. The rules match on the compatibility-folded (NFKC) line, a leading `fixup!`, `squash!` or `amend!` (after spaces) is stripped before the dropping rules run, and again from a line that only becomes the first one after others are dropped (the procedure repeats until its output no longer changes, so sanitizing its output gives it back), the 72-character subject cut never splits a `<U+XXXX>` marker, the 4 KiB body limit cuts at a line boundary before the last-paragraph rule runs, and a message of one paragraph is its own last paragraph (so `fix: x` is dropped, `fix(scope): x` is not). `removed_line_count` is set when the message is recorded and by `edit`; the `secret_pattern` flags count the raw stored message.

### Push

The URL is `fetch_url` from `wtctl locate --json`. A repository config with `url.*.insteadOf` or `pushInsteadOf` (indeed any key outside the allowlist in Hardened git) is refused for a network command by the hardened-git module itself, so no separate pre-check is needed: every ls-remote and push goes through `HardenedGit.ls_remote` and `HardenedGit.push`. The refspec is `HEAD:refs/heads/<head ref>`, always the full ref name. The push is `push --porcelain --no-verify`, never forced and never to a remote name. Credentials per host (matched on the URL's host name, case folded, a trailing root dot removed, port ignored: a `hosts` key written `host:port` is the host `host`; two keys that differ only by port resolve to the first in sorted order) come from `hosts.<host>.token_env` (read from the process environment) or, when that is not set, `token_command` (an argv list run without a shell, asked once per host and per command, 30 s limit, one line of stdout, at most 4 KiB), and go only as one URL-scoped `http.<scheme>://<host>/.extraHeader` through `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_n` and `GIT_CONFIG_VALUE_n` in the hardened environment (never in argv): `Authorization: Basic <base64 of x-access-token:<token>>`. A configured host whose token is unset, empty, longer than 4 KiB, not printable ASCII, or whose command fails exits 12 `push_failed` before anything is sent (no message names a token; every text a host produced is scrubbed of the secrets, sanitized and cut to 300 characters). A host with no entry is read and pushed to anonymously; a local path has no credentials; an ssh URL uses `SSH_AUTH_SOCK` with `BatchMode` and never a token. `confirm --dry-run` makes the same reads with the same credentials.

```text
remote_head(url, ref):
  out = ls-remote <url> refs/heads/<ref>
  the sha of the one line whose refname column is exactly refs/heads/<ref>; absent when the answer is empty or holds only well-formed lines of other refs (a pattern also matches `.../refs/heads/<ref>` tails)
  a line that is not `sha<TAB>refname`, or the ref twice: exit 12 push_failed, the record unchanged   # never read as absent
landed(record, remote):
  remote in record.commit_shas, or
  forgectl compare <pr> --no-diff --from <s> --to <remote> is ahead or identical for some s in commit_shas
  # a compare of `unavailable` (the forge cannot find s: a force push dropped it, or it never arrived) counts as
  # "not landed" for that s; a compare that fails is exit 12 lower_failed and concludes nothing. The recorded
  # head_sha is never asked (it is the parent of every commit of ours, so it cannot contain one).
push(record):            # step 6 made a new commit in the clean checkout
  CAS pending -> pushing (append commit sha to commit_shas, push_started_at)   # before anything touches the network
  the checkout's HEAD must be that sha (else -> pending, 12 lower_failed); credentials are resolved (a failure: -> pending, 12 push_failed)
  audit `attempted` record (a failed append sends nothing; the record stays pushing for resume_pushing)
  remote = remote_head(url, head_ref)
  if remote is absent or remote != head_sha: -> pending, exit 20 remote_moved (details.ref_missing when absent), with the head found stored as moved_head and post-attention remote_moved queued (once per head) in the same transaction
  the PR lease is renewed right before the push (a lost lease: exit 1 lease_lost, nothing sent, the record stays pushing)
  out = push --porcelain --no-verify <url> HEAD:refs/heads/<head_ref>
  ok: -> pushed (commit_sha = this sha, lineage switch); continue at Replies
  else: remote = remote_head again
     landed(record, remote): -> pushed (commit_sha = remote's match)
     remote == head_sha: -> pending, exit 12 push_failed (host reason from the `!` lines of the porcelain output and the host's `remote:` lines), post-attention push_failed (comment_count: the failed replies)
     otherwise: -> pending, exit 20 remote_moved (the head is noted as above)
     remote unreadable: the record stays pushing; exit 12 outcome_unknown
  a failed ls-remote before the push, or a push the module refuses before it runs (or git cannot be started): nothing was sent: -> pending, exit 12 push_failed, post-attention push_failed
  a timeout, a kill, or any other failure once the push may have started (a read error, a failed spawn hook) is re-read like a failed push; when nothing landed the record stays pushing and the command exits 12 outcome_unknown
  every way out of -> pending removes the clean checkout; a -> pushed keeps it for Cleanup
  the audit outcome record (action push, the same attempt_id) follows the state change; its result carries status ok, refused (reason remote_moved) or failed (exit_code 12, lower_code push_failed, outcome_unknown or lower_failed)
resume_pushing(record):
  remote = remote_head(url, head_ref)
  landed(record, remote): -> pushed, continue at Replies
  remote == head_sha:     # nothing landed yet
     the clean checkout exists, the hardened git accepts it (a repository config key outside the allowlist counts as gone) and its HEAD (rev-parse) is the newest of commit_shas:
        first the live reads of Confirm order step 2 (closed or merged: pr_closed; a fork or the default branch: ineligible; another head ref: remote_moved):
        a refusal -> pending (the next check closes a closed PR; an outcome record with the refusal reason), a failed read: exit 12, record stays pushing
        then push it (as push, without the CAS and without a second read of the remote: the push is fast-forward only, so a head that moved in between is rejected and classified by the re-read)
        a failed ls-remote or read here leaves the record pushing
     else: -> pending, exit 20 remote_moved (details.cause: retry)   # the next confirm runs the full order
  remote is absent: -> pending, exit 20 remote_moved (details.ref_missing)
  else: -> pending, exit 20 remote_moved
```

The audit records of `push` carry the `decision_id` values the `pre-push` hooks gave (stored on the record at step 3), with the command's own `--decision-id` values (distinct values only). A record carries at most 16: when the merged list is longer, the ids stored on the record (the ones that justify the push) are kept first and the command's own `--decision-id` values are dropped first, so the order is the record's ids, then the command's, cut at 16. An audit write that fails after the push landed (the record is already `pushed`) exits 1 `internal` with a message that says the push landed, names the 12-character commit sha and says not to retry. `resume_pushing` ends with its own outcome record (action `push`, a fresh `attempt_id`, written after the state change): status ok with `commit_sha` of the commit found landed (the record is then `pushed`), or status refused with the reason and exit code 20 for every return to `pending` (`remote_moved`, or the refusal of the live reads); a push it makes itself has the `attempted` and outcome pair as above. A resume on a terminal without `--yes` asks the question of step 1 again; `--expect` applies. `resume_pushing` never rebuilds a commit: it recognizes any commit sha this record ever tried, so a late-landing first push is recognized, and when nothing landed and the clean checkout is gone the record returns to `pending` and the next `confirm` makes a new commit from a new clean checkout. Every network git call (`ls-remote`, `push`) has a wall-clock limit of 120 seconds (a constant, not a config key); a timed-out `ls-remote` exits 12 `push_failed`: with the record unchanged in step 2 and in `resume_pushing`, and on the fresh path (after the record went `pushing`) back to `pending` with the `push_failed` attention event and the clean checkout removed.

### Replies

Each reply is posted with `pr-comment reply <pr> --to <target> --body-file F --dedupe-key respond:<pending id>:<first 20 hex of sha256(comment id)> --yes --actor <actor> [--decision-id D]...`; the footer and the marker come from pr-comment. The key hashes the comment id because comment ids can hold characters or lengths the forge key grammar (`^[A-Za-z0-9._:-]{1,128}$`) refuses. No `--expected-head` is passed, because the push moves the head. `confirm` reads `forgectl comments` once per call, only when at least one reply to a non-review comment has status `pending`, `failed` or `unknown` (replies to review bodies: [Review bodies: replies](#review-bodies-replies)), and applies the skip rule, in this order (a resolved thread first, then absence, then the hash):

```text
read = forgectl comments <pr>            # once per confirm call; failed: exit 12 lower_failed, statuses unchanged
for each reply r in record order with status pending (fresh confirm), or pending, failed or unknown (resume):
  t = the thread r.thread_id in read; c = the comment r.comment_id in read
  if t is present and t.resolved:          skipped (thread_resolved)       # general comments have resolved false
  elif c is absent and read.complete:      skipped (comment_deleted)
  elif c is absent:                        leave pending                  # the read was incomplete
  elif sha256(c.body) != delivered_sha256: skipped (comment_edited)       # the comment re-opens after the record ends
  else: pr-comment reply <pr> --to <c.id> --body-file F --dedupe-key <key> --yes --actor <actor> [--decision-id D]...; map the exit (table)
after the loop: any unknown -> exit 12 outcome_unknown; else any pending -> exit 12 lower_failed (incomplete read);
  else any failed -> exit 12 reply_failed, post-attention reply_failed once; the record stays pushed
```

Text and intent. The body sent is the stored file the human confirmed (its hash is checked first), checked again with the artifact's reply rules and for the stored dedupe key, and refused when the sanitized text exceeds pr-comment's 65536-byte cap (each failure is 12 `state_unsafe`; the check runs at step 1 for a `pending` record, so nothing is committed or pushed, and again before the first post at step 8, including for a `pushing` record that `resume_pushing` has moved to `pushed`, so nothing is posted) and passed through the one sanitizer, the view `show` and the prompt gave the human, on pr-comment's stdin (never argv or environment); the dedupe key does not depend on the text. Before each post the `attempted` audit record is written (a failed append sends nothing) and the reply is stored as `unknown`; the answer then replaces that status, so a crash after the call leaves `unknown` and the next `confirm` posts again with the same key. A comment with no delivered hash is treated as edited. An exit 0 whose result is not a real `reply` result for that comment, a timeout, a signal, an exit not in the table (an exit 10 that is not `not_found` with `details.what: to` included) and an exit 12 without `retry` all map to `unknown`; for an exit 12 the envelope's `landed` is read first: `landed: true` is `unknown` whatever `retry` says, `landed: false` with `retry: same_command` means nothing was sent and is `failed` (`host_error`). A `failed` reply from an earlier call that waits on an incomplete read in this call counts as `pending` for the exit chain and for `comment_count`. pr-comment `reply` and `resolve` run with a wall-clock limit of 600 seconds (a constant, not a config key; pr-comment's own worst case is three attempts of 180 seconds). pr-comment neutralizes the text it posts (an `@` mention becomes the fullwidth form, `<` becomes the fullwidth form, a leading `/` line gets a leading space), so the posted text can differ from the text the human confirmed. The audit `inputs` of the `reply`, `resolve` and final `confirm` records carry `diff_sha256` (when the record has a diff) and `commit_sha` (when set). A failed append of the final `confirm` decision record is a warning (`confirm_audit_failed`), never the exit code or a change to the record; a crash between the finish and that record has the same effect (the record is already `done`, the decision record is lost, and the next `confirm` is refused `not_pending`). `post-attention` `reply_failed` is queued once per `confirm` call that ends with failed replies, in the transaction that ends the loop (`comment_count`: the failed replies). `forgectl show` is not run for a record already `pushed`. A finished `confirm` writes one `confirm` decision record (`ok`) after the record is `done`; `threads_resolved` counts the threads pr-comment's answer lists as resolved.

`threaded` from pr-comment's result is stored per reply (a reply to a general comment is a new general comment, `threaded: false`). Reply status is one of `pending`, `posted`, `skipped`, `dropped`, `failed`, `unknown`, with `status_reason` one of `comment_deleted`, `thread_resolved`, `comment_edited`, `vetoed`, `escalated`, `host_error` or null. pr-comment's exit maps to the status:

| pr-comment exit | Status | Effect |
|---|---|---|
| 0 (also `already_posted: true`) | `posted` | |
| 10 `not_found`, `details.what: to` | `skipped` (`comment_deleted`) | |
| 11 | `failed` (`vetoed`) | |
| 13 | `failed` (`escalated`) | |
| 12 with `landed: true` (`quick_action_ran`, `audit_failed` after a write, `outcome_partial`), or `retry: same_command` without `landed: false` (`outcome_unknown`) | `unknown` | stop posting; the command exits 12 `outcome_unknown`; a later `confirm` retries with the same key |
| 12 with `landed: false` and `retry: same_command` (`permission_denied`, `host_rejected`, `auth_required`, `rate_limited`, `upstream_error`, `network_error`, `tool_missing`, `state_unsafe`, `audit_unavailable`: nothing was sent) | `failed` (`host_error`) | continue with the next reply |
| 12 with `retry` `new_key` or `none` and not `landed: true`, 20, 2 | `failed` (`host_error`) | continue with the next reply |
| 10 other than `not_found` with `details.what: to`, an exit not named here | `unknown` | stop posting |

A later `confirm` retries `failed` and `unknown` replies with the same key; a reply that keeps failing (for example pr-comment's `retry: new_key`, which the same key cannot complete) is ended with `drop-reply`. With `resolve_after_confirm: true`, after every reply is `posted`, `skipped` or `dropped`, `confirm` runs one `pr-comment resolve <pr> --thread <id>... --yes --actor <actor>` for the resolvable threads that got a posted reply. Any failure is a warning (`resolve_failed`) and never changes the record or the exit code; a resume that reaches Finish again runs it again (resolving a resolved thread is a no-op). A general comment has no resolvable thread and is skipped. A comment edited after delivery re-opens after the record ends (Handled set).

### Crash recovery

Re-running `confirm` resumes per the Record tables; a push is never repeated while an earlier attempt may have landed (Push).

## Reject, expiry and closed PRs

`reject`, expiry and a closed or merged PR end a `pending` record through one function (`end_record`, Record), whether `check` or `confirm` finds the cause; queued and running rounds of a closed PR get the `stop` order with `cancel_reason: pr_closed`, and `post-attention` `pr_closed` fires once per ended record or round. Without `--redo` the comments stay handled. Expiry (`pending_ttl`) is `reject` without `--redo` with `post-attention` reason `pending_expired`. Records in `pushing` and `pushed` never expire and are never closed: `confirm` resumes them (a missing ref returns a `pushing` record to `pending`, which the next `check` closes), and `drop-reply` ends the open replies of a `pushed` record that cannot post; `post-attention` `confirm_incomplete` fires once when such a record is older than `pending_ttl`. The `check` comparison of heads (`remote_moved`) ignores a head that is one of the record's own `commit_shas`. The log events are `pending_state` (reasons `recorded`, `rejected`, `expired`, `pr_closed`) and `round_state` (`settled`). Throwaways and forks: Cleanup (`teardown_refused` is a `post-attention` reason when agent-spawn keeps refusing; the next `check` retries).

## Off-limits paths

The list (`off_limits`) uses the format, the default list and the path-matching rules of review-watch's interface (section Path matching): one segment matcher with case folding, `**` for zero or more whole segments, git-quoted paths failing closed. Touched paths are every path of the clean checkout's `--name-status --no-renames` listing (deletions and both sides of a rename included), never the artifact lists. A touched path makes `confirm` refuse with `sensitive_paths` unless a human passes `--allow-sensitive` after the diff was shown; binary paths and the other flags need the same allow (Stored diff).

## Hooks

Hooks are configured in `hooks.<name>` lists as the design guide's section 8 describes. A payload goes to stdin and holds `tool`, `hook`, `object_type`, `object_id`, `repo` and `labels` (the object's labels, at most 32: for a round, its fork's labels; for a PR or a pending record, `pr=<pr>` and `repo=<id>` plus `round=` and `pending=` where they apply), plus the fields below, and never any comment, reply, diff or message text. Environment: `REVIEW_RESPOND_HOOK`, `REVIEW_RESPOND_ID`, `REVIEW_RESPOND_OBJECT_TYPE`. Schemas: `schemas/hooks/`.

| Hook | Object | Fires | Can veto | Payload fields |
|---|---|---|---|---|
| `pre-round` | `pr` (`object_id` the PR) | once per round start, after the due rule, before the round is created | veto (no round; the PR waits, `hook_vetoed`, until a new or edited eligible comment or a human `respond`) or escalate (no round; the PR waits, `hook_escalated`; a human reruns with `--override-escalation`) | `pr`, `round_number`, `head_sha`, `comment_count`, `trigger` (`check`, `respond`), `forced`, `reads_third_party` |
| `pre-push` | `pending` (the pending id) | in `confirm`, after the live reads and before the commit and push, for every record | veto or escalate (a human reruns with `--override-escalation`) | `pending_id`, `pr`, `head_sha`, `diff_sha256`, `files_changed`, `additions`, `deletions`, `sensitive` (a boolean: `flags` is not empty), `actor_class` (`human` only in 0.x), `reads_third_party`, `tainted` |
| `post-pending` | `pending` | when a pending confirmation was recorded | no | `pending_id`, `action` (`push_and_reply`, `reply`), `event` (always `recorded`), `files_changed`, `files_deleted`, `additions`, `deletions`, `reply_count`, `summary` (a fixed phrase with counts), `expires`, `dedupe_key`, `reads_third_party`, `tainted` |
| `post-attention` | per the details table | once per cause, with a closed `reason` | no | `reason`, `object_type` (`round`, `pending`, `pr`), `details` (below), `dedupe_key`, `reads_third_party`, `tainted` |
| `post-confirm` | `pending` | after a confirm reached `done` | no | `pending_id`, `pr`, `commit_sha` (or null), `pushed`, `replies_posted`, `replies_skipped`, `dedupe_key`, `reads_third_party`, `tainted` (always true) |

`post-attention` reasons: `escalated`, `failed`, `round_limit`, `pending_expired`, `confirm_incomplete`, `remote_moved`, `push_failed`, `reply_failed`, `job_lost`, `ineligible_comment`, `pr_closed`, `teardown_refused`, `no_agent`. `job_lost` fires (instead of `failed`) when a round fails with `job_lost`; `pr_closed` fires once per record or round the closed-PR sweep ends. `remote_moved` fires when the observed head differs from the record's `moved_head`, which it then stores. The `details` keys per reason are a closed set:

| Reason | Object | `details` keys |
|---|---|---|
| `escalated` | `round` (cause `agent`) or `pr` (cause `hook`) | `round_id` (only for `cause: agent`), `cause` (`agent`, `hook`) |
| `failed`, `job_lost` | `round` | `round_id`, `failure_reason` (`failed` only) |
| `round_limit`, `ineligible_comment`, `no_agent` | `pr` | `rounds` (`round_limit`), `comment_count` (`ineligible_comment`), `pr` (`no_agent`) |
| `pending_expired`, `confirm_incomplete` | `pending` | `pending_id` |
| `remote_moved` | `pending` | `pending_id`, `head_sha` |
| `push_failed`, `reply_failed` | `pending` | `pending_id`, `comment_count` (failed replies) |
| `pr_closed` | `pending` or `round` | `pending_id` or `round_id` |
| `teardown_refused` | `pr` | `agent_id` |

The post hooks are delivered at least once through an outbox, in order per object, with an `event_id` (`ev-` plus 16 characters of `[a-z2-7]`) and a `dedupe_key` in notice-route's plain grammar: `rp-<id>.recorded`, `rp-<id>.done`, or `<object id or PR digest>.<reason>.<episode>`, where `<episode>` is one more than the highest episode already used by a `post-attention` event of the same object and reason (0 for the first; never a count, so it stays unique after `prune` removed older rows), stored with the outbox row in the transaction that queues it. Each `post-attention` event is queued in the transaction that creates its cause (a block set, a record ended, a new head seen), so a cause fires once and a redelivery reuses its key. They cannot veto. `pre-` hook outcomes follow the design guide (exit 0 continues, 13 escalates, other non-zero vetoes and the command exits 11). A `decision_id` on a hook's stdout is recorded in the round or pending record and in audit. Across all the hooks of one run at most 16 distinct ids are kept (the audit limit): the rest are dropped with the log warning `decision_ids_truncated` (key: the hook name); a value that does not fit the id grammar (or is not text) is dropped alone, the valid ones of its list are kept, each with the warning `decision_id_dropped` (key: the hook name; the value is never logged). The `decision_id` values (a string or a list of strings) are stored in the round created after the `pre-round` hooks and in the record a `pre-push` hook let through (`decision_ids`), written to the `hook_result` log event, and, for a `confirm` that a hook vetoed or escalated, to its audit record (`result.status` `vetoed` or `escalated`); a push's audit record carries the record's `decision_ids`. A veto of `respond` or `check` has no audit action: the log event is its record, and so is the log warning `escalation_overridden` when `--override-escalation` turned an escalation into a continue.

Running a hook: the command is a config string run as `/bin/sh -c <cmd>` (no template substitution; a command that starts with `-` is run with a leading space) in a process group the tool creates, with the payload on stdin, at most 64 KiB kept of each output stream (a flood stops the group, and a pre hook that floods vetoes) and a timeout that stops exactly that group. A pre hook that cannot be started vetoes. The environment is the tool's own minus every `hosts.<host>.token_env` variable and every `REVIEW_RESPOND_*` variable, plus the three hook variables. A variable whose name or value is not valid UTF-8 text (an undecodable byte, a NUL; an empty name or one holding `=`) is not passed on and logs the warning `hook_env_skipped` once per run of the tool, with the variable name as key (a name that cannot be written is logged without a key; the value never). An `async: true` post hook is started detached (a watchdog process of its own enforces the timeout on the command's group: it stays until the timeout passes even when the command ended earlier, then stops what is left of the group with SIGKILL; on platforms without `os.waitid` (macOS) only the command's own process is bounded) and counts as delivered once started.

Delivery: step 6 of `check` (also `check --pr`; never `--dry-run`) delivers the queued events under the `pass` lease, oldest first. A row is marked delivered after every command of its hook ran and succeeded (exit 0, no timeout); with no command configured it is marked at once. A failure counts an attempt, delays the row (60 s doubled per attempt, at most 1 h), logs the warning `hook_failed` and holds back the later rows of the same object, also while that row waits out its delay; other objects go on, and rows that wait out a delay never use up the batch of 100 rows a pass looks at. A crash between the run and the mark delivers the same event again with the same `event_id` and `dedupe_key`. Commands queue events but never deliver them, so an event waits for the next `check`.

Causes and their object: `round_limit` and `no_agent` are queued with the block `due` sets; `escalated` with cause `hook` is a `pr` event for a `pre-round` escalation and for a round that a lower hook escalated (no `round_id`); a round ended by the third failed comment read in a row is `failed` without `failure_reason`; `pr_closed` is queued once per round whose cancel reason is `pr_closed` and once per record the closed-PR sweep or `confirm` ends; `pending_expired` with the expiry; `remote_moved` with the stored `moved_head`; `confirm_incomplete` once per record (the outbox row is the marker); `teardown_refused` with `forks.refused_at`. A throwaway that stays stuck is a log warning only. `ineligible_comment` (opt-in, `attention.ineligible_comment`) fires once per PR for the first comment ineligible as `unknown_author` or `no_access`; `own`, `bot`, `resolved`, `minimized` and `unknown_access` (a lookup that may pass on the next read) never fire it. `reads_third_party` and `tainted` are true on every payload that has them in 0.x. Deviation from the design guide's `post-pending` wording: the record's `summary` is a fixed phrase and never agent text, so a notification can use it.

## Config

Location, drop-ins and precedence follow the design guide (`~/.config/review-respond/config.yaml`, `config.d/*.yaml`, `XDG_CONFIG_HOME`, flags over per-repo over environment over config over defaults). `schemas/config.json` is self-contained and `config.example.yaml` documents every key.

| Key | Default | Meaning |
|---|---|---|
| `me.name`, `me.accounts` | OS user, none | your name for audit and the trailer; per-host account ids (a map from host to id; otherwise `forgectl whoami`) |
| `hosts.<host>.token_env`, `.token_command` | none | credentials for the push (a variable name or an argv list); never stored. A `<host>:<port>` key matches the host with any port (the port is ignored); two keys that reduce to one hostname must carry the same credentials, or the push step refuses them as `config_invalid` |
| `hosts_to_check` | hosts that `forgectl whoami` lists with a credential | hosts whose PRs `check` lists |
| `reviewers` | `[]` | entries `<host>:<id>` whose comments are always eligible; `repos.<id>.reviewers` replaces this list |
| `bot_authors` | `[]` | entries `<host>:<id>` treated as bots |
| `respond_to_own_comments_prefix` | `null` | opt-in prefix for your own comments |
| `settle` | `5m` | minimum age of the newest eligible comment |
| `max_rounds` | `3` | counted rounds per PR |
| `pending_ttl` | `7d` | pending confirmation lifetime |
| `access_cache_ttl` | `1h` | cache of `forgectl access` answers |
| `prefer_owner` | `ticket-work` | preferred owner label when several agents match |
| `resolve_after_confirm` | `false` | resolve replied threads after confirm |
| `off_limits` | review-watch's list | globs |
| `skill`, `permission_profile`, `sandbox`, `setting_sources`, `env_allowlist`, `model`, `agent.timeout` | `respond-to-review`, bundled profile, `required`, empty, `[]`, none, none (the kind's own timeout applies) | per-call safety settings (Session settings); `setting_sources` must stay empty |
| `jobs.queue`, `.kill_grace`, `.max_running`, `.pass_env` | `respond`, `125s`, `1`, `[]` | job placement; `max_running` bounds queued plus running rounds in both placements; `pass_env` names the variables passed to the job (with jobsctl their values come from jobsctl's `env_file`) |
| `git.user_name`, `git.user_email`, `git.trailer` | from your git config, from your git config, the default trailer | commit identity; the trailer is a non-empty string |
| `limits.requests_per_host`, `.prompt_bytes`, `.reply_bytes`, `.diff_bytes` | `120`, `65536`, `8192`, `262144` | bounds; a stored diff over `diff_bytes` is flagged `oversized` |
| `attention.ineligible_comment` | `false` | fire a hook for ineligible comments |
| `retention.records` | `30d` | prune age |
| `cron.env_file` | `null` | absolute path of a file sourced before `check` in the cron line |
| `hooks.<name>` | none | hook command lists |
| `review_bodies.enabled`, `review_bodies.states` | `false`, `[changes_requested, commented]` | 1.x: a boolean; a non-empty list of distinct strings from `approved`, `changes_requested`, `commented`, `dismissed` (see Review bodies: config) |
| `repos.<id>.*` | none | per-repo overrides, exactly these keys: `respond_fresh`, `respond.allow_commands`, `respond.read_dirs`, `settle`, `max_rounds`, `reviewers`, `review_bodies.enabled`, `review_bodies.states` |

Every duration (config keys, `--older-than`, `--since`) is an integer and a unit: `ms`, `s`, `m`, `h` or `d`. Invalid config fails fast with the key's name. Every command except `validate` loads the config first and exits 2 `config_invalid` (the message names the file or `REVIEW_RESPOND_*` variable and the key, never the value) when it is invalid.

Loading: with `--config PATH` that file replaces `config.yaml` (it must exist) and the drop-ins are read from the `config.d` beside it. A missing default `config.yaml` means built-in defaults (any other failure to read it, such as a permission error, exits 2). In `config.d`, dotfiles and names that do not end in lowercase `.yaml` are skipped; symlinks are followed and the target is checked. Each file and drop-in is at most 256 KiB (1 MiB together, 256 drop-ins) and must be a regular file owned by you and not writable by group or others, because hooks run from this config; the same owner and write checks apply to the `config.d` directory and to the directory containing the config file (the sticky bit waives only the group/world-writable refusal; the directory must still be owned by you, so a root-owned `/tmp` is refused). When the config file or a drop-in is a symlink, the directory holding its target gets the same owner and write checks. YAML anchors, aliases, tags, duplicate keys, non-string keys and the merge key are refused, and `yes`, `no`, `on` and `off` are strings. A bare YAML `0` is an integer, not a duration: write a zero duration quoted (`'0'`, `'0s'`); the error message says so. A key may be `null` only where `schemas/config.json` allows it. A `repos.<id>` key left out inherits the global value. Narrower than the schema: durations are at most `3650d`, `pending_ttl`, `agent.timeout`, `jobs.kill_grace` and hook timeouts are not `0`, a hook timeout is at most 600 seconds, `async` is for post hooks only, `jobs.pass_env` cannot name `REVIEW_RESPOND_*`, a trailing newline is refused in every pattern-checked field, free text (`skill`, `permission_profile`, `model`, `git.*`, `token_command`, `allow_commands`, `read_dirs`, `respond_to_own_comments_prefix` and hook commands) has no control characters, U+2028, U+2029 or bidirectional control characters (a hook `cmd` may hold a newline or tab), `skill`, `model`, `git.user_name` and `git.trailer` are not blank, and `cron.env_file` uses only letters, digits and `. _ / ~ + @ : = , -` (the cron line sources it in a shell). `sandbox: preferred` or `off` prints the warning `sandbox_weakened` (also under `--quiet`, since it concerns a safety setting). A `REVIEW_RESPOND_*` variable that is not in the Environment variables list below is ignored with the warning `env_ignored` (`--quiet` suppresses only the stderr display; the warning is still logged in `log.jsonl`, see Audit and log).

## Environment variables

`REVIEW_RESPOND_<KEY>` sets only these keys (nested keys joined with `__`): `settle`, `max_rounds`, `access_cache_ttl`, `prefer_owner`, `retention.records` (`REVIEW_RESPOND_RETENTION__RECORDS`) and `limits.requests_per_host`. An override applies to the command that reads it; jobs never see `REVIEW_RESPOND_*` (Job). Every other key is config-file only, including every safety key (`off_limits`, `sandbox`, `permission_profile`, `setting_sources`, `env_allowlist`, `skill`, `hosts.*`, `git.*`, `jobs.*`, `hooks`, `reviewers`, `bot_authors`, `respond_to_own_comments_prefix`, `resolve_after_confirm`, `repos`). Credentials are named in config and read from the environment. A listed variable with an invalid value exits 2 naming the variable (an empty value is invalid, not unset). Hook variables are listed under Hooks.

## Labels

review-respond puts these labels on what it creates: on forks, `pr=<host/path#N>`, `owner=review-respond`, `repo=<id>` and `round=<round id>`; on throwaways, `app=review-respond`, `role=round` or `role=clean`, `round=<round id>` (the round throwaway) and `pending=<pending id>` (added to the round throwaway with `wtctl label add` when the record is created, given at create time to the clean one); on jobs, the correlation labels `pr`, `round` and `owner`. It gives no meaning to any other label. It reads the `pr` and `owner` labels of agents only to find the original agent and verifies the match.

A label value is at most 256 characters; a PR reference or repo id longer than that is not used as a label (warning `label_skipped`), and such a PR has no label lookup of the original agent (a fresh session if the repo opted in, else block `no_agent`).

## Files and state

State under `~/.local/state/review-respond/` (`XDG_STATE_HOME` respected): `state.db` (private SQLite, WAL, versioned additive migrations), `log.jsonl` (public, hash-only, no comment text), `audit.jsonl` (public), and directories for prompt files, generated profiles, the output of detached jobs (`jobs/`), stored artifacts, stored diffs and reply drafts, each deleted when its record ends or by `prune`. The state directory and its subdirectories are created 0700 and every file 0600 (explicit modes, not the umask). Every command except `validate` refuses to run (exit 12 `state_unsafe`) when the state directory is not owned by you or is accessible to group or others. The state check is the first step of every command except `validate` (which never opens the state; its own check reports a bad directory), before the config is read, so a bad state directory is reported whatever the config says. A symlinked or non-directory state path, and a `state.db`, `state.db-wal`, `state.db-shm` or stored file that is a symlink, not a regular file, hard-linked, owned by another user or not mode 0600, is refused the same way; so is a stored file that is missing or whose sha256 differs from its record, a `state.db` that is corrupt or not SQLite, and one that belongs to another program (a non-zero SQLite `application_id` other than review-respond's `0x52525350`, a negative `user_version`, or tables with no version). Migration 1 sets that `application_id`. Nothing unsafe is repaired. The first run of any command except `validate` and `--dry-run` creates the state directory (0700); `--dry-run` verifies an existing directory but never creates one. Stored text files (prompts, profiles, artifact copies, stored diffs and reply drafts) live in a directory named by the id of the one round or pending record that owns them and are named by the sha256 of their content, so no file is shared between records, and a file is deleted only with its owner. The prompt file is the exception: `prompts/<round id>.md` is not named by hash, not recorded with a sha256, and is deleted when the round ends. The managed crontab block written by `cron install` has the first line `# review-respond managed v1 every=5m`, a `PATH=` line, then the line `*/5 * * * * [. '<env_file>' &&] [XDG_CONFIG_HOME='<dir>'] [XDG_STATE_HOME='<dir>'] '<absolute review-respond>' check --quiet` (the env-file prefix only with `cron.env_file`, each XDG assignment inline only when that variable is set at install, with the same refusal rules as `PATH`) and the last line `# review-respond managed end`.

## Concurrency

One lease table has three key kinds: `pass`, `pr:<PR digest>` and `round:<round id>`, one row format and one takeover rule. A lease row holds the holder's PID, process start time, boot id, `acquired_at`, `renewed_at` and `expires_at`. The holder renews it every 60 seconds from a heartbeat while it holds it; it expires 5 minutes after the last renewal. Another process takes a lease over when its holder is verified gone (PID absent, a zombie, or its start time or the boot id differs), whether or not it expired. Without `/proc`, or when a live PID's `/proc` entry cannot be parsed, only an absent PID counts as gone: a live PID is never judged gone. The state directory must be used from one PID namespace (all commands of one state directory run in the same namespace; PIDs from another namespace cannot be verified). An expired lease whose holder is alive is never taken over; it is logged (`lease`, `stalled`). Every state write is a compare-and-set on the row's `rev` in a transaction that also checks the writer still holds its lease; a lost lease aborts the command with exit 1 `lease_lost`. No lease is held across a jobsctl queue wait; the `round:` lease is held by `_job` for its whole life (it is the job's liveness). After the round is `running`, `_job` takes no `pr:` lease: each of its transitions is one transaction that checks the `round:` lease and is a compare-and-set on the row's `rev`, so another command's write to the PR's rows (which holds `pr:`) cannot be lost or interleaved with it.

| Command | Leases | When contended |
|---|---|---|
| `check`, `prune` | `pass` for the run; `check` also takes `pr:` per PR step without waiting | a second caller exits 0 with `already_running: true` (also `check --pr`); a held `pr:` lease skips that PR (`lease_held` in its result) |
| `respond`, `stop` | `pr:` | wait up to 30 s, then exit 20 `busy` |
| `confirm`, `reject`, `edit`, `drop-reply` | `pr:` of the record's PR, held for the whole command | wait up to 30 s, then exit 20 `busy` |
| `_job` | `round:` for its life, taken without waiting (a live holder: exit 0); `pr:` only for the PR and comment read, the record of that read and `queued -> running`; every later transition runs under `round:` alone | `pr:` waits up to 60 s, then exit 1 `lease_timeout` (the round stays as stored, for the finalizer or the queued reconcile) |
| finalizer in `check`, `show`, `confirm` | `round:` only by takeover | a live holder: skip; `show` prints the stored row with `finalize: busy` |
| `list`, `show`, `pending`, `export`, `validate` | none | |

The closed-PR sweep calls the `stop` function inside the `pr:` lease `check` already holds for that PR. Only `check` and `prune` report `already_running`; a contended `confirm` exits 20 `busy`, never 0.

## Audit and log

`audit.jsonl` records every external action: each push and each reply post, as an `attempted` record before the call and an outcome record after it sharing an `attempt_id` (22 URL-safe characters, 128 random bits), with `ts`, `actor`, `decision_id`, `target` (PR), `action`, `inputs` (head sha, diff sha256, commit sha, the pending id, `config_sha256` of the merged config after defaults, and `override_escalation: true` when given) and `result`. The `action` is one of `push`, `reply`, `resolve`, `confirm`, `reject`, `edit`, `drop_reply`, `stop`, `teardown`. Human decisions (`confirm`, `reject`, `edit`, `drop_reply`, `stop`) are single outcome records. If the first append fails nothing is sent. `log.jsonl` holds events (`check_pass`, `pr_state`, `round_state`, `pending_state`, `hook_result`, `finalize`, `host_failed`, `lease`, `warning`) with ids and hashes only. Schemas: `schemas/audit.json`, `schemas/log.json`.

Details of the writers:

- `validate`, `--dry-run` and the read-only commands (`list`, `show`, `pending`, `export`, `cron`) neither create nor write `audit.jsonl` or `log.jsonl`; they only print config warnings. `show` runs the finalizer, which writes round state: the finalizer opens the writers itself when it acts.
- An existing `audit.jsonl` or `log.jsonl` that is a symlink, a FIFO or other special file, hard-linked, owned by another user, or accessible to group or others, or that was replaced, renamed or unlinked while open (checked again under the lock on every append), makes a write command exit 12 `state_unsafe`. Nothing is repaired.
- A failed `attempted` append exits 1 `internal` and the caller does not act. A failed `outcome` append after the action exits 1 `internal` (the action already happened; the failure is the record of it). A failed `log.jsonl` append prints one stderr warning and the command continues.
- `decision_id` is `null` with no ids, a string with one, an array with two or more (at most 16, duplicates removed, order kept).
- Warning events (`warning`: a code, an optional PR or round id, and a `key` that is sanitized and at most 256 characters; the message is never logged) are written even under `--quiet`, once per invocation. `log.jsonl` has no rotation and no deduplication and grows without bound; a persistent warning adds a line per run.
- `lease` events: `lost` is level `error`, `taken_over` and `stalled` are `warn`. `acquired` and `released` are in the schema enum but are not emitted. A `pr:<digest>` key has no canonical PR, so its event has no `pr`; a `round:<id>` key fills `round` only when the id matches the round-id pattern, otherwise the event has no `round`.
- `inputs` may also hold `round` (a round id), `comment_id` and `actor_source` (`flag`, `tty` or `default`; reserved, not yet written by any command).
- `result.exit_code` is `null` or an integer from -2147483648 to 2147483647 (negative values are signals); timestamps given as datetimes must carry a time zone.

## Hardened git

review-respond runs git itself, only in the clean throwaway that no agent wrote, and always through one module that implements architecture section 13.2 rule 10: an environment built from scratch, the full override list, the injected flags and rejected options, a fixed allowlist of subcommands (`rev-parse`, `config`, `ls-remote`, `add`, `diff`, `commit`, `push`, and `check-ref-format`, which reads no repository and so runs with the scrubbed environment only, as does the `--version` check), filter-driver and extra-header blanking from `config --list -z`, explicit `--git-dir` and `--work-tree`. Deviations from the recipe's literal text, all found against real git and recorded in `docs/design.md`. The override list is a superset of the recipe's: besides every recipe entry it sets `color.ui=never`, `diff.noprefix=false`, `diff.mnemonicPrefix=false`, `core.commentChar=#`, `i18n.commitEncoding=utf-8`, `core.quotePath=true` and `core.abbrev=40`, so that repository config cannot change the bytes of the stored diff or of the committed message. The environment holds exactly `PATH` (the git directory first, then `/usr/bin:/bin`), `HOME`, `LC_ALL=C`, `GIT_CONFIG_NOSYSTEM`, `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_TERMINAL_PROMPT=0`, `GIT_EDITOR=:`, `GIT_ALLOW_PROTOCOL`, `GIT_NO_LAZY_FETCH`, `GIT_NO_REPLACE_OBJECTS`, `GIT_GRAFT_FILE`, `GIT_SHALLOW_FILE`, `GIT_SSH_VARIANT=ssh`, `GIT_LITERAL_PATHSPECS=1`, `GIT_OPTIONAL_LOCKS=0` (git takes no optional lock, so a read does not write the index), `SSH_AUTH_SOCK` for an ssh URL only, and the `GIT_CONFIG_COUNT` entries.

1. `GIT_ALLOW_PROTOCOL` is `none` for every command except `push` and `ls-remote`, which get the scheme of the URL in use (`file` for a plain path); a push over `none` fails.
2. `GIT_SHALLOW_FILE` is the clean throwaway's own shallow file, not `/dev/null`. With `/dev/null`, a push of a new commit to an existing branch from a shallow clone (`--depth 1 --no-single-branch` of a multi-branch remote) fails (`Could not read <sha>`, rc 1); reproduced on git 2.34.1 and cited for 2.43, a `live` control pins it.
3. `GIT_LITERAL_PATHSPECS=1` is set in the environment and paths go through `--pathspec-from-file` with `--pathspec-file-nul`, since a leading `--literal-pathspecs` option is refused by the recipe's option rule.
4. `core.sshCommand` is one argv element, `core.sshCommand=ssh -o BatchMode=yes`.
5. review-respond's own injected diff flags `--text --full-index --no-renames` and, for patch output, `--no-color --src-prefix=a/ --dst-prefix=b/` (and `--cleanup=verbatim` for a commit): the module inserts them with the other injected flags, callers may not pass them, and the option-abbreviation rule compares against the table of exact options (so `--text` is not an abbreviation of `--textconv`); a `live` test covers both.

The module (`src/review_respond/hgit.py`) is the only caller of git. It takes the clean checkout (a real directory owned by the current user whose `.git` is a real directory: no symlink, pointer file or `commondir`; checked again before every call), always passes `--git-dir` and `--work-tree`, and accepts only the options in a per-subcommand table of exact spellings (an abbreviation is not in the table, so it is refused; an option given twice is refused; a value after an option never starts with `-`; file values are absolute paths of regular files owned by the current user, not symlinks and not under the checkout's `.git`, and the caller keeps them in its own stored-file directory). Positionals are refused unless they are a revision of `diff` or `rev-parse` (`HEAD` with one `~N` or `^N` suffix, or a full hex object id: no path, `:`, `..` or `@{`, so `diff` never becomes a `--no-index` diff of two host files) or the one key of `config --get`. A `--pathspec-from-file` list is read by the module, always NUL-separated (`--pathspec-file-nul` is injected), and every entry passes the artifact path rules; paths in argv follow a `--` the module adds, pass the same rules and are capped in count and in total size (64 KiB). `push` and `ls-remote` have fixed shapes: the URL is `https://host[:port]/path` (no userinfo), `ssh://[user@]host[:port]/path` or `user@host:path`, or an absolute local path (never `file://`, a transport helper or any other form; a port outside 1 to 65535, `%`, `?`, `#`, whitespace, an IPv6 literal, an uppercase scheme and `::` are refused), the refspec is `HEAD:refs/heads/<ref>` (no force, no deletion), and a token goes only over https as the one URL-scoped header.

Branch names (the head ref of a push) are narrower than git's: components of `[A-Za-z0-9_][A-Za-z0-9._-]*` joined by `/`, no component ending in `.lock` or `.`, no `..`, at most 200 bytes, not `HEAD` and not `refs/...`; a non-ASCII name is refused with a clear error (a name git accepts, such as `feat/a+b`, `feat/#12`, `@types` or `fix-é`, is refused here).

Every call has a timeout (60 s for a local command, 120 s for `push` and `ls-remote`) and an output cap through the gateway (1 MiB by default; the caller may lower it), and the gateway stops the whole process group on either. Output that is not valid UTF-8 is refused (fail closed), as is a repository config with a driver or header name that is not valid UTF-8. Three more refusals follow from the recipe. First, a failed or cut-off `config --list -z` fails the call closed, and so does a config with a `hook.*` key (newer git runs hooks from `hook.<name>.command`). Second, `push` and `ls-remote` accept only a repository config whose keys are all on an allowlist (after dropping the entries that equal the module's own overrides): `core.{repositoryformatversion,filemode,bare,logallrefupdates,ignorecase,symlinks,precomposeunicode}`, `extensions.{objectformat,worktreeconfig}`, `user.*`, `branch.*`, `remote.<name>.{url,fetch}` where `<name>` matches `[A-Za-z0-9_.-]+`, and the `http.*extraheader` keys, which the module blanks. A denylist cannot work here: git looks up `remote.<the URL it was given>.url` and uses it, so a config with such a key redirects a push to another host; a `<name>` that contains `:` or `/` is refused for that reason. `url.*.insteadOf`, `pushInsteadOf`, `http.*`, `credential.*`, `core.gitProxy` and `remote.*.uploadpack|receivepack|uploadarchive|proxy|proxyauthmethod|pushurl|vcs|mirror` all fall outside the allowlist. The keys git writes for a partial clone (`remote.<name>.promisor`, `remote.<name>.partialclonefilter`, `extensions.partialclone`), sparse checkout (`core.sparsecheckout`), a `--mirror` clone (`remote.<name>.mirror`) and `remote.<name>.tagopt` are outside it too, so such a checkout is refused for `ls-remote` and `push` (fail closed): the clean throwaway must be a plain clone. Third, the key is named in the error (truncated and printed with escapes). A push to a plain local path starts that repository's own `receive-pack`, which does not inherit the overrides (git clears `GIT_CONFIG_PARAMETERS` for local transports); the target of a real push is a forge URL. The `live` suite does not exercise an https redirect, `http.proxy`, a credential helper or an https token on the wire: they need a TLS server, so they are checked as effective config and as allowlist refusals only (listed in the PR as not live-tested).

The vector tests against real git are `live` (`tests/test_hgit_vectors.py`, run with `pytest -m live`), as the plan lists them; the argv, refusal and correction tests, and a smoke run against real git, run in CI (`tests/test_hgit.py`).

A `live` regression test of the recipe is required, on the git floor before 1.0.

## Review bodies (1.x)

Implemented in 1.x (decisions D-31 to D-40 in [`design.md`](design.md#1x-review-bodies-46)). Every rule in this section applies only to a repo whose `review_bodies.enabled` is true; with it false (the default) review-respond behaves as 0.x apart from the two additive output members `kind` and `review_state` (goldens and the schema gain exactly those; every other 0.x test passes unchanged) and makes no `forgectl reviews` call in `check` or `respond`. The one exception is `confirm`, which reads reviews for an open reply to a review body, so replies already delivered stay answerable after the option is turned off. Whenever the current config has the source off for a repo, its review records are excluded from `eligible_unhandled`, `list` counts, `respond` and job selection, whatever their stored state. Rules not named here (settle, due rule, rounds, the record, confirm order, hooks, cleanup) apply to a review body as to a general comment. GitLab has no review objects (forgectl's `reviews` is always empty there; a GitLab review's text is a discussion note that `comments` already returns), so the source changes nothing on GitLab.

### Review bodies: config

| Key | Default | Meaning |
|---|---|---|
| `review_bodies.enabled` | `false` | read review bodies as comments |
| `review_bodies.states` | `[changes_requested, commented]` | review states whose body is eligible; a subset of `approved`, `changes_requested`, `commented`, `dismissed`, not empty |

`repos.<id>.review_bodies.enabled` and `.states` (a boolean and a list of strings, as above) override the global keys. Each key is resolved separately (the repo's, else the global, else the default); the object is never replaced as a whole. Both are config-file only (no `REVIEW_RESPOND_*` variable). A `REVIEW_RESPOND_REVIEW_BODIES__*` variable is ignored with the warning `env_ignored`. The minimum forgectl rises to the release that reports `minimized` on reviews (a cross-tool need, design D-36); `validate` checks it only when the source is on for some repo (see Dependencies).

### Review bodies: detection

```text
read_comments(pr):                        # 0.x steps unchanged; first, always: pr.review_records_current = false; then, when the source is on for pr's repo:
   forgectl reviews <pr> --json            # checked against its pinned schema like every forgectl answer
   failed or bad_output: review records unchanged; warning reviews_read_failed (key: the PR digest); the comment read stands
   upsert every returned review whose id has a stored record (a body now empty: empty_body, hash updated) and every never-stored review with a non-empty body; skip only a never-stored empty review
   complete: true: a stored review id absent from the read's full review list -> deleted; pr.review_records_current = true
   complete: false: nothing deleted, flag stays cleared
at the start of every check pass and respond, for each repo (independent of any PR read; under `--dry-run` the same exclusions are computed in memory and nothing is written):
   source off: clear its review_bodies_since; its unhandled review records -> seen
   source on and no watermark: review_bodies_since = the command's start
```

`review_records_current` (an additive column of `prs`) is cleared at the start of each `read_comments` and set by any `complete: true` reviews read whose processing finished (including a PR with no reviews or unchanged ones). A review record is eligible-unhandled for due, `respond`, job selection and the prompt only while it is set, so after a failed or incomplete reviews read the PR's review records are excluded until the next complete read; the comment path is unaffected.

The reviews read costs 1 more in the budget estimate (`2 + stored records / 100`). Its `complete: false` marks nothing deleted and is not a failure. When `forgectl whoami` was answered in the same command and names the PR's host as `gitlab` (it is asked when the host has no configured account id or `hosts_to_check` is unset; the backend is not stored), no `reviews` call is made: the read counts as a complete one with no reviews. Otherwise a GitLab PR makes the call and gets an empty complete answer. `records_current` and `last_comments_read_at` follow the comment read alone. `latest_by_reviewer`, `review_decision` and the approval counts of the answer are not used (they are still checked against the pinned schema, item by item).

### Review bodies: eligibility

A review body is eligible by rules 1 to 3 of Eligibility (own, bot, unknown author, `reviewers` or write access, the same access cache and budget) and these: its `state` is in `review_bodies.states` (else reason `review_state`), it is not minimized (reason `minimized`), and its body is not empty by the artifact's reply-body emptiness rule (reason `empty_body`; a never-stored review with an empty body is not stored, a stored one is still upserted so its hash updates). Rule 4 (the PR) applies; rule 5's thread part does not (a review has no thread). The reporting order is `unknown_author`, `own`, `bot`, `minimized`, `empty_body`, `review_state`, then the access reasons. A state is re-read on every read: a `changes_requested` review that is dismissed becomes ineligible (`review_state`, under the default list) and so is never delivered if it was still unhandled. `attention.ineligible_comment` covers review bodies as comments.

### Review bodies: handled set

A review body is a comment record with `kind: review`, the id `gh:r:<node>`, `thread_id` stored as the empty string (the column is NOT NULL) and printed as null, `path` and `line` null, `review_state` the latest state read, `created_at` the review's `submitted_at`, and the body hash of forgectl's `body`. The states and rows of Handled set apply, with these differences:

- First sight: a review whose `submitted_at` is before the repo's `review_bodies_since` (the local start of the first `check` pass or `respond` that found the source on for that repo with no watermark, stored per repo) is `seen`; any later one is `unhandled`.
- The resolution rows never apply. The edit row (`handled` to `unhandled`) reads "still eligible" for "its thread is unresolved".
- A state change alone is not an edit: it changes `review_state` and eligibility, never `edited`, `settle_ts` or a pending reply.
- Turning the source off for a repo (applied at the start of the next `check` pass or `respond`, not by a PR read) clears `review_bodies_since` and moves its `unhandled` review records to `seen`; `delivered` and `handled` ones are left to their rounds and records. Under `--dry-run` the same exclusions are computed in memory and nothing is written. Turning it on again sets a new watermark, so nothing written while it was off is answered.

### Review bodies: prompt

Review bodies go in the same fence as comments, ordered by `settle_ts` with ties broken by kind (`review` first) and then id. A review body's header line is `review id=... author=... edited=true state=... commit=...` (`state` the review state, `commit` the review's 40-hex commit sha or the bare word `none`), (the `review id=`, `author=`, `state=` and `commit=` values follow the quoting rules of Prompt details; `commit` is the bare word `none` when absent), followed by its body with the same bar prefix, the same sanitizer and the same 16 KiB cut. While the source is on for the repo, an inline comment's header gains `review="<id>"` (quoted, after `reply_to`) when forgectl names its review (stored with the comment record from 1.x on). A review header has no `thread`, `reply_to`, `outdated`, `path`, `line` or `side`. The job selects review bodies by the rule of the due rule and `respond` (the source on for the repo and the PR's review records current) and shows the text of its own reviews read, so a review-only PR gets a real round. Nothing else in the prompt changes.

### Review bodies: replies

A reply to a review body is posted as in Replies with `--to <the gh:r: id>`; pr-comment posts a new general comment and reports `threaded: false`. The dedupe key, statuses and exit mapping are unchanged. A review id is judged only by the reviews read; the comments read is made only when a non-review reply is open, so a record with only review replies open makes no comments read for judging (the optional resolve step reads comments only when a threaded comment reply posted). `confirm` reads `forgectl reviews <pr>` once per call, only when an open reply targets a review id, and both reads happen before the first post; a failed read exits 12 `lower_failed` with no status changed. A review absent from a complete read is `skipped` (`comment_deleted`), absent from an incomplete one stays `pending`, a body hash other than `delivered_sha256` is `skipped` (`comment_edited`); the review's state never skips a reply. Review replies have no thread (`thread_id` null in `resolved` and `delivered` lookups), so `thread_resolved` never applies and `resolve_after_confirm` skips them. A review is also `skipped` (`comment_deleted`) when its live read says `minimized: true` (hidden; checked after the absent test and before the hash test, so a hidden and edited body is `comment_deleted`): a hidden body is ineligible (design D-36), and posting would publish a standalone comment beside a body the forge hid. The reason reuses `comment_deleted`; there is no schema change. A dismissal and every other state change still post. A comment reply is unchanged (its reply stays inside a collapsed thread). A review reply that went out before a crash (`unknown`) can end `skipped` (`comment_edited` or `comment_deleted`) at the next `confirm` when the review changed or was hidden while the process was dead, with no second post; the audit then shows `attempted` without an outcome, as for comments. The bundled skill tells the agent that a reply to a review body appears as a standalone comment.

### Review bodies: output

- Every comment record (`show --json`) gains `kind` (`comment` or `review`) and `review_state` (one of the four states, null for `kind: comment`); inline comments store `review_id` from the forgectl comment object (used for the `review=` prompt attribute, not printed); `schemas/defs.json` `ineligible_reason` gains `review_state` and `empty_body`. Both are additive and appear on every record once 1.x ships. The migration is additive: `ADD COLUMN` `kind` (default `comment`), `review_state`, `review_id` on `comments`, `review_records_current` on `prs`, and a new `review_bodies_since` table keyed by repo.
- `list` counts, `nothing_to_respond`, `respond --dry-run`, `no_reply_comment_ids` and the hook payloads' `comment_count` include review bodies like comments. No hook payload key, audit field, log event field or artifact key is added; the log gains the warning code `reviews_read_failed`. `check` and `respond` count only eligible review bodies of repos with the source on. The `list` counts follow the same exclusion as the due rule: `unhandled` and `seen` count a review body only while the source is on and the PR's `review_records_current` is set; `ineligible` and `edited` count stored review records while the source is on, whatever the flag. A stored block's `comment_set_sha256` covers the eligible unhandled ids with review bodies counted while the source is on, whatever the flag, so a failed or incomplete reviews read never changes or clears a block.
- The artifact is unchanged: a reply's `comment_id` may be a delivered `gh:r:` id, which the existing comment-id pattern accepts.

## Upgrades

`state.db` migrations are additive. A newer schema than the binary knows makes read-only commands work and write commands exit 12 `version_skew`. The read-only commands are `list`, `show`, `pending`, `export`, `validate` and `cron` (`--dry-run` of any command is the other case: `--dry-run` only reads; `_job` is a write unless `--dry-run` is given). A read command still upgrades an older schema, because migrations are additive; only `--dry-run` and `validate` never migrate. `validate` does not open the state at all (its own check reports a bad state directory). `--dry-run` of any command creates nothing: with no state directory it runs without a store, with one it verifies the directory (an unsafe one exits 12) and reads `state.db` as it is, an older schema unchanged and a newer one as a read. The one thing a `confirm --dry-run` (and a `confirm`) creates in the state directory is the transient `probe-*` directory of step 2 (an empty repository skeleton for `ls-remote`), which it removes again; a `probe-*` directory a crash left behind is removed by the next probe once it is an hour old (only a real directory owned by you, never a symlink). Config keys added later have defaults. Hook payload keys are only added.

## Residual risks

- A prompt-injected fork can steer its own outputs (the edits, replies and message). They are untrusted and shown to you before anything is pushed or posted; nothing happens without your `confirm`.
- A fork carries its source conversation, which may contain secrets the original agent read. The sandbox has no network and the throwaway holds only the PR's files (architecture section 13.2, residual risk (i)).
- A human-only rule is advisory against a same-user process that claims a human actor.
- wtctl's throwaway `max_age` and an operator's own `prune` can remove a throwaway under a pending confirmation; `confirm` then refuses with `error.code: throwaway_missing` (exit 12) and `reject --redo` starts again.
- The edit test uses a body hash, so an edit that restores the earlier text is not seen.
- Access answers are cached and are by login; a collaborator removed within the cache lifetime stays eligible until it expires.
- The commit message and the diff are reviewed by you; a convincing change that you approve is yours.
- Between the last `ls-remote` and the push a branch deletion can still turn the push into a branch creation; the window is milliseconds and the host's ref lock covers every other race.
- A new file is committed without the executable bit.
- A PR on a host with a port has a non-plain id in notifications; notice-route stores its object id as null.
- The secret tripwire knows only a closed list of token prefixes and PEM headers; an encoded secret in the diff, the message or a reply is caught only by your reading of it.
- A stored file edited by a same-user process is detected by its hash; the state database itself is not authenticated.

## Platform notes

Linux and WSL are supported. macOS is checked by a manual checklist (the sandbox is Seatbelt; `lsof` for `in_use`). Interactive forks need tmux and are unverified in 0.x.

## TUI

None in 0.x. A `browse` command (`--focus`, `--result-file`) is a 1.x item and follows a feature inventory of forgectl's TUI. Automatic modes (`auto_reply`, `auto_push`), and fork PRs are 1.x items too.

## Objects

- **PR state** (`list`, `show`): `pr`, `repo`, `state`, `waiting_reason`, `block` (`reason`, `set_at`), `head_sha`, `head_ref`, `base_ref`, `is_fork`, `base_agent`, `rounds`, `unhandled`, `seen`, `ineligible`, `edited`, `pending_id`, `updated`.
- **Round** (`respond`, `show`): `id`, `pr`, `number`, `state`, `head_sha` (null until the job starts the round), `agent_id`, `base_agent_id`, `job_id`, `comment_ids`, `delivered` (comment ids), `counted`, `cancel_requested_at`, `cancel_reason` (`stopped`, `pr_closed`, `nothing_to_respond`, `read_failed`), `note_sha256`, `include_existing`, `escalation` (`{reason, summary}` or null, untrusted), `failure` (`reason`, `detail`), `started`, `ended`, `warnings`.
- **Pending confirmation**: Pending confirmations, Record.
- **Comment record** (`show --json`): `id`, `author_id` (null when the host gave none), `eligible`, `reason`, `state`, `delivered_sha256`, `delivered_from`, `handled_reason`, `first_seen_at`, `edited`, `thread_id`, `path`, `line`, `body` (untrusted, sanitized).

Every `--json` output is described in `schemas/cli/<command>.json`; fields that carry comment, reply, diff or message text are marked `x-untrusted`.

### Values

This subsection states what the schemas use so that they follow the interface.

- **PR reference**: forgectl's `pr` (`host/path#N`); `show` and `respond` also accept an https PR URL.
- **PR digest**: the first 20 hex characters of the sha256 of the PR reference; used in the job's unique key, the `pr:` lease key and hook dedupe keys.
- **Ids**: a round is `rd-` plus 8 characters of `[a-z2-7]`, a pending record `rp-` plus 8, a hook event `ev-` plus 16. A unique prefix of at least 4 characters after the prefix is accepted (several matches exit 21). Agent, job and throwaway ids are the siblings' own; comment and thread ids are forgectl's and opaque. `show` dispatches by prefix: `rp-` is a pending record, `rd-` a round, anything else a PR reference.
- **`pending` rows**: `id`, `tool` (`review-respond`), `action` (`push_and_reply`, `reply`), `target` and `pr` (the PR reference), `created`, `summary`, `expires`, `state`, `diff_sha256`, `content_sha256`, `files_changed`, `reply_count`.
- **Output envelopes**: `list` prints `{prs: [...]}`, `pending` prints `{pending: [...]}`, `respond` prints `{dry_run, round, comment_ids}`, `show` adds `object_type` (`pr`, `round`, `pending`), `check` prints `{already_running, dry_run, hosts: [{host, ok, code, warnings}], prs: [{pr, state, started_round, lease_held, errors}]}` (`errors` is a list of `error.code` values; an optional `error` member holds the envelope's object on exit 12), `stop` prints `{dry_run, round, changed, cancel_requested}` and `prune` prints `{already_running, dry_run, older_than, results: [{object_type, id, result}], warnings}` with `object_type` one of `round`, `pending`, `comments`, `throwaway` and `result` one of `deleted`, `would_delete`, `skipped`.
- **Stored text files** live in a directory named by their owning record's id and are named by the sha256 of their content (Files and state).
- **Config defaults** the schemas rely on: `me.accounts` maps host to id (default none), `agent.timeout` is null (the kind's own timeout applies), `permission_profile` is null (the bundled profile), `model` is null, `skill` is `respond-to-review`, `setting_sources` is empty (the only accepted value).
