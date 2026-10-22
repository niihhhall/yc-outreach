"""`outreach run`: every stage in order, on everything that is ready.

intake (file URLs + rows pasted in Airtable) -> research -> emails -> brief + plan
-> (only with draft=True) draft + gate for companies at stage plan.
Each stage picks up what is still missing, not just records at the previous stage:
founders without a finished email lookup (whatever their company's stage) and researched
companies not yet planned. A failed run or a missing key is retried on the next run, and a
finished stage is skipped (key record_id:stage), so no work or credit is spent twice.
Brief does not wait for emails (it reads facts only); plan does (see BriefAndPlan).
One company failing never stops the others.
Nothing is ever sent: sending stays `outreach send --approved`.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field

from outreach.actions.brief import BriefAndPlan
from outreach.actions.draft import Drafter
from outreach.actions.email_waterfall import EmailWaterfall
from outreach.actions.gate import Gate
from outreach.actions.intake import Intake, IntakeReport
from outreach.actions.research import Research
from outreach.adapters.store import Store
from outreach.domain.enums import Stage
from outreach.domain.models import StageResult

log = logging.getLogger(__name__)


def _count(results: Iterable[StageResult]) -> dict[str, int]:
    out = {"ok": 0, "skipped": 0, "failed": 0}
    for r in results:
        key = "failed" if not r.ok else "skipped" if r.data.get("skipped") else "ok"
        out[key] += 1
    return out


@dataclass
class RunReport:
    intake: IntakeReport = field(default_factory=IntakeReport)
    stages: dict[str, dict[str, int]] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)
    skipped_stages: list[str] = field(default_factory=list)


class Pipeline:
    def __init__(
        self,
        store: Store,
        intake: Intake,
        research: Research,
        emails: EmailWaterfall | None,
        brief: BriefAndPlan | None,
        drafter: Drafter | None = None,
        gate: Gate | None = None,
    ) -> None:
        self._store = store
        self._intake = intake
        self._research = research
        self._emails = emails
        self._brief = brief
        self._drafter = drafter
        self._gate = gate

    def _fail(self, report: RunReport, stage: str, rid: str, res: StageResult) -> None:
        if not res.ok:
            report.failures.append(f"{stage} {rid}: {res.error}")

    def run(
        self, lines: Iterable[str] = (), *, pasted: bool = True, draft: bool = False
    ) -> RunReport:
        report = RunReport()
        report.intake = self._intake.run(lines)
        if pasted:
            self._intake.adopt_pasted(report.intake)

        research = self._research.run()
        report.stages["research"] = _count(research.values())
        for rid, res in research.items():
            self._fail(report, "research", rid, res)

        if self._emails is None:
            report.skipped_stages.append("emails (no verifier key)")
        else:
            emails = self._emails.run()
            report.stages["emails"] = _count(emails.values())
            for rid, res in emails.items():
                self._fail(report, "emails", rid, res)

        if self._brief is None:
            report.skipped_stages.append("brief (no LLM key)")
        else:
            briefs = self._brief.run()
            report.stages["brief"] = _count(s for steps in briefs.values() for s in steps)
            for rid, steps in briefs.items():
                for s in steps:
                    self._fail(report, "brief", rid, s)

        if not draft:
            return report
        ready = [c.id for c in self._store.list_companies(Stage.PLAN) if c.id is not None]
        if self._drafter is None or self._gate is None:
            report.skipped_stages.append("draft + gate (no LLM key)")
            return report
        drafts = self._drafter.run(ready)
        report.stages["draft"] = _count(drafts.values())
        for rid, res in drafts.items():
            self._fail(report, "draft", rid, res)
        gated = self._gate.run(ready)
        report.stages["gate"] = _count(gated.values())
        for rid, res in gated.items():
            self._fail(report, "gate", rid, res)
        return report
