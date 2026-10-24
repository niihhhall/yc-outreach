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
- Never push to `main`; never merge without the operator's yes.

## Bot reviews (Greptile, Alex, Macroscope)
- Every PR gets reviewed by Greptile and Alex. Read both before asking to merge.
- Macroscope (GitHub app, installed for all repos) is a third, advisory reviewer. Trigger it by commenting @macroscope-app review on the PR. Read its findings like the others and fix real ones with a regression test; its output is not a merge gate (no score is required) until its format is known. Say here what it reports once it has reviewed a PR.
- Bot triggers: post /alex and @greptileai as their own comments, each alone on the line. A trigger buried inside a longer comment is ignored by Alex.
- Confidence 3/5 or lower, or any P1 → do not merge. Fix with a regression test per finding, push, then ask for re-review (comment `/alex` and `@greptileai`).
- Exception (operator approved): a P1 proven to be a false positive (shown by running the tool or a test, explained in a PR comment) does not block the merge, as long as the other bot scores 4/5 or higher, CI is green and no other P1 is open. Note it in the Linear review comment.
- After a review, comment on the Linear issue: score from each bot, P1/P2 counts, one line per P1, PR link.
- Review-result comments in Linear are posted by `.github/workflows/review-to-linear.yml` (one comment per bot review; label `review-low` while any review is 3/5 or lower or has a P1). Post by hand only if that job failed.
- Standing approval (operator, Phase 2): when a PR is clean (Greptile and Alex both 4/5 or higher on the current head commit, no open P1 except one proven false positive, CI green, no conflicts), the agent may merge it and start the next task without asking. Anything else goes back to the operator.
