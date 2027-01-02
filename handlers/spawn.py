"""Group-only card spawn listener, inline option claimer, `/win`, and `/testspawn`."""

from __future__ import annotations

import asyncio
import html
import io
import logging
import random
from urllib.parse import urlparse

import httpx
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update, User
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from config import FORMAT_LABELS
from handlers import (
    get_admin_manager,
    get_callback_dedup,
    get_collection_manager,
    get_currency_manager,
    get_dataset_manager,
    get_settings,
    get_spawn_manager,
)
from services.admin_manager import AdminStorageError
from services.collection_manager import CollectionError
from services.currency_manager import (
    CurrencyError,
    format_counters,
    roll_bonus_counters,
)
from services.dataset_manager import DatasetError
from services.role_detection import analyze_player
from services.spawn_manager import ActiveSpawn, SpawnMode
from utils.validators import canonical_name_key

logger = logging.getLogger(__name__)

_GROUP_CHAT_TYPES = {ChatType.GROUP, ChatType.SUPERGROUP}


def _is_group_chat(update: Update) -> bool:
    chat = update.effective_chat
    return chat is not None and chat.type in _GROUP_CHAT_TYPES


def _user_mention_html(user: User) -> str:
    label = html.escape(user.full_name or user.username or str(user.id))
    return f'<a href="tg://user?id={user.id}">{label}</a>'


async def _maybe_award_win_counters(
    context: ContextTypes.DEFAULT_TYPE,
    user: User,
    *,
    rng: random.Random | None = None,
) -> int | None:
    """Occasionally award 20–50 Counters (💮) on winning a drop."""
    bonus = roll_bonus_counters(probability=0.40, min_amount=20, max_amount=50, rng=rng)
    if bonus is None:
        return None
    currency_manager = get_currency_manager(context)
    try:
        await currency_manager.add_cash(user.id, bonus, username=user.username)
        return bonus
    except CurrencyError as exc:
        logger.warning("Failed crediting drop bonus Counters to %s: %s", user.id, exc)
        return None


def _is_valid_http_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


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
        logger.warning("Spawn image download failed for '%s': %s", image_url, exc)
        return None


