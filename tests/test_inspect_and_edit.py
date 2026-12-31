"""Tests for admin-only /inspect and /editplayer flows, partial patches, and cleanup."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from telegram.ext import ConversationHandler

from config import Settings
from handlers import CallbackDeduplicator
from handlers.editplayer import (
    WAITING_FOR_EDIT_INPUT,
    editplayer_command,
    editplayer_photo_handler,
    editplayer_text_followup_handler,
)
from handlers.inspect import (
    inspect_command,
    inspect_format_callback,
    inspect_suggestion_callback,
)
from services.admin_manager import AdminManager
from services.dataset_manager import (
    DatasetManager,
    DuplicatePlayerError,
    PlayerNotFoundError,
)
from services.github_upload import GitHubUploader, UploadResult
from services.role_detection import analyze_player
from utils.formatting import format_inspect_card
from utils.validators import ValidationError, parse_editplayer_caption


def _sample_player(
    name: str = "Virat Kohli",
    image: str = "https://raw.githubusercontent.com/minimalar/cricpics/main/players/vk_old.png",
) -> dict:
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


def _build_ctx(tmp_path: Path, *, owner_id: int = 7074080974, uploader=None):
    admins_file = tmp_path / "admins.json"
    cfg = Settings(
        telegram_bot_token="123456:TESTTOKEN",
        owner_id=owner_id,
        admins_file=admins_file,
        github_token="ghp_test",
        datasets_dir=tmp_path,
    )
    dm = DatasetManager(datasets_dir=tmp_path)
    dm.ensure_datasets_exist()
    am = AdminManager(owner_id=owner_id, admins_file=admins_file)
    am.ensure_initialized()

    bot = SimpleNamespace(
        send_photo=AsyncMock(),
        send_message=AsyncMock(),
        get_file=AsyncMock(),
    )
    return SimpleNamespace(
        bot=bot,
        args=[],
        bot_data={
            "settings": cfg,
            "dataset_manager": dm,
            "admin_manager": am,
            "github_uploader": uploader or SimpleNamespace(),
            "callback_dedup": CallbackDeduplicator(),
        },
    )


def test_parse_editplayer_caption_partial_and_inline_syntax() -> None:
    patch = parse_editplayer_caption(
        """/editplayer
Name: Virat Kohli
Format: ODI

Batting:
3: 98
5: 55

