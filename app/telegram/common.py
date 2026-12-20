"""Shared screen rendering."""

from __future__ import annotations

from telegram import (
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest


async def _send_or_edit(update: Update, text: str, kb: InlineKeyboardMarkup) -> None:
    if update.callback_query is not None:
        try:
            await update.callback_query.edit_message_text(
                text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except BadRequest as e:
            if "not modified" not in str(e).lower():
                raise
    else:
        await update.effective_message.reply_text(
            text,
            reply_markup=kb,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
