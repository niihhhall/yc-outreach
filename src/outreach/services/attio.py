"""Attio CRM view (https://docs.attio.com/rest-api/overview), MARKEYE-85.

Write only. Records are found by `pipeline_company_id` / `pipeline_founder_id` (Attio refused
`unique` on those text fields), a person also by email, before anything is created. A record
that already exists only gets pipeline-owned fields, never its name, company, notes, tasks
or owner. One `founder_outreach` entry per person. Bodies are never logged.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any, Final

import httpx

from outreach.domain.crm import CrmUpdate
from outreach.domain.models import Company, Founder
from outreach.errors import AuthError, ConfigError, VendorError
from outreach.services.http import RateLimiter, RetryPolicy, send_with_retry

log = logging.getLogger(__name__)

API_URL: Final = "https://api.attio.com/v2"
VENDOR: Final = "attio"
LIST: Final = "founder_outreach"
ENTRY_PAGE: Final = 500


def _name_parts(name: str) -> dict[str, str]:
    first, _, last = name.strip().partition(" ")
    return {"first_name": first, "last_name": last.strip(), "full_name": name.strip()}


class AttioCRM:
    def __init__(
        self,
        token: str,
        *,
        sandbox: bool,
        client: httpx.Client | None = None,
        policy: RetryPolicy | None = None,
        limiter: RateLimiter | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not token or not token.strip():
            raise ConfigError("ATTIO_API_KEY is missing")
        self._headers = {"Authorization": f"Bearer {token.strip()}"}
        self._sandbox = sandbox
        self._client = client or httpx.Client(timeout=httpx.Timeout(20.0, connect=5.0))
        self._policy = policy or RetryPolicy()
        self._limiter = limiter or RateLimiter(rate=5.0)
        self._sleep = sleep
        self._lock = threading.Lock()

    def close(self) -> None:
        self._client.close()

    # ---------- transport ----------
    def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        request = self._client.build_request(method, f"{API_URL}{path}", json=body,
                                             headers=self._headers)  # fmt: skip
        # A query (POST .../query) and every PATCH can be repeated; a create cannot.
        idempotent = method != "POST" or path.endswith("/query")
        resp = send_with_retry(self._client, request, vendor=VENDOR, policy=self._policy,
                               idempotent=idempotent, limiter=self._limiter,
                               sleep=self._sleep)  # fmt: skip
        if resp.status_code in (401, 403):
            raise AuthError(f"attio rejected the token ({resp.status_code})")
        if not 200 <= resp.status_code < 300:
            raise VendorError(VENDOR, resp.status_code, f"{method} {path.split('/')[1]}",
                              retryable=resp.status_code >= 500)  # fmt: skip
        data: dict[str, Any] = resp.json()
        return data

    def _find(self, obj: str, attribute: str, value: str) -> str | None:
        body = {"filter": {attribute: {"$eq": value}}, "limit": 1}
        rows = self._call("POST", f"/objects/{obj}/records/query", body).get("data") or []
        return str(rows[0]["id"]["record_id"]) if rows else None

    def _create(self, obj: str, values: dict[str, Any]) -> str:
        body = self._call("POST", f"/objects/{obj}/records", {"data": {"values": values}})
        return str(body["data"]["id"]["record_id"])

    def _update(self, obj: str, record_id: str, values: dict[str, Any]) -> None:
        self._call("PATCH", f"/objects/{obj}/records/{record_id}", {"data": {"values": values}})

    # ---------- records ----------
    def _company(self, c: Company) -> str:
        owned = {"pipeline_company_id": c.id, "yc_url": c.yc_url}
        if c.batch:
            owned["yc_batch"] = c.batch
        if c.summary:
            owned["summary"] = c.summary
        rid = self._find("companies", "pipeline_company_id", c.id or "")
        if rid is None:
            return self._create("companies", {"name": c.name, **owned})
        self._update("companies", rid, owned)
        return rid

    def _person(self, f: Founder, company_id: str) -> str:
        owned: dict[str, Any] = {"pipeline_founder_id": f.id}
        if f.pitch_rank is not None:
            owned["pitch_rank"] = f.pitch_rank
        if f.confidence is not None:
            owned["email_confidence"] = f.confidence.value
        if f.email_source is not None:
            owned["email_source"] = f.email_source.value
        rid = self._find("people", "pipeline_founder_id", f.id or "")
        if rid is None and f.email:
            rid = self._find("people", "email_addresses", f.email)
        if rid is not None:  # ours or the operator's: pipeline fields only
            self._update("people", rid, owned)
            return rid
        values: dict[str, Any] = {
            "name": [_name_parts(f.name)],
            "company": [{"target_object": "companies", "target_record_id": company_id}],
            **owned,
        }
        if f.email:
            values["email_addresses"] = [f.email]
        if f.linkedin_url:
            values["linkedin"] = f.linkedin_url
        if f.x_handle:
            values["twitter"] = f.x_handle
        return self._create("people", values)

    def _existing_entry(self, person_id: str) -> str | None:
        """The person's founder_outreach entry, read page by page (other lists too)."""
        offset = 0
        while True:
            page = self._call("GET", f"/objects/people/records/{person_id}/entries"
                              f"?limit={ENTRY_PAGE}&offset={offset}").get("data") or []  # fmt: skip
            for e in page:
                if e.get("list_api_slug") == LIST:
                    return str(e["entry_id"])
            if len(page) < ENTRY_PAGE:
                return None
            offset += ENTRY_PAGE

    def _entry(self, person_id: str, update: CrmUpdate) -> None:
        values = update.entry_values(sandbox=self._sandbox)
        entry_id = self._existing_entry(person_id)
        if entry_id is not None:
            self._call("PATCH", f"/lists/{LIST}/entries/{entry_id}",
                       {"data": {"entry_values": values}})  # fmt: skip
            return
        self._call("POST", f"/lists/{LIST}/entries", {"data": {
            "parent_record_id": person_id, "parent_object": "people", "entry_values": values,
        }})  # fmt: skip

    def record(self, company: Company, founder: Founder, update: CrmUpdate) -> None:
        """Find-then-create is serialized in this process (one client per process, see
        factory.build_crm). Across processes it is not: the worker writes sends and the web
        service writes webhook replies, which arrive after the send created the records."""
        with self._lock:
            cid = self._company(company)
            pid = self._person(founder, cid)
            self._entry(pid, update)
        log.info("crm_recorded", extra={"status": update.status})
