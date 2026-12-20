"""Owner identity checks and farm availability."""

from __future__ import annotations

from telegram import (
    Update,
)

from .. import config


def _is_paid_owner(chat_id: int) -> bool:
    return bool(
        config.PHASE2_BOT_ENABLED and config.ADMIN_CHAT_ID and chat_id == config.ADMIN_CHAT_ID
    )


def is_owner(update: Update) -> bool:
    """Require a private chat with the configured owner, including callbacks."""
    chat = update.effective_chat
    user = update.effective_user
    return bool(
        config.ADMIN_CHAT_ID > 0
        and chat
        and user
        and chat.type == "private"
        and chat.id == user.id == config.ADMIN_CHAT_ID
    )


async def _gate(update: Update) -> bool:
    if is_owner(update):
        return True
    if update.callback_query:
        await update.callback_query.answer("Private bot.", show_alert=True)
    return False
