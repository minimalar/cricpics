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
    get_clubhouse_manager,
    get_collection_manager,
    get_dataset_manager,
    get_settings,
)
from services.admin_manager import AdminStorageError
from services.collection_manager import CollectionError
from services.dataset_manager import DatasetError
from services.player_search import search_player_across_formats
from services.players_registry import MASTER_PLAYERS
from services.role_detection import analyze_player
from utils.formatting import format_mycards_paginated
from utils.validators import ValidationError, normalize_format

logger = logging.getLogger(__name__)

_MYCARDS_PER_PAGE = 10


def build_mycards_filter_keyboard(
    user_id: int,
    active_filter: str,
    *,
    page: int = 0,
    total_pages: int = 1,
    webapp_url: str = "",
    is_private_chat: bool = False,
) -> InlineKeyboardMarkup:
    """Build filter (`All`, `TEST`, `ODI`, `T20`, `IPL`, `Duplicates Only`) and pagination buttons."""
    items: list[tuple[str, str]] = [
        ("all", "All"),
        ("test", "TEST"),
        ("odi", "ODI"),
        ("t20", "T20"),
        ("ipl", "IPL"),
        ("dup", "Duplicates Only"),
    ]
    filter_btns = [
        InlineKeyboardButton(
            text=f"✓ {label}" if key == active_filter else label,
            callback_data=f"myc:{user_id}:{key}:0",
        )
        for key, label in items
    ]
    rows: list[list[InlineKeyboardButton]] = [filter_btns[:4], filter_btns[4:]]
    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(
                InlineKeyboardButton("⬅️ Prev", callback_data=f"myc:{user_id}:{active_filter}:{page - 1}")
            )
        nav_row.append(
            InlineKeyboardButton(f"Page {page + 1}/{total_pages}", callback_data=f"myc:{user_id}:noop:{page}")
        )
        if page + 1 < total_pages:
            nav_row.append(
                InlineKeyboardButton("Next ➡️", callback_data=f"myc:{user_id}:{active_filter}:{page + 1}")
            )
        rows.append(nav_row)
    else:
        rows.append(
            [InlineKeyboardButton(f"Page 1/{total_pages}", callback_data=f"myc:{user_id}:noop:0")]
        )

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


async def _load_roles_fallback(context: ContextTypes.DEFAULT_TYPE) -> dict[tuple[str, str], str]:
    """Only runs when `MASTER_PLAYERS` wasn't initialized (e.g. isolated unit tests)."""
    if MASTER_PLAYERS:
        return {}
    cfg = get_settings(context)
    dm = get_dataset_manager(context)
    try:
        all_ds = await dm.read_all_formats()
    except Exception:
        return {}
    roles: dict[tuple[str, str], str] = {}
    for fmt, recs in all_ds.items():
        for rec in recs:
            nm = str(rec.get("name", "")).strip()
            if nm:
                roles[(nm.casefold(), fmt.upper())] = analyze_player(rec, cfg.thresholds).role
    return roles


async def mycards_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Display grouped/stacked (`2x`, `🔒`) cards owned by the requesting user."""
    message = update.effective_message
    user = update.effective_user
    chat = getattr(update, "effective_chat", None)
    if message is None or user is None:
        return

    selected_format: str | None = None
    duplicates_only = False
    active_key = "all"
    if context.args:
        arg_str = " ".join(context.args).strip()
        if arg_str.casefold() in {"dup", "dups", "duplicates", "duplicates only"}:
            duplicates_only = True
            active_key = "dup"
        else:
            try:
                selected_format = normalize_format(arg_str)
                active_key = selected_format
            except ValidationError as exc:
                await message.reply_text(f"❌ {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
                return

    collection_manager = get_collection_manager(context)
    clubhouse_manager = get_clubhouse_manager(context)
    try:
        cards = await collection_manager.get_user_cards(user.id)
        equipped_uids = await clubhouse_manager.get_equipped_uids(user.id)
    except CollectionError as exc:
        logger.error("Failed reading user cards in /mycards: %s", exc)
        await message.reply_text("❌ Unable to load your card collection right now.")
        return

    roles_fb = await _load_roles_fallback(context)
    cfg = get_settings(context)
    is_private = chat is not None and chat.type == ChatType.PRIVATE
    owner_label = user.full_name or (f"@{user.username}" if user.username else str(user.id))
    text, safe_page, total_pages = format_mycards_paginated(
        cards,
        selected_format=selected_format,
        duplicates_only=duplicates_only,
        owner_label=owner_label,
        equipped_uids=equipped_uids,
        page=0,
        per_page=_MYCARDS_PER_PAGE,
        roles_fallback=roles_fb,
    )
    reply_markup = build_mycards_filter_keyboard(
        user.id,
        active_key,
        page=safe_page,
        total_pages=total_pages,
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
    """Switch `/mycards` format/duplicates filter and pagination in-place (owner-only)."""
    query = update.callback_query
    if query is None or not query.data:
        return

    parts = query.data.split(":")
    if len(parts) not in {3, 4}:
        await query.answer()
        return
    target_uid_str = parts[1]
    filter_key = parts[2]
    page = int(parts[3]) if len(parts) == 4 and parts[3].lstrip("-").isdigit() else 0
    if not target_uid_str.isdigit():
        await query.answer()
        return
    target_uid = int(target_uid_str)

    clicker = query.from_user
    if clicker is None or clicker.id != target_uid:
        await query.answer("Run /mycards to view your own collection.", show_alert=True)
        return

    if filter_key == "noop":
        await query.answer()
        return

    dedup = get_callback_dedup(context)
    if not await dedup.register_query_id(query.id):
        await query.answer()
        return

    message = query.message
    if message is None:
        await query.answer()
        return

    duplicates_only = filter_key == "dup"
    selected_format = None if filter_key in {"all", "dup"} else filter_key
    async with dedup.lock_message(message.chat_id, message.message_id):
        collection_manager = get_collection_manager(context)
        clubhouse_manager = get_clubhouse_manager(context)
        try:
            cards = await collection_manager.get_user_cards(target_uid)
            equipped_uids = await clubhouse_manager.get_equipped_uids(target_uid)
        except CollectionError as exc:
            logger.error("Failed reading cards in /mycards callback: %s", exc)
            await query.answer("Failed to load your cards.", show_alert=True)
            return

        roles_fb = await _load_roles_fallback(context)
        cfg = get_settings(context)
        chat = getattr(message, "chat", None)
        is_private = chat is not None and chat.type == ChatType.PRIVATE
        owner_label = clicker.full_name or (
            f"@{clicker.username}" if clicker.username else str(clicker.id)
        )
        text, safe_page, total_pages = format_mycards_paginated(
            cards,
            selected_format=selected_format,
            duplicates_only=duplicates_only,
            owner_label=owner_label,
            equipped_uids=equipped_uids,
            page=page,
            per_page=_MYCARDS_PER_PAGE,
            roles_fallback=roles_fb,
        )
        reply_markup = build_mycards_filter_keyboard(
            target_uid,
            filter_key,
            page=safe_page,
            total_pages=total_pages,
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
    """Owner-only `/givecard <player name> [format|all]` to grant cards for testing."""
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return

    admin_manager = get_admin_manager(context)
    if not admin_manager.is_owner(user.id):
        logger.warning("Unauthorized /givecard attempt by user_id=%s", user.id)
        await message.reply_text(
            "⛔ Unauthorized: Only the bot owner can use <code>/givecard</code>.",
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
