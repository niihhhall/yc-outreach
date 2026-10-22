"""Mailer, DNS and Notifier Protocols used by the send stage."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class SentMessage:
    message_id: str
    thread_id: str | None = None


class Mailer(Protocol):
    def send(
        self,
        *,
        to: str,
        subject: str,
        text: str,
        headers: Mapping[str, str],
        labels: list[str],
    ) -> SentMessage: ...

    @property
    def sender_address(self) -> str: ...


class DnsResolver(Protocol):
    def txt(self, name: str) -> list[str]: ...


class Notifier(Protocol):
    def post(self, text: str) -> None: ...
