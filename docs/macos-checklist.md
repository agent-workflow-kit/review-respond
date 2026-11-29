# macOS manual checklist

Run this once on a Mac before 1.0 (the macOS item of the [version roadmap](plan.md#version-roadmap) and [Platform notes](interface.md#platform-notes)). Everything review-respond does was verified on Linux and WSL only. This checklist is how it meets a real macOS.

**Status: not run on macOS.** Nothing below was observed on a Mac. Expected results are derived from the interface and the code. Items marked **to be observed** state the invariant that must hold and leave the value to the person running the step: record it, do not pre-fill it. Record results in the Result column of each step as `PASS`, `FAIL` (copy the output), `OBS` (copy the value, say whether the invariant holds) or `SKIP` (with the reason). A `FAIL` or a broken invariant is a finding: open an issue, do not edit the expected result to match.

## How to run it

- Use a Mac (Apple silicon or Intel) with the stock `/bin/zsh`, the Xcode command line tools, [`uv`](https://docs.astral.sh/uv/), `git` and the sibling tools from the README's Dependencies list.
- Install every tool first, in your real shell (M1.3 is the install of review-respond itself): `uv tool install` under the private environment below would put the binaries in the private home, and they would vanish with it. Enter the private environment only after M1.3; it keeps your real `PATH` and adds the directory of the installed binaries (see its first line).
- Environments: M1.3 runs in your real shell, before you enter the private environment. The rest of M1, and M2.1, M2.2, M2.3 and M3, run in the private environment. M2.4 and M5 run real, non-dry-run commands: they need a configured host and forgectl credentials, so run them where those credentials are available, against a disposable PR. M4 edits your real crontab in a fresh shell: read its warning first.
- The placeholders (`example.test`, PR references) must be replaced by a real host and a disposable PR of yours for the steps that contact a host. Never use a PR whose comments you would mind an agent reading.

### Private environment (steps M1.4 to M3, entered after M1.3)

```sh
export REAL_BIN_DIR="$HOME/.local/bin"   # where `uv tool` put the binaries; adjust if different
export RR_MAC=$(mktemp -d /tmp/rrm.XXXXXX)
mkdir -p "$RR_MAC/home" "$RR_MAC/xdg/config" "$RR_MAC/xdg/state"
chmod 700 "$RR_MAC/home" "$RR_MAC/xdg" "$RR_MAC/xdg/config" "$RR_MAC/xdg/state"
export HOME="$RR_MAC/home" XDG_CONFIG_HOME="$RR_MAC/xdg/config" XDG_STATE_HOME="$RR_MAC/xdg/state"
export PATH="$REAL_BIN_DIR:$PATH"
```

With a private `HOME`, tools resolve their config and state there, not in your real ones. Do not run `uv tool install` inside it: the binary would land under the private home and vanish with it. When you are done, remove the directory: check `echo "$RR_MAC"` first, then `rm -rf "$RR_MAC"`. Open a fresh shell for M4.

### Minimal config for the steps that need one

M2.3, M3.3 and M5 need a valid config (M4 has its own, below). Start from the README's [Minimal configuration](../README.md#minimal-configuration) in `$XDG_CONFIG_HOME/review-respond/config.yaml` (mode 0600, its directory mode 0700), with `git.example.test` replaced by your real host. Each step below names the keys it changes.

## M1. Baseline and versions

| ID | Step | Expected | Result |
|---|---|---|---|
| M1.1 | `uname -sm; sw_vers` | **To be observed**: record the macOS version and architecture. |
| M1.2 | `git --version` | 2.34 or newer. macOS ships Apple Git; the Xcode or Homebrew one may differ: record which `which git` resolves. Hardened commit and push need 2.34. |
| M1.3 | In your real shell, before entering the private environment: `uv tool install git+https://github.com/agent-workflow-kit/review-respond`, then, in the private environment (enter it now), `review-respond --version` | Prints `review-respond <version>`, the installed release (it must equal the version `uv tool list` shows; `0.0.0+unknown` means the package metadata is missing, which is a failure). The package needs Python 3.12 or newer; uv fetches one when none is installed. Record the Python version (`uv tool list --show-python` or `uv run python -V` in a checkout). |
| M1.4 | `review-respond validate` with no config | Runs the six checks and exits 0 or 12. Each missing sibling is named with its install command. No file appears under `$XDG_STATE_HOME` (`validate` never opens the state): `ls "$XDG_STATE_HOME"` is empty. |
| M1.5 | `forgectl --version`, `agent-spawn --version`, `pr-comment --version`, `wtctl --version`, `claude-session --version` | Each at or above the Minimum column of the [Dependencies](interface.md#dependencies) table. `claude-session` must come from `uv tool install --link-mode=copy`: record whether a plain install is refused when launching the `respond` kind. |

## M2. Sandbox availability

The `respond` kind needs a working sandbox (`sandbox: required`, the default). On macOS it is Seatbelt and needs no extra packages; on Linux it is `bubblewrap` and `socat`.

| ID | Step | Expected | Result |
|---|---|---|---|
| M2.1 | `claude-session kinds --kind respond --json` | The profile named `respond` reports `sandbox_available: true` and no `sandbox_problems`. **To be observed**: record the full object. | |
| M2.2 | `review-respond validate` | The `sandbox` check is `ok: true` and not skipped. A failure is `sandbox_unavailable` (with its problems) or `sandbox_probe_failed`. | |
| M2.3 | Copy the minimal config to `"$RR_MAC/c.yaml"` (mode 0600), add the top-level key `sandbox: preferred`, and run `validate --config "$RR_MAC/c.yaml"` | The `sandbox` check is skipped and the warning `sandbox_weakened` is printed, also with `--quiet`. Remove the file afterwards. | |
| M2.4 | Optional, billed: one real round on a disposable PR you own (README quick start, `respond`), then `review-respond show <round id>` | The round ends without the agent reading or writing outside the throwaway. In the agent's session, a read of `~/.ssh` or a network call is refused. **To be observed**: the exact refusal text. The deeper probe belongs to the live suite (#42). | |

## M3. Paths, case folding and the throwaway

macOS file systems are case-insensitive by default (APFS and HFS+ as shipped) and `/tmp`, `/var` and `/etc` are symlinks into `/private`. Path rules in review-respond (`off_limits`, the profile's `read_dirs` checks, the throwaway root checks) fold case and resolve symlinks, so these should hold; the steps check that they do on a real volume.

| ID | Step | Expected | Result |
|---|---|---|---|
| M3.1 | `python3 -c "import os; print(os.path.realpath('/tmp'))"` | `/private/tmp`. The throwaway root must be its own real path (no symlink): record where wtctl creates throwaways (`wtctl create --throwaway` output) and that the path has no symlink component. | |
| M3.2 | In a scratch git repository, create `Makefile`, then `git add makefile` and `git status --short` | **To be observed**: on a case-insensitive volume git sees one file. Invariant: the default `off_limits` entries `Makefile`, `CLAUDE*.md` and `.env` match a touched path in any case (the matcher folds case), so a rename that only changes case is still flagged. Record whether the clean checkout's `--name-status` listing shows the path as it is in the repository. | |
| M3.3 | In a copy of the minimal config, set `read_dirs` under `respond` of the snippet's repository entry to `["~/.SSH"]`, then to `["~/.Ssh"]`, and run `review-respond validate --config <copy>` for each | Both are refused with `config_invalid` (a credential directory matched in any case), whatever the volume's case sensitivity. | |
| M3.4 | `lsof -v` | `lsof` exists (`in_use` checks use it); record the path. | |

## M4. cron

**Warning: M4.3 to M4.10 edit your real crontab, and the installed block runs a real, non-dry-run `review-respond check --quiet` every 5 minutes.** With a default configuration that checks every host forgectl lists, and can start billed rounds on all your open PRs. Run M4 only with the isolated configuration below, whose `hosts_to_check` is empty, so the cron line contacts no host. `install` copies `XDG_CONFIG_HOME` and `XDG_STATE_HOME` into the cron line when they are set, so the cron job uses the same isolated config and state. Uninstall the block (M4.9) as soon as M4.8 is done.

Use a fresh shell with your real `HOME` and `PATH` for M4. Take the M4.0 backup first, then:

```sh
export RR_M4=$(mktemp -d /tmp/rrm4.XXXXXX)
mkdir -p -m 700 "$RR_M4/config/review-respond" "$RR_M4/state"
printf 'hosts_to_check: []\n' > "$RR_M4/config/review-respond/config.yaml"
chmod 600 "$RR_M4/config/review-respond/config.yaml"
export XDG_CONFIG_HOME="$RR_M4/config" XDG_STATE_HOME="$RR_M4/state"
```

Steps that need a different key (M4.7) use a copy of this file with `--config`. Remove `$RR_M4` after M4.10 (check `echo "$RR_M4"` first), then open a fresh shell (or run `unset XDG_CONFIG_HOME XDG_STATE_HOME`) before M5: M4's exported variables would otherwise point M5 at the removed directories.

On macOS the first `crontab` write may raise a system permission prompt (Full Disk Access for the terminal) and `cron` itself may need the same: record what appeared.

| ID | Step | Expected | Result |
|---|---|---|---|
| M4.0 | In the fresh shell, before the exports above: `crontab -l > ~/crontab.backup.$(date +%Y%m%d%H%M%S)`, then `ls -l ~/crontab.backup.*` | The backup file exists. An empty file means you had no crontab (crontab prints `no crontab for <user>` on stderr, and the file is empty). Restore with `crontab ~/crontab.backup.<stamp>`; if you had no crontab, restore with `crontab -r`. The tool keeps no backup. | |
| M4.1 | `crontab -l` | Prints your table, or says there is none. **To be observed**: record the exact wording when none exists (`crontab: no crontab for <user>` on macOS). The tool treats "no crontab" as an empty table; it never prints crontab's own error text. | |
| M4.2 | `review-respond cron install --dry-run` | Exit 0, `changed: true` (or `false` when already current), and the block printed: `# review-respond managed v1 every=5m`, a `PATH=` line, a `*/5 * * * *` line ending `check --quiet`, and `# review-respond managed end`. Nothing is written. | |
| M4.3 | `review-respond cron install`, then `crontab -l` | The same block is there and everything above it is unchanged, byte for byte except a final newline when the table lacked one. A second `install` reports `changed: false`. | |
| M4.4 | Read the `PATH=` line | The directories of `review-respond` and of `claude-session` appear (agent-spawn resolves `claude-session` on the cron `PATH`), then the sibling tools, then `~/.local/bin`, `/usr/local/bin`, `/usr/bin` and `/bin`. **To be observed**: whether Homebrew's directory (`/opt/homebrew/bin` on Apple silicon) appears only when a sibling or `git` resolves there. Every directory is absolute, none is world-writable. | |
| M4.5 | Add a job of your own below the block, then `review-respond cron install` again | **To be observed**: your job is kept, and it runs with the block's `PATH=` (the line applies to every later entry). Move your jobs above the block. | |
| M4.6 | `review-respond validate` | The `cron_path` check is `ok: true` and not skipped: each directory exists and each program `check` runs is an executable file in one. | |
| M4.7 | Copy the M4 config to `"$RR_M4/c.yaml"` (mode 0600), add `cron:` with `env_file: relative.env` (a relative path), and run `cron install --dry-run --config "$RR_M4/c.yaml"` | Exit 2 `config_invalid`: the path must be absolute. With an absolute path to a file that does not exist, `install --dry-run` works (the block is only printed). To see `validate` report `cron_path_invalid` for the env file you need a real install, which M4.3 to M4.9 cover and the backup protects. | |
| M4.8 | Wait for the next 5-minute mark (`date`), then look at the state: `ls "${XDG_STATE_HOME:-$HOME/.local/state}/review-respond"` and `tail -n 3 "${XDG_STATE_HOME:-$HOME/.local/state}/review-respond/log.jsonl"` | **To be observed**: a `check_pass` record appears, so cron ran the line with the stored `PATH`. If nothing appears, record the macOS log lines for cron and the permission state. | |
| M4.9 | `review-respond cron uninstall`, then `crontab -l` | The block is gone and your other lines are as before, byte for byte except a final newline when the table lacked one (compare with the M4.0 backup). If the table is left empty, `crontab -r` was used: record that `crontab -l` then says there is no crontab. | |
| M4.10 | Put a line `# review-respond managedx` in your table (an ordinary comment), then one `# review-respond managed oops` | The first is left alone. The second makes `cron install` and `cron uninstall` exit 2 `usage` with `details.kind: malformed_crontab` and change nothing. Remove the test lines afterwards (restore from the M4.0 backup if unsure). | |

## M5. Round and state files (optional, billed, disposable PR)

These run real, non-dry-run commands against a real host: use your normal config (the minimal config above with a real host and its credential variable set), not the M4 one, a disposable PR and an environment where forgectl credentials are available. Start from a fresh shell, or run `unset XDG_CONFIG_HOME XDG_STATE_HOME` (the M4 variables point at a removed directory), so that your real config lives at `~/.config/review-respond/config.yaml`. They write state under your real `XDG_STATE_HOME` or `$HOME/.local/state`.

| ID | Step | Expected | Result |
|---|---|---|---|
| M5.1 | `ls -ld "${XDG_STATE_HOME:-$HOME/.local/state}/review-respond"` after any non-dry-run command | Mode `drwx------`, owned by you. A group- or world-accessible directory makes every command except `validate` exit 12 `state_unsafe`. | |
| M5.2 | `review-respond check`, then `review-respond list --json` | The PR appears with a derived state; no error. Record the time one pass takes. | |
| M5.3 | `review-respond respond <pr>` on a PR with an eligible comment, then `show <round id>` | The round is created and runs. In this version it does not reach a pending confirmation (the commands are planned); record the state it ends in. | |

## Results record

Fill this in and commit it with the findings before closing the macOS item.

| Field | Value |
|---|---|
| Date | |
| macOS version and architecture | |
| Git (path and version) | |
| Python | |
| Tool versions (review-respond and each sibling) | |
| Steps run, and results (`PASS`, `FAIL`, `OBS`, `SKIP`) | |
| Findings (issue links) | |
