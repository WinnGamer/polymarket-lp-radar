"""Farm status and confirmation buttons."""

from __future__ import annotations

import html

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)


def _owner_panel_text(status) -> str:
    """Stable Phase 2 status body used for a direct panel refresh."""
    market = html.escape(status.question) if status.question else "not selected"
    return (
        "<b>Phase 2 · owner farm</b>\n\n"
        f"State: <b>{html.escape(status.state)}</b>\n"
        f"Market: <b>{market}</b>\n"
        f"Rating: <b>{status.rating:g}</b> · expected "
        f"<b>${status.expected_daily:g}/day</b>\n"
        f"Reason: <b>{html.escape(status.reason or 'ready')}</b>\n\n"
        "The farm has stopped when State is PAUSED or ERROR. Check the final "
        "message for any remaining filled position or break-even exit result."
    )


def _paid_kb(status=None, *, confirm: str = "", nonce: str = "") -> InlineKeyboardMarkup:
    """Current owner-farm controls (supersedes the blocked session UI)."""
    if confirm == "farm":
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✅ Start farming", callback_data=f"paid:farm:yes:{nonce}"
                    ),
                    InlineKeyboardButton("Cancel", callback_data="menu:paid"),
                ]
            ]
        )
    if confirm == "stop":
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🛑 Stop and cancel", callback_data="paid:stop:yes"),
                    InlineKeyboardButton("Continue farming", callback_data="menu:paid"),
                ]
            ]
        )
    active = bool(status is not None and getattr(status, "active", False))
    rows = [
        [
            InlineKeyboardButton(
                "🛑 Stop farming" if active else "🔎 Find a market to farm",
                callback_data="paid:stop" if active else "act:scan",
            )
        ]
    ]
    rows.append(
        [
            InlineKeyboardButton("🔄 Refresh", callback_data="menu:paid"),
            InlineKeyboardButton("📊 Farm stats", callback_data="paid:stats"),
        ]
    )
    rows.append([InlineKeyboardButton("🏠 Menu", callback_data="menu:main")])
    return InlineKeyboardMarkup(rows)
