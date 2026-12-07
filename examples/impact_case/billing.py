"""Billing rules for the demo service."""

from __future__ import annotations

from models import Invoice, User

TAX_RATE = 0.2


def amount_due(invoice: Invoice, user: User) -> float:
    total = invoice.total
    if not user.is_active():
        total += 5.0
    return round(total * (1 + TAX_RATE), 2)


def refund(invoice: Invoice, reason: str) -> dict:
    if not reason.strip():
        raise ValueError("refund reason is required")
    return {"invoice": invoice.id, "cents": invoice.cents, "reason": reason}


def summarize(invoices: list[Invoice]) -> str:
    cents = sum(invoice.cents for invoice in invoices)
    return f"{len(invoices)} invoices, {cents / 100:.2f} total"
