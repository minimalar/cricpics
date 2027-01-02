"""Tests for card ownership, /mycards, /flex gating, group spawns, /win, /givecard, and /testspawn."""

from __future__ import annotations

import json
import random
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.constants import ChatType

from config import Settings
from handlers import CallbackDeduplicator
from handlers.collection import (
    givecard_command,
    mycards_command,
    mycards_filter_callback,
)
from handlers.flex import flex_command, flex_format_callback
from handlers.spawn import (
    group_message_tracker,
    spawn_option_callback,
    testspawn_command as cmd_testspawn,
    win_command,
)
from services.admin_manager import AdminManager
from services.collection_manager import CollectionManager
from services.dataset_manager import DatasetManager
from services.spawn_manager import SpawnManager


def _player(name: str, image: str = "https://raw.githubusercontent.com/minimalar/cricpics/main/players/p.png") -> dict:
    return {
        "name": name,
        "image": image,
        "batting_positions": {
            "1": 10,
            "2": 75,
            "3": 95,
            "4": 80,
            "5": 30,
            "6": 0,
            "7": 0,
            "8": 0,
        },
        "bowling": {
            "arm": "right-arm",
            "styles": {
                "fast": 0,
                "fast-medium": 0,
                "medium": 0,
                "medium-fast": 0,
                "off-spin": 0,
                "leg-spin": 0,
                "left-arm orthodox": 0,
                "chinaman": 0,
            },
        },
        "wicketkeeping": 0,
        "fielding": 90,
    }


def _build_ctx(tmp_path: Path, *, user_threshold: int = 30, gc_threshold: int = 100):
    admins_file = tmp_path / "admins.json"
    cards_file = tmp_path / "user_cards.json"
    cfg = Settings(
        telegram_bot_token="123456:TESTTOKEN",
        owner_id=7074080974,
        admins_file=admins_file,
        user_cards_file=cards_file,
        datasets_dir=tmp_path,
        user_spawn_threshold=user_threshold,
        gc_spawn_threshold=gc_threshold,
    )
    dm = DatasetManager(datasets_dir=tmp_path)
    dm.ensure_datasets_exist()
    am = AdminManager(owner_id=7074080974, admins_file=admins_file)
    am.ensure_initialized()
    cm = CollectionManager(cards_file=cards_file)
    cm.ensure_initialized()
    sm = SpawnManager(user_threshold=user_threshold, gc_threshold=gc_threshold)

    bot = SimpleNamespace(
        send_photo=AsyncMock(),
        send_message=AsyncMock(),
    )
    return SimpleNamespace(
        bot=bot,
        args=[],
        bot_data={
            "settings": cfg,
            "dataset_manager": dm,
            "admin_manager": am,
            "collection_manager": cm,
            "spawn_manager": sm,
            "callback_dedup": CallbackDeduplicator(),
        },
    )


@pytest.mark.asyncio
async def test_collection_manager_persistence_and_duplicates(tmp_path: Path) -> None:
    cards_file = tmp_path / "user_cards.json"
    cm = CollectionManager(cards_file=cards_file)
    cm.ensure_initialized()

    assert json.loads(cards_file.read_text(encoding="utf-8")) == {"users": {}}

    r1 = await cm.grant_card(10, "Virat Kohli", "odi", username="u10")
    assert r1.is_new and r1.count == 1
    r2 = await cm.grant_card(10, "Virat Kohli", "odi", username="u10")
    assert not r2.is_new and r2.count == 2
    await cm.grant_card(10, "Virat Kohli", "ipl")

    assert await cm.get_owned_formats_for_player(10, "virat kohli") == ["odi", "ipl"]
    assert await cm.get_owned_formats_for_player(99, "Virat Kohli") == []

    reloaded = CollectionManager(cards_file=cards_file)
    cards = await reloaded.get_user_cards(10)
    assert len(cards) == 2


