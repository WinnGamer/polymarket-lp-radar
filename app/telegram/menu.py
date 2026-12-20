"""Owner workspace and command handlers."""

from __future__ import annotations

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    ContextTypes,
)

from .. import db
from .access import _gate, _is_paid_owner
from .common import _send_or_edit
from .farming import farm_callback
from .filters import (
    _show_alerts,
    _show_categories,
    _show_filters,
    _show_presets,
    _show_terms,
    filter_callback,
)
from .main_screen import _main_menu_kb, _show_main
from .messages import HELP_TEXT, _main_text
from .scanner import _scan_into


def _help_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔍 Scan now", callback_data="act:scan"),
                InlineKeyboardButton("⚡ Presets", callback_data="menu:presets"),
            ],
            [
                InlineKeyboardButton("🎛 Filters", callback_data="menu:filters"),
                InlineKeyboardButton("🏠 Menu", callback_data="menu:main"),
            ],
        ]
    )


async def _show_help(update: Update) -> None:
    # One message, edited in place from the panel — so leaving Help doesn't
    # strand a second page (HELP is kept trimmed under Telegram's 4096 cap).
    await _send_or_edit(update, HELP_TEXT, _help_kb())


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _gate(update):
        return
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    f = await db.get_filters(chat_id)
    await update.effective_message.reply_text(
        _main_text(paid_owner=_is_paid_owner(chat_id)),
        reply_markup=_main_menu_kb(f, paid_owner=_is_paid_owner(chat_id)),
        parse_mode=ParseMode.HTML,
    )


async def _help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _gate(update):
        return
    await db.upsert_user(update.effective_chat.id)
    await _show_help(update)


async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _gate(update):
        return
    q = update.callback_query
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    data = q.data or ""

    if data == "noop":
        await q.answer()
        return

    # Phase 2 status notifications are ephemeral.  They are sent only to the
    # configured owner, who may dismiss them without affecting farm state.
    if data == "phase2:del":
        await q.answer("Dismissed")
        if _is_paid_owner(chat_id):
            try:
                await q.message.delete()
            except BadRequest:
                pass
        return
    if data == "menu:paid" or data.startswith("paid:"):
        await farm_callback(update, ctx)
        return
    if data.startswith(("t:", "c:", "f:", "p:", "act:toggle")):
        await filter_callback(update, ctx)
        return
    if data == "menu:main":
        await q.answer()
        await _show_main(update, await db.get_filters(chat_id))
        return
    if data == "menu:filters":
        await q.answer()
        await _show_filters(update, await db.get_filters(chat_id))
        return
    if data == "menu:presets":
        await q.answer()
        await _show_presets(update)
        return
    if data == "menu:alerts":
        await q.answer()
        await _show_alerts(update, await db.get_filters(chat_id))
        return
    if data == "menu:cat":
        await q.answer()
        await _show_categories(update, await db.get_filters(chat_id))
        return
    if data == "menu:term":
        await q.answer()
        await _show_terms(update, await db.get_filters(chat_id))
        return

    if data == "menu:help":
        await q.answer()
        await _show_help(update)
        return

    # Dismiss button on the alert board: delete it and forget its id so the next
    # tick posts a fresh board instead of trying to edit a deleted message.
    if data == "board:del":
        await q.answer("Dismissed")
        try:
            await q.message.delete()
        except BadRequest:
            pass
        _, last_ts, last_sig = await db.get_alert_state(chat_id)
        await db.set_alert_state(chat_id, None, last_ts, last_sig)
        return

    if data in {"act:scan", "act:rescan"}:
        refresh = data == "act:rescan"
        await q.answer("Refreshing…" if refresh else "Scanning…")
        try:
            await q.edit_message_text(
                "⏳ Refreshing the top…" if refresh else "⏳ Scanning the LP sector…"
            )
        except BadRequest:
            pass
        await _scan_into(ctx, chat_id, q.message)
        return

    await q.answer()
