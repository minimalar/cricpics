"""Handler for `/flex` player search, format selection, and flex card rendering."""

from __future__ import annotations

import html
import io
import logging
from typing import Any
from urllib.parse import urlparse

import httpx
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from config import FORMAT_LABELS, SUPPORTED_FORMATS
from handlers import (
    button_already_marked,
    get_callback_dedup,
    get_collection_manager,
    get_dataset_manager,
    get_settings,
)
from services.collection_manager import CollectionError
from services.dataset_manager import DatasetError
from services.player_search import (
    find_player_by_callback_key,
    player_callback_key,
    search_player_across_formats,
)
from services.role_detection import analyze_player
from utils.formatting import format_flex_card
from utils.validators import canonical_name_key

logger = logging.getLogger(__name__)


def _is_valid_http_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def build_format_keyboard(
    player_name: str,
    available_formats: list[str],
    *,
    selected_formats: set[str] | None = None,
) -> InlineKeyboardMarkup:
    """Build inline keyboard with only the formats where the player exists (2 per row)."""
    cb_key = player_callback_key(player_name)
    selected = selected_formats or set()
    ordered = [fmt for fmt in SUPPORTED_FORMATS if fmt in available_formats]

    buttons = [
        InlineKeyboardButton(
            text=f"✓ {FORMAT_LABELS[fmt]}" if fmt in selected else FORMAT_LABELS[fmt],
            callback_data=f"flx:{fmt}:{cb_key}",
        )
        for fmt in ordered
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(rows)


def build_suggestions_keyboard(suggestions: list[str]) -> InlineKeyboardMarkup:
    """Build inline buttons allowing one-tap selection of fuzzy-matched players."""
    rows = [
        [
            InlineKeyboardButton(
                text=name,
                callback_data=f"sug:{player_callback_key(name)}",
            )
        ]
        for name in suggestions
    ]
    return InlineKeyboardMarkup(rows)


def _mark_button_selected(
    markup: InlineKeyboardMarkup | None, callback_data: str
) -> InlineKeyboardMarkup | None:
    if markup is None:
        return None
    new_rows: list[list[InlineKeyboardButton]] = []
    changed = False
    for row in markup.inline_keyboard:
        new_row: list[InlineKeyboardButton] = []
        for button in row:
            if button.callback_data == callback_data and not button.text.startswith("✓ "):
                new_row.append(
                    InlineKeyboardButton(
                        text=f"✓ {button.text}",
                        callback_data=button.callback_data,
                    )
                )
                changed = True
            else:
                new_row.append(button)
        new_rows.append(new_row)
    return InlineKeyboardMarkup(new_rows) if changed else markup


async def _fetch_image_bytes(image_url: str) -> bytes | None:
    """Download image bytes directly as fallback when Telegram URL fetch fails."""
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(image_url)
        if resp.status_code != 200 or not resp.content:
            return None
        content_type = resp.headers.get("content-type", "").casefold()
        if content_type and not (
            content_type.startswith("image/")
            or content_type == "application/octet-stream"
        ):
            return None
        return resp.content
    except httpx.HTTPError as exc:
        logger.warning("Fallback image download failed for '%s': %s", image_url, exc)
        return None


async def send_flex_card(
    bot: Bot,
    chat_id: int,
    player: dict[str, Any],
    fmt: str,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    reply_to_message_id: int | None = None,
) -> None:
    """Render and send a player's flex card with graceful fallback for missing images."""
    cfg = get_settings(context)
    analysis = analyze_player(player, thresholds=cfg.thresholds)
    caption = format_flex_card(player, fmt, analysis, image_unavailable=False)
    image_url = str(player.get("image", "")).strip()

    if _is_valid_http_url(image_url):
        try:
            await bot.send_photo(
                chat_id=chat_id,
                photo=image_url,
                caption=caption,
                parse_mode=ParseMode.HTML,
                has_spoiler=True,
                reply_to_message_id=reply_to_message_id,
            )
            return
        except TelegramError as exc:
            logger.warning(
                "Telegram send_photo via URL failed for '%s' (%s): %s; trying byte fallback",
                player.get("name"),
                fmt,
                exc,
            )
            image_bytes = await _fetch_image_bytes(image_url)
            if image_bytes:
                try:
                    bio = io.BytesIO(image_bytes)
                    bio.name = f"player_{fmt}.png"
                    await bot.send_photo(
                        chat_id=chat_id,
                        photo=bio,
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        has_spoiler=True,
                        reply_to_message_id=reply_to_message_id,
                    )
                    return
                except TelegramError as fallback_exc:
                    logger.warning(
                        "Telegram send_photo via bytes also failed for '%s': %s",
                        player.get("name"),
                        fallback_exc,
                    )

    fallback_text = format_flex_card(player, fmt, analysis, image_unavailable=True)
    await bot.send_message(
        chat_id=chat_id,
        text=fallback_text,
        parse_mode=ParseMode.HTML,
        reply_to_message_id=reply_to_message_id,
    )


async def flex_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/flex <player name>` lookups gated by the user's owned card collection."""
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return

    query_text = " ".join(context.args).strip() if context.args else ""
    if not query_text:
        await message.reply_text(
            "Please provide a player name.\n"
            "<b>Usage:</b> <code>/flex &lt;player name&gt;</code>\n"
            "<i>Example:</i> <code>/flex Virat Kohli</code>\n"
            "Use <code>/mycards</code> to see the cards you own.",
            parse_mode=ParseMode.HTML,
        )
        return

    cfg = get_settings(context)
    dataset_manager = get_dataset_manager(context)
    collection_manager = get_collection_manager(context)
    try:
        datasets = await dataset_manager.read_all_formats()
    except DatasetError as exc:
        logger.error("Failed to read datasets for /flex: %s", exc)
        await message.reply_text(
            "❌ Unable to search player datasets right now. Please check dataset files.",
            parse_mode=ParseMode.HTML,
        )
        return

    search_result = search_player_across_formats(
        datasets,
        query_text,
        fuzzy_threshold=cfg.fuzzy_match_threshold,
        max_suggestions=cfg.max_search_suggestions,
    )

    if search_result.exact_matches:
        first_player = next(iter(search_result.exact_matches.values()))
        display_name = str(first_player.get("name", search_result.query)).strip()
        try:
            owned_formats = await collection_manager.get_owned_formats_for_player(
                user.id, display_name
            )
        except CollectionError as exc:
            logger.error("Failed reading user cards in /flex: %s", exc)
            await message.reply_text("❌ Unable to verify your card collection right now.")
            return

        owned_matches = [
            fmt for fmt in search_result.exact_matches if fmt in owned_formats
        ]
        if not owned_matches:
            await message.reply_text(
                f"🔒 You don't own any cards for <b>{html.escape(display_name)}</b> yet.\n"
                "Win cards from group spawns (<code>/win</code>) or check your collection with <code>/mycards</code>.",
                parse_mode=ParseMode.HTML,
            )
            return

        if len(owned_matches) == 1:
            fmt = owned_matches[0]
            await send_flex_card(
                context.bot,
                message.chat_id,
                search_result.exact_matches[fmt],
                fmt,
                context,
                reply_to_message_id=message.message_id,
            )
            return

        keyboard = build_format_keyboard(display_name, owned_matches)
        await message.reply_text(
            f"<b>Select Player Format</b> for <b>{html.escape(display_name)}</b>:",
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
        return

    if search_result.suggestions:
        try:
            owned_keys = await collection_manager.get_owned_player_keys(user.id)
        except CollectionError as exc:
            logger.error("Failed reading user cards for suggestions in /flex: %s", exc)
            await message.reply_text("❌ Unable to verify your card collection right now.")
            return

        owned_suggestions = [
            name
            for name in search_result.suggestions
            if canonical_name_key(name) in owned_keys
        ]
        if owned_suggestions:
            keyboard = build_suggestions_keyboard(owned_suggestions)
            await message.reply_text(
                f"No exact match found for <b>{html.escape(search_result.query)}</b>.\n\n"
                "Did you mean one of your cards?",
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
            return

        await message.reply_text(
            f"🔒 You don't own any cards matching <b>{html.escape(search_result.query)}</b>.\n"
            "Use <code>/mycards</code> to see the cards you own.",
            parse_mode=ParseMode.HTML,
        )
        return

    await message.reply_text(
        f"No matching player found for <b>{html.escape(search_result.query)}</b>.\n"
        "Use <code>/mycards</code> to see your cards or <code>/players</code> to browse the database.",
        parse_mode=ParseMode.HTML,
    )


async def flex_format_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle inline format button selection (`flx:<fmt>:<key>`) without duplicates."""
    query = update.callback_query
    if query is None or not query.data:
        return

    dedup = get_callback_dedup(context)
    if not await dedup.register_query_id(query.id):
        await query.answer()
        return

    message = query.message
    if message is None:
        await query.answer()
        return

    parts = query.data.split(":", 2)
    if len(parts) != 3:
        await query.answer("Invalid selection.", show_alert=True)
        return
    _, fmt, cb_key = parts

    async with dedup.lock_message(message.chat_id, message.message_id):
        if button_already_marked(query) or await dedup.is_action_processed(
            message.chat_id, message.message_id, query.data
        ):
            await query.answer(
                f"{FORMAT_LABELS.get(fmt, fmt.upper())} flex card already displayed."
            )
            return

        dataset_manager = get_dataset_manager(context)
        try:
            datasets = await dataset_manager.read_all_formats()
        except DatasetError as exc:
            logger.error("Failed to load datasets in format callback: %s", exc)
            await query.answer("Failed to load player data.", show_alert=True)
            return

        _, matches = find_player_by_callback_key(datasets, cb_key)
        player = matches.get(fmt)
        if player is None:
            await query.answer(
                "Player record is not available in that format.", show_alert=True
            )
            return

        clicker = query.from_user
        if clicker is None:
            await query.answer("Unable to verify user.", show_alert=True)
            return
        collection_manager = get_collection_manager(context)
        try:
            owned_formats = await collection_manager.get_owned_formats_for_player(
                clicker.id, str(player.get("name", ""))
            )
        except CollectionError:
            await query.answer("Failed to check card ownership.", show_alert=True)
            return
        if fmt not in owned_formats:
            await query.answer("🔒 You don't own this card!", show_alert=True)
            return

        try:
            await send_flex_card(
                context.bot,
                message.chat_id,
                player,
                fmt,
                context,
            )
        except Exception:
            logger.exception("Error sending flex card from callback")
            await query.answer("Failed to display flex card.", show_alert=True)
            return

        await dedup.mark_action_processed(message.chat_id, message.message_id, query.data)

        updated_markup = _mark_button_selected(message.reply_markup, query.data)
        if updated_markup is not None and updated_markup != message.reply_markup:
            try:
                await query.edit_message_reply_markup(reply_markup=updated_markup)
            except BadRequest:
                pass

        await query.answer(f"Showing {FORMAT_LABELS.get(fmt, fmt.upper())} card")


async def flex_suggestion_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle inline fuzzy suggestion click (`sug:<key>`)."""
    query = update.callback_query
    if query is None or not query.data:
        return

    dedup = get_callback_dedup(context)
    if not await dedup.register_query_id(query.id):
        await query.answer()
        return

    message = query.message
    if message is None:
        await query.answer()
        return

    cb_key = query.data.split(":", 1)[1]

    async with dedup.lock_message(message.chat_id, message.message_id):
        if await dedup.is_action_processed(
            message.chat_id, message.message_id, query.data
        ):
            await query.answer("Selection already processed.")
            return

        dataset_manager = get_dataset_manager(context)
        try:
            datasets = await dataset_manager.read_all_formats()
        except DatasetError as exc:
            logger.error("Failed to load datasets in suggestion callback: %s", exc)
            await query.answer("Failed to load player data.", show_alert=True)
            return

        display_name, matches = find_player_by_callback_key(datasets, cb_key)
        if not matches or display_name is None:
            await query.answer("Suggested player is no longer available.", show_alert=True)
            return

        clicker = query.from_user
        if clicker is None:
            await query.answer("Unable to verify user.", show_alert=True)
            return
        collection_manager = get_collection_manager(context)
        try:
            owned_formats = await collection_manager.get_owned_formats_for_player(
                clicker.id, display_name
            )
        except CollectionError:
            await query.answer("Failed to check card ownership.", show_alert=True)
            return

        formats = [fmt for fmt in matches if fmt in owned_formats]
        if not formats:
            await query.answer("🔒 You don't own any cards for this player!", show_alert=True)
            return

        if len(formats) == 1:
            fmt = formats[0]
            try:
                await send_flex_card(
                    context.bot,
                    message.chat_id,
                    matches[fmt],
                    fmt,
                    context,
                )
            except Exception:
                logger.exception("Error sending flex card from suggestion callback")
                await query.answer("Failed to display flex card.", show_alert=True)
                return
            await dedup.mark_action_processed(message.chat_id, message.message_id, query.data)
            try:
                await query.edit_message_text(
                    text=(
                        f"Selected <b>{html.escape(display_name)}</b> "
                        f"({FORMAT_LABELS.get(fmt, fmt.upper())})."
                    ),
                    parse_mode=ParseMode.HTML,
                )
            except BadRequest:
                pass
            await query.answer()
            return

        await dedup.mark_action_processed(message.chat_id, message.message_id, query.data)

        format_keyboard = build_format_keyboard(display_name, formats)
        try:
            await query.edit_message_text(
                text=f"<b>Select Player Format</b> for <b>{html.escape(display_name)}</b>:",
                parse_mode=ParseMode.HTML,
                reply_markup=format_keyboard,
            )
        except BadRequest:
            await context.bot.send_message(
                chat_id=message.chat_id,
                text=f"<b>Select Player Format</b> for <b>{html.escape(display_name)}</b>:",
                parse_mode=ParseMode.HTML,
                reply_markup=format_keyboard,
            )
        await query.answer()
