"""Admin-only `/inspect` handler showing stored ratings, capabilities, and image URL."""

from __future__ import annotations

import html
import io
import logging
import re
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
    get_admin_manager,
    get_callback_dedup,
    get_dataset_manager,
    get_settings,
)
from services.admin_manager import AdminStorageError
from services.dataset_manager import DatasetError
from services.player_search import (
    find_player_by_callback_key,
    player_callback_key,
    search_player_across_formats,
)
from services.role_detection import analyze_player
from utils.formatting import format_inspect_card

logger = logging.getLogger(__name__)

_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _is_valid_http_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _visible_length(html_text: str) -> int:
    return len(_HTML_TAG_RE.sub("", html_text))


def build_inspect_format_keyboard(
    player_name: str,
    available_formats: list[str],
) -> InlineKeyboardMarkup:
    """Build format selector inline keyboard for `/inspect`."""
    cb_key = player_callback_key(player_name)
    ordered = [fmt for fmt in SUPPORTED_FORMATS if fmt in available_formats]
    buttons = [
        InlineKeyboardButton(
            text=FORMAT_LABELS[fmt],
            callback_data=f"ins:{fmt}:{cb_key}",
        )
        for fmt in ordered
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(rows)


def build_inspect_suggestions_keyboard(suggestions: list[str]) -> InlineKeyboardMarkup:
    """Build inline suggestion buttons for `/inspect`."""
    rows = [
        [
            InlineKeyboardButton(
                text=name,
                callback_data=f"ins_sug:{player_callback_key(name)}",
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
        logger.warning("Inspect image fallback fetch failed for '%s': %s", image_url, exc)
        return None


async def send_inspect_card(
    bot: Bot,
    chat_id: int,
    player: dict[str, Any],
    fmt: str,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    reply_to_message_id: int | None = None,
) -> None:
    """Send full admin inspection output (photo when feasible, text fallback otherwise)."""
    cfg = get_settings(context)
    analysis = analyze_player(player, thresholds=cfg.thresholds)
    inspect_text = format_inspect_card(player, fmt, analysis, image_unavailable=False)
    image_url = str(player.get("image", "")).strip()

    if _is_valid_http_url(image_url) and _visible_length(inspect_text) <= 1024:
        try:
            await bot.send_photo(
                chat_id=chat_id,
                photo=image_url,
                caption=inspect_text,
                parse_mode=ParseMode.HTML,
                has_spoiler=True,
                reply_to_message_id=reply_to_message_id,
            )
            return
        except TelegramError as exc:
            logger.warning(
                "Telegram send_photo failed in /inspect for '%s' (%s): %s",
                player.get("name"),
                fmt,
                exc,
            )
            image_bytes = await _fetch_image_bytes(image_url)
            if image_bytes:
                try:
                    bio = io.BytesIO(image_bytes)
                    bio.name = f"inspect_{fmt}.png"
                    await bot.send_photo(
                        chat_id=chat_id,
                        photo=bio,
                        caption=inspect_text,
                        parse_mode=ParseMode.HTML,
                        has_spoiler=True,
                        reply_to_message_id=reply_to_message_id,
                    )
                    return
                except TelegramError:
                    pass

    fallback_text = format_inspect_card(
        player,
        fmt,
        analysis,
        image_unavailable=not _is_valid_http_url(image_url)
        or _visible_length(inspect_text) <= 1024,
    )
    await bot.send_message(
        chat_id=chat_id,
        text=fallback_text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_to_message_id=reply_to_message_id,
    )


async def _is_authorized_admin(user_id: int | None, context: ContextTypes.DEFAULT_TYPE) -> bool:
    admin_manager = get_admin_manager(context)
    try:
        return await admin_manager.is_admin(user_id)
    except AdminStorageError as exc:
        logger.error("Failed checking admin permissions in /inspect: %s", exc)
        return False


async def inspect_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only `/inspect <player name>` showing full numeric stats and role analysis."""
    message = update.effective_message
    user = update.effective_user
    if message is None:
        return

    if not await _is_authorized_admin(user.id if user else None, context):
        logger.warning(
            "Unauthorized /inspect attempt by user_id=%s",
            user.id if user else "unknown",
        )
        await message.reply_text(
            "⛔ Unauthorized: <code>/inspect</code> is restricted to the bot owner and promoted administrators.",
            parse_mode=ParseMode.HTML,
        )
        return

    query_text = " ".join(context.args).strip() if context.args else ""
    if not query_text:
        await message.reply_text(
            "Please provide a player name.\n"
            "<b>Usage:</b> <code>/inspect &lt;player name&gt;</code>\n"
            "<i>Example:</i> <code>/inspect Virat Kohli</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    cfg = get_settings(context)
    dataset_manager = get_dataset_manager(context)
    try:
        datasets = await dataset_manager.read_all_formats()
    except DatasetError as exc:
        logger.error("Failed reading datasets in /inspect: %s", exc)
        await message.reply_text("❌ Unable to read player datasets right now.")
        return

    result = search_player_across_formats(
        datasets,
        query_text,
        fuzzy_threshold=cfg.fuzzy_match_threshold,
        max_suggestions=cfg.max_search_suggestions,
    )

    if result.exact_matches:
        formats = list(result.exact_matches.keys())
        if len(formats) == 1:
            fmt = formats[0]
            await send_inspect_card(
                context.bot,
                message.chat_id,
                result.exact_matches[fmt],
                fmt,
                context,
                reply_to_message_id=message.message_id,
            )
            return

        first_player = result.exact_matches[formats[0]]
        display_name = str(first_player.get("name", result.query)).strip()
        keyboard = build_inspect_format_keyboard(display_name, formats)
        await message.reply_text(
            f"<b>Select Format to Inspect</b> for <b>{html.escape(display_name)}</b>:",
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
        return

    if result.suggestions:
        keyboard = build_inspect_suggestions_keyboard(result.suggestions)
        await message.reply_text(
            f"No exact match found for <b>{html.escape(result.query)}</b>.\n\n"
            "Did you mean one of these players?",
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
        return

    await message.reply_text(
        f"No matching player found for <b>{html.escape(result.query)}</b>.",
        parse_mode=ParseMode.HTML,
    )


async def inspect_format_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Admin-only callback for `/inspect` format buttons (`ins:<fmt>:<key>`)."""
    query = update.callback_query
    if query is None or not query.data:
        return

    user = query.from_user
    if not await _is_authorized_admin(user.id if user else None, context):
        await query.answer("Unauthorized: Admins only.", show_alert=True)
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
                f"{FORMAT_LABELS.get(fmt, fmt.upper())} inspection already displayed."
            )
            return

        dataset_manager = get_dataset_manager(context)
        try:
            datasets = await dataset_manager.read_all_formats()
        except DatasetError as exc:
            logger.error("Failed loading datasets in inspect callback: %s", exc)
            await query.answer("Failed to load player data.", show_alert=True)
            return

        _, matches = find_player_by_callback_key(datasets, cb_key)
        player = matches.get(fmt)
        if player is None:
            await query.answer(
                "Player record is not available in that format.", show_alert=True
            )
            return

        try:
            await send_inspect_card(context.bot, message.chat_id, player, fmt, context)
        except Exception:
            logger.exception("Error sending inspect card from callback")
            await query.answer("Failed to display inspection.", show_alert=True)
            return

        await dedup.mark_action_processed(message.chat_id, message.message_id, query.data)
        updated_markup = _mark_button_selected(message.reply_markup, query.data)
        if updated_markup is not None and updated_markup != message.reply_markup:
            try:
                await query.edit_message_reply_markup(reply_markup=updated_markup)
            except BadRequest:
                pass
        await query.answer(f"Inspecting {FORMAT_LABELS.get(fmt, fmt.upper())}")


async def inspect_suggestion_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Admin-only callback for `/inspect` fuzzy suggestion buttons (`ins_sug:<key>`)."""
    query = update.callback_query
    if query is None or not query.data:
        return

    user = query.from_user
    if not await _is_authorized_admin(user.id if user else None, context):
        await query.answer("Unauthorized: Admins only.", show_alert=True)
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
            logger.error("Failed loading datasets in inspect suggestion callback: %s", exc)
            await query.answer("Failed to load player data.", show_alert=True)
            return

        display_name, matches = find_player_by_callback_key(datasets, cb_key)
        if not matches or display_name is None:
            await query.answer("Suggested player is no longer available.", show_alert=True)
            return

        formats = list(matches.keys())
        if len(formats) == 1:
            fmt = formats[0]
            try:
                await send_inspect_card(
                    context.bot, message.chat_id, matches[fmt], fmt, context
                )
            except Exception:
                logger.exception("Error sending inspect card from suggestion")
                await query.answer("Failed to display inspection.", show_alert=True)
                return
            await dedup.mark_action_processed(
                message.chat_id, message.message_id, query.data
            )
            try:
                await query.edit_message_text(
                    text=(
                        f"Inspecting <b>{html.escape(display_name)}</b> "
                        f"({FORMAT_LABELS.get(fmt, fmt.upper())})."
                    ),
                    parse_mode=ParseMode.HTML,
                )
            except BadRequest:
                pass
            await query.answer()
            return

        await dedup.mark_action_processed(message.chat_id, message.message_id, query.data)
        keyboard = build_inspect_format_keyboard(display_name, formats)
        try:
            await query.edit_message_text(
                text=f"<b>Select Format to Inspect</b> for <b>{html.escape(display_name)}</b>:",
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
        except BadRequest:
            await context.bot.send_message(
                chat_id=message.chat_id,
                text=f"<b>Select Format to Inspect</b> for <b>{html.escape(display_name)}</b>:",
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
        await query.answer()
