# Review bodies: live checks

Status: **live (not run)**. Nothing below was observed against a real forge. The checks are written, the tests exist and skip without their variables, and they are not run in CI (`pytest` runs `-m 'not live'`). Each row of the design's [live-verification table](design.md) (V-20 to V-22) points here. They belong to issue #110 (child 7.6 of #46) and to the live trackers #5 and #42. The [Results](#results) table below is the single record: fill it in, and the design's V rows follow it (do not keep a second copy). Open an issue for a failure; never edit the expectation to match what you saw.

## How to run

- Use a throwaway repository you own on GitHub, with one pull request that has: a submitted review with a non-empty body (V-20, V-21), and a second submitted review you will minimize by hand (V-20, V-22). Never use a PR whose text you would mind an agent reading, and never a work repository.
- forgectl 0.57.0 or newer and pr-comment 0.33.0 or newer, installed and logged in for that host.
- The live tests only talk to the real tools (the fake directory is removed from `PATH`) under the test's private `HOME`, which hides your real config files. The harness strips credentials from every test's environment, so the live tests read an explicit allowlist when the module is imported and pass only it to the real tools: `GH_TOKEN`, `GITHUB_TOKEN`, `GITLAB_TOKEN`, `GLAB_TOKEN`, and any `FORGECTL_*` or `PR_COMMENT_*` variable that is set and non-empty. Export the token in the shell that runs pytest (for example `GH_TOKEN`); values are never printed. Authentication that needs a file in your real `HOME` does not work.
- PR reference format: `github.com/<owner>/<repo>#<N>`; review ids are the `gh:r:<node>` ids that `forgectl reviews <pr> --json` prints.

| Variable | Meaning |
|---|---|
| `REVIEW_RESPOND_LIVE_REVIEWS_PR` | the throwaway PR |
| `REVIEW_RESPOND_LIVE_HIDDEN_REVIEW_ID` | `gh:r:` id of a review you minimized by hand (V-20) |
| `REVIEW_RESPOND_LIVE_REVIEW_ID` | `gh:r:` id of a visible review (V-21) |
| `REVIEW_RESPOND_LIVE_POST` | `1` allows the one test that posts a comment |

```sh
pytest -m live tests/test_reviews_live.py
```

## V-20

forgectl `reviews` shape and `minimized`. Expected: `forgectl reviews <pr> --json` fits the pinned schema (`{id, author, state, commit_sha, submitted_at, body, minimized}`, `gh:r:` ids, no `updated_at`, pending reviews left out), and the review you minimized by hand reports `minimized: true` while a visible one reports `false`. On a GitLab merge request the list is always empty and complete. Tests: `test_live_reviews_answer_fits_the_pinned_schema_with_minimized`, `test_live_v20_a_hidden_review_reports_minimized_true`.

## V-21

A reply to a `gh:r:` id posts one general comment. Expected: `pr-comment reply --to gh:r:<id>` reports `threaded: false` and one id; a second call with the same dedupe key reports `already_posted: true` and posts nothing; the comment appears on the PR timeline, not inside the review, with no link back to it. Tests: `test_live_v21_a_dry_run_reply_to_a_review_id_is_not_threaded` (reads only) and `test_live_v21_a_real_reply_posts_one_general_comment_and_the_key_dedupes` (posts one comment; needs `REVIEW_RESPOND_LIVE_POST=1`). Delete the comment by hand afterwards. A failure after the first post still leaves the comment; the assertion messages show the posted ids, so delete it by hand then too.

## V-22

Can a submitted review body be edited, deleted or minimized? This is a manual spike on the throwaway PR (it changes the PR, so it is human-gated and not a test). Steps, each followed by `forgectl reviews <pr> --json`:

1. Submit a review with a body. Record its id.
2. Edit the body in the web UI. Expected (as remembered, unverified): same id, new `body`; review-respond treats this as an edit (new hash).
3. Try to delete the review body or the review. Expected (unverified): not possible for a submitted review. If it is possible, record whether the id vanishes from a complete read (review-respond marks it `deleted`).
4. Minimize it (hide as outdated, off-topic or resolved). Expected (unverified): `minimized: true` on the same id. If the web UI has no way to hide a review body, record that.

Outcome: if a submitted review body can never be minimized, the D-36 gate (the `minimized` eligibility rule, its forgectl minimum and the confirm skip for a hidden review) has no use; open an issue to remove it, with this result. If it can, D-36 stays and V-20's hidden-review check is meaningful.

## A real round answers one review body

Human-gated and billed (the agent runs for real; the setup is the README quick start). On the throwaway PR set `review_bodies.enabled: true` for its repo, submit a review with a body of one clear request and, optionally, an inline comment of the same review, wait for the settle time, then `review-respond respond <pr>` and `review-respond confirm <round id>`. Expected: the prompt (`review-respond show`) holds a `review id=... state=... commit=...` header; the agent answers the review body with one standalone general comment that names the point it answers, and no review id is ever the `--to` of an inline reply or the other way round (the 7.4 review noted this as unverified with a real agent); the reply appears as a general comment after `confirm`. Delete the PR comments afterwards. The issue stays open until this has been done.

## Results

| Check | Date | forgectl | pr-comment | Result |
|---|---|---|---|---|
| V-20 | not run | | | |
| V-21 | not run | | | |
| V-22 | not run | | | |
| Real round | not run | | | |
