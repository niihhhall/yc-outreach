"""Public YC data shapes: directory entries (yc-oss) and company-page profiles (YC website)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class _Loose(BaseModel):
    # Vendor data: ignore fields we don't use so upstream additions don't break parsing.
    model_config = ConfigDict(extra="ignore", frozen=True)


class YCDirectoryEntry(_Loose):
    """One company from yc-oss (https://github.com/yc-oss/api). Company-level data only."""

    slug: str
    name: str
    yc_url: str  # canonical https://www.ycombinator.com/companies/<slug>
    website: str | None = None
    batch: str | None = None  # e.g. "Winter 2027"
    one_liner: str | None = None
    long_description: str | None = None
    team_size: int | None = None
    industry: str | None = None
    subindustry: str | None = None
    tags: tuple[str, ...] = ()
    stage: str | None = None  # YC's company stage, e.g. "Early" (not our pipeline Stage)
    status: str | None = None  # Active | Inactive | Acquired | Public
    is_hiring: bool = False
    source_url: str | None = None  # yc-oss per-company API URL (for fact citations)


class YCFounder(_Loose):
    full_name: str = Field(min_length=1)
    title: str | None = None  # as written on the YC page, e.g. "Founder/COO"
    linkedin_url: str | None = None
    x_handle: str | None = None  # normalized, no @
    is_active: bool = True


class YCProfile(_Loose):
    """What the public YC company page shows."""

    slug: str
    name: str
    yc_url: str
    website: str | None = None
    batch: str | None = None
    one_liner: str | None = None
    long_description: str | None = None
    team_size: int | None = None
    year_founded: int | None = None
    status: str | None = None
    tags: tuple[str, ...] = ()
    founders: tuple[YCFounder, ...] = ()

    @property
    def active_founders(self) -> tuple[YCFounder, ...]:
        return tuple(f for f in self.founders if f.is_active)
