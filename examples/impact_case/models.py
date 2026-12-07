"""Domain objects used by the demo service."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class User:
    id: int
    name: str | None = None
    email: str | None = None

    def is_active(self) -> bool:
        return self.email is not None


@dataclass
class Invoice:
    id: int
    user_id: int
    cents: int

    @property
    def total(self) -> float:
        return self.cents / 100
