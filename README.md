# review-respond

Respond to review comments on your own pull requests, with fixes and replies you confirm.

review-respond is an awkit L3 (workflow) tool. It works fully standalone at a terminal: it does not need the `awkit` harness. This README is a guide; the normative rules, exact JSON shapes and every edge case are in [`docs/interface.md`](docs/interface.md), and the guide links into it instead of repeating it.

## Status

Version 0.x, in progress. Detection, rounds and the session safety settings work; the confirmation half does not yet: nothing in this version commits, pushes or posts anything on your behalf. [Commands](#commands) marks every command that is **planned** and not yet implemented, so this README never claims more than the code does. The design is [`docs/design.md`](docs/design.md) and the staged plan is [`docs/plan.md`](docs/plan.md).

## What it does

- Finds your open PRs on the hosts you configure and reads their comments through forgectl. Only comments from reviewers you list or from accounts with write access start work; your own comments, bots and everyone else's are recorded and never shown to the agent. Review bodies (the summary text of a submitted review) are read only when you opt in ([Review bodies](#review-bodies)); a review's inline comments always are. A PR whose head lives in a fork gets no round of any kind.
- Waits for a short quiet period, then runs one round per PR: it creates a throwaway checkout at the PR head and forks the PR's agent session into it, with the eligible comments as fenced data. The fork cannot stage, commit, push or reach the network.
- The fork edits files and reports replies, the files it changed or deleted and a proposed commit message. The output becomes a pending confirmation with the diff computed in a clean checkout; you list it with `pending` and read it with `show`. `confirm` runs its checks; its commit, push and replies are planned.
- `confirm` (checks implemented; commit, push and replies planned) acts only on what you saw: it rebuilds the clean checkout, refuses if the diff changed or the content hash you saw differs, commits with your identity through hardened git, pushes fast-forward only to the PR head ref and then posts the replies through pr-comment.
- Every reply and push needs your `confirm`. Automatic replies and pushes are planned for a later version (1.x); in 0.x review-respond never pushes or posts without you.

## Dependencies

- Python 3.12 or newer (the tool is a Python package; `uv tool install` fetches one if needed).
- `forgectl` 0.55.2 or newer (reads; binding A): `uv tool install git+https://github.com/agent-workflow-kit/forgectl`
- `agent-spawn` 0.34.0 or newer (finds and forks agents; binding A): `uv tool install git+https://github.com/agent-workflow-kit/agent-spawn`
- `pr-comment` 0.33.0 or newer (posts replies; binding A): `uv tool install git+https://github.com/agent-workflow-kit/pr-comment`
- `wtctl` 0.31.0 or newer (throwaway checkouts and file extraction; binding A): `uv tool install git+https://github.com/agent-workflow-kit/wtctl`
- `git` 2.34 or newer (hardened commit and push; binding A)
- `claude-session` 0.45.2 or newer and Claude Code, through agent-spawn, with `bubblewrap` and `socat` on Linux and WSL (the respond kind needs the sandbox; macOS uses its built-in Seatbelt sandbox and needs nothing extra): `uv tool install --link-mode=copy git+https://github.com/agent-workflow-kit/claude-session` (the copy mode is required: the sandboxed kind refuses to launch from a linked install)
- `jobsctl` 0.32.1 or newer (optional, binding A): `uv tool install git+https://github.com/agent-workflow-kit/jobsctl`; without it a detached job runs under an internal cap
- `cron` (a `crontab` program), only for `review-respond cron install`.

A missing or too-old sibling stops the command with a message naming its install command. The minimum versions are the Minimum column of the interface's [Dependencies](docs/interface.md#dependencies) table; a test keeps this list equal to it. Set up forgectl's hosts and tokens first: review-respond holds no host credentials of its own for reading.

## Install

```sh
uv tool install git+https://github.com/agent-workflow-kit/review-respond
```

For development, clone the repository, run `uv sync` and use `uv run review-respond ...`.

## Quick start

The hosts, repositories and names below are placeholders. Add `--json` whenever a script reads the output; the human text has no stability guarantee.

1. Install the dependencies above (including the sandbox prerequisites) and this tool.
2. Write a minimal config (see [Minimal configuration](#minimal-configuration)) to `~/.config/review-respond/config.yaml`. The file and its directory must be owned by you and not writable by group or others, because hooks run from this config. Create them with the right modes, since the default umask often makes the directory group-writable and `validate` then fails with `config_invalid`:

   ```sh
   mkdir -p -m 700 ~/.config/review-respond
   # write config.yaml, then:
   chmod 600 ~/.config/review-respond/config.yaml
   ```

3. Check that everything is in place. It is offline and read-only; it never prompts and never sends anything:

   ```sh
   review-respond validate
   ```

   It reports, in order, the `config`, `state`, `dependencies`, `sandbox`, `cron_path` and `credentials` checks. A failed check exits 12 and names the problem. The `sandbox` check asks claude-session whether the sandbox works for the `respond` kind (it runs nothing inside it); the `cron_path` check is skipped until you install the cron block (below).
4. Run one pass by hand and see what it found. `--dry-run` reads the stored state only and changes nothing; without it `check` contacts the hosts:

   ```sh
   review-respond check --dry-run
   review-respond check
   review-respond list
   review-respond show example.test/team/service#42
   ```

   `check` lists your open PRs, reads their comments, and starts a round for each PR whose eligible comments have been quiet for `settle` (5 minutes by default). Comments that already existed when review-respond first read the PR (created before `installed_at`) are recorded as `seen` and never start a round, so a first `check` or `respond` on an existing PR starts nothing; `respond` exits 22. Only `respond --include-existing` selects them.
5. Start a round for one PR now, ignoring the settle delay, or stop a queued or running one:

   ```sh
   review-respond respond example.test/team/service#42
   review-respond stop <round id>
   ```

   `respond` runs a Claude fork against your PR and so incurs agent usage. It accepts `--note-file F` to add your own note to the prompt (a file or `-` for stdin; free text never goes in argv). It exits 22 when the PR has no eligible unhandled comment.
6. Run the pass every 5 minutes from cron:

   ```sh
   review-respond cron install --dry-run
   review-respond cron install
   ```

   Details are in [Cron](#cron).
7. The bundled `respond-to-review` skill and the session permission profile it assumes are what the forked agent runs with; see [Permission profile](#permission-profile). You do not install either one: the plugin directory ships inside the package and is passed to agent-spawn on every round.

### The confirmation flow

Per the interface, a finished round becomes a pending confirmation that you review and act on:

```text
review-respond pending
review-respond show <pending id>
review-respond confirm <id> [--expect SHA]   (alias: approve)
review-respond edit <id> [--reply COMMENT_ID --body-file F] [--message-file F]
review-respond drop-reply <id> <comment_id>
review-respond reject <id> [--redo]
```

You read the diff, the commit message and each reply (shown sanitized and marked agent-written), optionally edit or drop replies, then `confirm`. In this version a round that ends successfully becomes a pending record you can list (`pending`) and read (`show`); `confirm` runs its checks (preconditions, live reads, the clean checkout and the recomputed diff) and then stops before the commit, which is not implemented yet (see the [open issues](https://github.com/agent-workflow-kit/review-respond/issues)), so nothing is committed, pushed or posted. You can already `edit` a reply or the commit message, `drop-reply` and `reject` (`--redo` makes the comments unhandled again for one more round); `edit` and `drop-reply` need a human actor (exit 13 otherwise). `confirm` needs a human actor (a terminal, or `--yes --actor human:<user>`) and exits 13 otherwise; `confirm --dry-run` runs the preconditions and the live reads and prints the plan.

## Commands

All commands support `--json`. Free text comes from files or stdin. The full contract, exit codes (including 22 `nothing_to_respond`) and refusal reasons are in [`docs/interface.md`](docs/interface.md).

Implemented in this version:

```text
review-respond check [--pr PR]
review-respond respond <pr> [--force] [--include-existing] [--note-file F] [--skill S] [--mode headless|interactive] [--override-escalation]
review-respond list [--state S] [--repo ID] [--waiting]
review-respond show <pr | round id | pending id>
review-respond pending
review-respond reject <id> [--redo]
review-respond edit <id> [--reply COMMENT_ID --body-file F] [--message-file F]
review-respond drop-reply <id> <comment_id>
review-respond confirm <id> [--allow-sensitive] [--expect SHA] [--override-escalation]  (alias: approve; runs the checks of its steps 1 to 5, then stops with exit 1 `internal`: the commit, the push and the replies are not implemented yet)
review-respond stop <round>
review-respond cron install|uninstall
review-respond export [--since T]
review-respond prune [--older-than D] [--dry-run]
review-respond validate
```

`export` prints the records of `log.jsonl` and `audit.jsonl` as JSON lines (`--since` takes an RFC 3339 time with an offset or a duration). `prune` removes finished records, old rounds of closed PRs, their stored files and old throwaways, never a live round, a pending confirmation or either log file; `prune --dry-run` lists what it would remove. Like every command except `validate`, `export` exits 2 `config_invalid` with an invalid config: run `validate` and edit the file.

`check`, `respond`, `stop`, `prune` and `cron` take `--dry-run`: no sibling write is made and no host is contacted (version probes and the crontab read still run). `confirm --dry-run` reads (the PR, the comments, the remote's default branch) and writes nothing. `validate` takes no config-loading shortcut: it loads the config itself and reports a bad one as a failed check.

## Minimal configuration

`~/.config/review-respond/config.yaml` (plus `config.d/*.yaml`; `XDG_CONFIG_HOME` is respected). Every key and its default is documented in [`config.example.yaml`](config.example.yaml); a missing file means the defaults. A minimal setup names the host to check, the credential variable for the push, and the reviewers whose comments always count:

```yaml
me:
  name: me
hosts:
  git.example.test:
    token_env: EXAMPLE_PUSH_TOKEN
hosts_to_check:
  - git.example.test
reviewers:
  - git.example.test:12345
repos:
  git.example.test/team/service:
    respond:
      allow_commands:
        - ["make", "test"]
```

- Credentials for the push are named in config (`hosts.<host>.token_env` or `token_command`) and read from the environment; the value is never stored. `validate` checks that the variable is set.
- `reviewers` entries are `<host>:<account id>`. Accounts with write access to the repository are eligible too; `reviewers` adds accounts that lack it.
- `repos.<id>.respond.allow_commands` is how a repository lets the agent run its test or build command (see the next section).
- Environment overrides: the interface's [Environment variables](docs/interface.md#environment-variables) section lists the few keys `REVIEW_RESPOND_<KEY>` can set. Safety keys are config-file only.
- An invalid config fails fast and names the key, never the value.

## Review bodies

A review body is the top-level text of a submitted pull request review ("please also rename X everywhere"). forgectl's `comments` does not return it, so by default review-respond never answers it. The source is off by default, because opting in changes what an agent reads, like `respond_fresh`, and it is switched on in the config file only (no environment variable; a `REVIEW_RESPOND_REVIEW_BODIES__*` variable is ignored with the warning `env_ignored`):

```yaml
review_bodies:
  enabled: true
  states: [changes_requested, commented]
repos:
  git.example.test/team/service:
    review_bodies:
      enabled: true
```

- `review_bodies.enabled` (default `false`) and `review_bodies.states` (default `[changes_requested, commented]`; a non-empty list from `approved`, `changes_requested`, `commented`, `dismissed`). `repos.<id>.review_bodies` overrides each key separately: the repo's value, else the global one, else the default. An approval ("LGTM") starts no round unless you add `approved`.
- Cutoff: the first command that finds the source on for a repo sets a per-repo watermark (`review_bodies_since`); a review submitted before it is recorded as seen and never answered. Turning the source off clears the watermark and marks unanswered review bodies seen, so turning it on again never answers what was written while it was off.
- A review body must pass the same checks as a comment (not your own, not a bot, from a listed reviewer or an account with write access). It is also skipped when it is empty, when its state is not in `states`, or when it is hidden (`minimized`).
- Cost and versions: with the source on, every command that reads a PR's comments (`check`, `respond`, `job`) makes one more `forgectl reviews` call per PR it reads, counted in the request budget (`limits.requests_per_host`). forgectl `reviews` with `minimized` needs forgectl 0.57.0 or newer; `validate` requires it only while the source is on for some repo, and `confirm` requires it whenever a reply to a review body is open, even after you turn the source off.
- GitLab has no review objects (a review's text there is a discussion note that `comments` already returns), so the setting changes nothing on GitLab; when `whoami` already named the host as GitLab in the same command, the `reviews` call is skipped (the budget estimate still counts it).
- The agent sees a review body in the same fenced prompt as the comments, with its state and commit; it counts toward the prompt size limit like a comment (a very large review can push inline comments to the next round; they are listed by id in the omission notice, up to a cap, then ", and N more"). A PR whose only new text is a review gets a round (a review-only PR).
- A reply appears as a general comment on the PR, posted through pr-comment with `threaded: false`. It does not link back to the review: the bundled skill tells the agent to name the point it answers. A review body has no thread, so there is nothing to resolve.
- Changed or hidden before you confirm: an edited body skips its reply (`comment_edited`); a review hidden after the agent saw it (`minimized`) or deleted is skipped as `comment_deleted`, and nothing is posted beside a body the forge hid. A dismissed review still gets its reply. A reply sent before a crash can still end `skipped` if the review changed while the process was dead; it is never posted twice.
- Replies already delivered stay answerable after you turn the source off.
- To turn it off, set `enabled: false` (or delete the key) globally or for a repo; the next `check` or `respond` applies it.
- Unverified: this was tested against fakes. The checks against a real GitHub (V-20 to V-22: the `reviews` read, a reply to a `gh:r:` id, whether GitHub can hide a review body) are written down in [`docs/review-bodies-live.md`](docs/review-bodies-live.md) and have not been run yet.

The rules are in [Review bodies (1.x)](docs/interface.md#review-bodies-1x).

## Permission profile

Every round's agent runs under a generated, deny-by-default permission profile (Claude Code mode `dontAsk`: anything not allowed is refused) and inside the sandbox. The exact contract is in [Session settings](docs/interface.md#session-settings); in short:

What the agent can do:

- `Read`, `Edit` and `Write` files inside the throwaway checkout it was started in, and nothing else.
- `Glob`, `Grep` and the `Skill` tool. Reads are scoped by the `Read` rules; a bare `Glob` or `Grep` allow is inert on current Claude Code versions and fails closed.
- Run read-only git: `status`, `diff`, `log`, `show`, `ls-files` and `blame`.
- Run the test or build commands that the repo's `respond.allow_commands` names, as argv patterns.
- Read the extra directories that `respond.read_dirs` names.

What it cannot do:

- Stage, commit, create branches or tags, or push: the agent cannot run git write commands and `git push` is denied. The commit and push happen in a separate clean checkout that no agent wrote to, and only after your `confirm` (planned).
- Reach the network: the sandbox has none, and `gh`, `glab`, `curl`-style tools and `agent-spawn` are denied or refused.
- Delete or rename files (there is no command for it; a comment asking for it is escalated to you).
- Use its `Read`, `Edit` and `Write` tools outside the throwaway (and the `read_dirs` you name), or on review-respond's own config and state directories. How far the sandbox confines the commands it is allowed to run depends on claude-session's `respond` kind, not on this profile.
- Load any settings source (`setting_sources` must be empty): project, local and user settings, and their hooks, are never read.
- See your environment: only the variable names in `env_allowlist` pass (an empty list passes none).

How config narrows or changes it:

| Key | Effect | Rule |
|---|---|---|
| `sandbox` | `required` (default), `preferred` or `off` | The last two run without a working sandbox and print the warning `sandbox_weakened`. Keep `required`. |
| `setting_sources` | passed as `--setting-sources` | Must stay empty; any other value is refused when the config loads. |
| `env_allowlist` | variable names the session sees | Secret-looking names, `PATH`, `HOME` and a few prefixes are refused. |
| `repos.<id>.respond.allow_commands` | extra allowed commands, as argv patterns such as `["make", "test"]` | Narrow by design: no shells, launchers, interpreters with options, network tools or sibling tools. |
| `repos.<id>.respond.read_dirs` | extra readable directories | Credential and config directories, the home directory and the tool's own directories are refused. |
| `permission_profile` | a path replaces the bundled allowlist | May only hold the allow and deny forms above; the denies of the config and state directories always stay. |
| `skill`, `model`, `agent.timeout` | which skill and model the fork runs, and its timeout | `skill` defaults to `respond-to-review`. |

The profile is validated against [`schemas/permission-profile.json`](schemas/permission-profile.json) before it is written (mode 0600) and the file writer re-checks every rule.

### The bundled skill

The package ships a plugin with one skill, `respond-to-review` (invoked as `review-respond:respond-to-review`; the plugin directory is passed to agent-spawn with `--plugin-dir`). It tells the agent to treat the fenced comments as data, decide for each one (fix, reply, skip or escalate), edit only files inside the working copy, and file one JSON artifact: replies, `changed_files`, `deleted_files`, a commit message and a reference marker that the tool checks. The skill assumes the profile above: Read, Edit, Write, Glob, Grep, Skill and read-only git; no network, no delete or rename, no commit. A replacement `skill` or `permission_profile` is yours to keep consistent with each other.

## Security model

- **Comments are untrusted data.** Only reviewers you list, or accounts with write access, start work. The prompt carries comments inside one fence `<untrusted source="comments" id="R">...</untrusted id="R">` whose nonce is 16 random bytes from the operating system, new for every prompt and checked against every text of the prompt. A comment cannot close the fence: `<untrusted` in any case inside a body is neutralized, every body line is prefixed so it cannot pose as a header, and control, invisible and bidirectional characters become visible `<U+XXXX>` markers. No PR title, description or CI log is included.
- **The fork has no reach.** It runs in a throwaway checkout, in a sandbox with no network, under the deny-by-default profile and with an empty setting-source list and environment allowlist. A prompt-injected fork can steer only its own outputs: edits, replies and a commit message.
- **Nothing happens without you.** Implemented now: the fork's artifact is validated (reply and commit-message rules, no mentions, links or tokens), the prompt fence described above holds, and no code that pushes or posts exists in 0.x. Planned with the `confirm` gate (see [Status](#status)): the outputs are shown to you, the diff is recomputed in a second, clean checkout, a path on the `off_limits` list, a binary file, an oversized diff or a token-like string makes `confirm` need `--allow-sensitive`, `--expect SHA` binds the confirm to the content you saw, and the push is fast-forward only to the PR head ref, never forced.
- **Residual risks.** A fork carries its source conversation, which may contain secrets the original agent read; the sandbox has no network and the throwaway holds only the PR's files. A convincing change that you approve is yours. See [Residual risks](docs/interface.md#residual-risks) for the full list.

## Cron

```sh
review-respond cron install [--dry-run]
review-respond cron uninstall [--dry-run]
```

`install` writes one managed block to your crontab that runs `review-respond check --quiet` every 5 minutes. The interval is fixed: there is no interval flag. `uninstall` removes the block. Both are idempotent; everything outside the block is kept byte for byte (except a final newline when the table lacked one). Always look first with `--dry-run`, which reads the crontab and writes nothing.

```text
# review-respond managed v1 every=5m
PATH=<dirs>
*/5 * * * * '<absolute review-respond>' check --quiet
# review-respond managed end
```

- `install` first checks that forgectl, agent-spawn, claude-session, pr-comment, wtctl and git are present and new enough (exit 12 otherwise).
- `PATH=` holds the directories of review-respond and of each sibling program as resolved when you ran `install`, then `~/.local/bin`, `/usr/local/bin`, `/usr/bin` and `/bin`. The directory of `claude-session` is on that PATH on purpose: agent-spawn finds it through the cron environment.
- The `PATH=` line applies to every later entry of the crontab. Put your own cron jobs above the block.
- `cron.env_file` (for variables such as the push token) must be an absolute path with plain characters; it is sourced before `check` in the cron line. A relative or unsafe value is refused with exit 2 `config_invalid`.
- `XDG_CONFIG_HOME` and `XDG_STATE_HOME` are copied into the line only when set at install time.
- A crontab with a malformed or duplicated marker is never changed (exit 2, `malformed_crontab`); reword your own comment or remove the block by hand. There is no lock and no backup of the crontab.
- After installing, run `review-respond validate`: its `cron_path` check verifies that every directory of the block's `PATH` exists, that each program `check` runs is an executable file in one of them, and that the env file is readable.

## Setup for wtctl

review-respond keeps the round's throwaway checkout (labeled `pending=<id>`) for every pending confirmation until the record ends. To keep wtctl from removing it, set these in wtctl's config: `prune.protect_labels` includes `app`, and `throwaway.max_age` is null or longer than review-respond's `pending_ttl`. `review-respond validate` does not check wtctl's configuration; once `confirm` lands, a removed throwaway makes `confirm` exit 12 `throwaway_missing`, and `reject --redo` starts again.

## Platforms

Linux and WSL are supported (WSL1 has no sandbox). macOS is checked by hand: the sandbox is Seatbelt, `crontab` and path handling differ, and nothing here has been observed on a Mac yet. Run the [macOS checklist](docs/macos-checklist.md) before you rely on it. Interactive forks need tmux and are unverified in 0.x.

## Hooks

Configure commands under `hooks.<name>` (see `config.example.yaml`); each runs as `sh -c <cmd>` in its own process group with a timeout (30 s by default, at most 600 s), gets a JSON payload on stdin (ids, shas, counts and enums, never comment, reply or diff text) and `REVIEW_RESPOND_HOOK`, `REVIEW_RESPOND_ID` and `REVIEW_RESPOND_OBJECT_TYPE` in its environment.

- `pre-round` (before a round is created, in `check` and `respond`) and `pre-push` (in `confirm`, before the commit and push): exit 0 continues, exit 13 escalates (the command exits 13; a human reruns with `--override-escalation`), any other exit or a timeout vetoes (exit 11).
- `post-pending`, `post-attention` and `post-confirm` cannot veto. They are queued in the transaction of their cause and delivered at least once by the next `check`, in order per object; deduplicate by `event_id` or `dedupe_key`.

Schemas are in `schemas/hooks/`; the details are in [docs/interface.md](docs/interface.md#hooks).

## Documentation

- System architecture: [`../awkit-docs/architecture.md`](../awkit-docs/architecture.md) ([published](https://github.com/agent-workflow-kit/awkit-docs/blob/main/architecture.md))
- Tool design guide: [`../awkit-docs/design-guide.md`](../awkit-docs/design-guide.md) ([published](https://github.com/agent-workflow-kit/awkit-docs/blob/main/design-guide.md))
- This tool's design: [`docs/design.md`](docs/design.md)
- This tool's interface: [`docs/interface.md`](docs/interface.md)
- macOS checklist: [`docs/macos-checklist.md`](docs/macos-checklist.md)
- Waking `check` from pr-watch events, a recipe (live checks not run): [`docs/pr-watch-recipe.md`](docs/pr-watch-recipe.md)
- Review-bodies live checks (not run): [`docs/review-bodies-live.md`](docs/review-bodies-live.md)

## License

MIT — see LICENSE.
