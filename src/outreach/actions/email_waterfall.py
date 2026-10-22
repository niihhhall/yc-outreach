"""Stages email_find + verify (R3, R4), run as one step per founder.

Per company (once per run), cheapest first, stopping as soon as evidence is found:
  1. company pages (home, /about, /contact, /team): Tavily extract, then Bright Data Web
     Unlocker if Tavily found no personal address (sites that block bots, mailto: in HTML);
  2. public web search for "@domain": Tavily search -> Exa -> Bright Data SERP.
     LinkedIn / X / Facebook / Instagram / Google-account pages are never used.
Per founder (stop at the first candidate that is not invalid):
  published (address on the company's own site) -> pattern (only if >=1 published founder
  address uses it) -> finder (address on a third-party public page, or the GetProspect CSV).
No evidence = no email (no guessing). Each candidate is verified (Reoon, then MillionVerifier
on unknown) and scored with the email-waterfall table. Suppressed addresses are never stored.
Success marks the founder's stage `verify` (which implies `email_find`).
"""

from __future__ import annotations

import itertools
import logging
import secrets
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Final
from urllib.parse import urlsplit

from outreach.actions.research import website_urls
from outreach.actions.runner import run_stage
from outreach.adapters.email import EmailFinder, FinderQuery, Verifier
from outreach.adapters.research import PageText, Researcher, WebSearch
from outreach.adapters.store import Store
from outreach.domain.email import (
    GENERIC_LOCALS,
    GUESS_PATTERNS,
    apply_pattern,
    confidence_for,
    domain_of,
    find_emails,
    match_published,
    pattern_of,
)
from outreach.domain.enums import Confidence, EmailSource, EmailStatus, RecordKind, Stage
from outreach.domain.models import Company, Founder, StageResult
from outreach.domain.stages import is_done
from outreach.errors import OutreachError

log = logging.getLogger(__name__)

