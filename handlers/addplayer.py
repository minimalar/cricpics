"""Admin-only `/addplayer` photo-caption registration handler."""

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
from handlers import get_admin_manager, get_dataset_manager, get_github_uploader, get_settings
from services.admin_manager import AdminStorageError
from services.dataset_manager import DatasetError, DuplicatePlayerError
from services.github_upload import GitHubUploadError
from services.role_detection import analyze_player
from utils.formatting import format_addplayer_guide
from utils.validators import ValidationError, parse_addplayer_caption

logger = logging.getLogger(__name__)

WAITING_FOR_PLAYER_PHOTO = 1

_MIME_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
}


def _extract_image_source(message: Message | None) -> tuple[str | None, str | None]:
    """Return `(telegram_file_id, preferred_extension)` from a photo or image document."""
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
    """Return True if the request was rejected due to missing owner/admin privileges."""
    admin_manager = get_admin_manager(context)
    user = update.effective_user
    message = update.effective_message
    user_id = user.id if user else None

    try:
        authorized = await admin_manager.is_admin(user_id)
    except AdminStorageError as exc:
        logger.error("Failed checking admin authorization: %s", exc)
        if message is not None:
            await message.reply_text(
                "❌ Unable to verify administrator permissions right now.",
                parse_mode=ParseMode.HTML,
            )
        return True

    if authorized:
        return False

    logger.warning("Unauthorized /addplayer attempt by user_id=%s", user_id or "unknown")
    if message is not None:
        if admin_manager.owner_id is None:
            await message.reply_text(
                "⛔ Owner access is not configured. Set <code>OWNER_ID</code> in <code>.env</code>.",
                parse_mode=ParseMode.HTML,
            )
        else:
            await message.reply_text(
                "⛔ Unauthorized: This command is restricted to the bot owner and promoted administrators.",
                parse_mode=ParseMode.HTML,
            )
    return True


