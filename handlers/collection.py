"""Handlers for `/mycards` user collection view and admin `/givecard` test command."""

from __future__ import annotations

import html
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from config import FORMAT_LABELS, SUPPORTED_FORMATS
from handlers import (
    button_already_marked,
    get_admin_manager,
    get_callback_dedup,
    get_collection_manager,
    get_dataset_manager,
    get_settings,
)
from services.admin_manager import AdminStorageError
from services.collection_manager import CollectionError
from services.dataset_manager import DatasetError
from services.player_search import search_player_across_formats
from utils.formatting import format_mycards_list
from utils.validators import ValidationError, normalize_format

logger = logging.getLogger(__name__)


def build_mycards_filter_keyboard(
    user_id: int,
    active_filter: str,
    *,
    webapp_url: str = "",
    is_private_chat: bool = False,
) -> InlineKeyboardMarkup:
    """Build format filter buttons (and Web App button in DM) for `/mycards`."""
    items: list[tuple[str, str]] = [("all", "ALL")] + [
        (fmt, FORMAT_LABELS[fmt]) for fmt in SUPPORTED_FORMATS
    ]
    buttons = [
        InlineKeyboardButton(
            text=f"✓ {label}" if key == active_filter else label,
            callback_data=f"myc:{user_id}:{key}",
        )
        for key, label in items
    ]
    rows: list[list[InlineKeyboardButton]] = [buttons[:3], buttons[3:]]
    if is_private_chat and webapp_url:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🃏 Open Visual Card Vault (Web App)",
                    web_app=WebAppInfo(url=webapp_url),
                )
            ]
        )
    return InlineKeyboardMarkup(rows)


