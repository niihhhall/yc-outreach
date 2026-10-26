"""Airtable REST store (https://airtable.com/developers/web/api/introduction).

Notes on Airtable behaviour this code relies on:
- 5 requests/s per base; a 429 means wait ~30 s.
- Empty / false fields are omitted from responses, so reads fill model defaults.
- Responses may carry extra fields (link fields, `key`, operator-added columns); reads drop them.
- `filterByFormula` cannot match linked-record ids, so child tables also store a text id field.
- Lists page with `pageSize` (max 100) + `offset`; writes take at most 10 records per request.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Final, TypeVar
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ValidationError

from outreach.adapters.store import MAX_MESSAGE_ID
from outreach.domain.enums import RecordKind, Stage
from outreach.domain.models import (
    YC_URL_PATTERN,
    Company,
    Draft,
    Event,
    Founder,
    Record,
    RunRecord,
    Suppression,
    identity_hashes,
)
from outreach.domain.stages import check_stage_kind, is_done
from outreach.errors import AuthError, ConfigError, NotFoundError, VendorError
from outreach.services.http import RateLimiter, RetryPolicy, send_with_retry

log = logging.getLogger(__name__)

API_URL: Final = "https://api.airtable.com/v0/"
VENDOR: Final = "airtable"
MAX_BATCH: Final = 10
PAGE_SIZE: Final = 100


RECORD_ID = re.compile(r"^rec[A-Za-z0-9]{14}$")
BASE_ID = re.compile(r"^app[A-Za-z0-9]{14}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
_YC_URL = re.compile(YC_URL_PATTERN)

R = TypeVar("R", bound=Record)

# table name -> (model, {model field: airtable field} renames, link field -> source id field)
TABLES: Final[dict[type[Record], str]] = {
    Company: "companies",
    Founder: "founders",
    Draft: "drafts",
    Event: "events",
    Suppression: "suppressions",
    RunRecord: "runs",
}
_RENAMES: Final[dict[type[Record], dict[str, str]]] = {Event: {"reply_class": "class"}}
_LINKS: Final[dict[type[Record], tuple[str, str]]] = {
    Founder: ("company", "company_id"),
    Draft: ("founder", "founder_id"),
    Event: ("founder", "founder_id"),
}


def q(value: str) -> str:
    """Single-quoted Airtable formula string literal."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def check_record_id(value: str) -> str:
    if not RECORD_ID.match(value):
        raise ValueError(f"invalid Airtable record id: {value!r}")
    return value


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _to_airtable(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return _iso(value)
    if isinstance(value, list) and all(isinstance(v, BaseModel) for v in value):
        # Structured lists (e.g. Company.facts) live as JSON in a long-text field.
        return json.dumps([v.model_dump(mode="json") for v in value], ensure_ascii=False)
    return value


_JSON_FIELDS: Final[dict[type[Record], frozenset[str]]] = {Company: frozenset({"facts"})}


def _primary_key(rec: Record) -> str | None:
    if isinstance(rec, Draft):
        return f"{rec.founder_id}:{rec.channel.value}"
    if isinstance(rec, Event):
        return f"{rec.founder_id or '-'}:{rec.type.value}:{_iso(rec.at)}"
    if isinstance(rec, Suppression):
        return rec.email_sha256 or rec.linkedin_sha256 or rec.x_sha256 or rec.founder_id
    return None


def to_fields(rec: Record, *, for_update: bool) -> dict[str, Any]:
    """Model -> Airtable `fields`. Create omits None; update sends null to clear."""
    model = type(rec)
    renames = _RENAMES.get(model, {})
    fields: dict[str, Any] = {}
    for name in model.model_fields:
        if name == "id":
            continue
        value = getattr(rec, name)
        if (value is None or value == []) and not for_update:
            continue
        fields[renames.get(name, name)] = _to_airtable(value)
    link = _LINKS.get(model)
    if link is not None:
        link_field, id_field = link
        source = getattr(rec, id_field)
        fields[link_field] = [source] if source else []
    key = _primary_key(rec)
    if key is not None:
        fields["key"] = key
    return fields


def from_record[M: Record](model: type[M], rec: dict[str, Any]) -> M:
    """Airtable record -> model. Missing fields take defaults; unknown fields are dropped."""
    renames = {v: k for k, v in _RENAMES.get(model, {}).items()}
    raw: dict[str, Any] = rec.get("fields", {})
    data: dict[str, Any] = {"id": rec["id"]}
    for at_name, value in raw.items():
        name = renames.get(at_name, at_name)
        if name in model.model_fields and name != "id":
            if name in _JSON_FIELDS.get(model, frozenset()) and isinstance(value, str):
                value = json.loads(value) if value.strip() else []
            data[name] = value
    return model.model_validate(data)


def _partial_company(rec: dict[str, Any], yc_url: str) -> Company:
    """A matching row that fails validation, as a minimal Company (stage None, like a pasted
    row): enough for duplicate checks. Only its record id, name (or the slug) and url."""
    fields = rec.get("fields")
    name = fields.get("name") if isinstance(fields, dict) else None
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 200:
        name = yc_url.rsplit("/", 1)[-1]
    return Company(id=str(rec.get("id")), name=name.strip(), yc_url=yc_url, stage=None)


class AirtableStore:
    def __init__(
        self,
        token: str,
        base_id: str,
        *,
        client: httpx.Client | None = None,
        policy: RetryPolicy | None = None,
        limiter: RateLimiter | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not token or not token.strip():
            raise ConfigError("AIRTABLE_TOKEN is missing")
        if not base_id or not BASE_ID.match(base_id.strip()):
            raise ConfigError("AIRTABLE_BASE_ID is missing or not an Airtable base id (app...)")
        self._base = base_id.strip()
        self._client = client or httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))
        self._headers = {"Authorization": f"Bearer {token.strip()}"}
        self._policy = policy or RetryPolicy(default_429_wait=30.0)
        self._limiter = limiter or RateLimiter(rate=5.0)
        self._sleep = sleep

    # ---------- transport ----------
    def _url(self, table: str, record_id: str | None = None) -> str:
        url = f"{API_URL}{self._base}/{quote(table)}"
        return f"{url}/{check_record_id(record_id)}" if record_id else url

    def _request(
        self,
        method: str,
        table: str,
        *,
        record_id: str | None = None,
        params: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        request = self._client.build_request(
            method, self._url(table, record_id), params=params, json=json, headers=self._headers
        )
        resp = send_with_retry(
            self._client,
            request,
            vendor=VENDOR,
            policy=self._policy,
            idempotent=method != "POST",
            limiter=self._limiter,
            sleep=self._sleep,
        )
        log.debug(
            "airtable_request",
            extra={
                "method": method,
                "table": table,
                "record_id": record_id,
                "status": resp.status_code,
            },
        )
        if record_id is not None and self._deleted_record_403(resp):
            raise NotFoundError(f"airtable: not found in table {table}")
        return self._check(resp, table)

    def _deleted_record_403(self, resp: httpx.Response) -> bool:
        """Airtable answers a deleted (or never existing) record id with HTTP 403
        INVALID_PERMISSIONS_OR_MODEL_NOT_FOUND, not 404, the same code a token without access
        gets. For a read, one cheap read of the table tells them apart: if it works, the token
        is fine and the record is gone. For a write (DELETE, PATCH) the exact record is read
        first: if it answers, the record exists and the write was denied (AuthError, never
        gone). Only that one error type is probed; the answers are never logged."""
        if resp.status_code != 403:
            return False
        try:
            err = resp.json().get("error")
        except ValueError:
            return False
        if not isinstance(err, dict) or err.get("type") != "INVALID_PERMISSIONS_OR_MODEL_NOT_FOUND":
            return False
        record_url = str(resp.request.url)
        table = resp.request.url.path.rstrip("/").split("/")[-2]
        # A token that can read but not write gets this same 403 on a DELETE or PATCH. Read the
        # exact record first: if it answers, the record exists and the write was denied.
        # Only an answer that says the record is NOT there (403 or 404) lets us go on. It exists
        # (2xx), or the read failed or was throttled (None, 401, 429, 5xx): then we do not know,
        # and "unknown" must never turn into "gone", or cleanup would forget a live record.
        if resp.request.method != "GET" and self._probe(record_url, None) not in (403, 404):
            return False
        status = self._probe(f"{API_URL}{self._base}/{table}", {"maxRecords": "1"})
        return status is not None and 200 <= status < 300

    def _probe(self, url: str, params: dict[str, str] | None) -> int | None:
        """HTTP status of one GET, or None when it could not be answered at all. Only a
        tie-breaker: a failed probe never replaces the meaning of the 403 itself."""
        request = self._client.build_request("GET", url, params=params, headers=self._headers)
        try:
            answer = send_with_retry(
                self._client, request, vendor=VENDOR, policy=self._policy, idempotent=True,
                limiter=self._limiter, sleep=self._sleep,
            )  # fmt: skip
        except VendorError:
            return None
        return answer.status_code

    @staticmethod
    def _check(resp: httpx.Response, table: str) -> dict[str, Any]:
        status = resp.status_code
        if 200 <= status < 300:
            body: dict[str, Any] = resp.json()
            return body
        if status in (401, 403):
            raise AuthError(f"airtable rejected the token for table {table} ({status})")
        if status == 404:
            raise NotFoundError(f"airtable: not found in table {table}")
        err_type = "unknown"
        try:
            err = resp.json().get("error")
            err_type = err.get("type", "unknown") if isinstance(err, dict) else str(err)
        except ValueError:
            pass
        # Bodies are not logged/raised verbatim: they can echo personal data.
        raise VendorError(VENDOR, status, f"{table}: {err_type}", retryable=False)

    def _list(
        self, table: str, formula: str | None, *, limit: int | None = None
    ) -> Iterator[dict[str, Any]]:
        params: dict[str, str] = {"pageSize": str(PAGE_SIZE)}
        if formula:
            params["filterByFormula"] = formula
        if limit is not None:  # Airtable stops paging after maxRecords (callers pass >= 1)
            params["maxRecords"] = str(limit)
        while True:
            body = self._request("GET", table, params=params)
            yield from body.get("records", [])
            offset = body.get("offset")
            if not offset:
                return
            params = {**params, "offset": str(offset)}

    def _create_many(self, recs: Sequence[R]) -> list[R]:
        if not recs:
            return []
        model = type(recs[0])
        table = TABLES[model]
        out: list[R] = []
        for i in range(0, len(recs), MAX_BATCH):
            chunk = recs[i : i + MAX_BATCH]
            body = self._request(
                "POST",
                table,
                json={"records": [{"fields": to_fields(r, for_update=False)} for r in chunk]},
            )
            out.extend(from_record(model, r) for r in body["records"])
        return out

    def _create(self, rec: R) -> R:
        return self._create_many([rec])[0]

    def _get(self, model: type[R], id: str) -> R:
        return from_record(model, self._request("GET", TABLES[model], record_id=id))

    def _update(self, rec: R) -> R:
        if rec.id is None:
            raise ValueError("update needs an id")
        model = type(rec)
        body = self._request(
            "PATCH",
            TABLES[model],
            record_id=rec.id,
            json={"fields": to_fields(rec, for_update=True)},
        )
        return from_record(model, body)

    # ---------- companies ----------
    def create_company(self, c: Company) -> Company:
        return self._create(c)

    def create_companies(self, companies: Sequence[Company]) -> list[Company]:
        """Batch create (10 per request) for intake."""
        return self._create_many(companies)

    def get_company(self, id: str) -> Company:
        return self._get(Company, id)

    def find_company_by_yc_url(
        self, yc_url: str, *, exclude_id: str | None = None
    ) -> Company | None:
        if not _YC_URL.match(yc_url):
            raise ValueError("yc_url must be canonical; call normalize_yc_url() first")
        formula = f"{{yc_url}}={q(yc_url)}"
        if exclude_id is not None:
            formula = f"AND({formula},RECORD_ID()!={q(check_record_id(exclude_id))})"
        partial: Company | None = None
        for rec in self._list("companies", formula):
            try:
                return from_record(Company, rec)
            except ValidationError:
                # A half-filled row (e.g. pasted with no name yet) still matches: it must never
                # read as absent, or intake would create a duplicate company.
                log.warning("airtable_row_partial_match", extra={"record_id": rec.get("id")})
                if partial is None:
                    partial = _partial_company(rec, yc_url)
        return partial

    def list_companies(self, stage: Stage | None = None) -> list[Company]:
        formula = f"{{stage}}={q(stage.value)}" if stage else None
        return self._parse_rows(Company, self._list("companies", formula))

    @staticmethod
    def _parse_rows(model: type[R], rows: Iterator[dict[str, Any]]) -> list[R]:
        """Skip rows the operator left blank or half-filled in the UI instead of crashing."""
        out: list[R] = []
        for r in rows:
            try:
                out.append(from_record(model, r))
            except ValidationError:
                log.warning("airtable_row_skipped", extra={"record_id": r.get("id")})
        return out

    def update_company(self, c: Company) -> Company:
        return self._update(c)

    # ---------- founders ----------
    def create_founder(self, f: Founder) -> Founder:
        return self._create(f)

    def get_founder(self, id: str) -> Founder:
        return self._get(Founder, id)

    def list_founders(self, company_id: str) -> list[Founder]:
        formula = f"{{company_id}}={q(check_record_id(company_id))}"
        return self._parse_rows(Founder, self._list("founders", formula))

    def update_founder(self, f: Founder) -> Founder:
        return self._update(f)

    # ---------- drafts ----------
    def create_draft(self, d: Draft) -> Draft:
        return self._create(d)

    def get_draft(self, id: str) -> Draft:
        return self._get(Draft, id)

    @staticmethod
    def drafts_formula(
        *,
        founder_id: str | None = None,
        approved: bool | None = None,
        sent: bool | None = None,
        sent_since: datetime | None = None,
    ) -> str | None:
        parts: list[str] = []
        if founder_id is not None:
            parts.append(f"{{founder_id}}={q(check_record_id(founder_id))}")
        if approved is not None:
            parts.append("{approved}=TRUE()" if approved else "NOT({approved})")
        if sent is not None:
            parts.append("{sent_at}!=''" if sent else "{sent_at}=''")
        if sent_since is not None:
            if sent_since.tzinfo is None:
                raise ValueError("sent_since must be timezone-aware")
            parts.append(f"IS_AFTER({{sent_at}}, DATETIME_PARSE({q(_iso(sent_since))}))")
        if not parts:
            return None
        return parts[0] if len(parts) == 1 else "AND(" + ", ".join(parts) + ")"

    def list_drafts(
        self,
        *,
        founder_id: str | None = None,
        approved: bool | None = None,
        sent: bool | None = None,
        sent_since: datetime | None = None,
        limit: int | None = None,
    ) -> list[Draft]:
        if limit is not None and limit <= 0:
            return []
        formula = self.drafts_formula(
            founder_id=founder_id, approved=approved, sent=sent, sent_since=sent_since
        )
        return self._parse_rows(Draft, self._list("drafts", formula, limit=limit))

    def update_draft(self, d: Draft) -> Draft:
        return self._update(d)

    def find_draft_by_message_id(self, message_id: str) -> Draft | None:
        """The draft we sent as `message_id` (first match), or None (also for an id no draft
        could have: empty or over 998 chars, without a request)."""
        if not message_id or len(message_id) > MAX_MESSAGE_ID:
            return None
        rows = self._parse_rows(Draft, self._list("drafts", f"{{message_id}}={q(message_id)}"))
        return rows[0] if rows else None

    def find_founders_by_email(self, email: str) -> list[Founder]:
        """Founders whose email equals `email` (case and whitespace insensitive)."""
        key = email.strip().lower()
        if not key or len(key) > MAX_MESSAGE_ID:
            return []
        formula = f"LOWER(TRIM({{email}}))={q(key)}"
        return self._parse_rows(Founder, self._list("founders", formula))

    # ---------- events ----------
    def add_event(self, e: Event) -> Event:
        """An event with a payload_ref (the inbox message id or webhook event id) is upserted
        on that field (https://airtable.com/developers/web/api/update-multiple-records), so the
        AgentMail webhook and `sync-replies` racing on one message leave one row (MARKEYE-82)."""
        if not e.payload_ref:
            return self._create(e)
        existing = self.find_event_by_payload_ref(e.payload_ref)
        if existing is not None:  # recorded already: returned untouched, nothing written
            return existing
        return self.insert_event(e)[0]

    def insert_event(self, e: Event) -> tuple[Event, bool]:
        """Upsert on payload_ref; True when this call created the row (createdRecords).

        Airtable has no unique constraint, so two writers that both missed the lookup above
        both upsert: one row is kept, and the later writer's fields win on it. Both describe
        the same inbox message (same founder, id and time), so only the class can differ; a
        lost race is logged (`event_upsert_merged`) for the operator to check."""
        if not e.payload_ref:
            return self._create(e), True
        body = self._request("PATCH", TABLES[Event], json={
            "performUpsert": {"fieldsToMergeOn": ["payload_ref"]},
            "records": [{"fields": to_fields(e, for_update=False)}],
        })  # fmt: skip
        saved = from_record(Event, body["records"][0])
        created = saved.id in (body.get("createdRecords") or [])
        if not created:
            log.warning("event_upsert_merged", extra={"event_id": saved.id})
        return saved, created

    def find_event_by_payload_ref(self, payload_ref: str) -> Event | None:
        """The event recorded for this inbox message or webhook event id (any founder)."""
        if not payload_ref:
            return None
        rows = self._parse_rows(Event, self._list("events", f"{{payload_ref}}={q(payload_ref)}"))
        return rows[0] if rows else None

    def list_events(self, founder_id: str) -> list[Event]:
        formula = f"{{founder_id}}={q(check_record_id(founder_id))}"
        return self._parse_rows(Event, self._list("events", formula))

    # ---------- runs (MARKEYE-91: one row per stage run, ids and codes only) ----------
    def add_run(self, r: RunRecord) -> RunRecord:
        return self._create(r)

    def list_runs(self, since: datetime) -> list[RunRecord]:
        if since.tzinfo is None:
            raise ValueError("since must be timezone-aware")
        formula = f"IS_AFTER({{at}}, DATETIME_PARSE({q(_iso(since))}))"
        return self._parse_rows(RunRecord, self._list("runs", formula))

    # ---------- suppressions ----------
    def add_suppression(self, s: Suppression) -> Suppression:
        return self._create(s)

    @staticmethod
    def suppression_formula(
        *,
        email: str | None,
        founder_id: str | None,
        linkedin_url: str | None = None,
        x_handle: str | None = None,
    ) -> str | None:
        hashes = identity_hashes(email=email, linkedin_url=linkedin_url, x_handle=x_handle)
        parts = [
            f"{{{field}}}={q(value)}" for field, value in hashes.items() if SHA256.match(value)
        ]
        if founder_id and RECORD_ID.match(founder_id):
            parts.append(f"{{founder_id}}={q(founder_id)}")
        if not parts:
            return None
        return parts[0] if len(parts) == 1 else "OR(" + ", ".join(parts) + ")"

    def is_suppressed(
        self,
        *,
        email: str | None,
        founder_id: str | None,
        linkedin_url: str | None = None,
        x_handle: str | None = None,
    ) -> bool:
        formula = self.suppression_formula(
            email=email, founder_id=founder_id, linkedin_url=linkedin_url, x_handle=x_handle
        )
        if formula is None:
            return False
        body = self._request(
            "GET",
            "suppressions",
            params={"filterByFormula": formula, "maxRecords": "1", "pageSize": "1"},
        )
        return bool(body.get("records"))

    def list_suppressions(self) -> list[Suppression]:
        """Every suppression, all pages (100 per request). Hashes and founder ids only."""
        return self._parse_rows(Suppression, self._list("suppressions", None))

    # ---------- pasted rows ----------
    def list_pasted_companies(self) -> list[tuple[str, str]]:
        """Rows with a yc_url and no stage: what the operator pasted in the UI."""
        rows = self._list("companies", "AND({stage}='', {yc_url}!='')")
        return [
            (str(r["id"]), str(r["fields"]["yc_url"]))
            for r in rows
            if isinstance(r.get("fields"), dict) and r["fields"].get("yc_url")
        ]

    def adopt_pasted_company(self, id: str, c: Company) -> Company:
        """Fill a pasted row in place (keeps the operator's row, no duplicate)."""
        body = self._request(
            "PATCH", "companies", record_id=id,
            json={"fields": to_fields(c.model_copy(update={"id": id}), for_update=True)},
        )  # fmt: skip
        return from_record(Company, body)

    # ---------- deletes (sandbox cleanup only) ----------
    def _delete(self, model: type[Record], id: str) -> None:
        """DELETE one record (https://airtable.com/developers/web/api/delete-record).
        A bad id raises ValueError before any request; 404 is NotFoundError."""
        self._request("DELETE", TABLES[model], record_id=check_record_id(id))

    def delete_company(self, id: str) -> None:
        self._delete(Company, id)

    def delete_founder(self, id: str) -> None:
        self._delete(Founder, id)

    def delete_draft(self, id: str) -> None:
        self._delete(Draft, id)

    def delete_event(self, id: str) -> None:
        self._delete(Event, id)

    def delete_run(self, id: str) -> None:
        self._delete(RunRecord, id)

    def delete_suppression(self, id: str) -> None:
        self._delete(Suppression, id)

    # ---------- stages ----------
    def get_stage(self, kind: RecordKind, record_id: str) -> Stage | None:
        if kind is RecordKind.COMPANY:
            return self.get_company(record_id).stage
        return self.get_founder(record_id).stage

    def mark_stage(self, kind: RecordKind, record_id: str, stage: Stage) -> None:
        check_stage_kind(kind, stage)
        current = self.get_stage(kind, record_id)
        if is_done(current, stage):
            return
        table = "companies" if kind is RecordKind.COMPANY else "founders"
        self._request("PATCH", table, record_id=record_id, json={"fields": {"stage": stage.value}})

    def close(self) -> None:
        self._client.close()