async def _process_player_registration(
    *,
    reply_target: Message,
    file_id: str,
    preferred_ext: str | None,
    caption: str,
    context: ContextTypes.DEFAULT_TYPE,
) -> bool:
    """Validate caption, upload image to GitHub, and persist record safely.

    Returns True on successful registration, False when a validation/duplicate/IO error occurred.
    """
    cfg = get_settings(context)
    dataset_manager = get_dataset_manager(context)
    github_uploader = get_github_uploader(context)

    try:
        parsed = parse_addplayer_caption(caption)
    except ValidationError as exc:
        await reply_target.reply_text(
            f"❌ <b>Validation failed:</b>\n<pre>{html.escape(str(exc))}</pre>",
            parse_mode=ParseMode.HTML,
        )
        return False

    try:
        exists = await dataset_manager.player_exists(parsed.format, parsed.name)
    except DatasetError as exc:
        logger.error("Dataset read failed during duplicate check: %s", exc)
        await reply_target.reply_text(
            "❌ Failed to check existing player records. Registration aborted.",
            parse_mode=ParseMode.HTML,
        )
        return False

    if exists:
        fmt_label = FORMAT_LABELS.get(parsed.format, parsed.format.upper())
        await reply_target.reply_text(
            f"⚠️ <b>{html.escape(parsed.name)}</b> already exists in the "
            f"<b>{fmt_label}</b> dataset.\n"
            "Duplicate records in the same format are blocked, though you can add "
            "this player to other formats.",
            parse_mode=ParseMode.HTML,
        )
        return False

    try:
        tg_file = await context.bot.get_file(file_id)
        image_bytes = bytes(await tg_file.download_as_bytearray())
    except (TelegramError, OSError) as exc:
        logger.error("Failed to download Telegram photo for '%s': %s", parsed.name, exc)
        await reply_target.reply_text(
            "❌ Failed to download the image from Telegram. Please try sending the photo again.",
            parse_mode=ParseMode.HTML,
        )
        return False

    if not image_bytes:
        await reply_target.reply_text(
            "❌ Downloaded image file was empty. Please try again with a valid image.",
            parse_mode=ParseMode.HTML,
        )
        return False

    try:
        upload_result = await github_uploader.upload_image(
            image_bytes,
            parsed.name,
            parsed.format,
            ext=preferred_ext,
        )
    except GitHubUploadError as exc:
        logger.error("GitHub upload failed for '%s': %s", parsed.name, exc)
        await reply_target.reply_text(
            f"❌ <b>Image upload failed:</b> {html.escape(str(exc))}",
            parse_mode=ParseMode.HTML,
        )
        return False

    record = parsed.to_record(upload_result.raw_url)
    try:
        saved_record = await dataset_manager.add_player(parsed.format, record)
        from services.players_registry import upsert_master_player

        upsert_master_player(parsed.format, saved_record, thresholds=cfg.thresholds)
    except DuplicatePlayerError:
        await github_uploader.delete_file(upload_result.remote_path, upload_result.sha)
        fmt_label = FORMAT_LABELS.get(parsed.format, parsed.format.upper())
        await reply_target.reply_text(
            f"⚠️ <b>{html.escape(parsed.name)}</b> was just registered in <b>{fmt_label}</b>. "
            "Duplicate registration prevented.",
            parse_mode=ParseMode.HTML,
        )
        return False
    except (DatasetError, ValidationError, Exception) as exc:
        logger.exception("Failed saving '%s' to dataset; rolling back GitHub upload: %s", parsed.name, exc)
        rolled_back = await github_uploader.delete_file(
            upload_result.remote_path, upload_result.sha
        )
        rollback_note = (
            "Uploaded image was rolled back from GitHub."
            if rolled_back
            else "Warning: manual cleanup of the uploaded GitHub image may be needed."
        )
        await reply_target.reply_text(
            f"❌ Failed to save player record to dataset. {rollback_note}",
            parse_mode=ParseMode.HTML,
        )
        return False

    analysis = analyze_player(saved_record, thresholds=cfg.thresholds)
    fmt_label = FORMAT_LABELS.get(parsed.format, parsed.format.upper())
    await reply_target.reply_text(
        "✅ <b>Player Registered Successfully</b>\n\n"
        f"<b>Player:</b> {html.escape(saved_record['name'])}\n"
        f"<b>Format:</b> {fmt_label}\n"
        f"<b>Detected Role:</b> {html.escape(analysis.role)}\n"
        f"<b>Image URL:</b> {html.escape(saved_record['image'])}",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    return True


async def addplayer_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Entry command for `/addplayer` (supports template prompt or reply-to-photo)."""
    if await _reject_if_not_admin(update, context):
        return ConversationHandler.END

    message = update.effective_message
    if message is None:
        return ConversationHandler.END

    # Allow admins to reply `/addplayer\nName: ...` directly to an existing photo message.
    if message.reply_to_message:
        file_id, ext = _extract_image_source(message.reply_to_message)
        if file_id:
            raw_text = (message.text or "").strip()
            body_after_cmd = raw_text.split(None, 1)[1] if len(raw_text.split(None, 1)) > 1 else ""
            caption = body_after_cmd if body_after_cmd.strip() else (message.reply_to_message.caption or "")
            await _process_player_registration(
                reply_target=message,
                file_id=file_id,
                preferred_ext=ext,
                caption=caption,
                context=context,
            )
            return ConversationHandler.END

    await message.reply_text(
        format_addplayer_guide(),
        parse_mode=ParseMode.HTML,
    )
    return WAITING_FOR_PLAYER_PHOTO


async def addplayer_photo_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Handle a photo (or image document) sent with structured player caption."""
    if await _reject_if_not_admin(update, context):
        return ConversationHandler.END

    message = update.effective_message
    if message is None:
        return ConversationHandler.END

    caption = (message.caption or "").strip()
    is_oneshot = caption.casefold().startswith("/addplayer")

    file_id, ext = _extract_image_source(message)
    if not file_id:
        await message.reply_text(
            "❌ Please send a valid player <b>photo</b> (or image file) with the player caption, "
            "or send <code>/cancel</code>.",
            parse_mode=ParseMode.HTML,
        )
        return ConversationHandler.END if is_oneshot else WAITING_FOR_PLAYER_PHOTO

    if not caption:
        await message.reply_text(
            "❌ Photo caption is missing. Please attach the structured player caption with the photo"
            + ("." if is_oneshot else ", or send <code>/cancel</code>."),
            parse_mode=ParseMode.HTML,
        )
        return ConversationHandler.END if is_oneshot else WAITING_FOR_PLAYER_PHOTO

    succeeded = await _process_player_registration(
        reply_target=message,
        file_id=file_id,
        preferred_ext=ext,
        caption=caption,
        context=context,
    )
    if not succeeded and not is_oneshot:
        return WAITING_FOR_PLAYER_PHOTO
    return ConversationHandler.END


async def addplayer_non_photo_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Guide admin if they send text instead of a photo while in guided `/addplayer` state."""
    if await _reject_if_not_admin(update, context):
        return ConversationHandler.END
    message = update.effective_message
    if message is not None:
        await message.reply_text(
            "Please send a <b>player photo</b> with the structured player data in the caption, "
            "or send <code>/cancel</code> to exit.",
            parse_mode=ParseMode.HTML,
        )
    return WAITING_FOR_PLAYER_PHOTO


async def addplayer_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancel guided `/addplayer` registration."""
    message = update.effective_message
    if message is not None:
        await message.reply_text("Player registration cancelled.")
    return ConversationHandler.END


def build_addplayer_conversation_handler() -> ConversationHandler:
    """Create the ConversationHandler supporting one-shot photo+caption and guided `/addplayer`."""
    photo_or_image_doc = filters.PHOTO | filters.Document.IMAGE
    addplayer_caption_filter = filters.CaptionRegex(r"^/addplayer(?:@\w+)?(?:\s|$)")
    exclude_edit_caption = ~filters.CaptionRegex(r"^/editplayer(?:@\w+)?(?:\s|$)")

    return ConversationHandler(
        entry_points=[
            MessageHandler(
                photo_or_image_doc & addplayer_caption_filter,
                addplayer_photo_handler,
            ),
            CommandHandler("addplayer", addplayer_command),
        ],
        states={
            WAITING_FOR_PLAYER_PHOTO: [
                MessageHandler(
                    photo_or_image_doc & exclude_edit_caption,
                    addplayer_photo_handler,
                ),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    addplayer_non_photo_handler,
                ),
            ]
        },
        fallbacks=[
            CommandHandler("cancel", addplayer_cancel),
        ],
        allow_reentry=True,
        name="addplayer_conversation",
    )