@pytest.mark.asyncio
async def test_flex_enforces_per_format_ownership_and_mycards_works(tmp_path: Path) -> None:
    ctx = _build_ctx(tmp_path)
    dm: DatasetManager = ctx.bot_data["dataset_manager"]
    cm: CollectionManager = ctx.bot_data["collection_manager"]

    await dm.add_player("odi", _player("Virat Kohli"))
    await dm.add_player("test", _player("Virat Kohli"))
    await dm.add_player("ipl", _player("Virat Kohli"))

    owner_user = SimpleNamespace(id=7074080974, username="owner", full_name="Owner")
    other_user = SimpleNamespace(id=202, username="other", full_name="Other")

    # Even owner cannot /flex an unowned card!
    ctx.args = ["Virat", "Kohli"]
    denied_msg = SimpleNamespace(chat_id=1, message_id=1, reply_text=AsyncMock())
    await flex_command(
        SimpleNamespace(effective_message=denied_msg, effective_user=owner_user),
        ctx,
    )
    assert "don't own" in denied_msg.reply_text.call_args.args[0]
    ctx.bot.send_photo.assert_not_called()

    # Grant ONLY ODI to owner_user -> /flex Virat Kohli shows ODI directly (no TEST/IPL buttons)
    await cm.grant_card(owner_user.id, "Virat Kohli", "odi")
    one_msg = SimpleNamespace(chat_id=1, message_id=2, reply_text=AsyncMock())
    await flex_command(
        SimpleNamespace(effective_message=one_msg, effective_user=owner_user),
        ctx,
    )
    ctx.bot.send_photo.assert_awaited_once()
    assert "FORMAT:</b> ODI" in ctx.bot.send_photo.call_args.kwargs["caption"]

    # Grant IPL too -> /flex Virat Kohli shows [ODI] [IPL] only (not TEST)
    ctx.bot.send_photo.reset_mock()
    await cm.grant_card(owner_user.id, "Virat Kohli", "ipl")
    multi_msg = SimpleNamespace(chat_id=1, message_id=3, reply_text=AsyncMock())
    await flex_command(
        SimpleNamespace(effective_message=multi_msg, effective_user=owner_user),
        ctx,
    )
    markup = multi_msg.reply_text.call_args.kwargs["reply_markup"]
    labels = [b.text for r in markup.inline_keyboard for b in r]
    assert labels == ["ODI", "IPL"]

    # Another user who doesn't own Virat Kohli cannot click owner's /flex inline button
    odi_cb = markup.inline_keyboard[0][0].callback_data
    steal_query = SimpleNamespace(
        id="steal-1",
        data=odi_cb,
        from_user=other_user,
        message=SimpleNamespace(chat_id=1, message_id=30, reply_markup=markup),
        answer=AsyncMock(),
    )
    await flex_format_callback(SimpleNamespace(callback_query=steal_query), ctx)
    assert steal_query.answer.call_args.kwargs.get("show_alert") is True
    ctx.bot.send_photo.assert_not_called()

    # /mycards in DM includes WebApp button when webapp_url is set, and omits it in groups
    ctx.bot_data["settings"] = Settings(
        telegram_bot_token="123:TEST",
        owner_id=owner_user.id,
        webapp_url="https://cricpics.vercel.app/webapp",
        datasets_dir=tmp_path,
        user_cards_file=tmp_path / "user_cards.json",
    )
    ctx.args = []
    dm_msg = SimpleNamespace(chat_id=owner_user.id, message_id=40, reply_text=AsyncMock())
    await mycards_command(
        SimpleNamespace(
            effective_chat=SimpleNamespace(id=owner_user.id, type=ChatType.PRIVATE),
            effective_message=dm_msg,
            effective_user=owner_user,
        ),
        ctx,
    )
    dm_markup = dm_msg.reply_text.call_args.kwargs["reply_markup"]
    assert any(
        btn.web_app and btn.web_app.url == "https://cricpics.vercel.app/webapp"
        for row in dm_markup.inline_keyboard
        for btn in row
    )

    gc_msg = SimpleNamespace(chat_id=-1001, message_id=41, reply_text=AsyncMock())
    await mycards_command(
        SimpleNamespace(
            effective_chat=SimpleNamespace(id=-1001, type=ChatType.SUPERGROUP),
            effective_message=gc_msg,
            effective_user=owner_user,
        ),
        ctx,
    )
    gc_markup = gc_msg.reply_text.call_args.kwargs["reply_markup"]
    assert all(btn.web_app is None for row in gc_markup.inline_keyboard for btn in row)

    # /mycards displays owned card names & formats, and filter is locked to owner
    ctx.args = []
    my_msg = SimpleNamespace(chat_id=1, message_id=4, reply_text=AsyncMock())
    await mycards_command(
        SimpleNamespace(effective_message=my_msg, effective_user=owner_user),
        ctx,
    )
    my_text = my_msg.reply_text.call_args.args[0]
    assert "Virat Kohli" in my_text
    assert "ODI" in my_text and "IPL" in my_text
    my_markup = my_msg.reply_text.call_args.kwargs["reply_markup"]

    blocked_filter_q = SimpleNamespace(
        id="mf-0",
        data=f"myc:{owner_user.id}:ipl",
        from_user=other_user,
        message=SimpleNamespace(chat_id=1, message_id=4, reply_markup=my_markup),
        answer=AsyncMock(),
    )
    await mycards_filter_callback(SimpleNamespace(callback_query=blocked_filter_q), ctx)
    assert blocked_filter_q.answer.call_args.kwargs.get("show_alert") is True


