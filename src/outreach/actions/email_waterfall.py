"""Stages email_find + verify (R3, R4), run as one step per founder.

Order per founder (stop at the first candidate that is not invalid):
  published (public company pages only) -> pattern (only if >=1 published founder address
  uses it) -> finder (GetProspect CSV). No guessing: no evidence = no email.
Each candidate is verified (Reoon, then MillionVerifier on unknown) and scored with the
email-waterfall confidence table. Invalid -> next candidate. Suppressed addresses are never stored.
Success marks the founder's stage `verify` (which implies `email_find`).
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, field
from typing import Final

from outreach.actions.research import website_urls
from outreach.actions.runner import run_stage
from outreach.adapters.email import EmailFinder, Verifier
from outreach.adapters.research import Researcher
from outreach.adapters.store import Store
from outreach.domain.email import (
    apply_pattern,
    confidence_for,
    domain_of,
    find_emails,
    match_published,
    pattern_of,
)
from outreach.domain.enums import EmailSource, EmailStatus, RecordKind, Stage
from outreach.domain.models import Company, Founder, StageResult
from outreach.errors import OutreachError

log = logging.getLogger(__name__)

EXTRA_PAGES: Final = ("/contact", "/team")


@dataclass
class CompanyEvidence:
    domain: str | None
    published: set[str] = field(default_factory=set)  # addresses on the company domain
    pattern: str | None = None  # learnt from published founder addresses
    notes: list[str] = field(default_factory=list)


class EmailWaterfall:
    def __init__(
        self,
        store: Store,
        verifier: Verifier,
        researcher: Researcher | None = None,
        finder: EmailFinder | None = None,
    ) -> None:
        self._store = store
        self._verifier = verifier
        self._researcher = researcher
        self._finder = finder
        self._evidence: dict[str, CompanyEvidence] = {}

    # ---------- company evidence (once per company per run) ----------
    def evidence(self, company: Company, founders: list[Founder]) -> CompanyEvidence:
        key = company.id or company.yc_url
        if key in self._evidence:
            return self._evidence[key]
        ev = CompanyEvidence(domain=domain_of(company.website))
        if ev.domain is None:
            ev.notes.append("no company website/domain")
        elif self._researcher is None:
            ev.notes.append("published search skipped (no researcher)")
        else:
            base = website_urls(company.website)
            urls = base + [base[0].rstrip("/") + p for p in EXTRA_PAGES] if base else []
            result = self._researcher.extract(urls)
            if result.skipped_budget:
                ev.notes.append("published search skipped (daily Tavily budget used up)")
            for page in result.pages:
                ev.published |= find_emails(page.text, ev.domain)
        patterns = Counter(
            p
            for f in founders
            if (email := match_published(ev.published, f.name))
            and (p := pattern_of(email.split("@", 1)[0], f.name))
        )
        if patterns:
            top, count = patterns.most_common(1)[0]
            # Ambiguous evidence (two patterns tied) -> no pattern rather than a coin flip.
            if list(patterns.values()).count(count) == 1:
                ev.pattern = top
        self._evidence[key] = ev
        return ev

    # ---------- per founder ----------
    def candidates(self, founder: Founder, ev: CompanyEvidence) -> list[tuple[EmailSource, str]]:
        out: list[tuple[EmailSource, str]] = []
        if ev.domain is None:
            return out
        published = match_published(ev.published, founder.name)
        if published:
            out.append((EmailSource.PUBLISHED, published))
        if ev.pattern:
            guess = apply_pattern(ev.pattern, founder.name, ev.domain)
            if guess and guess not in {e for _, e in out}:
                out.append((EmailSource.PATTERN, guess))
        if self._finder is not None:
            found = self._finder.find(founder.name, ev.domain)
            if found and found not in {e for _, e in out}:
                out.append((EmailSource.FINDER, found))
        return out

    def process_founder(self, founder_id: str) -> StageResult:
        def work() -> StageResult:
            founder = self._store.get_founder(founder_id)
            company = self._store.get_company(founder.company_id)
            ev = self.evidence(company, self._store.list_founders(founder.company_id))
            if founder.email and founder.confidence is not None:
                # Already set by hand (operator) or an earlier run: keep it.
                return StageResult(ok=True, data={"result": "kept existing email"})
            todo = self.candidates(founder, ev)
            if founder.email:
                # Typed in by the operator without a score: verify it first (as `finder`
                # unless a source was given), never silently replace it.
                own = (founder.email_source or EmailSource.FINDER, founder.email)
                todo = [own, *[c for c in todo if c[1] != founder.email]]
            tried: list[str] = []
            for source, email in todo:
                if self._store.is_suppressed(email=email, founder_id=founder.id):
                    tried.append(f"{source.value}:suppressed")
                    continue
                check = self._verifier.verify(email)
                confidence = confidence_for(source, check.status)
                tried.append(f"{source.value}:{check.status.value}")
                if confidence is None:
                    continue  # invalid -> drop, try the next source
                founder.email = email
                founder.email_source = source
                founder.email_status = check.status
                founder.confidence = confidence
                self._store.update_founder(founder)
                return StageResult(
                    ok=True,
                    data={"result": f"{source.value} {check.status.value} -> {confidence.value}",
                          "tried": tried, "notes": ev.notes},
                )  # fmt: skip
            # Nothing usable: record the outcome so the operator sees it; LinkedIn first.
            founder.email = None
            founder.email_source = None
            founder.confidence = None
            founder.email_status = EmailStatus.INVALID if tried else None
            self._store.update_founder(founder)
            return StageResult(
                ok=True,
                data={"result": "no email found" if not tried else "all candidates invalid",
                      "tried": tried, "notes": ev.notes},
            )  # fmt: skip

        return run_stage(self._store, RecordKind.FOUNDER, founder_id, Stage.VERIFY, work)

    def run(self, company_ids: list[str] | None = None) -> dict[str, StageResult]:
        """Founders not yet verified, of the given companies or of all researched companies."""
        if company_ids is None:
            company_ids = [
                c.id for c in self._store.list_companies(Stage.RESEARCH) if c.id is not None
            ]
        results: dict[str, StageResult] = {}
        for cid in company_ids:
            for founder in self._store.list_founders(cid):
                if founder.id is None:
                    continue
                try:
                    results[founder.id] = self.process_founder(founder.id)
                except OutreachError as exc:
                    log.error("email_waterfall_failed", extra={"error": type(exc).__name__})
                    results[founder.id] = StageResult(
                        ok=False, error=f"{type(exc).__name__}: {exc}"
                    )
        return results
