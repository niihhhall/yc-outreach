"""Pure helpers: stage order, idempotency keys, identifier normalization and hashing."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final
from urllib.parse import urlsplit

from outreach.domain.enums import RecordKind, Stage

STAGE_ORDER: Final[tuple[Stage, ...]] = tuple(Stage)

# Which record carries each stage. triage (P2) lives on events and is not tracked here.
STAGE_KIND: Final[Mapping[Stage, RecordKind]] = MappingProxyType(
    {
        Stage.INTAKE: RecordKind.COMPANY,
        Stage.RESEARCH: RecordKind.COMPANY,
        Stage.BRIEF: RecordKind.COMPANY,
        Stage.PLAN: RecordKind.COMPANY,
        Stage.EMAIL_FIND: RecordKind.FOUNDER,
        Stage.VERIFY: RecordKind.FOUNDER,
        Stage.DRAFT: RecordKind.FOUNDER,
        Stage.GATE: RecordKind.FOUNDER,
        Stage.SEND: RecordKind.FOUNDER,
    }
)

_YC_SLUG = re.compile(r"^[a-z0-9-]+$")
_X_HANDLE = re.compile(r"^[a-z0-9_]{1,15}$")


def check_stage_kind(kind: RecordKind, stage: Stage) -> None:
    """Raise ValueError when `stage` is not tracked on records of `kind`."""
    expected = STAGE_KIND.get(stage)
    if expected is None:
        raise ValueError(f"stage {stage} is not tracked on records in Phase 1")
    if expected is not kind:
        raise ValueError(f"stage {stage} belongs to {expected}, not {kind}")


def stage_index(stage: Stage) -> int:
    return STAGE_ORDER.index(stage)


def is_done(current: Stage | None, target: Stage) -> bool:
    """True when a record whose last finished stage is `current` has already passed `target`."""
    if current is None:
        return False
    return stage_index(current) >= stage_index(target)


def idempotency_key(record_id: str, stage: Stage) -> str:
    return f"{record_id}:{stage.value}"


def normalize_email(value: str) -> str:
    return value.strip().lower()


def normalize_linkedin(url: str) -> str:
    """Return `linkedin.com/in/<slug>`; ValueError unless it is a profile URL."""
    raw = url.strip().lower()
    if "://" not in raw:
        raw = "https://" + raw
    parts = urlsplit(raw)
    host = parts.netloc.removeprefix("www.")
    if host != "linkedin.com" and not host.endswith(".linkedin.com"):
        raise ValueError("not a linkedin URL")
    segments = [s for s in parts.path.split("/") if s]
    if len(segments) < 2 or segments[0] != "in":
        raise ValueError("not a linkedin /in/ profile URL")
    return f"linkedin.com/in/{segments[1]}"


def normalize_x(handle: str) -> str:
    """Return a lowercase X handle without `@` or URL prefix; ValueError if invalid."""
    raw = handle.strip().lower()
    for prefix in ("https://", "http://"):
        raw = raw.removeprefix(prefix)
    raw = raw.removeprefix("www.")
    for prefix in ("x.com/", "twitter.com/"):
        raw = raw.removeprefix(prefix)
    raw = raw.removeprefix("@").split("/")[0].split("?")[0]
    if not _X_HANDLE.match(raw):
        raise ValueError("not a valid X handle")
    return raw


def normalize_yc_url(url: str) -> str:
    """Return `https://www.ycombinator.com/companies/<slug>`; ValueError otherwise."""
    raw = url.strip()
    if "://" not in raw:
        raw = "https://" + raw
    parts = urlsplit(raw)
    host = parts.netloc.lower().removeprefix("www.")
    if host != "ycombinator.com":
        raise ValueError("not a ycombinator.com URL")
    segments = [s for s in parts.path.split("/") if s]
    if len(segments) != 2 or segments[0].lower() != "companies":
        raise ValueError("not a /companies/<slug> URL")
    slug = segments[1].lower()
    if not _YC_SLUG.match(slug):
        raise ValueError("invalid company slug")
    return f"https://www.ycombinator.com/companies/{slug}"


def identity_sha256(normalized: str) -> str:
    """Hex sha256 of an already-normalized identifier (pseudonymized, not anonymous)."""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
