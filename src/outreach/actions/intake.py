"""Stage intake (R1): YC URLs and/or a screenshot -> `companies` records (stage=intake).

Never invents a company: every candidate must resolve to a real YC slug via the
directory (yc-oss) or the public YC page. Duplicates (in the input or already stored) are skipped.
"""

from __future__ import annotations

import base64
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, ValidationError

from outreach.adapters.llm import LLM, Message
from outreach.adapters.store import Store
from outreach.adapters.yc import CompanyDirectory, CompanyPageReader
from outreach.domain.enums import Confidence, EmailSource, EmailStatus, ModelRole, Stage
from outreach.domain.manual import MANUAL_BATCH, manual_yc_url
from outreach.domain.models import Company, Founder
from outreach.domain.stages import normalize_yc_url, stage_index
from outreach.domain.yc import YCDirectoryEntry
from outreach.errors import OutreachError
from outreach.log import log_context

log = logging.getLogger(__name__)

IMAGE_TYPES: Final = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                      ".webp": "image/webp"}  # fmt: skip
MAX_IMAGE_BYTES: Final = 8 * 1024 * 1024
_URL = re.compile(r"(?:https?://)?(?:www\.)?ycombinator\.com/companies/[A-Za-z0-9-]+[^\s,;]*")
VISION_PROMPT: Final = (
    "List every company name and YC link visible in this image as JSON. "
    "Only include companies you can actually see. Use null for a link that is not shown."
)


class ScreenshotCompany(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    yc_url: str | None = None


class ScreenshotCompanies(BaseModel):
    companies: list[ScreenshotCompany] = Field(default_factory=list, max_length=200)


@dataclass
class IntakeReport:
    created: list[Company] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)  # yc_urls already stored / repeated
    invalid: list[str] = field(default_factory=list)  # input lines that are not YC company URLs
    not_found: list[str] = field(default_factory=list)  # yc_urls with no YC company page
    unresolved: list[str] = field(default_factory=list)  # screenshot names we could not match
    errors: list[str] = field(default_factory=list)  # per-company failures (id-free messages)

    @property
    def ok(self) -> bool:
        return not self.errors


def parse_url_lines(lines: Iterable[str]) -> tuple[list[str], list[str]]:
    """Return (canonical yc_urls, invalid lines). Blank lines and `#` comments are ignored."""
    urls: list[str] = []
    invalid: list[str] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        found = _URL.findall(line)
        if not found:
            invalid.append(line[:200])
            continue
        for candidate in found:
            try:
                urls.append(normalize_yc_url(candidate))
            except ValueError:
                invalid.append(candidate[:200])
    return urls, invalid


def image_message(path: Path) -> Message:
    mime = IMAGE_TYPES.get(path.suffix.lower())
    if mime is None:
        raise ValueError(f"unsupported image type {path.suffix!r}; use png, jpg or webp")
    data = path.read_bytes()
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("image larger than 8 MB")
    url = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
    return {
        "role": "user",
        "content": [
            {"type": "text", "text": VISION_PROMPT},
            {"type": "image_url", "image_url": {"url": url}},
        ],
    }


class Intake:
    def __init__(
        self,
        store: Store,
        directory: CompanyDirectory,
        pages: CompanyPageReader,
        llm: LLM | None = None,
    ) -> None:
        self._store = store
        self._directory = directory
        self._pages = pages
        self._llm = llm
        self._directory_ok = True

    def _lookup(self, slug: str) -> YCDirectoryEntry | None:
        if not self._directory_ok:
            return None
        try:
            return self._directory.get(slug)
        except OutreachError as exc:
            # Directory is a convenience; the YC page is the fallback source of truth.
            self._directory_ok = False
            log.warning("directory_unavailable", extra={"error": type(exc).__name__})
            return None

    def urls_from_image(self, path: Path, report: IntakeReport) -> list[str]:
        if self._llm is None:
            raise ValueError("screenshot intake needs an LLM")
        result = self._llm.complete_json(
            ModelRole.BRAIN_VISION, [image_message(path)], ScreenshotCompanies
        )
        urls: list[str] = []
        for item in result.value.companies:
            if item.yc_url:
                try:
                    urls.append(normalize_yc_url(item.yc_url))
                    continue
                except ValueError:
                    pass
            matches = self._directory.find_by_name(item.name) if item.name else []
            if len(matches) == 1:
                urls.append(matches[0].yc_url)
            elif item.name:
                report.unresolved.append(item.name.strip()[:200])
        return urls

    def _build(self, yc_url: str) -> Company | None:
        slug = yc_url.rsplit("/", 1)[-1]
        entry = self._lookup(slug)
        if entry is not None:
            return Company(
                name=entry.name, yc_url=entry.yc_url, website=entry.website,
                batch=entry.batch, stage=Stage.INTAKE,
            )  # fmt: skip
        profile = self._pages.read(yc_url)
        if profile is None:
            return None
        return Company(
            name=profile.name, yc_url=profile.yc_url, website=profile.website,
            batch=profile.batch, stage=Stage.INTAKE,
        )  # fmt: skip

    def adopt_pasted(self, report: IntakeReport | None = None) -> IntakeReport:
        """Rows the operator pasted in Airtable (yc_url only): fill them in place.
        Bad URLs, non-YC companies and duplicates are reported and left untouched."""
        report = report or IntakeReport()
        with log_context(stage=Stage.INTAKE.value):
            for rid, raw in self._store.list_pasted_companies():
                try:
                    yc_url = normalize_yc_url(raw)
                except ValueError:
                    report.invalid.append(f"{rid}: {raw[:120]}")
                    continue
                match = self._store.find_company_by_yc_url(yc_url, exclude_id=rid)
                if match is not None and match.id != rid:  # the pasted row itself is no dup
                    report.duplicates.append(f"{rid}: {yc_url}")
                    continue
                try:
                    company = self._build(yc_url)
                    if company is None:
                        report.not_found.append(f"{rid}: {yc_url}")
                        continue
                    if company.yc_url != yc_url and self._store.find_company_by_yc_url(
                        company.yc_url, exclude_id=rid
                    ):
                        report.duplicates.append(f"{rid}: {yc_url}")  # slug renamed to a stored one
                        continue
                    created = self._store.adopt_pasted_company(rid, company)
                except OutreachError as exc:
                    report.errors.append(f"{rid}: {type(exc).__name__}: {exc}")
                    continue
                report.created.append(created)
        return report

    def run(self, lines: Iterable[str] = (), image: Path | None = None) -> IntakeReport:
        report = IntakeReport()
        with log_context(stage=Stage.INTAKE.value):
            urls, report.invalid = parse_url_lines(lines)
            if image is not None:
                urls.extend(self.urls_from_image(image, report))
            seen: set[str] = set()
            for yc_url in urls:
                if yc_url in seen:
                    report.duplicates.append(yc_url)
                    continue
                seen.add(yc_url)
                if self._store.find_company_by_yc_url(yc_url) is not None:
                    report.duplicates.append(yc_url)
                    continue
                try:
                    company = self._build(yc_url)
                    if company is None:
                        report.not_found.append(yc_url)
                        continue
                    if company.yc_url != yc_url and self._store.find_company_by_yc_url(
                        company.yc_url
                    ):
                        report.duplicates.append(yc_url)  # slug renamed to an existing one
                        continue
                    created = self._store.create_company(company)
                except OutreachError as exc:
                    report.errors.append(f"{yc_url}: {type(exc).__name__}: {exc}")
                    log.error("intake_failed", extra={"error": type(exc).__name__})
                    continue
                report.created.append(created)
                with log_context(company_id=created.id):
                    log.info("company_created")
            log.info(
                "intake_done",
                extra={
                    "n_created": len(report.created), "n_duplicates": len(report.duplicates),
                    "n_invalid": len(report.invalid), "n_not_found": len(report.not_found),
                    "n_unresolved": len(report.unresolved), "n_errors": len(report.errors),
                },
            )  # fmt: skip
        return report


