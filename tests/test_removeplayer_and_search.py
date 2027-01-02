"""Tests for /removeplayer, Telegram spoiler photos, and 1-hour /search workflow."""

from __future__ import annotations

import random
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config import Settings
from handlers import CallbackDeduplicator
from handlers.inspect import send_inspect_card
from handlers.removeplayer import removeplayer_callback, removeplayer_command
from handlers.search import (
    process_due_searches,
    search_choice_callback,
    search_command,
    search_duel_callback,
)
from main import (
    ADMIN_ONLY_BOT_COMMANDS,
    BOT_COMMANDS,
    OWNER_ONLY_BOT_COMMANDS,
    build_application,
)
from services.admin_manager import AdminManager
from services.collection_manager import CollectionManager
from services.dataset_manager import DatasetManager, PlayerNotFoundError
from services.search_manager import (
    SearchManager,
    find_matching_cards,
    normalize_search_role,
)


def _make_record(
    name: str,
    *,
    image: str = "https://raw.githubusercontent.com/minimalar/cricpics/main/players/p.png",
    bat3: int = 90,
    fast: int = 0,
    wk: int = 0,
) -> dict:
    return {
        "name": name,
        "image": image,
        "batting_positions": {
            "1": 10,
            "2": 50,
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


def _build_ctx(tmp_path: Path, *, search_duration_seconds: int = 0):
    admins_file = tmp_path / "admins.json"
    cards_file = tmp_path / "user_cards.json"
    cfg = Settings(
        telegram_bot_token="123456:TESTTOKEN",
        owner_id=7074080974,
        admins_file=admins_file,
        user_cards_file=cards_file,
        datasets_dir=tmp_path,
        search_duration_seconds=search_duration_seconds,
    )
    dm = DatasetManager(datasets_dir=tmp_path)
    dm.ensure_datasets_exist()
    am = AdminManager(owner_id=7074080974, admins_file=admins_file)
    am.ensure_initialized()
    cm = CollectionManager(cards_file=cards_file)
    cm.ensure_initialized()
    sm = SearchManager(duration_seconds=search_duration_seconds)
    gh = SimpleNamespace(delete_file_by_raw_url=AsyncMock(return_value=True))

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
            "search_manager": sm,
            "github_uploader": gh,
            "callback_dedup": CallbackDeduplicator(),
        },
    )


@pytest.mark.asyncio
async def test_dataset_remove_player_and_inspect_no_spoiler(tmp_path: Path) -> None:
    ctx = _build_ctx(tmp_path)
    dm: DatasetManager = ctx.bot_data["dataset_manager"]

    kohli = _make_record("Virat Kohli", bat3=95)
    await dm.add_player("odi", kohli)
    await dm.add_player("test", kohli)

    removed = await dm.remove_player("odi", "virat kohli")
    assert removed["name"] == "Virat Kohli"
    assert await dm.get_player("odi", "Virat Kohli") is None
    assert await dm.get_player("test", "Virat Kohli") is not None

    with pytest.raises(PlayerNotFoundError):
        await dm.remove_player("odi", "Virat Kohli")

    await send_inspect_card(ctx.bot, 123, kohli, "test", ctx)
    ctx.bot.send_photo.assert_awaited_once()
    assert not ctx.bot.send_photo.call_args.kwargs.get("has_spoiler")


