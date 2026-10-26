"""Best-effort CRM writes (MARKEYE-85): a CRM failure is logged and never stops a send or a
reply. The CRM is a view only; nothing here reads from it."""

from __future__ import annotations

import logging

from outreach.adapters.crm import CRM
from outreach.adapters.store import Store
from outreach.domain.crm import CrmUpdate
from outreach.domain.models import Founder

log = logging.getLogger(__name__)


def sync_crm(crm: CRM | None, store: Store, founder: Founder, update: CrmUpdate) -> None:
    if crm is None or founder.id is None:
        return
    try:
        crm.record(store.get_company(founder.company_id), founder, update)
    except Exception as exc:  # the pipeline already did its work; the view can lag
        log.warning("crm_write_failed", extra={"founder_id": founder.id,
                                               "error": type(exc).__name__})  # fmt: skip