EXTRA_PAGES: Final = ("/contact", "/team")
COLLEAGUE: Final = "colleague:"
NEVER_USE_HOSTS: Final = (
    "linkedin.com", "x.com", "twitter.com", "facebook.com", "instagram.com", "google.com",
)  # fmt: skip


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def _on(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


@dataclass
class CompanyEvidence:
    domain: str | None
    published: dict[str, str] = field(default_factory=dict)  # email -> company-site URL
    third_party: dict[str, str] = field(default_factory=dict)  # email -> other public URL
    pattern: str | None = None  # learnt from published founder addresses
    guessable: bool | None = None  # None = not probed yet; False = catch-all/unknown
    notes: list[str] = field(default_factory=list)

    def personal(self) -> bool:
        return any(e.split("@", 1)[0] not in GENERIC_LOCALS for e in self.published)


class EmailWaterfall:
    def __init__(
        self,
        store: Store,
        verifier: Verifier,
        researcher: Researcher | None = None,
        finders: Sequence[EmailFinder] = (),
        *,
        fallback_fetchers: Sequence[Researcher] = (),
        searchers: Sequence[WebSearch] = (),
        guess: bool = False,
        guess_verifier: Verifier | None = None,
    ) -> None:
        self._store = store
        self._verifier = verifier
        self._fetchers = [f for f in (researcher, *fallback_fetchers) if f is not None]
        self._searchers = list(searchers)
        self._finders = list(finders)
        self._guess = guess
        self._guess_verifier = guess_verifier or verifier
        self._evidence: dict[str, CompanyEvidence] = {}

    # ---------- company evidence (once per company per run) ----------
    def _scan(self, ev: CompanyEvidence, hits: Sequence[PageText]) -> None:
        if ev.domain is None:
            return
        for hit in hits:
            host = _host(hit.url)
            if not host or any(_on(host, bad) for bad in NEVER_USE_HOSTS):
                continue
            target = ev.published if _on(host, ev.domain) else ev.third_party
            for email in find_emails(hit.text, ev.domain):
                target.setdefault(email, hit.url)

    def _fetch_pages(self, ev: CompanyEvidence, company: Company) -> None:
        base = website_urls(company.website)
        urls = base + [base[0].rstrip("/") + p for p in EXTRA_PAGES] if base else []
        for fetcher in self._fetchers:
            try:
                result = fetcher.extract(urls)
            except OutreachError as exc:
                # One source failing (bad zone, auth, outage) must not block the others.
                ev.notes.append(f"{type(fetcher).__name__} failed: {type(exc).__name__}: {exc}")
                continue
            if result.skipped_budget:
                ev.notes.append(f"{type(fetcher).__name__}: daily budget used up")
                continue
            self._scan(ev, result.pages)
            if ev.personal():
                return

    def _search_web(self, ev: CompanyEvidence, founders: list[Founder]) -> None:
        query = f'"@{ev.domain}"'
        for searcher in self._searchers:
            try:
                result = searcher.search(query)
            except OutreachError as exc:
                ev.notes.append(f"{searcher.name} failed: {type(exc).__name__}: {exc}")
                continue
            if result.skipped:
                ev.notes.append(f"{searcher.name}: {result.note or 'skipped'}")
                continue
            self._scan(ev, result.hits)
            everyone = {**ev.third_party, **ev.published}
            if any(match_published(everyone, f.name) for f in founders):
                return

    def evidence(self, company: Company, founders: list[Founder]) -> CompanyEvidence:
        key = company.id or company.yc_url
        if key in self._evidence:
            return self._evidence[key]
        ev = CompanyEvidence(domain=domain_of(company.website))
        if ev.domain is None:
            ev.notes.append("no company website/domain")
        else:
            if self._fetchers:
                self._fetch_pages(ev, company)
            else:
                ev.notes.append("published search skipped (no researcher)")
            if self._searchers and not all(match_published(ev.published, f.name) for f in founders):
                self._search_web(ev, founders)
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
    def candidates(
        self, founder: Founder, ev: CompanyEvidence
    ) -> list[tuple[EmailSource, str, str | None]]:
        """Evidence-based candidates only (no paid lookups): published, pattern, third-party."""
        out: list[tuple[EmailSource, str, str | None]] = []
        if ev.domain is None:
            return out
        seen: set[str] = set()

        def add(source: EmailSource, email: str | None, url: str | None) -> None:
            if email and email not in seen:
                seen.add(email)
                out.append((source, email, url))

        published = match_published(ev.published, founder.name)
        add(EmailSource.PUBLISHED, published, ev.published.get(published or ""))
        if ev.pattern:
            add(EmailSource.PATTERN, apply_pattern(ev.pattern, founder.name, ev.domain), None)
        elsewhere = match_published(ev.third_party, founder.name)
        add(EmailSource.FINDER, elsewhere, ev.third_party.get(elsewhere or ""))
        return out

    def _all_candidates(
        self, founder: Founder, company: Company, ev: CompanyEvidence
    ) -> Iterator[tuple[EmailSource, str, str | None]]:
        """Waterfall order, lazily: a finder API is called only if everything before missed."""
        seen: set[str] = set()
        for cand in self.candidates(founder, ev):
            seen.add(cand[1])
            yield cand
        if ev.domain is None:
            return
        query = FinderQuery(
            full_name=founder.name,
            domain=ev.domain,
            company_name=company.name,
            linkedin_url=founder.linkedin_url,
        )
        for finder in self._finders:
            try:
                hit = finder.find(query)
            except OutreachError as exc:
                ev.notes.append(f"{finder.name} failed: {type(exc).__name__}: {exc}")
                continue
            if hit is None or hit.email in seen:
                continue
            seen.add(hit.email)
            if hit.published_url:
                yield EmailSource.PUBLISHED, hit.email, hit.published_url
            else:
                yield EmailSource.FINDER, hit.email, f"{hit.vendor}"
        # Colleague pattern: formats used by co-founders' already-verified addresses.
        for pattern in self._colleague_patterns(founder):
            email = apply_pattern(pattern, founder.name, ev.domain)
            if email and email not in seen:
                seen.add(email)
                yield EmailSource.GUESS, email, f"{COLLEAGUE}{pattern}"
        if self._guess and self._guessable(ev):
            for pattern in GUESS_PATTERNS:
                guess = apply_pattern(pattern, founder.name, ev.domain)
                if guess and guess not in seen:
                    seen.add(guess)
                    yield EmailSource.GUESS, guess, f"guess:{pattern}"

    def _colleague_patterns(self, founder: Founder) -> list[str]:
        """Patterns of co-founders' stored, verified (non-low) emails; most common first."""
        counts: Counter[str] = Counter()
        for other in self._store.list_founders(founder.company_id):
            if other.id == founder.id or not other.email or other.confidence is None:
                continue
            if other.confidence is Confidence.LOW:
                continue  # never learn from a guess we would not send to
            pattern = pattern_of(other.email.split("@", 1)[0], other.name)
            if pattern:
                counts[pattern] += 1
        return [p for p, _ in counts.most_common()]

    def _guessable(self, ev: CompanyEvidence) -> bool:
        """Probe a mailbox no one could own: rejected -> server tells the truth -> guess."""
        if ev.domain is None:
            return False
        if ev.guessable is None:
            probe = f"zq7x-{secrets.token_hex(4)}-nobody@{ev.domain}"
            try:
                status = self._guess_verifier.verify(probe).status
            except OutreachError as exc:
                ev.notes.append(f"catch-all probe failed: {type(exc).__name__}")
                status = EmailStatus.UNKNOWN
            ev.guessable = status is EmailStatus.INVALID
            if not ev.guessable:
                ev.notes.append(f"no guessing: domain probe returned {status.value}")
        return ev.guessable

    def process_founder(self, founder_id: str) -> StageResult:
        def work() -> StageResult:
            founder = self._store.get_founder(founder_id)
            company = self._store.get_company(founder.company_id)
            ev = self.evidence(company, self._store.list_founders(founder.company_id))
            if founder.email and founder.confidence is not None:
                # Already set by hand (operator) or an earlier run: keep it.
                return StageResult(ok=True, data={"result": "kept existing email"})
            todo: Iterable[tuple[EmailSource, str, str | None]] = self._all_candidates(
                founder, company, ev
            )
            if founder.email:
                # Typed in by the operator without a score: verify it first (as `finder`
                # unless a source was given), never silently replace it.
                own = (founder.email_source or EmailSource.FINDER, founder.email, "operator")
                todo = itertools.chain([own], (c for c in todo if c[1] != founder.email))
            tried: list[str] = []
            low_fallback: tuple[str, str | None, EmailStatus] | None = None
            for source, email, url in todo:
                if self._store.is_suppressed(email=email, founder_id=founder.id):
                    tried.append(f"{source.value}:suppressed")
                    continue
                verifier = self._guess_verifier if source is EmailSource.GUESS else self._verifier
                check = verifier.verify(email)
                confidence = confidence_for(source, check.status)
                colleague = bool(url and url.startswith(COLLEAGUE))
                tried.append(f"{'colleague' if colleague else source.value}:{check.status.value}")
                if source is EmailSource.GUESS and check.status is not EmailStatus.VALID:
                    if colleague and check.status is EmailStatus.CATCH_ALL and not low_fallback:
                        # Catch-all domain: plausible but unprovable. Keep as `low`
                        # (never emailed) only if nothing better turns up.
                        low_fallback = (email, url, check.status)
                    continue  # guesses count only when proven valid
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
                          "evidence_url": url, "tried": tried, "notes": ev.notes},
                )  # fmt: skip
            if low_fallback is not None:
                email, url, status = low_fallback
                founder.email = email
                founder.email_source = EmailSource.GUESS
                founder.email_status = status
                founder.confidence = Confidence.LOW  # never emailed: LinkedIn first
                self._store.update_founder(founder)
                return StageResult(
                    ok=True,
                    data={"result": f"guess {status.value} -> low (colleague pattern, not sent)",
                          "evidence_url": url, "tried": tried, "notes": ev.notes},
                )  # fmt: skip
            # Nothing usable: record the outcome so the operator sees it; LinkedIn first.
            founder.email = None
            founder.email_source = None
            founder.confidence = None
            all_invalid = bool(tried) and all(t.endswith(":invalid") for t in tried)
            founder.email_status = EmailStatus.INVALID if all_invalid else None
            self._store.update_founder(founder)
            result = (
                "no email found" if not tried
                else "all candidates invalid" if all_invalid
                else "no usable email (unverifiable)"
            )  # fmt: skip
            return StageResult(
                ok=True,
                data={"result": result,
                      "tried": tried, "notes": ev.notes},
            )  # fmt: skip

        return run_stage(self._store, RecordKind.FOUNDER, founder_id, Stage.VERIFY, work)

    def run(self, company_ids: list[str] | None = None) -> dict[str, StageResult]:
        """Founders of the given companies, or by default every founder still missing the
        lookup (stage before verify) of any researched company, whatever the company's own
        stage: a run that failed or had no verifier key is picked up next time. Founders
        already verified are skipped (no credits spent twice)."""
        only_pending = company_ids is None
        if company_ids is None:
            company_ids = [
                c.id
                for c in self._store.list_companies()
                if c.id is not None and is_done(c.stage, Stage.RESEARCH)
            ]
        results: dict[str, StageResult] = {}
        for cid in company_ids:
            for founder in self._store.list_founders(cid):
                if founder.id is None:
                    continue
                if only_pending and is_done(founder.stage, Stage.VERIFY):
                    continue
                try:
                    results[founder.id] = self.process_founder(founder.id)
                except OutreachError as exc:
                    log.error("email_waterfall_failed", extra={"error": type(exc).__name__})
                    results[founder.id] = StageResult(
                        ok=False, error=f"{type(exc).__name__}: {exc}"
                    )
        return results
