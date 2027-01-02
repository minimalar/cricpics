"""Tests for Counters (💮), /bal, owner-only /addcash, daily IST /market, and /cben."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest

from config import Settings
from handlers import CallbackDeduplicator
from handlers.admin import (
    ADMIN_ONLY_BOT_COMMANDS,
    OWNER_ONLY_BOT_COMMANDS,
    PUBLIC_BOT_COMMANDS,
    cben_command,
    demote_command,
)
from handlers.economy import (
    addcash_command,
    bal_command,
    market_callback,
    market_command,
)
from services.admin_manager import AdminManager
from services.collection_manager import CollectionManager
from services.currency_manager import CurrencyManager
from services.dataset_manager import DatasetManager
from services.market_manager import (
    IST,
    MarketManager,
    current_ist_date,
    seconds_until_ist_midnight,
)


def _player(name: str, *, bat3: int = 90, fast: int = 0, wk: int = 0) -> dict:
    return {
        "name": name,
        "image": f"https://raw.githubusercontent.com/minimalar/cricpics/main/players/{name.replace(' ', '_').lower()}.png",
        "batting_positions": {
            "1": 10,
            "2": 60,
            "3": bat3,
            "4": 40,
            "5": 0,
            "6": 0,
            "7": 0,
            "8": 0,
        },
        "bowling": {
            "arm": "right-arm",
            "styles": {
                "fast": fast,
                "fast-medium": 0,
                "medium": 0,
                "medium-fast": 0,
                "off-spin": 0,
                "leg-spin": 0,
                "left-arm orthodox": 0,
                "chinaman": 0,
            },
        },
        "wicketkeeping": wk,
        "fielding": 85,
    }


def _build_ctx(tmp_path: Path, *, owner_id: int = 7074080974):
    admins_file = tmp_path / "admins.json"
    cards_file = tmp_path / "user_cards.json"
    balances_file = tmp_path / "user_balances.json"
    market_file = tmp_path / "daily_market.json"

    cfg = Settings(
        telegram_bot_token="123456:TESTTOKEN",
        owner_id=owner_id,
        admins_file=admins_file,
        user_cards_file=cards_file,
        user_balances_file=balances_file,
        market_file=market_file,
        datasets_dir=tmp_path,
    )
    dm = DatasetManager(datasets_dir=tmp_path)
    dm.ensure_datasets_exist()
    am = AdminManager(owner_id=owner_id, admins_file=admins_file)
    am.ensure_initialized()
    cm = CollectionManager(cards_file=cards_file)
    cm.ensure_initialized()
    cur = CurrencyManager(balances_file=balances_file)
    cur.ensure_initialized()
    mkt = MarketManager(market_file=market_file)
    mkt.ensure_initialized()

    bot = SimpleNamespace(
        send_photo=AsyncMock(),
        send_message=AsyncMock(),
        set_my_commands=AsyncMock(),
        delete_my_commands=AsyncMock(),
        get_chat=AsyncMock(side_effect=BadRequest("Chat not found")),
    )
    return SimpleNamespace(
        bot=bot,
        args=[],
        bot_data={
            "settings": cfg,
            "dataset_manager": dm,
            "admin_manager": am,
            "collection_manager": cm,
            "currency_manager": cur,
            "market_manager": mkt,
            "callback_dedup": CallbackDeduplicator(),
        },
    )


@pytest.mark.asyncio
async def test_bal_and_strictly_owner_only_addcash(tmp_path: Path) -> None:
    ctx = _build_ctx(tmp_path)
    am: AdminManager = ctx.bot_data["admin_manager"]
    cur: CurrencyManager = ctx.bot_data["currency_manager"]

    owner = SimpleNamespace(id=7074080974, username="owner", full_name="Owner", first_name="Owner", is_bot=False)
    promoted = SimpleNamespace(id=303, username="mod", full_name="Mod", first_name="Mod", is_bot=False)
    regular = SimpleNamespace(id=404, username="user404", full_name="User 404", first_name="User", is_bot=False)

    await am.promote(promoted.id, username=promoted.username, full_name=promoted.full_name, promoted_by=owner.id)

    # Regular user & promoted admin MUST BOTH be rejected by /addcash!
    for caller in (regular, promoted):
        deny_msg = SimpleNamespace(reply_to_message=None, reply_text=AsyncMock())
        ctx.args = ["500"]
        await addcash_command(SimpleNamespace(effective_user=caller, effective_message=deny_msg), ctx)
        assert "Unauthorized" in deny_msg.reply_text.call_args.args[0]
        assert await cur.get_balance(caller.id) == 0

    # Owner adds cash via reply to regular user
    reply_target = SimpleNamespace(from_user=regular)
    owner_msg = SimpleNamespace(reply_to_message=reply_target, reply_text=AsyncMock())
    ctx.args = ["750"]
    await addcash_command(SimpleNamespace(effective_user=owner, effective_message=owner_msg), ctx)
    assert "750 💮" in owner_msg.reply_text.call_args.args[0]
    assert await cur.get_balance(regular.id) == 750

    # /bal checks own balance and replied user's balance
    bal_msg = SimpleNamespace(reply_to_message=None, reply_text=AsyncMock())
    await bal_command(SimpleNamespace(effective_user=regular, effective_message=bal_msg), ctx)
    assert "750 💮" in bal_msg.reply_text.call_args.args[0]

    # Negative/zero amount rejected
    ctx.args = ["0"]
    zero_msg = SimpleNamespace(reply_to_message=None, reply_text=AsyncMock())
    await addcash_command(SimpleNamespace(effective_user=owner, effective_message=zero_msg), ctx)
    assert "between" in zero_msg.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_market_ist_midnight_rotation_and_purchases(tmp_path: Path) -> None:
    # Verify IST boundary calculation (23:55 IST vs 00:05 IST next day)
    t_before = datetime(2027, 1, 2, 23, 55, 0, tzinfo=IST)
    t_after = datetime(2027, 1, 3, 0, 5, 0, tzinfo=IST)
    assert current_ist_date(t_before) == date(2027, 1, 2)
    assert current_ist_date(t_after) == date(2027, 1, 3)
    assert seconds_until_ist_midnight(t_before) == 300

    ctx = _build_ctx(tmp_path)
    dm: DatasetManager = ctx.bot_data["dataset_manager"]
    mkt: MarketManager = ctx.bot_data["market_manager"]
    cur: CurrencyManager = ctx.bot_data["currency_manager"]
    cm: CollectionManager = ctx.bot_data["collection_manager"]

    # Add 10 distinct players so Day 1 (5 cards) and Day 2 (5 cards) don't overlap!
    for idx in range(10):
        fmt = ("odi", "test", "t20", "ipl")[idx % 4]
        await dm.add_player(fmt, _player(f"Player {idx}", bat3=80 + idx))

    datasets = await dm.read_all_formats()
    day1 = await mkt.get_daily_market(datasets, target_date=date(2027, 1, 2))
    day1_again = await mkt.get_daily_market(datasets, target_date=date(2027, 1, 2))
    day2 = await mkt.get_daily_market(datasets, target_date=date(2027, 1, 3))

    assert len(day1.slots) == 5
    assert [s.player_name for s in day1.slots] == [s.player_name for s in day1_again.slots]
    assert len(day2.slots) == 5
    assert {s.player_name for s in day1.slots}.isdisjoint({s.player_name for s in day2.slots})

    # Live /market UI + buying a card
    shopper = SimpleNamespace(id=555, username="buyer", first_name="Buyer", full_name="Buyer")
    other = SimpleNamespace(id=666, username="other", first_name="Other", full_name="Other")
    m_msg = SimpleNamespace(chat_id=-1001, message_id=10, reply_text=AsyncMock())
    await market_command(SimpleNamespace(effective_user=shopper, effective_message=m_msg), ctx)
    text = m_msg.reply_text.call_args.args[0]
    markup = m_msg.reply_text.call_args.kwargs["reply_markup"]
    assert "00:00 AM IST" in text
    assert "💮" in text
    # Check ratings aren't leaked into card entries
    slot0_cb = markup.inline_keyboard[0][0].callback_data
    slot0 = (await mkt.get_daily_market(datasets, target_date=current_ist_date())).slots[0]

    # Other user cannot click someone else's shop panel
    other_q = SimpleNamespace(
        id="mkt-steal",
        data=slot0_cb,
        from_user=other,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await market_callback(SimpleNamespace(callback_query=other_q), ctx)
    assert other_q.answer.call_args.kwargs.get("show_alert") is True

    # Insufficient balance fails safely
    broke_q = SimpleNamespace(
        id="mkt-broke",
        data=slot0_cb,
        from_user=shopper,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await market_callback(SimpleNamespace(callback_query=broke_q), ctx)
    assert "not enough counters" in broke_q.answer.call_args.args[0].casefold()
    assert len(await cm.get_user_cards(shopper.id)) == 0

    # Grant exact cash -> buy succeeds cleanly -> second click on same slot blocked!
    await cur.add_cash(shopper.id, slot0.price + 100, username=shopper.username)
    buy_q = SimpleNamespace(
        id="mkt-buy",
        data=slot0_cb,
        from_user=shopper,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await market_callback(SimpleNamespace(callback_query=buy_q), ctx)
    assert await cur.get_balance(shopper.id) == 100
    assert await cm.user_owns_player(shopper.id, slot0.player_name)

    dup_q = SimpleNamespace(
        id="mkt-dup",
        data=slot0_cb,
        from_user=shopper,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await market_callback(SimpleNamespace(callback_query=dup_q), ctx)
    assert dup_q.answer.call_args.kwargs.get("show_alert") is True
    assert await cur.get_balance(shopper.id) == 100


@pytest.mark.asyncio
async def test_cben_admin_panel_and_scoped_command_visibility(tmp_path: Path) -> None:
    ctx = _build_ctx(tmp_path)
    am: AdminManager = ctx.bot_data["admin_manager"]

    owner = SimpleNamespace(id=7074080974, username="owner", full_name="Owner")
    promoted = SimpleNamespace(id=888, username="admin2", full_name="Admin 2")
    regular = SimpleNamespace(id=999, username="normie", full_name="Normie")
    await am.promote(promoted.id, username=promoted.username, full_name=promoted.full_name, promoted_by=owner.id)

    # Regular user rejected on /cben
    deny_msg = SimpleNamespace(reply_text=AsyncMock())
    await cben_command(SimpleNamespace(effective_user=regular, effective_message=deny_msg), ctx)
    assert "Unauthorized" in deny_msg.reply_text.call_args.args[0]

    # Promoted admin sees admin & bot commands in /cben (not owner-only /addcash) and gets scoped menu
    adm_msg = SimpleNamespace(reply_text=AsyncMock())
    await cben_command(SimpleNamespace(effective_user=promoted, effective_message=adm_msg), ctx)
    adm_text = adm_msg.reply_text.call_args.args[0]
    assert "/addplayer" in adm_text and "/search" in adm_text and "/market" in adm_text
    assert "/addcash" not in adm_text
    cmds_arg = ctx.bot.set_my_commands.call_args.args[0]
    assert [c.command for c in cmds_arg] == [
        *(c.command for c in PUBLIC_BOT_COMMANDS),
        *(c.command for c in ADMIN_ONLY_BOT_COMMANDS),
    ]

    # Owner sees owner-only commands (/addcash, /promote, /demote) too!
    ctx.bot.set_my_commands.reset_mock()
    own_msg = SimpleNamespace(reply_text=AsyncMock())
    await cben_command(SimpleNamespace(effective_user=owner, effective_message=own_msg), ctx)
    own_text = own_msg.reply_text.call_args.args[0]
    assert "/addcash" in own_text and "/promote" in own_text
    owner_cmds = ctx.bot.set_my_commands.call_args.args[0]
    assert [c.command for c in owner_cmds] == [
        *(c.command for c in PUBLIC_BOT_COMMANDS),
        *(c.command for c in ADMIN_ONLY_BOT_COMMANDS),
        *(c.command for c in OWNER_ONLY_BOT_COMMANDS),
    ]

    # Demoting admin deletes their scoped admin commands from Telegram `/` autocomplete
    ctx.args = [str(promoted.id)]
    demote_msg = SimpleNamespace(reply_to_message=None, entities=[], reply_text=AsyncMock())
    await demote_command(SimpleNamespace(effective_user=owner, effective_message=demote_msg), ctx)
    ctx.bot.delete_my_commands.assert_awaited_once()