def build_spawn_options_keyboard(spawn: ActiveSpawn) -> InlineKeyboardMarkup | None:
    """Build inline cricketer option buttons (`spn:<spawn_id>:<idx>`) for options mode."""
    if spawn.mode != "options" or not spawn.options:
        return None
    buttons = [
        InlineKeyboardButton(
            text=option_name,
            callback_data=f"spn:{spawn.spawn_id}:{idx}",
        )
        for idx, option_name in enumerate(spawn.options)
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(rows)


def format_spawn_caption(spawn: ActiveSpawn, role_label: str) -> str:
    """Build spawn prompt without giving away the cricketer's name."""
    fmt_label = FORMAT_LABELS.get(spawn.format, spawn.format.upper())
    if spawn.allowed_user_id is not None:
        mention = spawn.allowed_user_mention or f"User <code>{spawn.allowed_user_id}</code>"
        header = f"🎯 <b>Personal Card Drop for {mention}!</b>"
        scope_note = "Only this user can claim this drop."
    else:
        header = "⚡ <b>Group Card Drop!</b>"
        scope_note = "First player in the group to get it right wins this card!"

    prompt = (
        "Tap the matching cricketer below:"
        if spawn.mode == "options"
        else "Guess the cricketer using:\n<code>/win &lt;cricketer name&gt;</code>"
    )

    return (
        f"{header}\n"
        f"<b>Format:</b> {html.escape(fmt_label)} | <b>Role:</b> {html.escape(role_label)}\n"
        f"<i>{scope_note}</i>\n\n"
        f"{prompt}"
    )


async def send_spawn_message(
    bot: Bot,
    chat_id: int,
    spawn: ActiveSpawn,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Post a spawned card drop (photo with fallback to text) to the group chat."""
    cfg = get_settings(context)
    analysis = analyze_player(spawn.player_record, thresholds=cfg.thresholds)
    caption = format_spawn_caption(spawn, analysis.role)
    reply_markup = build_spawn_options_keyboard(spawn)
    image_url = str(spawn.player_record.get("image", "")).strip()

    if _is_valid_http_url(image_url):
        try:
            await bot.send_photo(
                chat_id=chat_id,
                photo=image_url,
                caption=caption,
                parse_mode=ParseMode.HTML,
                has_spoiler=True,
                reply_markup=reply_markup,
            )
            return
        except TelegramError as exc:
            logger.warning("Spawn send_photo URL failed (%s): %s", spawn.player_name, exc)
            image_bytes = await _fetch_image_bytes(image_url)
            if image_bytes:
                try:
                    bio = io.BytesIO(image_bytes)
                    bio.name = f"drop_{spawn.format}.png"
                    await bot.send_photo(
                        chat_id=chat_id,
                        photo=bio,
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        has_spoiler=True,
                        reply_markup=reply_markup,
                    )
                    return
                except TelegramError:
                    pass

    await bot.send_message(
        chat_id=chat_id,
        text=f"{caption}\n\n<i>(Card image unavailable)</i>",
        parse_mode=ParseMode.HTML,
        reply_markup=reply_markup,
    )


async def group_message_tracker(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Track non-command group messages and trigger 100-message GC card spawns."""
    if not _is_group_chat(update):
        return
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None or user.is_bot:
        return

    spawn_manager = get_spawn_manager(context)
    triggers = await spawn_manager.record_group_message(chat.id, user.id)
    if not triggers:
        return

    dataset_manager = get_dataset_manager(context)
    try:
        datasets = await dataset_manager.read_all_formats()
    except DatasetError as exc:
        logger.error("Failed reading datasets during spawn trigger: %s", exc)
        return

    mention = _user_mention_html(user)
    for trigger in triggers:
        spawn = await asyncio.to_thread(
            spawn_manager.create_spawn,
            chat_id=chat.id,
            datasets=datasets,
            allowed_user_id=trigger.allowed_user_id,
            allowed_user_mention=mention if trigger.allowed_user_id else None,
        )
        if spawn is None:
            logger.debug("Skipping spawn in chat %s: datasets are empty.", chat.id)
            return
        try:
            await send_spawn_message(context.bot, chat.id, spawn, context)
        except Exception:
            logger.exception("Failed sending spawned drop in chat %s", chat.id)


async def spawn_option_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle inline option button taps on an active group card drop."""
    query = update.callback_query
    if query is None or not query.data:
        return

    dedup = get_callback_dedup(context)
    if not await dedup.register_query_id(query.id):
        await query.answer()
        return

    message = query.message
    clicker = query.from_user
    if message is None or clicker is None:
        await query.answer()
        return

    parts = query.data.split(":", 2)
    if len(parts) != 3 or not parts[2].isdigit():
        await query.answer("Invalid option.", show_alert=True)
        return
    _, spawn_id, idx_str = parts
    chosen_idx = int(idx_str)

    spawn_manager = get_spawn_manager(context)
    collection_manager = get_collection_manager(context)

    outcome = await spawn_manager.try_claim_option(
        message.chat_id, spawn_id, clicker.id, chosen_idx
    )
    if outcome.status == "expired":
        await query.answer("This card drop has expired.", show_alert=True)
        return
    if outcome.status == "not_owner":
        await query.answer(
            "🎯 This personal card drop belongs to the user who triggered it!",
            show_alert=True,
        )
        return
    if outcome.status == "already_claimed":
        await query.answer("This card has already been claimed!", show_alert=True)
        return
    if outcome.status == "already_missed":
        await query.answer("You already missed your guess for this drop!", show_alert=True)
        return
    if outcome.status == "wrong":
        is_open = outcome.spawn is not None and outcome.spawn.allowed_user_id is None
        msg_txt = (
            "❌ Wrong cricketer! Wait for the next drop."
            if is_open
            else "❌ Wrong cricketer — try again!"
        )
        await query.answer(msg_txt, show_alert=True)
        return

    spawn = outcome.spawn
    if spawn is None:
        await query.answer("Error claiming card.", show_alert=True)
        return

    try:
        grant_res = await collection_manager.grant_card(
            clicker.id,
            spawn.player_name,
            spawn.format,
            username=clicker.username,
            source="spawn_options",
        )
    except CollectionError as exc:
        logger.error("Failed granting claimed option card: %s", exc)
        await query.answer("Error saving card. Please try again.", show_alert=True)
        return

    bonus_cash = await _maybe_award_win_counters(context, clicker)
    bonus_line = (
        f"\n💰 Bonus: <b>+{format_counters(bonus_cash)}</b> Counters!"
        if bonus_cash
        else ""
    )

    fmt_label = FORMAT_LABELS.get(spawn.format, spawn.format.upper())
    winner_mention = _user_mention_html(clicker)
    copies_note = f" (×{grant_res.count})" if grant_res.count > 1 else ""
    claimed_text = (
        f"🎉 <b>Card Claimed!</b>\n"
        f"{winner_mention} got <b>{html.escape(spawn.player_name)}</b> "
        f"(<b>{fmt_label}</b>){copies_note}!{bonus_line}\n"
        f"Use <code>/flex {html.escape(spawn.player_name)}</code> or <code>/mycards</code>."
    )

    try:
        if message.photo:
            await query.edit_message_caption(
                caption=claimed_text,
                parse_mode=ParseMode.HTML,
                reply_markup=None,
            )
        else:
            await query.edit_message_text(
                text=claimed_text,
                parse_mode=ParseMode.HTML,
                reply_markup=None,
            )
    except BadRequest:
        await context.bot.send_message(
            chat_id=message.chat_id,
            text=claimed_text,
            parse_mode=ParseMode.HTML,
        )

    await query.answer(f"🎉 Claimed {spawn.player_name} ({fmt_label})!")


async def win_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Claim an active `/win` card drop in a group by guessing the cricketer's name."""
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None:
        return

    if not _is_group_chat(update):
        await message.reply_text(
            "Card spawns and <code>/win</code> only work in group chats.",
            parse_mode=ParseMode.HTML,
        )
        return

    guess = " ".join(context.args).strip() if context.args else ""
    if not guess:
        await message.reply_text(
            "<b>Usage:</b> <code>/win &lt;cricketer name&gt;</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    spawn_manager = get_spawn_manager(context)
    collection_manager = get_collection_manager(context)
    outcome = await spawn_manager.try_claim_win(chat.id, user.id, guess)

    if outcome.status == "no_active":
        await message.reply_text("No active card drops in this group right now.")
        return
    if outcome.status == "not_owner":
        await message.reply_text(
            "🎯 The active <code>/win</code> drop is a personal spawn for another user!",
            parse_mode=ParseMode.HTML,
        )
        return
    if outcome.status == "wrong_mode":
        await message.reply_text(
            "Tap one of the inline option buttons on the active drop to claim it!"
        )
        return
    if outcome.status == "wrong" or outcome.spawn is None:
        await message.reply_text("❌ Wrong guess! Try again.")
        return

    spawn = outcome.spawn
    try:
        grant_res = await collection_manager.grant_card(
            user.id,
            spawn.player_name,
            spawn.format,
            username=user.username,
            source="spawn_win",
        )
    except CollectionError as exc:
        logger.error("Failed granting /win card: %s", exc)
        await message.reply_text("❌ Failed to save card to your collection.")
        return

    bonus_cash = await _maybe_award_win_counters(context, user)
    bonus_line = (
        f"\n💰 Bonus: <b>+{format_counters(bonus_cash)}</b> Counters!"
        if bonus_cash
        else ""
    )

    fmt_label = FORMAT_LABELS.get(spawn.format, spawn.format.upper())
    copies_note = f" (×{grant_res.count})" if grant_res.count > 1 else ""
    await message.reply_text(
        f"🎉 {_user_mention_html(user)} guessed correctly and won "
        f"<b>{html.escape(spawn.player_name)}</b> (<b>{fmt_label}</b>){copies_note}!{bonus_line}\n"
        f"View with <code>/flex {html.escape(spawn.player_name)}</code> or <code>/mycards</code>.",
        parse_mode=ParseMode.HTML,
    )


async def testspawn_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only `/testspawn [personal|gc] [options|win]` to test drops immediately in a group."""
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None:
        return

    admin_manager = get_admin_manager(context)
    try:
        is_admin = await admin_manager.is_admin(user.id)
    except AdminStorageError:
        is_admin = False

    if not is_admin:
        logger.warning("Unauthorized /testspawn attempt by user_id=%s", user.id)
        await message.reply_text(
            "⛔ Unauthorized: <code>/testspawn</code> is restricted to the bot owner and promoted administrators.",
            parse_mode=ParseMode.HTML,
        )
        return

    if not _is_group_chat(update):
        await message.reply_text(
            "<code>/testspawn</code> can only be used inside a group chat.",
            parse_mode=ParseMode.HTML,
        )
        return

    scope = "gc"
    mode: SpawnMode | None = None
    for raw_arg in context.args or ():
        token = raw_arg.strip().casefold()
        if token in {"personal", "user"}:
            scope = "personal"
        elif token in {"gc", "group"}:
            scope = "gc"
        elif token == "options":
            mode = "options"
        elif token == "win":
            mode = "win"
        else:
            await message.reply_text(
                "Invalid argument.\n"
                "<b>Usage:</b> <code>/testspawn [personal|gc] [options|win]</code>",
                parse_mode=ParseMode.HTML,
            )
            return

    dataset_manager = get_dataset_manager(context)
    try:
        datasets = await dataset_manager.read_all_formats()
    except DatasetError as exc:
        logger.error("Failed reading datasets in /testspawn: %s", exc)
        await message.reply_text("❌ Unable to read player datasets.")
        return

    spawn_manager = get_spawn_manager(context)
    spawn = await asyncio.to_thread(
        spawn_manager.create_spawn,
        chat_id=chat.id,
        datasets=datasets,
        allowed_user_id=user.id if scope == "personal" else None,
        allowed_user_mention=_user_mention_html(user) if scope == "personal" else None,
        mode=mode,
    )
    if spawn is None:
        await message.reply_text(
            "⚠️ Cannot spawn: all player datasets are currently empty. Add players first with <code>/addplayer</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    await send_spawn_message(context.bot, chat.id, spawn, context)