async def mycards_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Display all cricket cards owned by the requesting Telegram user."""
    message = update.effective_message
    user = update.effective_user
    chat = getattr(update, "effective_chat", None)
    if message is None or user is None:
        return

    selected_format: str | None = None
    if context.args:
        try:
            selected_format = normalize_format(" ".join(context.args))
        except ValidationError as exc:
            await message.reply_text(f"❌ {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
            return

    collection_manager = get_collection_manager(context)
    try:
        cards = await collection_manager.get_user_cards(user.id)
    except CollectionError as exc:
        logger.error("Failed reading user cards in /mycards: %s", exc)
        await message.reply_text("❌ Unable to load your card collection right now.")
        return

    cfg = get_settings(context)
    is_private = chat is not None and chat.type == ChatType.PRIVATE
    owner_label = user.full_name or (f"@{user.username}" if user.username else str(user.id))
    text = format_mycards_list(
        cards,
        selected_format=selected_format,
        owner_label=owner_label,
    )
    active_key = selected_format or "all"
    reply_markup = build_mycards_filter_keyboard(
        user.id,
        active_key,
        webapp_url=cfg.webapp_url,
        is_private_chat=is_private,
    )

    await message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=reply_markup,
    )


async def mycards_filter_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Switch `/mycards` format filter in-place (locked to the card owner)."""
    query = update.callback_query
    if query is None or not query.data:
        return

    parts = query.data.split(":", 2)
    if len(parts) != 3:
        await query.answer()
        return
    _, target_uid_str, filter_key = parts
    if not target_uid_str.isdigit():
        await query.answer()
        return
    target_uid = int(target_uid_str)

    clicker = query.from_user
    if clicker is None or clicker.id != target_uid:
        await query.answer("Run /mycards to view your own collection.", show_alert=True)
        return

    dedup = get_callback_dedup(context)
    if not await dedup.register_query_id(query.id):
        await query.answer()
        return

    message = query.message
    if message is None:
        await query.answer()
        return

    selected_format = None if filter_key == "all" else filter_key
    async with dedup.lock_message(message.chat_id, message.message_id):
        if button_already_marked(query):
            await query.answer("Already showing this view.")
            return

        collection_manager = get_collection_manager(context)
        try:
            cards = await collection_manager.get_user_cards(target_uid)
        except CollectionError as exc:
            logger.error("Failed reading cards in /mycards callback: %s", exc)
            await query.answer("Failed to load your cards.", show_alert=True)
            return

        cfg = get_settings(context)
        chat = getattr(message, "chat", None)
        is_private = chat is not None and chat.type == ChatType.PRIVATE
        owner_label = clicker.full_name or (
            f"@{clicker.username}" if clicker.username else str(clicker.id)
        )
        text = format_mycards_list(
            cards,
            selected_format=selected_format,
            owner_label=owner_label,
        )
        reply_markup = build_mycards_filter_keyboard(
            target_uid,
            filter_key,
            webapp_url=cfg.webapp_url,
            is_private_chat=is_private,
        )

        try:
            await query.edit_message_text(
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        except BadRequest as exc:
            if "message is not modified" not in str(exc).casefold():
                logger.warning("Failed updating /mycards message: %s", exc)
        await query.answer()


async def givecard_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only `/givecard <player name> [format|all]` to grant cards for testing."""
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return

    admin_manager = get_admin_manager(context)
    try:
        is_admin = await admin_manager.is_admin(user.id)
    except AdminStorageError:
        is_admin = False

    if not is_admin:
        logger.warning("Unauthorized /givecard attempt by user_id=%s", user.id)
        await message.reply_text(
            "⛔ Unauthorized: <code>/givecard</code> is restricted to the bot owner and promoted administrators.",
            parse_mode=ParseMode.HTML,
        )
        return

    if not context.args:
        await message.reply_text(
            "<b>Usage:</b>\n"
            "• <code>/givecard &lt;player name&gt; [ODI|TEST|T20|IPL|ALL]</code> (grants to yourself)\n"
            "• Reply to another user's message with <code>/givecard ...</code> to grant to them\n\n"
            "<i>Examples:</i>\n"
            "<code>/givecard Virat Kohli ODI</code>\n"
            "<code>/givecard Virat Kohli ALL</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    target_user = user
    if message.reply_to_message and message.reply_to_message.from_user:
        replied_user = message.reply_to_message.from_user
        if replied_user.is_bot:
            await message.reply_text("❌ Cannot grant cards to a bot.")
            return
        target_user = replied_user

    args = list(context.args)
    requested_format: str | None = None
    grant_all = False
    last_token = args[-1].strip().casefold()
    if len(args) >= 2 and last_token == "all":
        grant_all = True
        args = args[:-1]
    elif len(args) >= 2 and last_token in SUPPORTED_FORMATS:
        requested_format = last_token
        args = args[:-1]

    player_query = " ".join(args).strip()
    if not player_query:
        await message.reply_text("❌ Please specify a player name.")
        return

    dataset_manager = get_dataset_manager(context)
    try:
        datasets = await dataset_manager.read_all_formats()
    except DatasetError as exc:
        logger.error("Failed reading datasets in /givecard: %s", exc)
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

    if grant_all:
        formats_to_grant = available_formats
    elif requested_format is not None:
        if requested_format not in search_result.exact_matches:
            avail_str = ", ".join(FORMAT_LABELS[f] for f in available_formats)
            await message.reply_text(
                f"❌ <b>{html.escape(display_name)}</b> is not registered in "
                f"<b>{FORMAT_LABELS[requested_format]}</b>.\n"
                f"Available formats: <b>{avail_str}</b>",
                parse_mode=ParseMode.HTML,
            )
            return
        formats_to_grant = [requested_format]
    elif len(available_formats) == 1:
        formats_to_grant = available_formats
    else:
        avail_str = ", ".join(FORMAT_LABELS[f] for f in available_formats)
        await message.reply_text(
            f"<b>{html.escape(display_name)}</b> exists in multiple formats: <b>{avail_str}</b>.\n"
            f"Specify one or <code>ALL</code>, e.g.:\n"
            f"<code>/givecard {html.escape(display_name)} {FORMAT_LABELS[available_formats[0]]}</code>\n"
            f"<code>/givecard {html.escape(display_name)} ALL</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    collection_manager = get_collection_manager(context)
    granted_labels: list[str] = []
    try:
        for fmt in formats_to_grant:
            res = await collection_manager.grant_card(
                target_user.id,
                display_name,
                fmt,
                username=target_user.username,
                source="admin_givecard",
            )
            granted_labels.append(f"{FORMAT_LABELS[fmt]} (×{res.count})")
    except CollectionError as exc:
        logger.error("Failed granting card in /givecard: %s", exc)
        await message.reply_text("❌ Failed to save card to collection.")
        return

    recipient_label = (
        "yourself"
        if target_user.id == user.id
        else html.escape(target_user.full_name or str(target_user.id))
    )
    await message.reply_text(
        f"✅ Granted <b>{html.escape(display_name)}</b> ({', '.join(granted_labels)}) "
        f"to {recipient_label}.\n"
        f"Test with <code>/mycards</code> or <code>/flex {html.escape(display_name)}</code>.",
        parse_mode=ParseMode.HTML,
    )
