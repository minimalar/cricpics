"""Admin-only `/editplayer` handler for updating an existing player's image or stats."""

from __future__ import annotations

import html
import logging

from telegram import Message, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from config import FORMAT_LABELS
from handlers import (
    get_admin_manager,
    get_dataset_manager,
    get_github_uploader,
    get_settings,
)
from services.admin_manager import AdminStorageError
from services.dataset_manager import (
    DatasetError,
    DuplicatePlayerError,
    PlayerNotFoundError,
)
from services.github_upload import GitHubUploadError, UploadResult
from services.role_detection import analyze_player
from utils.formatting import format_editplayer_guide
from utils.validators import ValidationError, parse_editplayer_caption

logger = logging.getLogger(__name__)

WAITING_FOR_EDIT_INPUT = 1

_MIME_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
}


def _extract_image_source(message: Message | None) -> tuple[str | None, str | None]:
    if message is None:
        return None, None
    if message.photo:
        return message.photo[-1].file_id, ".jpg"
    if message.document:
        mime = (message.document.mime_type or "").casefold()
        if mime.startswith("image/"):
            return message.document.file_id, _MIME_TO_EXT.get(mime, ".png")
    return None, None


async def _reject_if_not_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    admin_manager = get_admin_manager(context)
    user = update.effective_user
    message = update.effective_message
    user_id = user.id if user else None

    try:
        authorized = await admin_manager.is_admin(user_id)
    except AdminStorageError as exc:
        logger.error("Failed checking admin authorization in /editplayer: %s", exc)
        if message is not None:
            await message.reply_text(
                "❌ Unable to verify administrator permissions right now.",
                parse_mode=ParseMode.HTML,
            )
        return True

    if authorized:
        return False

    logger.warning("Unauthorized /editplayer attempt by user_id=%s", user_id or "unknown")
    if message is not None:
        await message.reply_text(
            "⛔ Unauthorized: This command is restricted to the bot owner and promoted administrators.",
            parse_mode=ParseMode.HTML,
        )
    return True