@dataclass
class ManualReport:
    company: Company | None = None
    founder: Founder | None = None
    created_company: bool = False
    duplicate_founder: bool = False  # this person is already on the company
    too_late: bool = False  # the company is already planned: the pitch order is fixed
    suppressed: bool = False  # this address or person is on the never-contact list

    @property
    def ok(self) -> bool:
        return self.founder is not None and not self.duplicate_founder and not self.suppressed


def _website(raw: str) -> str:
    """https URL of the company site. ValueError for anything else: facts must cite an https
    page (Fact.source_url), so an http site could only ever produce zero facts."""
    text = raw.strip()
    parts = urlsplit(text)
    if parts.scheme != "https" or not parts.netloc or " " in text:
        raise ValueError("website must be a full address starting with https://")
    return text


class ManualIntake:
    """A company with no YC page, typed by the operator: name, website and one founder with the
    role and email the operator gives. No lookup, nothing invented. The company stays at stage
    `intake` (research reads its website only); the founder is ready at `verify`, because the
    address came from the operator, and `send` still re-verifies it before any email."""

    def __init__(self, store: Store) -> None:
        self._store = store

    def add(self, *, company: str, website: str, name: str, role: str, email: str) -> ManualReport:
        site = _website(website)
        slug_url = manual_yc_url(company, site)  # ValueError: no usable company name
        person = " ".join(name.split())
        if not person:
            raise ValueError("founder name is required")
        title = " ".join(role.split()) or None
        report = ManualReport()
        with log_context(stage=Stage.INTAKE.value):
            try:
                founder = Founder(  # validates and normalizes the email
                    company_id="pending", name=person, title=title, email=email,
                    email_source=EmailSource.PUBLISHED, email_status=EmailStatus.UNKNOWN,
                    confidence=Confidence.CONFIRMED, stage=Stage.VERIFY,
                )  # fmt: skip
            except ValidationError as exc:
                # pydantic's own text repeats the rejected input (the address): field and rule
                # only, and no chained error either
                problems = "; ".join(
                    f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()
                )
                raise ValueError(problems) from None
            if self._store.is_suppressed(email=founder.email, founder_id=None):
                report.suppressed = True
                return report
            existing = self._store.find_company_by_yc_url(slug_url)
            if existing is None:
                existing = self._store.create_company(
                    Company(
                        name=" ".join(company.split()),
                        yc_url=slug_url,
                        website=site,
                        batch=MANUAL_BATCH,
                        stage=Stage.INTAKE,
                    )
                )
                report.created_company = True
            report.company = existing
            company_id = existing.id or ""
            # The plan stage fixes the pitch order and the founder list the workflow works
            # through; a founder added after it has no rank and never enters the sequence.
            if existing.stage is not None and stage_index(existing.stage) >= stage_index(
                Stage.PLAN
            ):
                report.too_late = True
                return report
            # The same person is the same email at this company. A name alone is not enough: two
            # founders can share one (the store lowercases and trims the address).
            same = [f for f in self._store.find_founders_by_email(founder.email or "")
                    if f.company_id == company_id]  # fmt: skip
            if same:
                report.duplicate_founder = True
                return report
            report.founder = self._store.create_founder(
                founder.model_copy(update={"company_id": company_id})
            )
            with log_context(company_id=company_id, founder_id=report.founder.id):
                log.info("manual_founder_created")
        return report
