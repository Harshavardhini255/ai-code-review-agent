"""Weekly report assembly for the demo service."""

from __future__ import annotations

from billing import summarize
from models import Invoice


def weekly_report(invoices: list[Invoice], week: int) -> str:
    if week < 1 or week > 53:
        raise ValueError("week must be between 1 and 53")
    return f"Week {week}: {summarize(invoices)}"


def largest(invoices: list[Invoice]) -> Invoice | None:
    if not invoices:
        return None
    return max(invoices, key=lambda invoice: invoice.cents)
