"""Admin-only `/removeplayer` handler for deleting player records from datasets."""

from __future__ import annotations

import html
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from config import FORMAT_LABELS, SUPPORTED_FORMATS
from handlers import (
    get_admin_manager,
    get_callback_dedup,
    get_dataset_manager,
    get_github_uploader,
)
from services.admin_manager import AdminStorageError
from services.dataset_manager import DatasetError, DatasetManager, PlayerNotFoundError
from services.github_upload import GitHubUploader
from services.player_search import (
    find_player_by_callback_key,
    player_callback_key,
    search_player_across_formats,
)

logger = logging.getLogger(__name__)


async def _is_authorized_admin(
    user_id: int | None, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    admin_manager = get_admin_manager(context)
    try:
        return await admin_manager.is_admin(user_id)
    except AdminStorageError as exc:
        logger.error("Failed verifying admin permissions in /removeplayer: %s", exc)
        return False


def build_remove_keyboard(
    requester_id: int,
    player_name: str,
    available_formats: list[str],
) -> InlineKeyboardMarkup:
    """Build inline confirmation / format selector buttons locked to `requester_id`."""
    cb_key = player_callback_key(player_name)
    ordered = [fmt for fmt in SUPPORTED_FORMATS if fmt in available_formats]

    if len(ordered) == 1:
        fmt = ordered[0]
        rows = [
            [
                InlineKeyboardButton(
                    text=f"🗑 Remove {FORMAT_LABELS[fmt]}",
                    callback_data=f"rmp:{requester_id}:{fmt}:{cb_key}",
                ),
                InlineKeyboardButton(
                    text="✖ Cancel",
                    callback_data=f"rmp:{requester_id}:cancel:{cb_key}",
                ),
            ]
        ]
        return InlineKeyboardMarkup(rows)

    fmt_buttons = [
        InlineKeyboardButton(
            text=FORMAT_LABELS[fmt],
            callback_data=f"rmp:{requester_id}:{fmt}:{cb_key}",
        )
        for fmt in ordered
    ]
    rows = [fmt_buttons[i : i + 2] for i in range(0, len(fmt_buttons), 2)]
    rows.append(
        [
            InlineKeyboardButton(
                text="🗑 Remove ALL Formats",
                callback_data=f"rmp:{requester_id}:all:{cb_key}",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="✖ Cancel",
                callback_data=f"rmp:{requester_id}:cancel:{cb_key}",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


async def _execute_removal(
    dataset_manager: DatasetManager,
    github_uploader: GitHubUploader,
    player_name: str,
    target_formats: list[str],
) -> tuple[list[str], int]:
    """Remove player from `target_formats` and best-effort delete orphaned GitHub images."""
    removed_formats: list[str] = []
    candidate_images: set[str] = set()
    display_name = player_name

    for fmt in target_formats:
        try:
            removed = await dataset_manager.remove_player(fmt, player_name)
        except PlayerNotFoundError:
            continue
        from services.players_registry import remove_master_player

        remove_master_player(fmt, str(removed.get("name", player_name)))
        removed_formats.append(fmt)
        display_name = str(removed.get("name", display_name)).strip() or display_name
        img = str(removed.get("image", "")).strip()
        if img:
            candidate_images.add(img)

    if not removed_formats:
        return [], 0

    deleted_images = 0
    if candidate_images:
        try:
            remaining = await dataset_manager.read_all_formats()
            active_images = {
                str(rec.get("image", "")).strip()
                for recs in remaining.values()
                for rec in recs
                if str(rec.get("image", "")).strip()
            }
        except DatasetError:
            active_images = set()

        for img_url in candidate_images:
            if img_url not in active_images:
                if await github_uploader.delete_file_by_raw_url(img_url):
                    deleted_images += 1

    return removed_formats, deleted_images


def _format_removal_success(
    display_name: str, removed_formats: list[str], deleted_images: int
) -> str:
    fmt_labels = ", ".join(FORMAT_LABELS[f] for f in removed_formats)
    img_note = (
        f"\n🖼 Cleaned up {deleted_images} unreferenced image(s) from GitHub."
        if deleted_images
        else ""
    )
    return (
        f"🗑 Removed <b>{html.escape(display_name)}</b> from "
        f"<b>{html.escape(fmt_labels)}</b>.{img_note}"
    )


async def removeplayer_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Admin-only `/removeplayer <player name> [ODI|TEST|T20|IPL|ALL]` handler."""
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return

    if not await _is_authorized_admin(user.id, context):
        logger.warning("Unauthorized /removeplayer attempt by user_id=%s", user.id)
        await message.reply_text(
            "⛔ Unauthorized: <code>/removeplayer</code> is restricted to the bot owner and promoted administrators.",
            parse_mode=ParseMode.HTML,
        )
        return

    if not context.args:
        await message.reply_text(
            "<b>Remove a Player (Admin Only)</b>\n\n"
            "<b>Usage:</b>\n"
            "• <code>/removeplayer &lt;player name&gt;</code> — Choose format or confirm deletion\n"
            "• <code>/removeplayer &lt;player name&gt; &lt;ODI|TEST|T20|IPL|ALL&gt;</code> — Remove immediately\n\n"
            "<i>Examples:</i>\n"
            "<code>/removeplayer Virat Kohli</code>\n"
            "<code>/removeplayer Virat Kohli ODI</code>\n"
            "<code>/removeplayer Virat Kohli ALL</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    args = list(context.args)
    requested_format: str | None = None
    remove_all = False
    last_token = args[-1].strip().casefold()
    if len(args) >= 2 and last_token == "all":
        remove_all = True
        args = args[:-1]
    elif len(args) >= 2 and last_token in SUPPORTED_FORMATS:
        requested_format = last_token
        args = args[:-1]

    player_query = " ".join(args).strip()
    if not player_query:
        await message.reply_text("❌ Please specify a player name.")
        return

    dataset_manager = get_dataset_manager(context)
    github_uploader = get_github_uploader(context)
    try:
        datasets = await dataset_manager.read_all_formats()
    except DatasetError as exc:
        logger.error("Failed reading datasets in /removeplayer: %s", exc)
        await message.reply_text("❌ Unable to read player datasets.")
        return

    search_result = search_player_across_formats(datasets, player_query)
    if not search_result.exact_matches:
        hint = (
            "\nDid you mean: " + ", ".join(html.escape(s) for s in search_result.suggestions)
            if search_result.suggestions
            else ""
        )
        await message.reply_text(
            f"❌ Player <b>{html.escape(player_query)}</b> not found in any dataset.{hint}",
            parse_mode=ParseMode.HTML,
        )
        return

    first_record = next(iter(search_result.exact_matches.values()))
    display_name = str(first_record.get("name", player_query)).strip()
    available_formats = list(search_result.exact_matches.keys())

    if requested_format is not None:
        if requested_format not in search_result.exact_matches:
            avail_str = ", ".join(FORMAT_LABELS[f] for f in available_formats)
            await message.reply_text(
                f"❌ <b>{html.escape(display_name)}</b> is not registered in "
                f"<b>{FORMAT_LABELS[requested_format]}</b>.\n"
                f"Available formats: <b>{avail_str}</b>",
                parse_mode=ParseMode.HTML,
            )
            return
        removed_formats, deleted_images = await _execute_removal(
            dataset_manager, github_uploader, display_name, [requested_format]
        )
        await message.reply_text(
            _format_removal_success(display_name, removed_formats, deleted_images),
            parse_mode=ParseMode.HTML,
        )
        return

    if remove_all:
        removed_formats, deleted_images = await _execute_removal(
            dataset_manager, github_uploader, display_name, available_formats
        )
        await message.reply_text(
            _format_removal_success(display_name, removed_formats, deleted_images),
            parse_mode=ParseMode.HTML,
        )
        return

    avail_str = ", ".join(FORMAT_LABELS[f] for f in available_formats)
    keyboard = build_remove_keyboard(user.id, display_name, available_formats)
    prompt = (
        f"Confirm removing <b>{html.escape(display_name)}</b> (<b>{avail_str}</b>):"
        if len(available_formats) == 1
        else f"<b>{html.escape(display_name)}</b> exists in: <b>{avail_str}</b>.\nSelect format to remove:"
    )
    await message.reply_text(
        prompt,
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
    )


async def removeplayer_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle `rmp:<requester_id>:<action>:<cb_key>` inline confirmation callbacks."""
    query = update.callback_query
    if query is None or not query.data:
        return

    dedup = get_callback_dedup(context)
    if not await dedup.register_query_id(query.id):
        await query.answer()
        return

    clicker = query.from_user
    if clicker is None:
        await query.answer()
        return

    parts = query.data.split(":", 3)
    if len(parts) != 4:
        await query.answer("Invalid removal action.", show_alert=True)
        return

    _, req_id_str, action, cb_key = parts
    try:
        requester_id = int(req_id_str)
    except ValueError:
        await query.answer("Invalid removal action.", show_alert=True)
        return

    if clicker.id != requester_id or not await _is_authorized_admin(clicker.id, context):
        await query.answer(
            "⛔ Only the administrator who initiated this removal can confirm it.",
            show_alert=True,
        )
        return

    if action == "cancel":
        try:
            await query.edit_message_text("✖ Removal cancelled.")
        except BadRequest:
            pass
        await query.answer("Cancelled.")
        return

    dataset_manager = get_dataset_manager(context)
    github_uploader = get_github_uploader(context)
    try:
        datasets = await dataset_manager.read_all_formats()
    except DatasetError:
        await query.answer("❌ Unable to read player datasets.", show_alert=True)
        return

    resolved_name, matches = find_player_by_callback_key(datasets, cb_key)
    if not matches or not resolved_name:
        try:
            await query.edit_message_text("⚠️ This player has already been removed.")
        except BadRequest:
            pass
        await query.answer()
        return

    display_name = str(next(iter(matches.values())).get("name", resolved_name)).strip()
    if action == "all":
        target_formats = list(matches.keys())
    elif action in matches:
        target_formats = [action]
    else:
        await query.answer("That format was already removed.", show_alert=True)
        return

    removed_formats, deleted_images = await _execute_removal(
        dataset_manager, github_uploader, display_name, target_formats
    )
    summary = _format_removal_success(display_name, removed_formats, deleted_images)
    try:
        await query.edit_message_text(summary, parse_mode=ParseMode.HTML)
    except BadRequest:
        pass
    await query.answer("Player removed.")
