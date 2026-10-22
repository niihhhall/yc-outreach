"""Pick the offer / proof / gift for one founder. Pure.

First found wins, per piece:
  offer, proof: founder field > role playbook > settings.copy (global default) > none
  gift:         founder field > company field > settings.copy (global default) > none
Placeholder or blank values count as missing. Never invents a value.
"""

from __future__ import annotations

from dataclasses import dataclass

from outreach.config import CopyConfig, PlaybookConfig
from outreach.domain.models import Company, Founder
from outreach.domain.pitch import role_group


@dataclass(frozen=True)
class ResolvedCopy:
    offer: str | None
    proof: str | None
    gift_url: str | None
    role: str
    source: str  # e.g. "offer:role:ceo proof:none gift:company"

    @property
    def numbers_text(self) -> str:
        """Text whose numbers the gate accepts for this founder only."""
        return " ".join(v for v in (self.offer, self.proof) if v)


def _value(raw: str | None) -> str | None:
    text = (raw or "").strip()
    return text if text and "{{" not in text else None


def resolve_copy(
    founder: Founder, company: Company, playbook: PlaybookConfig, defaults: CopyConfig
) -> ResolvedCopy:
    role = role_group(founder.title)
    play = playbook.for_role(role)
    picks: dict[str, tuple[str | None, str]] = {}
    for piece, options in (
        ("offer", [(founder.offer, "founder"), (play.offer, f"role:{role}"),
                   (defaults.offer, "default")]),
        ("proof", [(founder.proof, "founder"), (play.proof, f"role:{role}"),
                   (defaults.proof, "default")]),
        ("gift", [(founder.gift_url, "founder"), (company.gift_url, "company"),
                  (defaults.gift_url, "default")]),
    ):  # fmt: skip
        found = next(((v, src) for raw, src in options if (v := _value(raw))), (None, "none"))
        picks[piece] = found
    source = " ".join(f"{piece}:{src}" for piece, (_, src) in picks.items())
    return ResolvedCopy(
        offer=picks["offer"][0], proof=picks["proof"][0], gift_url=picks["gift"][0],
        role=role, source=source,
    )  # fmt: skip
