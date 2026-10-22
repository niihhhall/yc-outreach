# Style (strict)

- Never use an em dash or an en dash, anywhere: drafts, briefs, summaries, docs, commit messages, code comments, chat replies. Use a comma, a period, parentheses or a plain hyphen.
- Code enforces it for every generated text: `outreach.domain.text.sanitize_dashes` cleans it, the gate and `can_send_email` reject anything left (`dash` reason).
- Tests: `tests/unit/test_text.py`. Do not weaken this rule.
