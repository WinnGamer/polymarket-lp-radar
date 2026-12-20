"""Main menu navigation."""

from __future__ import annotations

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)

from .access import _is_paid_owner
from .common import _send_or_edit
from .messages import _main_text


def _main_menu_kb(f, *, paid_owner: bool = False) -> InlineKeyboardMarkup:
    alerts = f"{'🔔' if f.enabled else '🔕'} Alerts: {'ON' if f.enabled else 'OFF'}"
    rows = [
        [InlineKeyboardButton("🔍 Scan now", callback_data="act:scan")],
        [
            InlineKeyboardButton("🎛 Filters", callback_data="menu:filters"),
            InlineKeyboardButton("⚡ Presets", callback_data="menu:presets"),
        ],
        [InlineKeyboardButton(alerts, callback_data="menu:alerts")],
        [InlineKeyboardButton("❓ Help", callback_data="menu:help")],
    ]
    if paid_owner:
        rows.insert(-1, [InlineKeyboardButton("⚙️ Auto-farm", callback_data="menu:paid")])
    return InlineKeyboardMarkup(rows)


async def _show_main(update: Update, f) -> None:
    chat_id = update.effective_chat.id
    paid_owner = _is_paid_owner(chat_id)
    await _send_or_edit(
        update, _main_text(paid_owner=paid_owner), _main_menu_kb(f, paid_owner=paid_owner)
    )