@pytest.mark.asyncio
async def test_removeplayer_auth_formats_and_image_cleanup(tmp_path: Path) -> None:
    ctx = _build_ctx(tmp_path)
    dm: DatasetManager = ctx.bot_data["dataset_manager"]
    gh = ctx.bot_data["github_uploader"]

    shared_img = "https://raw.githubusercontent.com/minimalar/cricpics/main/players/vk.png"
    unique_img = "https://raw.githubusercontent.com/minimalar/cricpics/main/players/jb.png"
    await dm.add_player("odi", _make_record("Virat Kohli", image=shared_img))
    await dm.add_player("test", _make_record("Virat Kohli", image=shared_img))
    await dm.add_player("t20", _make_record("Jasprit Bumrah", image=unique_img, bat3=10, fast=98))

    owner = SimpleNamespace(id=7074080974, username="owner", full_name="Owner")
    non_admin = SimpleNamespace(id=555, username="normie", full_name="Normie")

    # Non-admin denied
    deny_msg = SimpleNamespace(chat_id=1, reply_text=AsyncMock())
    ctx.args = ["Virat", "Kohli", "ODI"]
    await removeplayer_command(SimpleNamespace(effective_user=non_admin, effective_message=deny_msg), ctx)
    assert "Unauthorized" in deny_msg.reply_text.call_args.args[0]
    assert await dm.player_exists("odi", "Virat Kohli")

    # Remove ONLY ODI where TEST still uses shared_img -> GitHub image MUST NOT be deleted yet!
    ok_msg = SimpleNamespace(chat_id=1, reply_text=AsyncMock())
    ctx.args = ["Virat", "Kohli", "ODI"]
    await removeplayer_command(SimpleNamespace(effective_user=owner, effective_message=ok_msg), ctx)
    assert not await dm.player_exists("odi", "Virat Kohli")
    assert await dm.player_exists("test", "Virat Kohli")
    gh.delete_file_by_raw_url.assert_not_awaited()

    # Now remove remaining TEST via ALL -> shared_img is orphaned so GitHub delete IS called!
    ctx.args = ["Virat", "Kohli", "ALL"]
    all_msg = SimpleNamespace(chat_id=1, reply_text=AsyncMock())
    await removeplayer_command(SimpleNamespace(effective_user=owner, effective_message=all_msg), ctx)
    assert not await dm.player_exists("test", "Virat Kohli")
    gh.delete_file_by_raw_url.assert_awaited_once_with(shared_img)

    # Interactive single-format prompt -> wrong user cannot confirm; owner can confirm!
    gh.delete_file_by_raw_url.reset_mock()
    ctx.args = ["Jasprit", "Bumrah"]
    prompt_msg = SimpleNamespace(chat_id=1, reply_text=AsyncMock())
    await removeplayer_command(SimpleNamespace(effective_user=owner, effective_message=prompt_msg), ctx)
    markup = prompt_msg.reply_text.call_args.kwargs["reply_markup"]
    confirm_cb = markup.inline_keyboard[0][0].callback_data

    blocked_q = SimpleNamespace(
        id="rmp-no",
        data=confirm_cb,
        from_user=non_admin,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await removeplayer_callback(SimpleNamespace(callback_query=blocked_q), ctx)
    assert blocked_q.answer.call_args.kwargs.get("show_alert") is True
    assert await dm.player_exists("t20", "Jasprit Bumrah")

    ok_q = SimpleNamespace(
        id="rmp-yes",
        data=confirm_cb,
        from_user=owner,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await removeplayer_callback(SimpleNamespace(callback_query=ok_q), ctx)
    assert not await dm.player_exists("t20", "Jasprit Bumrah")
    gh.delete_file_by_raw_url.assert_awaited_once_with(unique_img)


@pytest.mark.asyncio
async def test_search_role_normalization_and_matching(tmp_path: Path) -> None:
    assert normalize_search_role("wicketkeeper") == "wicketkeeper"
    assert normalize_search_role("WK") == "wicketkeeper"
    assert normalize_search_role("bowler") == "bowler"
    assert normalize_search_role("Batter") == "batter"
    assert normalize_search_role("all rounder") == "all-rounder"
    assert normalize_search_role("all-rounder") == "all-rounder"
    assert normalize_search_role("invalid_role") is None

    default_cfg = Settings.from_env(tmp_path / "missing.env")
    assert default_cfg.search_duration_seconds == 3600

    datasets = {
        "odi": [
            _make_record("Virat Kohli", bat3=95, fast=0, wk=0),
            _make_record("Hardik Pandya", bat3=85, fast=85, wk=0),
        ],
        "test": [
            _make_record("Jasprit Bumrah", bat3=10, fast=98, wk=0),
            _make_record("Rishabh Pant", bat3=88, fast=0, wk=92),
        ],
        "t20": [],
        "ipl": [],
    }

    batters = [c.player_record["name"] for c in find_matching_cards(datasets, "batter")]
    bowlers = [c.player_record["name"] for c in find_matching_cards(datasets, "bowler")]
    all_rounders = [c.player_record["name"] for c in find_matching_cards(datasets, "all rounder")]
    keepers = [c.player_record["name"] for c in find_matching_cards(datasets, "wicketkeeper")]

    assert set(batters) == {"Virat Kohli", "Rishabh Pant"}
    assert set(bowlers) == {"Jasprit Bumrah"}
    assert set(all_rounders) == {"Hardik Pandya"}
    assert set(keepers) == {"Rishabh Pant"}


@pytest.mark.asyncio
async def test_search_outcomes_not_found_single_and_choose_two(tmp_path: Path) -> None:
    ctx = _build_ctx(tmp_path, search_duration_seconds=0)
    dm: DatasetManager = ctx.bot_data["dataset_manager"]
    cm: CollectionManager = ctx.bot_data["collection_manager"]

    await dm.add_player("odi", _make_record("Virat Kohli", bat3=95, fast=0, wk=0))
    await dm.add_player("t20", _make_record("Rohit Sharma", bat3=92, fast=0, wk=0))

    user = SimpleNamespace(id=111, username="seeker", first_name="Seeker")
    other = SimpleNamespace(id=222, username="thief", first_name="Thief")
    chat = SimpleNamespace(id=-10055)

    # 1. Invalid / empty /search usage message
    ctx.args = []
    usage_msg = SimpleNamespace(chat_id=chat.id, message_id=1, reply_text=AsyncMock())
    await search_command(SimpleNamespace(effective_user=user, effective_chat=chat, effective_message=usage_msg), ctx)
    assert "Usage:" in usage_msg.reply_text.call_args.args[0]

    # 2. Force NOT_FOUND outcome in DM (/search works in DM and sends result to user DM)
    dm_chat = SimpleNamespace(id=user.id)
    ctx.args = ["wicketkeeper"]
    start_msg = SimpleNamespace(chat_id=dm_chat.id, message_id=2, reply_text=AsyncMock())
    await search_command(SimpleNamespace(effective_user=user, effective_chat=dm_chat, effective_message=start_msg), ctx)
    assert "Search Started" in start_msg.reply_text.call_args.args[0]

    # While search is pending, starting another /search is blocked cleanly
    dup_msg = SimpleNamespace(chat_id=dm_chat.id, message_id=3, reply_text=AsyncMock())
    await search_command(SimpleNamespace(effective_user=user, effective_chat=dm_chat, effective_message=dup_msg), ctx)
    assert "already have an active" in dup_msg.reply_text.call_args.args[0]

    delivered = await process_due_searches(ctx)
    assert delivered == 1
    ctx.bot.send_message.assert_awaited_once()
    assert ctx.bot.send_message.call_args.kwargs["chat_id"] == user.id
    assert "no matching card was found" in ctx.bot.send_message.call_args.kwargs["text"].casefold()

    # 3. Group /search result delivers card name to USER DM (`chat_id=user.id`), not leaking in GC!
    ctx.bot.send_message.reset_mock()
    ctx.bot.send_photo.reset_mock()
    sm_single = SearchManager(
        duration_seconds=0,
        not_found_probability=0.0,
        choose_two_probability=0.0,
        duel_probability=0.0,
    )
    ctx.bot_data["search_manager"] = sm_single
    ctx.args = ["batter"]
    s_msg = SimpleNamespace(chat_id=chat.id, message_id=4, reply_text=AsyncMock())
    await search_command(SimpleNamespace(effective_user=user, effective_chat=chat, effective_message=s_msg), ctx)
    assert await process_due_searches(ctx, rng=random.Random(42)) == 1
    ctx.bot.send_photo.assert_awaited_once()
    kwargs = ctx.bot.send_photo.call_args.kwargs
    assert kwargs["chat_id"] == user.id
    assert kwargs.get("has_spoiler") is True
    assert "Found card:" in kwargs["caption"]
    assert "95" not in kwargs["caption"] and "85" not in kwargs["caption"]
    assert len(await cm.get_user_cards(user.id)) == 1

    # 4. Two-card choice outcome (delivers spoiler photos + buttons to user DM)
    ctx.bot.send_message.reset_mock()
    ctx.bot.send_photo.reset_mock()
    sm_two = SearchManager(
        duration_seconds=0,
        not_found_probability=0.0,
        choose_two_probability=1.0,
    )
    ctx.bot_data["search_manager"] = sm_two
    ctx.args = ["all", "rounder"]
    # Add 2 distinct all-rounders so choose_two picks 2 distinct cards
    await dm.add_player("odi", _make_record("Hardik Pandya", bat3=85, fast=85))
    await dm.add_player("test", _make_record("Ravindra Jadeja", bat3=86, fast=88))

    two_msg = SimpleNamespace(chat_id=chat.id, message_id=5, reply_text=AsyncMock())
    await search_command(SimpleNamespace(effective_user=user, effective_chat=chat, effective_message=two_msg), ctx)
    assert await process_due_searches(ctx, rng=random.Random(7)) == 1
    assert ctx.bot.send_photo.await_count == 2
    for call in ctx.bot.send_photo.call_args_list:
        assert call.kwargs["chat_id"] == user.id
        assert call.kwargs.get("has_spoiler") is True
        assert "85" not in call.kwargs["caption"] and "88" not in call.kwargs["caption"]

    # First send_message goes to DM (with inline buttons); second goes to GC as heads-up
    dm_choice_call = next(
        c for c in ctx.bot.send_message.call_args_list if c.kwargs.get("chat_id") == user.id
    )
    choice_markup = dm_choice_call.kwargs["reply_markup"]
    cb0 = choice_markup.inline_keyboard[0][0].callback_data
    cb1 = choice_markup.inline_keyboard[1][0].callback_data

    # Other user cannot pick!
    other_q = SimpleNamespace(id="sr-no", data=cb0, from_user=other, answer=AsyncMock(), edit_message_text=AsyncMock())
    await search_choice_callback(SimpleNamespace(callback_query=other_q), ctx)
    assert other_q.answer.call_args.kwargs.get("show_alert") is True
    assert len(await cm.get_user_cards(other.id)) == 0

    # Searcher claims option 0, then cannot ALSO claim option 1!
    before_count = sum(c["count"] for c in await cm.get_user_cards(user.id))
    q0 = SimpleNamespace(id="sr-ok", data=cb0, from_user=user, answer=AsyncMock(), edit_message_text=AsyncMock())
    await search_choice_callback(SimpleNamespace(callback_query=q0), ctx)
    after_count = sum(c["count"] for c in await cm.get_user_cards(user.id))
    assert after_count == before_count + 1

    q1 = SimpleNamespace(id="sr-double", data=cb1, from_user=user, answer=AsyncMock(), edit_message_text=AsyncMock())
    await search_choice_callback(SimpleNamespace(callback_query=q1), ctx)
    assert q1.answer.call_args.kwargs.get("show_alert") is True
    assert sum(c["count"] for c in await cm.get_user_cards(user.id)) == after_count


class _ControlledDuelRng:
    """Deterministic stub implementing randrange/choice/random for 3-ball duel tests."""

    def __init__(self, *, deliveries: list[str], sign_roll: float = 0.25) -> None:
        self._deliveries = iter(deliveries)
        self._sign_roll = sign_roll

    def randrange(self, _stop: int) -> int:
        return 0  # Always picks clue 0 ("Yorker" vs "Bouncer")

    def choice(self, seq):
        items = list(seq)
        # Used when choosing from candidate pool or deliveries
        if items and isinstance(items[0], str) and items[0] in {"Yorker", "Bouncer", "Slower Ball"}:
            return next(self._deliveries)
        return items[0]

    def random(self) -> float:
        return self._sign_roll

    def randint(self, a: int, b: int) -> int:
        return (a + b) // 2


@pytest.mark.asyncio
async def test_search_duel_three_ball_over_all_twists(tmp_path: Path) -> None:
    ctx = _build_ctx(tmp_path, search_duration_seconds=0)
    dm: DatasetManager = ctx.bot_data["dataset_manager"]
    cm: CollectionManager = ctx.bot_data["collection_manager"]

    await dm.add_player("odi", _make_record("Virat Kohli", bat3=95))
    user = SimpleNamespace(id=111, username="seeker", first_name="Seeker")
    other = SimpleNamespace(id=222, username="thief", first_name="Thief")
    chat = SimpleNamespace(id=-10055)

    # 1. 3/3 wins -> 100% card sign inside ONE edited photo message!
    ctx.bot_data["search_manager"] = SearchManager(
        duration_seconds=0,
        not_found_probability=0.0,
        choose_two_probability=0.0,
        duel_probability=1.0,
    )
    ctx.args = ["batter"]
    dm_start_msg = SimpleNamespace(chat_id=user.id, message_id=10, reply_text=AsyncMock())
    dm_chat_only = SimpleNamespace(id=user.id)
    await search_command(SimpleNamespace(effective_user=user, effective_chat=dm_chat_only, effective_message=dm_start_msg), ctx)
    rng_3_0 = _ControlledDuelRng(deliveries=["Yorker", "Yorker", "Yorker"])
    assert await process_due_searches(ctx, rng=rng_3_0) == 1
    ctx.bot.send_photo.assert_awaited_once()
    ctx.bot.send_message.assert_not_called()
    assert ctx.bot.send_photo.call_args.kwargs.get("has_spoiler") is True

    duel_msg = SimpleNamespace(chat_id=user.id, message_id=77, photo=[1])
    markup = ctx.bot.send_photo.call_args.kwargs["reply_markup"]
    loft_0 = markup.inline_keyboard[0][0].callback_data  # shot 0 = Lofted Drive beats Yorker

    # Wrong user blocked
    thief_q = SimpleNamespace(
        id="d-thief",
        data=loft_0,
        from_user=other,
        message=duel_msg,
        answer=AsyncMock(),
        edit_message_caption=AsyncMock(),
    )
    await search_duel_callback(SimpleNamespace(callback_query=thief_q), ctx, rng=rng_3_0)
    assert thief_q.answer.call_args.kwargs.get("show_alert") is True

    # Play Balls 1, 2, 3 via single-message edit_message_caption
    for b_idx in range(3):
        cb_data = loft_0 if b_idx == 0 else markup.inline_keyboard[0][0].callback_data
        q = SimpleNamespace(
            id=f"d3-{b_idx}",
            data=cb_data,
            from_user=user,
            message=duel_msg,
            answer=AsyncMock(),
            edit_message_caption=AsyncMock(),
        )
        await search_duel_callback(SimpleNamespace(callback_query=q), ctx, rng=rng_3_0)
        q.edit_message_caption.assert_awaited_once()
        if b_idx < 2:
            markup = q.edit_message_caption.call_args.kwargs["reply_markup"]
        else:
            assert q.edit_message_caption.call_args.kwargs["reply_markup"] is None
            assert "3/3 CLEAN SWEEP" in q.edit_message_caption.call_args.kwargs["caption"]

    assert len(await cm.get_user_cards(user.id)) == 1
    ctx.bot.send_photo.assert_awaited_once()  # No second photo ever sent!

    # 2. 2/3 wins with winning 50% roll -> signed; 2/3 with losing 50% roll -> missed!
    for idx, sign_roll, expect_won in ((1, 0.25, True), (2, 0.85, False)):
        ctx.bot.send_photo.reset_mock()
        ctx.args = ["batter"]
        await search_command(SimpleNamespace(effective_user=user, effective_chat=dm_chat_only, effective_message=dm_start_msg), ctx)
        rng_case = _ControlledDuelRng(
            deliveries=["Yorker", "Yorker", "Bouncer"],  # Lofted Drive wins first 2, loses 3rd
            sign_roll=sign_roll,
        )
        assert await process_due_searches(ctx, rng=rng_case) == 1
        search_id = ctx.bot.send_photo.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data.split(":")[1]
        before_total = sum(c["count"] for c in await cm.get_user_cards(user.id))
        last_caption = ""
        for b_idx in range(3):
            q = SimpleNamespace(
                id=f"d2-{idx}-{b_idx}",
                data=f"sduel:{search_id}:{b_idx}:0",
                from_user=user,
                message=duel_msg,
                answer=AsyncMock(),
                edit_message_caption=AsyncMock(),
            )
            await search_duel_callback(SimpleNamespace(callback_query=q), ctx, rng=rng_case)
            last_caption = q.edit_message_caption.call_args.kwargs["caption"]
        after_total = sum(c["count"] for c in await cm.get_user_cards(user.id))
        assert (after_total > before_total) is expect_won
        if expect_won:
            assert "50% Signing Roll Won" in last_caption
        else:
            assert "50% Signing Roll Missed" in last_caption

    # 3. 1/3 wins (loss) -> player gets nothing
    ctx.bot.send_photo.reset_mock()
    ctx.args = ["batter"]
    await search_command(SimpleNamespace(effective_user=user, effective_chat=dm_chat_only, effective_message=dm_start_msg), ctx)
    rng_loss = _ControlledDuelRng(deliveries=["Yorker", "Bouncer", "Bouncer"])
    assert await process_due_searches(ctx, rng=rng_loss) == 1
    search_id = ctx.bot.send_photo.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data.split(":")[1]
    before_total = sum(c["count"] for c in await cm.get_user_cards(user.id))
    last_caption = ""
    for b_idx in range(3):
        q = SimpleNamespace(
            id=f"dl-{b_idx}",
            data=f"sduel:{search_id}:{b_idx}:0",
            from_user=user,
            message=duel_msg,
            answer=AsyncMock(),
            edit_message_caption=AsyncMock(),
        )
        await search_duel_callback(SimpleNamespace(callback_query=q), ctx, rng=rng_loss)
        last_caption = q.edit_message_caption.call_args.kwargs["caption"]
    assert sum(c["count"] for c in await cm.get_user_cards(user.id)) == before_total
    assert "Duel Lost (1/3)" in last_caption


def test_bot_commands_and_build_application_registers_new_commands(tmp_path: Path) -> None:
    public_names = {c.command for c in BOT_COMMANDS}
    admin_names = {c.command for c in ADMIN_ONLY_BOT_COMMANDS}
    owner_names = {c.command for c in OWNER_ONLY_BOT_COMMANDS}

    assert {"start", "flex", "mycards", "search", "market", "bal", "clubhouse", "contracted", "win", "players"}.issubset(public_names)
    # Admin & owner commands MUST stay hidden from public BOT_COMMANDS!
    assert public_names.isdisjoint(admin_names | owner_names)
    assert {"cben", "addplayer", "editplayer", "removeplayer", "inspect", "givecard", "testspawn", "admins"}.issubset(admin_names)
    assert {"addcash", "addcontract", "promote", "demote"}.issubset(owner_names)

    cfg = Settings(
        telegram_bot_token="123456:TESTTOKEN",
        owner_id=7074080974,
        admins_file=tmp_path / "admins.json",
        user_cards_file=tmp_path / "user_cards.json",
        user_balances_file=tmp_path / "user_balances.json",
        market_file=tmp_path / "daily_market.json",
        auctions_file=tmp_path / "auctions.json",
        user_clubhouse_file=tmp_path / "user_clubhouse.json",
        datasets_dir=tmp_path,
    )
    app = build_application(cfg, serverless=True)
    assert "search_manager" in app.bot_data
    assert "currency_manager" in app.bot_data
    assert "market_manager" in app.bot_data
    assert "auction_manager" in app.bot_data
    assert "clubhouse_manager" in app.bot_data