@pytest.mark.asyncio
async def test_group_only_spawn_thresholds_and_claiming_modes(tmp_path: Path) -> None:
    # Use 3-user / 5-gc thresholds for fast counter verification, and test default 30/100 config separately
    ctx = _build_ctx(tmp_path, user_threshold=3, gc_threshold=5)
    dm: DatasetManager = ctx.bot_data["dataset_manager"]
    sm: SpawnManager = ctx.bot_data["spawn_manager"]
    cm: CollectionManager = ctx.bot_data["collection_manager"]

    await dm.add_player("odi", _player("Virat Kohli"))
    await dm.add_player("t20", _player("Jasprit Bumrah"))
    await dm.add_player("ipl", _player("MS Dhoni"))
    await dm.add_player("test", _player("Rohit Sharma"))

    user1 = SimpleNamespace(id=101, username="u1", full_name="Alice", is_bot=False)
    user2 = SimpleNamespace(id=202, username="u2", full_name="Bob", is_bot=False)

    # 1. Private DM messages NEVER increment or spawn
    private_chat = SimpleNamespace(id=101, type=ChatType.PRIVATE)
    for _ in range(10):
        await group_message_tracker(
            SimpleNamespace(
                effective_chat=private_chat,
                effective_user=user1,
                effective_message=SimpleNamespace(text="hello"),
            ),
            ctx,
        )
    assert sm.get_counts(101, 101) == (0, 0)
    ctx.bot.send_photo.assert_not_called()

    # 2. Group messages trigger personal spawn at user1's 3rd message (locked to user1)
    gc_chat = SimpleNamespace(id=-10099, type=ChatType.SUPERGROUP)
    for _ in range(3):
        await group_message_tracker(
            SimpleNamespace(
                effective_chat=gc_chat,
                effective_user=user1,
                effective_message=SimpleNamespace(text="hi"),
            ),
            ctx,
        )
    assert ctx.bot.send_photo.await_count == 1
    personal_spawns = sm.get_active_spawns(-10099)
    assert len(personal_spawns) == 1
    p_spawn = personal_spawns[0]
    assert p_spawn.allowed_user_id == 101

    # User2 CANNOT steal user1's personal spawn!
    if p_spawn.mode == "options":
        other_click = SimpleNamespace(
            id="spn-steal",
            data=f"spn:{p_spawn.spawn_id}:{p_spawn.correct_index}",
            from_user=user2,
            message=SimpleNamespace(chat_id=-10099, message_id=50, photo=[1]),
            answer=AsyncMock(),
        )
        await spawn_option_callback(SimpleNamespace(callback_query=other_click), ctx)
        assert "personal card drop" in other_click.answer.call_args.args[0].casefold()
        assert not p_spawn.claimed

        # User1 clicks correct option -> wins!
        win_click = SimpleNamespace(
            id="spn-win",
            data=f"spn:{p_spawn.spawn_id}:{p_spawn.correct_index}",
            from_user=user1,
            message=SimpleNamespace(chat_id=-10099, message_id=50, photo=[1]),
            answer=AsyncMock(),
            edit_message_caption=AsyncMock(),
        )
        await spawn_option_callback(SimpleNamespace(callback_query=win_click), ctx)
        assert p_spawn.claimed and p_spawn.claimed_by == 101
    else:
        ctx.args = p_spawn.player_name.split()
        steal_msg = SimpleNamespace(chat_id=-10099, reply_text=AsyncMock())
        await win_command(
            SimpleNamespace(effective_chat=gc_chat, effective_user=user2, effective_message=steal_msg),
            ctx,
        )
        assert "personal spawn for another user" in steal_msg.reply_text.call_args.args[0]

        win_msg = SimpleNamespace(chat_id=-10099, reply_text=AsyncMock())
        await win_command(
            SimpleNamespace(effective_chat=gc_chat, effective_user=user1, effective_message=win_msg),
            ctx,
        )
        assert p_spawn.claimed and p_spawn.claimed_by == 101

    assert await cm.user_owns_player(101, p_spawn.player_name)

    # 3. User2 sends 2 messages -> GC hits 5th total message -> open GC spawn triggers!
    ctx.bot.send_photo.reset_mock()
    for _ in range(2):
        await group_message_tracker(
            SimpleNamespace(
                effective_chat=gc_chat,
                effective_user=user2,
                effective_message=SimpleNamespace(text="chatting"),
            ),
            ctx,
        )
    assert ctx.bot.send_photo.await_count == 1
    gc_spawns = [s for s in sm.get_active_spawns(-10099) if s.allowed_user_id is None]
    assert len(gc_spawns) == 1