Bowling Medium: 30
Fielding: 97"""
    )
    assert patch.name == "Virat Kohli"
    assert patch.format == "odi"
    assert patch.batting_positions == {"3": 98, "5": 55}
    assert patch.bowling_styles == {"medium": 30}
    assert patch.fielding == 97
    assert patch.has_stat_changes

    merged, changes = patch.apply_to(_sample_player())
    assert merged["batting_positions"]["3"] == 98
    assert merged["batting_positions"]["5"] == 55
    assert merged["batting_positions"]["2"] == 75  # unchanged
    assert merged["bowling"]["styles"]["medium"] == 30
    assert merged["fielding"] == 97
    assert merged["image"].endswith("vk_old.png")
    assert len(changes) == 3

    image_only = parse_editplayer_caption("Name: Virat Kohli\nFormat: Test")
    assert not image_only.has_stat_changes

    with pytest.raises(ValidationError):
        parse_editplayer_caption("/editplayer\nName: Virat Kohli")


@pytest.mark.asyncio
async def test_dataset_update_player_and_rename_guards(tmp_path: Path) -> None:
    dm = DatasetManager(datasets_dir=tmp_path)
    dm.ensure_datasets_exist()
    await dm.add_player("odi", _sample_player("Virat Kohli"))
    await dm.add_player("odi", _sample_player("Rohit Sharma"))

    with pytest.raises(PlayerNotFoundError):
        await dm.update_player("odi", "Unknown", _sample_player("Unknown"))

    with pytest.raises(DuplicatePlayerError):
        await dm.update_player("odi", "Virat Kohli", _sample_player("Rohit Sharma"))

    updated = _sample_player("Virat Kohli")
    updated["fielding"] = 99
    saved = await dm.update_player("odi", "virat kohli", updated)
    assert saved["fielding"] == 99
    loaded = await dm.get_player("odi", "Virat Kohli")
    assert loaded is not None
    assert loaded["fielding"] == 99


@pytest.mark.asyncio
async def test_github_delete_file_by_raw_url(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.method == "GET":
            return httpx.Response(200, json={"sha": "oldsha99"})
        if request.method == "DELETE":
            return httpx.Response(200, json={"commit": {"sha": "delsha"}})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def mock_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)

    uploader = GitHubUploader(
        token="tok",
        owner="minimalar",
        repo="cricpics",
        branch="main",
        image_dir="players",
    )
    ok = await uploader.delete_file_by_raw_url(
        "https://raw.githubusercontent.com/minimalar/cricpics/main/players/vk_old.png"
    )
    assert ok is True
    assert calls[0][0] == "GET"
    assert calls[1][0] == "DELETE"

    # External URL outside repo should safely return False without API calls.
    calls.clear()
    assert await uploader.delete_file_by_raw_url("https://example.com/other.png") is False
    assert calls == []


def test_format_inspect_card_includes_all_ratings() -> None:
    player = _sample_player("Virat Kohli")
    analysis = analyze_player(player)
    text = format_inspect_card(player, "odi", analysis)
    assert "INSPECT: VIRAT KOHLI" in text
    assert "1: 10 | 2: 75 | 3: 100 | 4: 85" in text
    assert "Fielding:</b> 95" in text
    assert "Wicketkeeping:</b> 0" in text
    assert "vk_old.png" in text


@pytest.mark.asyncio
async def test_inspect_command_admin_only_and_callbacks(tmp_path: Path) -> None:
    ctx = _build_ctx(tmp_path)
    dm: DatasetManager = ctx.bot_data["dataset_manager"]
    am: AdminManager = ctx.bot_data["admin_manager"]
    await am.promote(42, username="mod")
    await dm.add_player("odi", _sample_player("Virat Kohli"))
    await dm.add_player("test", _sample_player("Virat Kohli"))

    # Non-admin rejected on /inspect
    unauth_msg = SimpleNamespace(chat_id=1, message_id=1, reply_text=AsyncMock())
    ctx.args = ["Virat", "Kohli"]
    await inspect_command(
        SimpleNamespace(effective_user=SimpleNamespace(id=999), effective_message=unauth_msg),
        ctx,
    )
    assert "Unauthorized" in unauth_msg.reply_text.call_args.args[0]

    # Promoted admin /inspect multi-format shows format keyboard
    admin_msg = SimpleNamespace(chat_id=1, message_id=2, reply_text=AsyncMock())
    await inspect_command(
        SimpleNamespace(effective_user=SimpleNamespace(id=42), effective_message=admin_msg),
        ctx,
    )
    markup = admin_msg.reply_text.call_args.kwargs["reply_markup"]
    odi_cb_data = markup.inline_keyboard[0][0].callback_data
    assert odi_cb_data.startswith("ins:odi:")

    # Non-admin cannot click admin's /inspect callback button
    sel_msg = SimpleNamespace(chat_id=1, message_id=20, reply_markup=markup)
    non_admin_q = SimpleNamespace(
        id="iq-0",
        data=odi_cb_data,
        from_user=SimpleNamespace(id=999),
        message=sel_msg,
        answer=AsyncMock(),
    )
    await inspect_format_callback(SimpleNamespace(callback_query=non_admin_q), ctx)
    assert non_admin_q.answer.call_args.kwargs.get("show_alert") is True
    ctx.bot.send_photo.assert_not_called()

    # Admin clicking callback displays full inspect ratings
    admin_q = SimpleNamespace(
        id="iq-1",
        data=odi_cb_data,
        from_user=SimpleNamespace(id=42),
        message=sel_msg,
        answer=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
    )
    await inspect_format_callback(SimpleNamespace(callback_query=admin_q), ctx)
    ctx.bot.send_photo.assert_awaited_once()
    caption = ctx.bot.send_photo.call_args.kwargs["caption"]
    assert "INSPECT: VIRAT KOHLI" in caption
    assert "Fielding:</b> 95" in caption

    # Fuzzy suggestion /inspect works for admin
    ctx.args = ["Virat", "Kholi"]
    fuzzy_msg = SimpleNamespace(chat_id=1, message_id=3, reply_text=AsyncMock())
    await inspect_command(
        SimpleNamespace(effective_user=SimpleNamespace(id=7074080974), effective_message=fuzzy_msg),
        ctx,
    )
    sug_markup = fuzzy_msg.reply_text.call_args.kwargs["reply_markup"]
    sug_data = sug_markup.inline_keyboard[0][0].callback_data
    assert sug_data.startswith("ins_sug:")

    sug_q = SimpleNamespace(
        id="isug-1",
        data=sug_data,
        from_user=SimpleNamespace(id=7074080974),
        message=SimpleNamespace(chat_id=1, message_id=21, reply_markup=sug_markup),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await inspect_suggestion_callback(SimpleNamespace(callback_query=sug_q), ctx)
    assert "Select Format to Inspect" in sug_q.edit_message_text.call_args.kwargs["text"]


@pytest.mark.asyncio
async def test_editplayer_stats_image_swap_guided_and_rollback(tmp_path: Path) -> None:
    mock_uploader = SimpleNamespace(
        upload_image=AsyncMock(
            return_value=UploadResult(
                raw_url="https://raw.githubusercontent.com/minimalar/cricpics/main/players/vk_new.jpg",
                remote_path="players/vk_new.jpg",
                sha="newsha123",
            )
        ),
        delete_file=AsyncMock(return_value=True),
        delete_file_by_raw_url=AsyncMock(return_value=True),
    )
    ctx = _build_ctx(tmp_path, uploader=mock_uploader)
    dm: DatasetManager = ctx.bot_data["dataset_manager"]
    await dm.add_player("odi", _sample_player("Virat Kohli"))

    # 1. Non-admin rejected
    unauth_msg = SimpleNamespace(
        chat_id=1,
        text="/editplayer\nName: Virat Kohli\nFormat: ODI\nFielding: 99",
        reply_to_message=None,
        reply_text=AsyncMock(),
    )
    res = await editplayer_command(
        SimpleNamespace(effective_user=SimpleNamespace(id=555), effective_message=unauth_msg),
        ctx,
    )
    assert res == ConversationHandler.END
    assert "Unauthorized" in unauth_msg.reply_text.call_args.args[0]

    # 2. One-shot stat update only (no GitHub upload called, other fields preserved)
    stat_msg = SimpleNamespace(
        chat_id=1,
        text="/editplayer\nName: Virat Kohli\nFormat: ODI\nBatting:\n3: 96\nFielding: 98",
        reply_to_message=None,
        reply_text=AsyncMock(),
    )
    await editplayer_command(
        SimpleNamespace(effective_user=SimpleNamespace(id=7074080974), effective_message=stat_msg),
        ctx,
    )
    assert "Player Updated Successfully" in stat_msg.reply_text.call_args.args[0]
    mock_uploader.upload_image.assert_not_called()

    updated = await dm.get_player("odi", "Virat Kohli")
    assert updated is not None
    assert updated["batting_positions"]["3"] == 96
    assert updated["batting_positions"]["2"] == 75
    assert updated["fielding"] == 98
    assert updated["image"].endswith("vk_old.png")

    # 3. Photo-only swap uploads new image, updates JSON, and cleans up old image
    tg_file = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(b"\xff\xd8\xffnew")))
    ctx.bot.get_file = AsyncMock(return_value=tg_file)
    photo_msg = SimpleNamespace(
        chat_id=1,
        photo=[SimpleNamespace(file_id="new-photo-id")],
        document=None,
        caption="/editplayer\nName: Virat Kohli\nFormat: ODI",
        reply_text=AsyncMock(),
    )
    await editplayer_photo_handler(
        SimpleNamespace(effective_user=SimpleNamespace(id=7074080974), effective_message=photo_msg),
        ctx,
    )
    assert "Player Updated Successfully" in photo_msg.reply_text.call_args.args[0]
    mock_uploader.upload_image.assert_awaited_once()
    mock_uploader.delete_file_by_raw_url.assert_awaited_once_with(
        "https://raw.githubusercontent.com/minimalar/cricpics/main/players/vk_old.png"
    )
    after_photo = await dm.get_player("odi", "Virat Kohli")
    assert after_photo is not None
    assert after_photo["image"].endswith("vk_new.jpg")
    assert after_photo["fielding"] == 98  # stat edit preserved!

    # 4. Missing player fails BEFORE GitHub upload
    mock_uploader.upload_image.reset_mock()
    missing_msg = SimpleNamespace(
        chat_id=1,
        photo=[SimpleNamespace(file_id="new-photo-id")],
        document=None,
        caption="/editplayer\nName: Nonexistent Player\nFormat: ODI",
        reply_text=AsyncMock(),
    )
    await editplayer_photo_handler(
        SimpleNamespace(effective_user=SimpleNamespace(id=7074080974), effective_message=missing_msg),
        ctx,
    )
    assert "was not found" in missing_msg.reply_text.call_args.args[0]
    mock_uploader.upload_image.assert_not_called()

    # 5. Guided mode enters WAITING_FOR_EDIT_INPUT and accepts text followup
    guide_msg = SimpleNamespace(
        chat_id=1, text="/editplayer", reply_to_message=None, reply_text=AsyncMock()
    )
    state = await editplayer_command(
        SimpleNamespace(effective_user=SimpleNamespace(id=7074080974), effective_message=guide_msg),
        ctx,
    )
    assert state == WAITING_FOR_EDIT_INPUT

    followup_msg = SimpleNamespace(
        chat_id=1,
        text="Name: Virat Kohli\nFormat: ODI\nWicketkeeping: 5",
        reply_text=AsyncMock(),
    )
    end_state = await editplayer_text_followup_handler(
        SimpleNamespace(effective_user=SimpleNamespace(id=7074080974), effective_message=followup_msg),
        ctx,
    )
    assert end_state == ConversationHandler.END
    final_rec = await dm.get_player("odi", "Virat Kohli")
    assert final_rec is not None
    assert final_rec["wicketkeeping"] == 5

    # 6. Dataset update failure rolls back newly uploaded image
    mock_uploader.upload_image.reset_mock()
    mock_uploader.delete_file.reset_mock()

    async def broken_update(*_args, **_kwargs):
        raise OSError("Disk full")

    dm.update_player = broken_update  # type: ignore[method-assign]
    fail_msg = SimpleNamespace(
        chat_id=1,
        photo=[SimpleNamespace(file_id="new-photo-id")],
        document=None,
        caption="/editplayer\nName: Virat Kohli\nFormat: ODI",
        reply_text=AsyncMock(),
    )
    await editplayer_photo_handler(
        SimpleNamespace(effective_user=SimpleNamespace(id=7074080974), effective_message=fail_msg),
        ctx,
    )
    mock_uploader.delete_file.assert_awaited_once_with("players/vk_new.jpg", "newsha123")