async def _process_player_edit(
    *,
    reply_target: Message,
    payload_text: str,
    file_id: str | None,
    preferred_ext: str | None,
    context: ContextTypes.DEFAULT_TYPE,
) -> bool:
    """Validate partial edit, upload new image if provided, and atomically update JSON."""
    cfg = get_settings(context)
    dataset_manager = get_dataset_manager(context)
    github_uploader = get_github_uploader(context)

    try:
        patch = parse_editplayer_caption(payload_text)
    except ValidationError as exc:
        await reply_target.reply_text(
            f"❌ <b>Validation failed:</b>\n<pre>{html.escape(str(exc))}</pre>",
            parse_mode=ParseMode.HTML,
        )
        return False

    if file_id is None and not patch.has_stat_changes:
        await reply_target.reply_text(
            "❌ No changes specified. Attach a new photo and/or include at least one field "
            "to update (e.g. <code>Fielding: 96</code>, <code>Batting:</code>, <code>Bowling:</code>).",
            parse_mode=ParseMode.HTML,
        )
        return False

    fmt_label = FORMAT_LABELS.get(patch.format, patch.format.upper())
    try:
        existing = await dataset_manager.get_player(patch.format, patch.name)
    except DatasetError as exc:
        logger.error("Dataset read failed in /editplayer: %s", exc)
        await reply_target.reply_text(
            "❌ Failed to read player dataset. Update aborted.",
            parse_mode=ParseMode.HTML,
        )
        return False

    if existing is None:
        await reply_target.reply_text(
            f"⚠️ <b>{html.escape(patch.name)}</b> was not found in <b>{fmt_label}</b>.\n"
            "Use <code>/addplayer</code> to register a new player.",
            parse_mode=ParseMode.HTML,
        )
        return False

    if patch.new_name is not None and patch.new_name.casefold() != existing["name"].casefold():
        if await dataset_manager.player_exists(patch.format, patch.new_name):
            await reply_target.reply_text(
                f"⚠️ Cannot rename to <b>{html.escape(patch.new_name)}</b>: "
                f"a player with that name already exists in <b>{fmt_label}</b>.",
                parse_mode=ParseMode.HTML,
            )
            return False

    upload_result: UploadResult | None = None
    if file_id is not None:
        try:
            tg_file = await context.bot.get_file(file_id)
            image_bytes = bytes(await tg_file.download_as_bytearray())
        except (TelegramError, OSError) as exc:
            logger.error("Failed downloading Telegram photo in /editplayer: %s", exc)
            await reply_target.reply_text(
                "❌ Failed to download the new photo from Telegram. Please try again.",
                parse_mode=ParseMode.HTML,
            )
            return False

        if not image_bytes:
            await reply_target.reply_text(
                "❌ Downloaded image file was empty. Please send a valid image.",
                parse_mode=ParseMode.HTML,
            )
            return False

        target_name = patch.new_name or existing["name"]
        try:
            upload_result = await github_uploader.upload_image(
                image_bytes,
                target_name,
                patch.format,
                ext=preferred_ext,
            )
        except GitHubUploadError as exc:
            logger.error("GitHub upload failed during /editplayer for '%s': %s", target_name, exc)
            await reply_target.reply_text(
                f"❌ <b>Image upload failed:</b> {html.escape(str(exc))}",
                parse_mode=ParseMode.HTML,
            )
            return False

    old_image_url = str(existing.get("image", "")).strip()
    try:
        merged_record, changes = patch.apply_to(
            existing,
            new_image_url=upload_result.raw_url if upload_result else None,
        )
        saved_record = await dataset_manager.update_player(
            patch.format,
            existing["name"],
            merged_record,
        )
        from services.players_registry import upsert_master_player

        upsert_master_player(
            patch.format,
            saved_record,
            previous_name=existing["name"],
            thresholds=cfg.thresholds,
        )
    except (DuplicatePlayerError, PlayerNotFoundError, ValidationError, DatasetError, Exception) as exc:
        logger.exception("Dataset update failed in /editplayer for '%s': %s", patch.name, exc)
        if upload_result is not None:
            await github_uploader.delete_file(upload_result.remote_path, upload_result.sha)
        await reply_target.reply_text(
            f"❌ Failed to update player record: {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
        )
        return False

    if upload_result is not None and old_image_url and old_image_url != upload_result.raw_url:
        await github_uploader.delete_file_by_raw_url(old_image_url)

    analysis = analyze_player(saved_record, thresholds=cfg.thresholds)
    changes_text = "\n".join(f"• {html.escape(item)}" for item in changes)
    await reply_target.reply_text(
        "✅ <b>Player Updated Successfully</b>\n\n"
        f"<b>Player:</b> {html.escape(saved_record['name'])}\n"
        f"<b>Format:</b> {fmt_label}\n"
        f"<b>Detected Role:</b> {html.escape(analysis.role)}\n"
        f"<b>Changes:</b>\n{changes_text}\n"
        f"<b>Image URL:</b> {html.escape(saved_record['image'])}",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    return True


async def editplayer_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Entry handler for `/editplayer` text command (one-shot, reply-to-photo, or guided)."""
    if await _reject_if_not_admin(update, context):
        return ConversationHandler.END

    message = update.effective_message
    if message is None:
        return ConversationHandler.END

    raw_text = (message.text or "").strip()
    parts = raw_text.split(None, 1)
    has_body = len(parts) > 1 and bool(parts[1].strip())

    if message.reply_to_message:
        file_id, ext = _extract_image_source(message.reply_to_message)
        payload = raw_text if has_body else (message.reply_to_message.caption or "")
        if file_id or has_body:
            await _process_player_edit(
                reply_target=message,
                payload_text=payload,
                file_id=file_id,
                preferred_ext=ext,
                context=context,
            )
            return ConversationHandler.END

    if has_body:
        await _process_player_edit(
            reply_target=message,
            payload_text=raw_text,
            file_id=None,
            preferred_ext=None,
            context=context,
        )
        return ConversationHandler.END

    await message.reply_text(
        format_editplayer_guide(),
        parse_mode=ParseMode.HTML,
    )
    return WAITING_FOR_EDIT_INPUT


async def editplayer_photo_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Handle a photo/image document sent with `/editplayer` caption or in guided mode."""
    if await _reject_if_not_admin(update, context):
        return ConversationHandler.END

    message = update.effective_message
    if message is None:
        return ConversationHandler.END

    caption = (message.caption or "").strip()
    is_oneshot = caption.casefold().startswith("/editplayer")
    file_id, ext = _extract_image_source(message)

    if not caption:
        await message.reply_text(
            "❌ Photo caption is missing. Include at least <code>Name:</code> and <code>Format:</code>"
            + ("." if is_oneshot else ", or send <code>/cancel</code>."),
            parse_mode=ParseMode.HTML,
        )
        return ConversationHandler.END if is_oneshot else WAITING_FOR_EDIT_INPUT

    succeeded = await _process_player_edit(
        reply_target=message,
        payload_text=caption,
        file_id=file_id,
        preferred_ext=ext,
        context=context,
    )
    if not succeeded and not is_oneshot:
        return WAITING_FOR_EDIT_INPUT
    return ConversationHandler.END


async def editplayer_text_followup_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Handle a plain-text stat patch sent in guided `/editplayer` mode."""
    if await _reject_if_not_admin(update, context):
        return ConversationHandler.END

    message = update.effective_message
    if message is None or not message.text:
        return WAITING_FOR_EDIT_INPUT

    succeeded = await _process_player_edit(
        reply_target=message,
        payload_text=message.text,
        file_id=None,
        preferred_ext=None,
        context=context,
    )
    return ConversationHandler.END if succeeded else WAITING_FOR_EDIT_INPUT


async def editplayer_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancel guided `/editplayer` flow."""
    message = update.effective_message
    if message is not None:
        await message.reply_text("Player edit cancelled.")
    return ConversationHandler.END


def build_editplayer_conversation_handler() -> ConversationHandler:
    """Create the ConversationHandler supporting one-shot and guided `/editplayer` flows."""
    photo_or_image_doc = filters.PHOTO | filters.Document.IMAGE
    edit_caption_filter = filters.CaptionRegex(r"^/editplayer(?:@\w+)?(?:\s|$)")
    exclude_add_caption = ~filters.CaptionRegex(r"^/addplayer(?:@\w+)?(?:\s|$)")

    return ConversationHandler(
        entry_points=[
            MessageHandler(
                photo_or_image_doc & edit_caption_filter,
                editplayer_photo_handler,
            ),
            CommandHandler("editplayer", editplayer_command),
        ],
        states={
            WAITING_FOR_EDIT_INPUT: [
                MessageHandler(
                    photo_or_image_doc & exclude_add_caption,
                    editplayer_photo_handler,
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    editplayer_text_followup_handler,
                ),
            ]
        },
        fallbacks=[
            CommandHandler("cancel", editplayer_cancel),
        ],
        allow_reentry=True,
        name="editplayer_conversation",
    )
