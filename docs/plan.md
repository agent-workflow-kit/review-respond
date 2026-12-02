# review-respond: implementation plan

This plan implements [`interface.md`](interface.md) and [`design.md`](design.md). Each stage becomes GitHub issues; an issue is expanded into bite-sized test-first steps when it is picked up. Nothing here restates the interface: stages name the headings they implement.

## Conventions for every stage

- **Gateway boundary.** Every subprocess call (forgectl, agent-spawn, pr-comment, wtctl, jobsctl, git) goes through `src/review_respond/gateway.py`. Time is injectable: the gateway's `Clock` covers the waits and timeouts of its process handling, and code that needs the current time takes a `now=` argument (duration parsing does), so a test never patches the clock; the system clock is read only as the default of those two. Tests substitute fakes at that boundary and never patch the standard library.
- **Fakes and pinned schemas.** Each sibling has a fake binary in `tests/fakebin/` (copied per repo, never shared) and a copy of its schemas pinned to the minimum version in the design. A fake fails the test when the real sibling would refuse the call (an unknown flag, an argument that is not the documented form, a missing required flag).
- **Process and live tests.** Unit and process tests (jobs, leases, crash recovery between each pair of confirm steps, concurrent commands, a killed `_job`) run in CI. Tests marked `live` (a real headless fork round, the hardened-git recipe against real git, a push from a shallow clean throwaway to a real forge, `extract` limits, throwaway pruning, the sandbox probe) are deselected by default and never run in CI.
- **Golden files.** Every `--json` output and every hook payload has a golden file validated against its schema; every refusal reason, error code and state has at least one test that produces it.
- **Spike regressions.** Each verified behavior in the design's live-verification table becomes a test: a process test against the fakes where the fake can model it, otherwise a `live` test. Unverified items keep their conservative default and a tracking issue.
- **Safety tests.** Adversarial inputs are fixtures from the first stage: hostile comment text (fence breakouts, control and invisible characters), forged agent ids and labels, planted config and hooks in the round throwaway, symlinks, hard links and special paths in the artifact, a binary or hidden change in the diff, a moved head, a deleted comment and a resolved thread at each confirm step.
- **`make verify`** (ruff, pyright, pytest, markdown lint) passes before every commit. CI runs the same target on Linux only, plus the schema checks.

## Module map

| Module | Stage | Responsibility |
|---|---|---|
| `cli.py`, `config.py` | 0 | commands, global flags, exit codes, error envelope, config load and validation |
| `gateway.py`, `store.py` | 0 | the call boundary; SQLite, migrations, compare-and-set, leases |
| `audit.py`, `hooks.py` | 0, 5 | audit and log files; hook running, outbox delivery |
| `detect.py` | 1 | listing, comment reads, eligibility, the handled set, settle |
| `rounds.py` | 2 | round states, due checks, lineage, job submission and finalizing, cleanup |
| `job.py`, `prompt.py`, `artifact.py` | 2 | the hidden `_job` command, fenced prompt and sanitizer, artifact validation |
| `pending.py`, `diffstore.py` | 3 | the pending record, stored diff and flags, edits, expiry |
| `hgit.py` | 4 | the hardened-git module |
| `confirm.py` | 4 | the confirm order, push recovery and replies |
| `cron.py`, `validate.py` | 5 | the managed crontab block, offline validation |
| `plugin/` | 6 | the bundled plugin: the skill and its marker string |

## Stage 0: Scaffold, config, store, gateway

**Goal**: A runnable CLI skeleton with config, state and the call boundary, and every sibling fake.
**Success Criteria**: `--version`, `validate` (config and dependency checks against the fakes), global flags and the error envelope work; config errors name the key; migrations apply and a newer schema makes writes exit 12; leases and compare-and-set are tested; `audit.jsonl` and `log.jsonl` append with the documented fields.
**Tests**: config golden cases (every key, per-repo overrides, environment overrides, drop-ins); migration tests; lease takeover only for a verified-gone holder; log and audit schema validation; a fake that rejects an undocumented flag.
**Status**: Not Started

