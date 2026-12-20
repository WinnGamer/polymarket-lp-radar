"""Only the owner's private Telegram chat can drive the bot or receive alerts."""

import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import config, db
from app.bot import build_application
from app.telegram import alerts, farming, menu
from app.telegram.access import is_owner
from app.telegram.filters import cmd_filters, cmd_presets
from app.telegram.scanner import cmd_scan


@pytest.fixture(autouse=True)
def owner_config(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", 42)
    monkeypatch.setattr(config, "PHASE2_BOT_ENABLED", True)
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "test.db"))


def update(chat=42, user=42, kind="private", data=None):
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat, type=kind),
        effective_user=SimpleNamespace(id=user),
        effective_message=AsyncMock(),
        callback_query=SimpleNamespace(data=data, answer=AsyncMock()) if data else None,
    )


@pytest.mark.parametrize("admin", [0, -42])
def test_no_owner_fails_before_application_setup(monkeypatch, admin):
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", admin)
    assert not is_owner(update(admin, admin))
    with pytest.raises(ValueError, match="ADMIN_CHAT_ID"):
        build_application()


@pytest.mark.parametrize(
    "command",
    [
        menu.cmd_start,
        menu._help_cmd,
        cmd_filters,
        cmd_presets,
        cmd_scan,
        alerts.cmd_pause,
        alerts.cmd_resume,
        farming.cmd_paid,
    ],
)
async def test_other_private_user_cannot_use_commands(command, monkeypatch):
    upsert = AsyncMock()
    monkeypatch.setattr(db, "upsert_user", upsert)
    other = update(73, 73)
    await command(other, SimpleNamespace(args=["OLD_CODE"]))
    other.effective_message.reply_text.assert_not_awaited()
    upsert.assert_not_awaited()


@pytest.mark.parametrize(
    "chat,user,kind",
    [
        (42, 42, "group"),
        (42, 73, "private"),
        (73, 42, "private"),
        (73, 73, "private"),
    ],
)
async def test_stale_callback_rejected_before_accessing_state(chat, user, kind):
    other = update(chat, user, kind, "paid:farm:yes:1234")
    await menu.on_callback(other, None)
    other.callback_query.answer.assert_awaited_once()


async def test_owner_start_preserves_existing_filters_and_ignores_invite():
    await db.init()
    await db.upsert_user(42)
    await db.set_filter(42, "min_rating", 66)
    owner = update()
    await menu.cmd_start(owner, SimpleNamespace(args=["IGNORED"]))
    owner.effective_message.reply_text.assert_awaited_once()
    assert (await db.get_filters(42)).min_rating == 66


async def test_retired_signer_controls_only_show_expiry(monkeypatch):
    await db.init()
    owner = update(data="paid:authorize:yes")
    ctx = SimpleNamespace(application=SimpleNamespace(bot_data={}))
    monkeypatch.setattr(farming, "_show_paid", AsyncMock())
    await menu.on_callback(owner, ctx)
    owner.callback_query.answer.assert_awaited_once_with(
        "This Phase 2 control has expired", show_alert=True
    )
    assert not ctx.application.bot_data["phase2_farm_controller"].status().active


async def test_existing_invitee_cannot_receive_board_or_activate_bot(monkeypatch):
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.execute("CREATE TABLE invite_codes(code TEXT, used_by_chat_id INTEGER)")
        conn.execute("INSERT INTO invite_codes VALUES ('OLD_CODE', 73)")
    await db.init()
    await db.upsert_user(73)
    assert await db.alerts_enabled(73)
    scan = AsyncMock()
    monkeypatch.setattr(alerts, "scan_rated", scan)
    ctx = SimpleNamespace(bot=AsyncMock(), args=["OLD_CODE"])
    other = update(73, 73)
    await menu.cmd_start(other, ctx)
    await alerts.alert_job(ctx)
    scan.assert_not_awaited()
    ctx.bot.send_message.assert_not_awaited()
    other.effective_message.reply_text.assert_not_awaited()
    with sqlite3.connect(config.DB_PATH) as conn:
        assert conn.execute("SELECT * FROM invite_codes").fetchall() == [("OLD_CODE", 73)]


async def test_application_wires_private_commands_without_admin_or_network(monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "123456:offline-test")
    application = build_application()
    try:
        commands = {
            cmd for handler in application.handlers[0] for cmd in getattr(handler, "commands", ())
        }
        assert commands == {
            "start",
            "menu",
            "filters",
            "presets",
            "pause",
            "resume",
            "scan",
            "paid",
            "help",
        }
    finally:
        await application.bot_data["pm"].aclose()


async def test_disabled_farming_cannot_run_stale_button(monkeypatch):
    await db.init()
    monkeypatch.setattr(config, "PHASE2_BOT_ENABLED", False)
    ctx = SimpleNamespace(application=SimpleNamespace(bot_data={}))
    owner = update(data="paid:farm:yes:1234")
    await menu.on_callback(owner, ctx)
    owner.callback_query.answer.assert_awaited_once()
    assert not ctx.application.bot_data
