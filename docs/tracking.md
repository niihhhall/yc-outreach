# Repo Tracking: builds, PRs, reviews

Snapshot of `niihhhall/yc-outreach` as of **2026-10-23**.
Generated from GitHub Actions + Pull Request APIs.

---

## Pull requests

| PR | Title | Branch | State | Merged | Size | CI | Reviews |
|----|-------|--------|-------|--------|------|----|---------|
| [#9](https://github.com/niihhhall/yc-outreach/pull/9) | MARKEYE-24 T15: Temporal `founder_sequence` and `daily_batch` | `markeye-24-t15-temporal-workflows` | 🟢 open | - | 5 commits, +2706/-23, 30 files | 🟡 running (test, Greptile pending) | Alex ✅, Greptile ✅, author replies |
| [#8](https://github.com/niihhhall/yc-outreach/pull/8) | MARKEYE-23 T14: AI Gateway routes for the LLM adapter | `markeye-23-t14-ai-gateway` | ✅ closed | 2026-10-23 06:46 | 2 commits, +587/-22, 11 files | ✅ test, Greptile | Greptile + author |
| [#7](https://github.com/niihhhall/yc-outreach/pull/7) | MARKEYE-35 Post Greptile and Alex review results to Linear | `markeye-35-review-results-to-linear` | ✅ closed | 2026-10-22 19:09 | 6 commits, +2086/-9, 22 files | ✅ test (sync skipped) | Greptile, Alex, author |
| [#6](https://github.com/niihhhall/yc-outreach/pull/6) | MARKEYE-34 `outreach run`: whole pipeline + pasted Airtable rows | `run-pipeline` | ✅ closed | 2026-10-23 05:06 | 47 commits, +4215/-111, 43 files | ✅ test, Greptile | Greptile, Alex, author (long thread) |
| [#5](https://github.com/niihhhall/yc-outreach/pull/5) | Tracking: replies, bounces, opt-outs, report | `tracking-replies` | ✅ closed | 2026-10-23 05:06 | 3 commits, +1197/-12, 16 files | ✅ test | Greptile, Alex |
| [#4](https://github.com/niihhhall/yc-outreach/pull/4) | T12: send, status, notify | `t12-send-status` | ✅ closed | 2026-10-23 05:06 | 1 commit, +726/-12, 12 files | ✅ test, Greptile | Greptile, Alex |
| [#3](https://github.com/niihhhall/yc-outreach/pull/3) | T10 + T11: drafts and rules gate, no-dash rule | `t10-action-draft` | ✅ closed | 2026-10-22 12:23 | 7 commits, +1280/-56, 26 files | ✅ test | Greptile, Alex |
| [#2](https://github.com/niihhhall/yc-outreach/pull/2) | T02: let gitleaks read PR commits in CI | `t02-ci-gitleaks-pr-permissions` | ✅ closed | 2026-10-22 11:09 | 1 commit, +1/-0, 1 file | ✅ test | - |
| [#1](https://github.com/niihhhall/yc-outreach/pull/1) | Phase 1: foundation + stages T01-T09 | `phase1-foundation-t01-t09` | ✅ closed | 2026-10-22 10:38 | 19 commits, +9804/-57, 94 files | ⚠️ test (1 failure then success) | - |

**Totals:** 9 PRs, 8 merged, 1 open. All target `base: main`.

---

## Builds (GitHub Actions)

169 total workflow runs across two workflows. The counts below cover only the latest 100 runs at snapshot time (one API page); use the paginated command at the end for all runs.

### `ci` (test / lint / gitleaks)
- ✅ success: **21**
- ❌ failure: **3**
- ⚪ in-progress/null: **2**

Triggered on `push` and `pull_request`. The only failures are early on PR #1 (foundation) before it went green.

### `review-to-linear` (posts Greptile/Alex reviews to Linear)
- ✅ success: **31**
- ⏭️ skipped: **34** (fires only when a review/comment matches)
- 🚫 cancelled: **9**

Triggered on `pull_request_review` and `issue_comment`.

---

## Reviews

Automated reviewers **Greptile** (`greptile-apps[bot]`) and **Alex** (`alexreview-ai[bot]`) comment on PRs; results are mirrored to Linear by `.github/workflows/review-to-linear.yml`.

| PR | Greptile | Alex | Author replies | Inline comments |
|----|----------|------|----------------|-----------------|
| #9 | ✅ | ✅ | 9 | 19 |
| #8 | ✅ | - | 1 | 2 |
| #7 | ✅ | ✅ | 1 | 10 |
| #6 | ✅ (x3) | ✅ (x5) | 2 | 30 |
| #5 | ✅ | ✅ | - | 11 |
| #4 | ✅ | ✅ | - | 12 |
| #3 | ✅ | ✅ | - | 12 |
| #2 | - | - | - | 0 |
| #1 | - | - | - | 0 |

PRs #1 and #2 predate the review bots being active on this repo.

---

## How to refresh this

```bash
# PRs
gh api "repos/niihhhall/yc-outreach/pulls?state=all&per_page=30" \
  --jq '.[] | "#\(.number) [\(.state)] \(.title)"'

# Builds
gh api --paginate "repos/niihhhall/yc-outreach/actions/runs?per_page=100" \
  --jq '.workflow_runs[] | "\(.created_at) \(.name) \(.conclusion) \(.html_url)"'

# Reviews on a PR
gh api "repos/niihhhall/yc-outreach/pulls/<n>/reviews" \
  --jq '.[] | "\(.user.login) [\(.state)] \(.submitted_at)"'

# Re-sync one PR's reviews into Linear
gh workflow run review-to-linear.yml -f pr_number=<n>
```
