---
inclusion: always
---
# Linear tracking

Workspace team: `Markeye` (issue IDs `MARKEYE-n`). Project: `YC Outreach Pipeline`. GitHub repo `niihhhall/yc-outreach` is connected to Linear (Linear GitHub app), so PRs link to issues automatically.

Each task in `tasks.md` = one Linear issue; title starts with its number (`T07 Action research`). Task to issue ID:
T01=12 T02=10 T03=11 T04=13 T05=14 T06=17 T07=15 T08=16 T09=18 T10=20 T11=19 T12=21 T13=22 T14=23 T15=24 T16=25 T17=26 T18=27 T19=28 T20=29 T21=30 (all `MARKEYE-n`). Look up any other ID in Linear before using it; never guess.

## Issue lifecycle
- Start a task → set issue `In Progress`.
- Task done (tests green) → set `Done`, comment: what changed + test command.
- Blocked → add `Blocked` label, comment the blocker.
- New work found → create an issue in the project (label `discovered`); never add tasks silently.
Labels: `phase-1` | `phase-2`, `pipeline-skill`, `infra`, `discovered`, `Blocked`.

## Branches, commits, PRs (this is how Linear links them)
- Branch name starts with the issue ID, then the task: `markeye-15-t07-action-research`. Copy it from the issue ("Copy git branch name", Ctrl+Shift+.).
- PR title starts with the issue ID: `MARKEYE-15 T07: action research`.
- PR description ends with a magic word line:
  - `Fixes MARKEYE-15` when merging finishes the issue (Linear moves it to Done on merge).
  - `Refs MARKEYE-15` when the PR only contributes (links, no status change).
  - One line per issue when a PR covers several.
- Commit messages that finish an issue may also say `Fixes MARKEYE-15`.
- One task per PR where possible. If PRs are stacked, say so in the description and name the base PR.
- Code changes (fixing, developing, coding anything under `src/`, `tests/`, `scripts/`, `.github/`, config that changes behavior): always a branch and a PR, never a direct push to `main`. Never merge without the operator's yes, except under the standing approval below.
- Document-only changes (operator rule, 2026-10-25): steering files, `.md` files, docs, new notes, folder moves of documents: commit and push straight to `main`, no PR. Keep these commits separate from code changes, and never mix a document update into a code PR. Run the dash and code-map checks first.

## Bot reviews (Alex, Macroscope, CodeRabbit; Greptile paused)
- Greptile is unavailable (operator decision 2026-10-25: free plan, the 50 credits are used up). Do not trigger it and do not wait for it. Its 50 credits come back after 2026-11-20; the operator decides then whether to restore it.
- CodeRabbit replaces Greptile as the third reviewer (operator decision 2026-10-26: 14-day advanced plan, installed on the repo, verified active on PR 28). Trigger it by commenting @coderabbitai review alone on the line; it also reviews new PRs and pushes on its own. It reports a `CodeRabbit` GitHub check, a walkthrough comment and inline comments. It counts as clean when its check passes on the current head and every actionable inline comment on the current head is fixed (failing test first) or answered with evidence. Nitpick and optional comments do not block. When the trial ends (about 2026-11-09) and no plan is bought, stop triggering it and tell the operator.
- Every PR gets reviewed by Alex and Macroscope. Read both before asking to merge.
- Macroscope (GitHub app, installed for all repos): trigger it by commenting @macroscope-app review on the PR. It reports two GitHub checks, Approvability and Correctness, plus a comment with a verdict ("Approved at <sha>") and no numeric score. It counts as clean when Approvability says Approved on the current head commit and the Correctness check passes. Fix its real findings with a regression test.
- Bot triggers: post /alex, @macroscope-app review and @coderabbitai review as their own comments, each alone on the line. A trigger buried inside a longer comment is ignored by Alex.
- Alex confidence 3/5 or lower, any P1, or a Macroscope review that is not approved or has a failing Correctness check → do not merge. Fix with a regression test per finding, push, then ask for re-review (comment `/alex` and `@macroscope-app review`).
- Exception (operator approved): a P1 proven to be a false positive (shown by running the tool or a test, explained in a PR comment) does not block the merge, as long as the other bot is clean (Alex 4/5 or higher, or Macroscope approved), CI is green and no other P1 is open. Note it in the Linear review comment.
- Review loop (operator rule, 2026-10-25): after a code PR is pushed, run a workflow loop on it instead of checking by hand. Each round waits until Alex and Macroscope have both reviewed the CURRENT head commit and CI has finished, reads every inline comment, fixes each real P1/P2 or blocking finding (including actionable CodeRabbit comments) with a failing test first (one commit per finding, in the PR's own worktree), pushes, and asks for re-review (`/alex`, then `@macroscope-app review`, then `@coderabbitai review`, each alone). It stops when the PR is clean (Alex 4/5 or higher with no P1, Macroscope Correctness passing with no blocking finding on the current head, CodeRabbit clean as defined above, CI green) or after 4 rounds, then pauses and reports to the operator. A finding judged not real is answered in a PR comment with evidence, not ignored. The loop never merges; merging follows the standing approval below.
- After a review, comment on the Linear issue: score from each bot, P1/P2 counts, one line per P1, PR link.
- Review-result comments in Linear are posted by `.github/workflows/review-to-linear.yml` (one comment per bot review; label `review-low` while any review is 3/5 or lower or has a P1). Post by hand only if that job failed.
- Standing approval (operator, Phase 2): when a PR is clean (Alex 4/5 or higher, Macroscope approved with a passing Correctness check, and CodeRabbit clean, all on the current head commit, no open P1 except one proven false positive, CI green, no conflicts), the agent may merge it and start the next task without asking. Anything else goes back to the operator.
