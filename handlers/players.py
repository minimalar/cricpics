"""Handler for `/players` command and format filter callbacks."""

from __future__ import annotations

import html
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from config import FORMAT_LABELS, SUPPORTED_FORMATS
from handlers import (
    button_already_marked,
    get_admin_manager,
    get_callback_dedup,
    get_dataset_manager,
)
from services.admin_manager import AdminStorageError
from services.dataset_manager import DatasetError
from utils.formatting import format_players_list
from utils.validators import ValidationError, normalize_format

logger = logging.getLogger(__name__)


def build_players_filter_keyboard(active_filter: str) -> InlineKeyboardMarkup:
    """Build inline format filter buttons for the `/players` roster view."""
    items: list[tuple[str, str]] = [("all", "ALL")] + [
        (fmt, FORMAT_LABELS[fmt]) for fmt in SUPPORTED_FORMATS
    ]
    buttons = [
        InlineKeyboardButton(
            text=f"✓ {label}" if key == active_filter else label,
            callback_data=f"plr:{key}",
        )
        for key, label in items
    ]
    # Two balanced rows: [ALL, ODI, TEST] and [T20, IPL]
    return InlineKeyboardMarkup([buttons[:3], buttons[3:]])


async def players_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only `/players` command displaying registered players across formats."""
    message = update.effective_message
    user = update.effective_user
    if message is None:
        return

    admin_manager = get_admin_manager(context)
    try:
        is_admin = await admin_manager.is_admin(user.id if user else None)
    except AdminStorageError:
        is_admin = False

    if not is_admin:
        logger.warning(
            "Unauthorized /players attempt by user_id=%s",
            user.id if user else "unknown",
        )
        await message.reply_text(
            "⛔ Unauthorized: <code>/players</code> is restricted to bot administrators.",
            parse_mode=ParseMode.HTML,
        )
        return

    selected_format: str | None = None
    if context.args:
        try:
            selected_format = normalize_format(" ".join(context.args))
        except ValidationError as exc:
            await message.reply_text(
                f"❌ {html.escape(str(exc))}",
                parse_mode=ParseMode.HTML,
            )
            return

    dataset_manager = get_dataset_manager(context)
    try:
        datasets = await dataset_manager.read_all_formats()
    except DatasetError as exc:
        logger.error("Failed to read datasets for /players: %s", exc)
        await message.reply_text(
            "❌ Unable to read player datasets right now. Please check dataset files.",
            parse_mode=ParseMode.HTML,
        )
        return

    text = format_players_list(datasets, selected_format=selected_format)
    active_key = selected_format or "all"
    reply_markup = build_players_filter_keyboard(active_key)

    await message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=reply_markup,
    )


async def players_filter_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Switch the `/players` message between All / ODI / TEST / T20 / IPL views."""
    query = update.callback_query
    if query is None or not query.data:
        return

    dedup = get_callback_dedup(context)
    if not await dedup.register_query_id(query.id):
        await query.answer()
        return

    message = query.message
    clicker = query.from_user
    if message is None:
        await query.answer()
        return

    admin_manager = get_admin_manager(context)
    try:
        is_admin = await admin_manager.is_admin(clicker.id if clicker else None)
    except AdminStorageError:
        is_admin = False

    if not is_admin:
        await query.answer(
            "⛔ Only bot administrators can browse the database roster.",
            show_alert=True,
        )
        return

    filter_key = query.data.split(":", 1)[1]
    selected_format = None if filter_key == "all" else filter_key

    async with dedup.lock_message(message.chat_id, message.message_id):
        if button_already_marked(query):
            await query.answer("Already showing this view.")
            return

        dataset_manager = get_dataset_manager(context)
        try:
            datasets = await dataset_manager.read_all_formats()
        except DatasetError as exc:
            logger.error("Failed to read datasets for players callback: %s", exc)
            await query.answer("Failed to load player datasets.", show_alert=True)
            return

        text = format_players_list(datasets, selected_format=selected_format)
        reply_markup = build_players_filter_keyboard(filter_key)

        try:
            await query.edit_message_text(
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        except BadRequest as exc:
            if "message is not modified" not in str(exc).casefold():
                logger.warning("Failed to edit /players message: %s", exc)

        await query.answer()
