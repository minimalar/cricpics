"""Async handler tests for /start, /players, /flex, callbacks, and /addplayer."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest
from telegram.ext import ConversationHandler

from config import Settings
from handlers import CallbackDeduplicator
from handlers.addplayer import (
    WAITING_FOR_PLAYER_PHOTO,
    addplayer_command,
    addplayer_photo_handler,
)
from handlers.admin import admins_command, demote_command, promote_command
from handlers.flex import (
    flex_command,
    flex_format_callback,
    flex_suggestion_callback,
)
from handlers.players import players_command, players_filter_callback
from handlers.start import start_command
from services.admin_manager import AdminManager
from services.collection_manager import CollectionManager
from services.dataset_manager import DatasetManager
from services.github_upload import GitHubUploadError, UploadResult
from tests.test_validators import VALID_CAPTION


def _build_context(tmp_path: Path, *, owner_id: int = 7074080974, uploader=None):
    admins_file = tmp_path / "admins.json"
    cards_file = tmp_path / "user_cards.json"
    cfg = Settings(
        telegram_bot_token="123456:TESTTOKEN",
        owner_id=owner_id,
        admins_file=admins_file,
        user_cards_file=cards_file,
        github_token="ghp_test",
        datasets_dir=tmp_path,
    )
    manager = DatasetManager(datasets_dir=tmp_path)
    manager.ensure_datasets_exist()

    admin_manager = AdminManager(owner_id=owner_id, admins_file=admins_file)
    admin_manager.ensure_initialized()

    collection_manager = CollectionManager(cards_file=cards_file)
    collection_manager.ensure_initialized()

    bot = SimpleNamespace(
        send_photo=AsyncMock(),
        send_message=AsyncMock(),
        get_file=AsyncMock(),
        get_chat=AsyncMock(side_effect=BadRequest("Chat not found")),
    )
    return SimpleNamespace(
        bot=bot,
        args=[],
        bot_data={
            "settings": cfg,
            "dataset_manager": manager,
            "admin_manager": admin_manager,
            "collection_manager": collection_manager,
            "github_uploader": uploader or SimpleNamespace(),
            "callback_dedup": CallbackDeduplicator(),
        },
    )


def _sample_player(name: str, image: str = "https://raw.githubusercontent.com/minimalar/cricpics/main/players/p.png") -> dict:
    return {
        "name": name,
        "image": image,
        "batting_positions": {
            "1": 10,
            "2": 75,
            "3": 100,
            "4": 85,
            "5": 40,
            "6": 10,
            "7": 0,
            "8": 0,
        },
        "bowling": {
            "arm": "right-arm",
            "styles": {
                "fast": 0,
                "fast-medium": 0,
                "medium": 10,
                "medium-fast": 0,
                "off-spin": 0,
                "leg-spin": 0,
                "left-arm orthodox": 0,
                "chinaman": 0,
            },
        },
        "wicketkeeping": 0,
        "fielding": 95,
    }


@pytest.mark.asyncio
async def test_start_and_players_commands(tmp_path: Path) -> None:
    ctx = _build_context(tmp_path, owner_id=7074080974)
    owner = SimpleNamespace(id=7074080974)
    non_admin = SimpleNamespace(id=7)

    msg = SimpleNamespace(chat_id=100, message_id=1, reply_text=AsyncMock())
    await start_command(SimpleNamespace(effective_message=msg, effective_user=non_admin), ctx)
    msg.reply_text.assert_awaited_once()
    assert "/flex" in msg.reply_text.call_args.args[0]

    # /players is admin-only: regular user denied, owner succeeds
    msg.reply_text.reset_mock()
    await players_command(SimpleNamespace(effective_message=msg, effective_user=non_admin), ctx)
    assert "Unauthorized" in msg.reply_text.call_args.args[0]

    msg.reply_text.reset_mock()
    await players_command(SimpleNamespace(effective_message=msg, effective_user=owner), ctx)
    assert "No players have been registered" in msg.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_flex_single_format_multi_format_and_callback_dedup(tmp_path: Path) -> None:
    ctx = _build_context(tmp_path)
    dm: DatasetManager = ctx.bot_data["dataset_manager"]
    cm: CollectionManager = ctx.bot_data["collection_manager"]

    await dm.add_player("odi", _sample_player("Virat Kohli"))
    await dm.add_player("test", _sample_player("Virat Kohli"))
    await dm.add_player("t20", _sample_player("Jasprit Bumrah"))

    # Grant cards to user 101
    await cm.grant_card(101, "Virat Kohli", "odi")
    await cm.grant_card(101, "Virat Kohli", "test")
    await cm.grant_card(101, "Jasprit Bumrah", "t20")
    user_101 = SimpleNamespace(id=101, username="u101", full_name="User 101")

    # 1. Empty /flex query
    msg_empty = SimpleNamespace(chat_id=10, message_id=1, reply_text=AsyncMock())
    await flex_command(SimpleNamespace(effective_message=msg_empty, effective_user=user_101), ctx)
    assert "Usage:" in msg_empty.reply_text.call_args.args[0]

    # 2. Single-format direct display
    ctx.args = ["jasprit", "bumrah"]
    msg_single = SimpleNamespace(chat_id=10, message_id=2, reply_text=AsyncMock())
    await flex_command(SimpleNamespace(effective_message=msg_single, effective_user=user_101), ctx)
    ctx.bot.send_photo.assert_awaited_once()
    assert "JASPRIT BUMRAH" in ctx.bot.send_photo.call_args.kwargs["caption"]

    # 3. Multi-format inline keyboard shows ONLY formats where player exists & user owns (ODI & TEST)
    ctx.bot.send_photo.reset_mock()
    ctx.args = ["Virat", "Kohli"]
    msg_multi = SimpleNamespace(chat_id=10, message_id=3, reply_text=AsyncMock())
    await flex_command(SimpleNamespace(effective_message=msg_multi, effective_user=user_101), ctx)
    reply_markup = msg_multi.reply_text.call_args.kwargs["reply_markup"]
    button_labels = [btn.text for row in reply_markup.inline_keyboard for btn in row]
    assert button_labels == ["ODI", "TEST"]
    odi_cb_data = reply_markup.inline_keyboard[0][0].callback_data
    test_cb_data = reply_markup.inline_keyboard[0][1].callback_data

    # 4. Clicking ODI displays card once; duplicate query ID & second click on ODI do NOT resend.
    selector_msg = SimpleNamespace(
        chat_id=10, message_id=99, reply_markup=reply_markup
    )
    query_odi_1 = SimpleNamespace(
        id="qid-1",
        data=odi_cb_data,
        from_user=user_101,
        message=selector_msg,
        answer=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
    )
    await flex_format_callback(SimpleNamespace(callback_query=query_odi_1), ctx)
    assert ctx.bot.send_photo.await_count == 1
    assert "FORMAT:</b> ODI" in ctx.bot.send_photo.call_args.kwargs["caption"]

    # Duplicate callback query ID replay
    query_odi_replay = SimpleNamespace(
        id="qid-1",
        data=odi_cb_data,
        from_user=user_101,
        message=selector_msg,
        answer=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
    )
    await flex_format_callback(SimpleNamespace(callback_query=query_odi_replay), ctx)
    assert ctx.bot.send_photo.await_count == 1

    # Second distinct tap on already-selected ODI button
    query_odi_2 = SimpleNamespace(
        id="qid-2",
        data=odi_cb_data,
        from_user=user_101,
        message=selector_msg,
        answer=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
    )
    await flex_format_callback(SimpleNamespace(callback_query=query_odi_2), ctx)
    assert ctx.bot.send_photo.await_count == 1

    # Clicking TEST on the same selector works normally
    query_test = SimpleNamespace(
        id="qid-3",
        data=test_cb_data,
        from_user=user_101,
        message=selector_msg,
        answer=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
    )
    await flex_format_callback(SimpleNamespace(callback_query=query_test), ctx)
    assert ctx.bot.send_photo.await_count == 2
    assert "FORMAT:</b> TEST" in ctx.bot.send_photo.call_args.kwargs["caption"]


@pytest.mark.asyncio
async def test_flex_fuzzy_suggestion_and_missing_image_fallback(tmp_path: Path) -> None:
    ctx = _build_context(tmp_path)
    dm: DatasetManager = ctx.bot_data["dataset_manager"]
    cm: CollectionManager = ctx.bot_data["collection_manager"]
    await dm.add_player("odi", _sample_player("Virat Kohli", image="https://bad.invalid/missing.png"))
    await cm.grant_card(101, "Virat Kohli", "odi")
    user_101 = SimpleNamespace(id=101, username="u101", full_name="User 101")

    # Fuzzy match suggestion
    ctx.args = ["Virat", "Kholi"]
    msg = SimpleNamespace(chat_id=55, message_id=10, reply_text=AsyncMock())
    await flex_command(SimpleNamespace(effective_message=msg, effective_user=user_101), ctx)
    markup = msg.reply_text.call_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].text == "Virat Kohli"
    sug_data = markup.inline_keyboard[0][0].callback_data

    # Force send_photo to fail (missing image) -> gracefully falls back to send_message!
    ctx.bot.send_photo = AsyncMock(side_effect=BadRequest("Wrong HTTP URL"))
    sug_msg = SimpleNamespace(chat_id=55, message_id=11, reply_markup=markup)
    sug_query = SimpleNamespace(
        id="sug-1",
        data=sug_data,
        from_user=user_101,
        message=sug_msg,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await flex_suggestion_callback(SimpleNamespace(callback_query=sug_query), ctx)
    ctx.bot.send_message.assert_awaited_once()
    sent_text = ctx.bot.send_message.call_args.kwargs["text"]
    assert "VIRAT KOHLI" in sent_text
    assert "Player image unavailable" in sent_text


@pytest.mark.asyncio
async def test_players_filter_callback_switches_formats(tmp_path: Path) -> None:
    ctx = _build_context(tmp_path, owner_id=7074080974)
    dm: DatasetManager = ctx.bot_data["dataset_manager"]
    await dm.add_player("odi", _sample_player("Virat Kohli"))
    await dm.add_player("ipl", _sample_player("MS Dhoni"))

    owner = SimpleNamespace(id=7074080974)
    non_admin = SimpleNamespace(id=999)

    msg = SimpleNamespace(chat_id=1, message_id=5, reply_text=AsyncMock())
    await players_command(SimpleNamespace(effective_message=msg, effective_user=owner), ctx)
    markup = msg.reply_text.call_args.kwargs["reply_markup"]

    filter_msg = SimpleNamespace(chat_id=1, message_id=6, reply_markup=markup)
    deny_q = SimpleNamespace(
        id="plr-deny",
        data="plr:ipl",
        from_user=non_admin,
        message=filter_msg,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await players_filter_callback(SimpleNamespace(callback_query=deny_q), ctx)
    assert deny_q.answer.call_args.kwargs.get("show_alert") is True

    query = SimpleNamespace(
        id="plr-1",
        data="plr:ipl",
        from_user=owner,
        message=filter_msg,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await players_filter_callback(SimpleNamespace(callback_query=query), ctx)
    edited_text = query.edit_message_text.call_args.kwargs["text"]
    assert "MS Dhoni" in edited_text
    assert "Virat Kohli" not in edited_text


@pytest.mark.asyncio
async def test_addplayer_auth_upload_duplicate_and_rollback(tmp_path: Path) -> None:
    mock_uploader = SimpleNamespace(
        upload_image=AsyncMock(
            return_value=UploadResult(
                raw_url="https://raw.githubusercontent.com/minimalar/cricpics/main/players/vk_odi.jpg",
                remote_path="players/vk_odi.jpg",
                sha="sha123",
            )
        ),
        delete_file=AsyncMock(return_value=True),
    )
    ctx = _build_context(tmp_path, owner_id=7074080974, uploader=mock_uploader)

    # 1. Unauthorized user rejected
    unauth_msg = SimpleNamespace(chat_id=1, reply_text=AsyncMock())
    res = await addplayer_command(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=999),
            effective_message=unauth_msg,
        ),
        ctx,
    )
    assert res == ConversationHandler.END
    assert "Unauthorized" in unauth_msg.reply_text.call_args.args[0]

    # 2. Owner promotes user 42 via /promote reply; non-owner cannot promote
    non_owner_promote_msg = SimpleNamespace(
        chat_id=1, reply_to_message=None, entities=(), reply_text=AsyncMock()
    )
    ctx.args = ["42"]
    await promote_command(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=999),
            effective_message=non_owner_promote_msg,
        ),
        ctx,
    )
    assert "Only the bot owner" in non_owner_promote_msg.reply_text.call_args.args[0]

    owner_promote_msg = SimpleNamespace(
        chat_id=1,
        reply_to_message=SimpleNamespace(
            from_user=SimpleNamespace(
                id=42, username="helper_admin", full_name="Helper Admin", is_bot=False
            )
        ),
        entities=(),
        reply_text=AsyncMock(),
    )
    ctx.args = []
    await promote_command(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=7074080974),
            effective_message=owner_promote_msg,
        ),
        ctx,
    )
    assert "Promoted" in owner_promote_msg.reply_text.call_args.args[0]

    # Promoted admin can view /admins and run /addplayer
    admins_msg = SimpleNamespace(chat_id=1, reply_text=AsyncMock())
    await admins_command(
        SimpleNamespace(effective_user=SimpleNamespace(id=42), effective_message=admins_msg),
        ctx,
    )
    assert "7074080974" in admins_msg.reply_text.call_args.args[0]
    assert "42" in admins_msg.reply_text.call_args.args[0]

    # Promoted admin cannot /demote or /promote
    admin_demote_attempt = SimpleNamespace(
        chat_id=1, reply_to_message=None, entities=(), reply_text=AsyncMock()
    )
    ctx.args = ["7074080974"]
    await demote_command(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=42),
            effective_message=admin_demote_attempt,
        ),
        ctx,
    )
    assert "Only the bot owner" in admin_demote_attempt.reply_text.call_args.args[0]

    # 3. Promoted admin /addplayer command enters WAITING_FOR_PLAYER_PHOTO
    admin_msg = SimpleNamespace(
        chat_id=1, reply_to_message=None, reply_text=AsyncMock()
    )
    state = await addplayer_command(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=42),
            effective_message=admin_msg,
        ),
        ctx,
    )
    assert state == WAITING_FOR_PLAYER_PHOTO

    # 4. Valid admin photo + caption uploads to GitHub and saves to odi_players.json
    tg_file = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(b"\xff\xd8\xffimg")))
    ctx.bot.get_file = AsyncMock(return_value=tg_file)

    photo_msg = SimpleNamespace(
        chat_id=1,
        photo=[SimpleNamespace(file_id="file-high")],
        document=None,
        caption=VALID_CAPTION,
        reply_text=AsyncMock(),
    )
    end_state = await addplayer_photo_handler(
        SimpleNamespace(effective_user=SimpleNamespace(id=42), effective_message=photo_msg),
        ctx,
    )
    assert end_state == ConversationHandler.END
    assert "Player Registered Successfully" in photo_msg.reply_text.call_args.args[0]
    mock_uploader.upload_image.assert_awaited_once()

    dm: DatasetManager = ctx.bot_data["dataset_manager"]
    odi = await dm.read_players("odi")
    assert len(odi) == 1
    assert odi[0]["name"] == "Virat Kohli"

    # 4. Duplicate registration blocked BEFORE GitHub upload!
    mock_uploader.upload_image.reset_mock()
    dup_msg = SimpleNamespace(
        chat_id=1,
        photo=[SimpleNamespace(file_id="file-high")],
        document=None,
        caption=VALID_CAPTION,
        reply_text=AsyncMock(),
    )
    await addplayer_photo_handler(
        SimpleNamespace(effective_user=SimpleNamespace(id=42), effective_message=dup_msg),
        ctx,
    )
    assert "already exists" in dup_msg.reply_text.call_args.args[0]
    mock_uploader.upload_image.assert_not_called()

    # 5. Guided mode stays in WAITING_FOR_PLAYER_PHOTO on validation error
    bad_guided_msg = SimpleNamespace(
        chat_id=1,
        photo=[SimpleNamespace(file_id="file-high")],
        document=None,
        caption="Name: Incomplete Player",
        reply_text=AsyncMock(),
    )
    retry_state = await addplayer_photo_handler(
        SimpleNamespace(effective_user=SimpleNamespace(id=42), effective_message=bad_guided_msg),
        ctx,
    )
    assert retry_state == WAITING_FOR_PLAYER_PHOTO
    assert "Validation failed" in bad_guided_msg.reply_text.call_args.args[0]

    # 6. GitHub upload failure does not touch dataset
    t20_caption = VALID_CAPTION.replace("Format: ODI", "Format: T20")
    mock_uploader.upload_image = AsyncMock(side_effect=GitHubUploadError("Upload timeout"))
    fail_gh_msg = SimpleNamespace(
        chat_id=1,
        photo=[SimpleNamespace(file_id="file-high")],
        document=None,
        caption=t20_caption,
        reply_text=AsyncMock(),
    )
    await addplayer_photo_handler(
        SimpleNamespace(effective_user=SimpleNamespace(id=42), effective_message=fail_gh_msg),
        ctx,
    )
    assert "Image upload failed" in fail_gh_msg.reply_text.call_args.args[0]
    assert await dm.read_players("t20") == []

    # 7. Dataset write failure triggers GitHub delete_file rollback
    mock_uploader.upload_image = AsyncMock(
        return_value=UploadResult(
            raw_url="https://raw.githubusercontent.com/minimalar/cricpics/main/players/vk_t20.jpg",
            remote_path="players/vk_t20.jpg",
            sha="sha-rollback",
        )
    )
    mock_uploader.delete_file.reset_mock()

    async def broken_add(*_args, **_kwargs):
        raise OSError("Disk full")

    dm.add_player = broken_add  # type: ignore[method-assign]
    fail_ds_msg = SimpleNamespace(
        chat_id=1,
        photo=[SimpleNamespace(file_id="file-high")],
        document=None,
        caption=t20_caption,
        reply_text=AsyncMock(),
    )
    await addplayer_photo_handler(
        SimpleNamespace(effective_user=SimpleNamespace(id=42), effective_message=fail_ds_msg),
        ctx,
    )
    mock_uploader.delete_file.assert_awaited_once_with("players/vk_t20.jpg", "sha-rollback")
    assert "rolled back" in fail_ds_msg.reply_text.call_args.args[0]

    # 8. Owner demotes user 42 by @username; user 42 loses /addplayer access immediately
    owner_demote_msg = SimpleNamespace(
        chat_id=1, reply_to_message=None, entities=(), reply_text=AsyncMock()
    )
    ctx.args = ["@helper_admin"]
    await demote_command(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=7074080974),
            effective_message=owner_demote_msg,
        ),
        ctx,
    )
    assert "Demoted" in owner_demote_msg.reply_text.call_args.args[0]

    revoked_msg = SimpleNamespace(chat_id=1, reply_to_message=None, reply_text=AsyncMock())
    revoked_state = await addplayer_command(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=42),
            effective_message=revoked_msg,
        ),
        ctx,
    )
    assert revoked_state == ConversationHandler.END
    assert "Unauthorized" in revoked_msg.reply_text.call_args.args[0]
