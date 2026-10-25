<!-- alex-summary -->
## Alex review · Confidence 4/5 ●●●●○

**[Medium impact]** Fast, reliable Slack Approve and Reject clicks

Safe to merge after the small cleanup below.

### Findings
1. 🟡 **P2** · **Review lock never released on early return** [▶](https://github.com/niihhhall/yc-outreach/pull/24#discussion_r4400000001) `src/outreach/web/slack_review.py:88-91`

### Summary
- Slack clicks are acknowledged at once and the store write runs after the reply.
- A per-draft lock stops a double click from writing twice.

<sub>Reviews (6) · Last reviewed commit: [bd8c983 fast Slack clicks](https://github.com/niihhhall/yc-outreach/commit/bd8c983a60cf9b650a2c1ca5bd6da8f16806be57) · Pushed fixes? Comment `/alex` to review again</sub>
<!-- alex-meta: {"reviews": 6, "head": "bd8c983a60cf9b650a2c1ca5bd6da8f16806be57"} -->