## Stage 1: Detection and eligibility

**Goal**: `check` lists your PRs, reads comments, applies eligibility and the handled-set rules and reports which PRs are due, without starting anything.
**Success Criteria**: per-host listing within the request budget, least recently read first; eligibility reasons recorded; edited, deleted and resolved comments handled as specified; first-sight rule per comment; settle clock from local first-seen times; `list` and `show` print the PR state.
**Tests**: fixtures from the digest of real forgectl output (ids, `is_bot: null`, `access` null, outdated threads); an edit that restores old text; a deleted comment; a host failure for one host; budget exhaustion.
**Status**: Not Started

## Stage 2: Rounds, job and artifact

**Goal**: A due PR gets a round: throwaway, prompt, forked session, validated artifact, recorded outcome.
**Success Criteria**: the round state table and the exit-code mapping of the run outcomes hold; a queued round whose job never ran is reconciled; fork lineage (base agent only changes on a confirmed round); cleanup of throwaways and forks; with and without jobsctl; `stop`; the prompt fence, the sanitizer and prompt limits; strict artifact validation (marker, ids, paths, sizes, `report.implicit`).
**Tests**: process tests with fake agent-spawn and wtctl for every outcome code; a killed `_job`; label forgery and unrecorded agent ids; a prompt with a fence breakout; each artifact failure; the `live` fork round (spike regression).
**Status**: In Progress (session settings #21, artifact validation #22, the `_job` command #23, job placement, the queued reconcile and the finalizer #24 done up to a validated artifact; `respond`, `stop` and the closed-PR stop #25 done; cleanup of throwaways and forks #26 done; the stored diff and the pending record follow)

## Stage 3: Pending confirmations and stored diff

**Goal**: A validated round becomes a pending confirmation with a diff the user can read.
**Success Criteria**: clean checkout, extraction and hardened `add` and `diff --cached` produce the stored diff, its hash and the flags list; the record, `pending`, `show`, `edit`, `drop-reply`, `reject` (with `--redo`) and expiry follow the state tables; the content hash covers diff, message and replies.
**Tests**: golden diffs including binary, renames, case-folding and hidden-change fixtures; `extract` refusals (atomic) and its known gaps; edit by an automatic actor refused; expiry and closed-PR sweeps.
**Status**: In Progress (the stored diff, flags and off-limits paths #28 and the pending record, `pending`, `show` and the state-by-command table #29 done; reject, edit and drop-reply #30 done; end_record and confirm follow)

## Stage 4: Hardened git and confirm

**Goal**: `confirm` commits and pushes exactly what was reviewed, then posts replies.
**Success Criteria**: the hardened-git module with the five documented corrections; the confirm order with its intent states and re-entry from every state; push guards (head repo, default branch, exact ref match); `remote_moved` detection; the commit message reduction; replies with per-comment dedupe keys and each skip rule; thread resolution when enabled.
**Tests**: every vector of the recipe against real git (`live`); a kill between each pair of steps; two racing confirms; a head that moves; a deleted comment and a resolved thread; a push that lands after a timeout; the three rejection texts.
**Status**: In Progress (confirm steps 1 to 9 done #32 to #35; the crash-recovery and race suite #36 done: real-process kills between each pair of steps 4 to 9, racing confirms, moved heads, late pushes, the three-line `ls-remote` case and `throwaway_missing`; the `live` hardened-git vectors remain)

## Stage 5: Hooks, cron, validate, maintenance

**Goal**: The operational surface.
**Success Criteria**: the five hooks with payload schemas and outbox delivery; the managed crontab block with a golden test (the harness reproduces it); `validate` probes the sandbox and dependency versions; `export`, `prune` (never touching a live round or a pending confirmation).
**Tests**: hook veto and escalation outcomes; outbox redelivery after a crash; cron block replacement (idempotent, an end-less block refused); prune never removes a protected throwaway.
**Status**: In Progress (hooks and the outbox #37 done; cron, validate, export and prune exist)

## Stage 6: Plugin, live suite, release readiness

**Goal**: A usable 0.x.
**Success Criteria**: the bundled `respond-to-review` skill and its marker string (equal to `job.SKILL_MARKER`); a documented permission profile; the `live` suite passes on the maintainer's machines (Linux, WSL); a macOS checklist is written; README quick start verified end to end against real siblings.
**Tests**: the `live` suite; a manual end-to-end round on a real PR.
**Status**: Not Started

## Stage 7 (1.x): Review bodies (#46)

**Goal**: With `review_bodies.enabled` on, review bodies are answered like general comments ([Review bodies (1.x)](interface.md#review-bodies-1x), design D-31 to D-40); with it off review-respond behaves as 0.x apart from the two additive output members.
**Success Criteria**: with the source off, review-respond behaves as 0.x apart from the two additive output members `kind` and `review_state` (goldens and the schema gain exactly those; every other 0.x test passes unchanged); with it on, a review body is detected, settles, is delivered, answered and replied to as a general comment, and the skip rules hold.
**Tests**: per child issue below; a full process round with one review body and one inline comment of the same review.
**Status**: In Progress (7.1 to 7.5 done; 7.6: README, banners and the live procedure done, the live runs V-20 to V-22 and the real round are human-gated and not run, so #110 and #46 stay open)

Child issues, in order:

1. **7.1 (done, #105) Config, schemas and migration.** `review_bodies` (global and per repo) in `config.py`, `schemas/config.json` and `config.example.yaml`; Each key is resolved separately (repo, else global, else default). Additive migration: `ADD COLUMN` `kind` (default `comment`), `review_state` and `review_id` on `comments`, `review_records_current` on `prs`, and a new `review_bodies_since` table keyed by repo; review records store `thread_id` as the empty string (the column is NOT NULL) and output prints it as null. `comment_record` and `ineligible_reason` in `schemas/defs.json`; `show` prints `kind` and `review_state`. Until 7.5 landed, `review_bodies.enabled: true` (global or per repo) failed config and `validate` with `config_invalid`, so no interim release had a silent no-op key; the refusal was a single release-gate constant, with a test-only override for the tests of 7.3 to 7.5, and both were removed in 7.5. The config hash (`config_sha256`) leaves `review_bodies` out while it holds only defaults, so a 0.x config keeps its hash. Depends on: none. Acceptance: 0.x goldens and the schema gain exactly the two new members and every other 0.x test passes unchanged; config errors name the key; a `REVIEW_RESPOND_REVIEW_BODIES__ENABLED` variable is ignored with `env_ignored`; until 7.5, `enabled: true` was refused as above. Tests: config golden cases (per-key resolution), migration up from a 0.x schema with real rows (comments keep their data and gain `kind: comment`), schema validation of the new members; until 7.5, the shipped default refused `enabled: true` (global and per repo) with `config_invalid`.
2. **7.2 (done, #106) forgectl `reviews` in the fake, the gateway and the pin.** Re-pin forgectl at the release that reports `minimized` on reviews and raise the minimum; add a strict `reviews` subcommand to `tests/fakebin/forgectl`; `gateway.forgectl.reviews`; the `reviews` entry in `grammar.json` and the `reviews` use and conditional minimum in the Dependencies row. The forgectl tracking issue (cross-tool) is in agent-workflow-kit/forgectl and linked from #46. Depends on: 7.1 and the forgectl release. Acceptance: the fake refuses what forgectl refuses; an answer with a missing or extra member is `bad_output`; `validate` checks the new minimum only when the source is on. Tests: fake contract tests; pinned-schema checks.
3. **7.3 (done, #107) Detection, eligibility and the handled set.** The second read in `read_comments`, the per-repo watermark, eligibility (state list, `empty_body`, `minimized`, reporting order), edits, deletions on complete reads only, the off-switch rule (run at the start of every `check` pass and `respond`, independent of any PR read), the `review_records_current` flag, the budget estimate and `reviews_read_failed`; populating `review_id` on inline comments from the forgectl comment object; review bodies in `list` counts, `nothing_to_respond`, `respond --dry-run`, `no_reply_comment_ids`, `check` and the hook `comment_count`. Depends on: 7.2. Acceptance: every rule of Review bodies: detection, eligibility and handled set has a test; a reviews read that fails or is incomplete never changes the comment path; review records are excluded from due, `respond`, job selection and the prompt after such a read until the next complete one, and whenever the source is off for the repo. Tests: on, off, on again with reviews written in between (none answered); dismissed while unhandled; edited after handled; a body that becomes empty (stored record upserted as `empty_body`, hash updated) and a never-stored empty review skipped; an empty-body review gaining text; a stored review absent from a complete read `deleted` and from an incomplete one not; a failed then an incomplete then a complete reviews read with the flag; an unhandled review record with the source off in config (excluded whatever its stored state); one test each for `review_id` population and for review bodies counted in `list`, `nothing_to_respond`, `respond --dry-run`, `no_reply_comment_ids`, `check` and hook `comment_count`.
4. **7.4 (done, #108) Prompt and skill.** The `review` header, the `review=` attribute on inline comments, the tie order, and the bundled skill's sentence on standalone review replies. Depends on: 7.3. Acceptance: prompt goldens with and without the source; fence-breakout and invisible-character fixtures inside a review body. Tests: prompt goldens; the marker test still passes.
5. **7.5 (done, #109) Replies at confirm.** The conditional `forgectl reviews` read, the skip rules for review ids, no resolve for them; the comments read only when a non-review reply is open; removal of the 7.1 `config_invalid` refusal of `enabled: true` (the release-gate constant); a reply created for a review record maps the stored empty-string `thread_id` to null (confirmreply tests `thread_id is not None`). Depends on: 7.3. Acceptance: deleted, edited and dismissed review bodies at confirm give `comment_deleted`, `comment_edited` and a posted reply; a failed reviews read exits 12 with statuses unchanged; a record with only review replies open makes no comments read; replies already delivered stay answerable with the source off; crash recovery tests still pass. Tests: process tests with fake forgectl and pr-comment; a reply to a review record is created with `thread_id` null, not the empty string.
6. **7.6 (live runs pending, #110) Live checks and docs.** V-20 to V-22 as `live` or spike checks on GitHub (V-22 is a throwaway test PR spike that edits, deletes and minimizes a review, not read-only; a negative result removes the D-36 gate; it may run as a spike before 7.2; V-21 posts one reply on a test PR); the README section on opting in. Depends on: 7.4 and 7.5. Acceptance: the live-verification rows are updated with results; a real round answers one review body.

## Version roadmap

- **0.x** is stages 0 to 6. Any breaking change before 1.0 is a `feat` whose title names the break.
- **1.0** requires: the `live` suite green against released versions of forgectl, agent-spawn, pr-comment and wtctl without interface changes; a real round run end to end on the maintainer's machines; the macOS checklist done; a deliberate breaking-change commit declaring the interface stable.
- **1.x** (additive): the automatic modes with the narrowed rule set recorded in the design (behind an enforced gatectl policy, forking only the original agent, plain-text replies only, exact allowlists); fork PRs (needs a wtctl option to fetch a given ref and the head repository's clone URL from forgectl); review bodies as a comment source (Stage 7); interactive forks once verified; a `browse` TUI after a feature inventory of forgectl's; a per-round cost cap once agent-spawn reports cost; a recipe for wiring pr-watch events to `check`.
- **2.0**: nothing planned.
