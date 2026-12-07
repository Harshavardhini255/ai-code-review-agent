"""Notification formatting for the demo service."""

from __future__ import annotations

import textwrap

from models import User

MAX_LINE = 78


def welcome(user: User) -> str:
    body = f"Welcome aboard, user {user.id}."
    if user.email:
        body += f" We will write to {user.email}."
    return textwrap.fill(body, width=MAX_LINE)


def invoice_sent(user: User, invoice_id: int, total: float) -> str:
    lines = [
        f"Hello user {user.id},",
        f"Invoice {invoice_id} for {total:.2f} is ready.",
        "Reply to this message if anything looks wrong.",
    ]
    return "\n".join(lines)
