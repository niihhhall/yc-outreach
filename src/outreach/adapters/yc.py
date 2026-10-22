"""Adapters for public YC data. Actions depend on these, never on the HTTP clients."""

from __future__ import annotations

from typing import Protocol

from outreach.domain.yc import YCDirectoryEntry, YCProfile


class CompanyDirectory(Protocol):
    """Company-level lookup (P1: yc-oss daily snapshot)."""

    def get(self, slug: str) -> YCDirectoryEntry | None: ...
    def find_by_name(self, name: str) -> list[YCDirectoryEntry]: ...  # case-insensitive exact


class CompanyPageReader(Protocol):
    """Reads the public YC company page (founders live only here)."""

    def read(self, yc_url: str) -> YCProfile | None: ...  # None if the page does not exist