@pytest.mark.asyncio
async def test_default_thresholds_30_user_and_100_gc(tmp_path: Path) -> None:
    cfg = Settings.from_env(tmp_path / "nonexistent.env")
    assert cfg.user_spawn_threshold == 30
    assert cfg.gc_spawn_threshold == 100

    sm = SpawnManager(
        user_threshold=cfg.user_spawn_threshold,
        gc_threshold=cfg.gc_spawn_threshold,
    )
    # 29 messages by user 1 -> no trigger yet; 30th -> personal trigger
    for i in range(29):
        assert await sm.record_group_message(-500, 1) == []
    t30 = await sm.record_group_message(-500, 1)
    assert [t.kind for t in t30] == ["personal"]

    # Continue with other users until total GC reaches 100 (70 more messages)
    for i in range(69):
        uid = 1000 + i  # distinct users so personal 30 isn't hit
        assert await sm.record_group_message(-500, uid) == []
    t100 = await sm.record_group_message(-500, 9999)
    assert [t.kind for t in t100] == ["gc"]


@pytest.mark.asyncio
async def test_win_and_options_race_and_admin_givecard_testspawn(tmp_path: Path) -> None:
    ctx = _build_ctx(tmp_path)
    dm: DatasetManager = ctx.bot_data["dataset_manager"]
    sm: SpawnManager = ctx.bot_data["spawn_manager"]
    cm: CollectionManager = ctx.bot_data["collection_manager"]

    await dm.add_player("odi", _player("Virat Kohli"))
    await dm.add_player("test", _player("Virat Kohli"))
    await dm.add_player("t20", _player("Jasprit Bumrah"))
    await dm.add_player("ipl", _player("MS Dhoni"))

    owner = SimpleNamespace(id=7074080974, username="owner", full_name="Owner")
    non_admin = SimpleNamespace(id=999, username="normie", full_name="Normie")
    gc_chat = SimpleNamespace(id=-10077, type=ChatType.SUPERGROUP)

    # Non-admin rejected for /givecard and /testspawn
    deny_gc = SimpleNamespace(chat_id=1, reply_text=AsyncMock())
    ctx.args = ["Virat", "Kohli", "ODI"]
    await givecard_command(SimpleNamespace(effective_user=non_admin, effective_message=deny_gc), ctx)
    assert "Unauthorized" in deny_gc.reply_text.call_args.args[0]

    deny_ts = SimpleNamespace(chat_id=-10077, reply_text=AsyncMock())
    ctx.args = []
    await cmd_testspawn(
        SimpleNamespace(effective_chat=gc_chat, effective_user=non_admin, effective_message=deny_ts),
        ctx,
    )
    assert "Unauthorized" in deny_ts.reply_text.call_args.args[0]

    # Admin uses /givecard Virat Kohli ALL -> grants ODI and TEST to self!
    ctx.args = ["Virat", "Kohli", "ALL"]
    ok_gc = SimpleNamespace(chat_id=1, reply_to_message=None, reply_text=AsyncMock())
    await givecard_command(SimpleNamespace(effective_user=owner, effective_message=ok_gc), ctx)
    assert "Granted" in ok_gc.reply_text.call_args.args[0]
    assert await cm.get_owned_formats_for_player(owner.id, "Virat Kohli") == ["odi", "test"]

    # Admin runs /testspawn gc win -> spawns win drop in group -> user wins via /win
    ctx.args = ["gc", "win"]
    ts_msg = SimpleNamespace(chat_id=-10077, reply_text=AsyncMock())
    await cmd_testspawn(
        SimpleNamespace(effective_chat=gc_chat, effective_user=owner, effective_message=ts_msg),
        ctx,
    )
    assert ctx.bot.send_photo.await_count == 1
    win_spawn = sm.get_active_spawns(-10077)[0]
    assert win_spawn.mode == "win"

    # Wrong guess keeps spawn alive; right guess claims it; second user cannot reclaim
    ctx.args = ["Wrong", "Player"]
    wrong_msg = SimpleNamespace(chat_id=-10077, reply_text=AsyncMock())
    await win_command(
        SimpleNamespace(effective_chat=gc_chat, effective_user=non_admin, effective_message=wrong_msg),
        ctx,
    )
    assert "Wrong guess" in wrong_msg.reply_text.call_args.args[0]
    assert not win_spawn.claimed

    ctx.args = win_spawn.player_name.split()
    right_msg = SimpleNamespace(chat_id=-10077, reply_text=AsyncMock())
    await win_command(
        SimpleNamespace(effective_chat=gc_chat, effective_user=non_admin, effective_message=right_msg),
        ctx,
    )
    assert win_spawn.claimed and win_spawn.claimed_by == non_admin.id
    assert "won" in right_msg.reply_text.call_args.args[0].casefold()

    # Half-name /win guess also wins!
    await dm.add_player("odi", _player("Josh Hazlewood"))
    datasets_hz = {"odi": [_player("Josh Hazlewood")], "test": [], "t20": [], "ipl": []}
    hz_spawn = sm.create_spawn(
        chat_id=-10077,
        datasets=datasets_hz,
        allowed_user_id=None,
        mode="win",
    )
    assert hz_spawn is not None
    ctx.args = ["josh"]
    half_win_msg = SimpleNamespace(chat_id=-10077, reply_text=AsyncMock())
    await win_command(
        SimpleNamespace(effective_chat=gc_chat, effective_user=non_admin, effective_message=half_win_msg),
        ctx,
    )
    assert hz_spawn.claimed and hz_spawn.claimed_by == non_admin.id
    assert "Josh Hazlewood" in half_win_msg.reply_text.call_args.args[0]

    # Open GC options mode: wrong option locks user out of guessing again on that drop
    datasets = await dm.read_all_formats()
    opt_spawn = sm.create_spawn(
        chat_id=-10077,
        datasets=datasets,
        allowed_user_id=None,
        mode="options",
        rng=random.Random(1),
    )
    assert opt_spawn is not None and opt_spawn.correct_index is not None
    wrong_idx = (opt_spawn.correct_index + 1) % len(opt_spawn.options)
    wrong_q = SimpleNamespace(
        id="opt-w1",
        data=f"spn:{opt_spawn.spawn_id}:{wrong_idx}",
        from_user=non_admin,
        message=SimpleNamespace(chat_id=-10077, message_id=90, photo=[1]),
        answer=AsyncMock(),
    )
    await spawn_option_callback(SimpleNamespace(callback_query=wrong_q), ctx)
    assert non_admin.id in opt_spawn.wrong_guessers

    # Same user cannot now click the correct option on that open GC drop
    retry_q = SimpleNamespace(
        id="opt-w2",
        data=f"spn:{opt_spawn.spawn_id}:{opt_spawn.correct_index}",
        from_user=non_admin,
        message=SimpleNamespace(chat_id=-10077, message_id=90, photo=[1]),
        answer=AsyncMock(),
    )
    await spawn_option_callback(SimpleNamespace(callback_query=retry_q), ctx)
    assert "already missed" in retry_q.answer.call_args.args[0].casefold()
    assert not opt_spawn.claimed
