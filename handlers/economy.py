"""Economy & Sport Marketplace handlers: /bal, /balance, /addcash, and /market."""

from __future__ import annotations

import html
import logging
from datetime import datetime, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from config import FORMAT_LABELS
from handlers import (
    get_admin_manager,
    get_callback_dedup,
    get_collection_manager,
    get_currency_manager,
    get_dataset_manager,
    get_market_manager,
    get_settings,
)
from handlers.admin import _format_user_label, _resolve_target_user
from services.admin_manager import AdminStorageError
from services.collection_manager import CollectionError
from services.currency_manager import CURRENCY_SYMBOL, CurrencyError, format_counters
from services.dataset_manager import DatasetError
from services.market_manager import (
    DAILY_MARKET_SLOTS,
    IST,
    DailyMarket,
    MarketError,
    current_ist_date,
    seconds_until_ist_midnight,
)
from services.search_manager import format_remaining_duration

logger = logging.getLogger(__name__)

_MAX_ADDCASH_AMOUNT = 10_000_000


async def bal_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/bal` and `/balance` to show a user's Counters (💮) cash."""
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return

    target = user
    if message.reply_to_message and message.reply_to_message.from_user:
        replied = message.reply_to_message.from_user
        if not replied.is_bot:
            target = replied

    currency_manager = get_currency_manager(context)
    try:
        balance = await currency_manager.get_balance(target.id)
    except CurrencyError as exc:
        logger.error("Failed fetching balance for user_id=%s: %s", target.id, exc)
        await message.reply_text("❌ Unable to load balance right now. Please try again.")
        return

    label = (
        f"@{html.escape(target.username)}"
        if target.username
        else html.escape(target.full_name or target.first_name or str(target.id))
    )
    await message.reply_text(
        f"💳 <b>{label}'s Wallet</b>\n"
        f"<b>Counters:</b> <code>{format_counters(balance)}</code>\n\n"
        "<i>Spend Counters in the daily Sport Marketplace with</i> <code>/market</code>.",
        parse_mode=ParseMode.HTML,
    )


async def addcash_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only `/addcash` to grant Counters (💮) to a user (or yourself)."""
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return

    admin_manager = get_admin_manager(context)
    if admin_manager.owner_id is None:
        await message.reply_text(
            "⛔ Owner access is not configured. Set <code>OWNER_ID</code> in <code>.env</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    if not admin_manager.is_owner(user.id):
        logger.warning("Unauthorized /addcash attempt by user_id=%s", user.id)
        await message.reply_text(
            f"⛔ Unauthorized: Only the bot owner can add Counters ({CURRENCY_SYMBOL}).",
            parse_mode=ParseMode.HTML,
        )
        return

    args = list(context.args or ())
    usage_html = (
        f"<b>Add Counters ({CURRENCY_SYMBOL}) — Owner Only</b>\n\n"
        "<b>Usage:</b>\n"
        "• Reply to a user's message: <code>/addcash 500</code>\n"
        "• By user ID or @username: <code>/addcash 123456789 500</code>\n"
        "• Add to yourself: <code>/addcash 500</code>"
    )

    if not args:
        await message.reply_text(usage_html, parse_mode=ParseMode.HTML)
        return

    target_id: int | None = None
    target_username: str | None = None
    target_full_name: str | None = None
    amount: int | None = None

    if len(args) == 1:
        raw_amt = args[0].strip()
        if not raw_amt.lstrip("+-").isdigit():
            await message.reply_text(usage_html, parse_mode=ParseMode.HTML)
            return
        amount = int(raw_amt)
        if message.reply_to_message and message.reply_to_message.from_user:
            replied = message.reply_to_message.from_user
            if replied.is_bot:
                await message.reply_text("❌ Cannot add Counters to a bot.")
                return
            target_id = replied.id
            target_username = replied.username
            target_full_name = replied.full_name
        else:
            target_id = user.id
            target_username = user.username
            target_full_name = user.full_name
    elif len(args) == 2:
        raw_amt = args[1].strip()
        if not raw_amt.lstrip("+-").isdigit():
            await message.reply_text(
                "❌ Second argument must be a whole number amount (e.g. <code>/addcash 123456789 500</code>).",
                parse_mode=ParseMode.HTML,
            )
            return
        amount = int(raw_amt)
        saved_args = context.args
        context.args = [args[0]]
        try:
            resolved = await _resolve_target_user(
                update,
                context,
                command_name="addcash",
                admin_manager=admin_manager,
            )
        finally:
            context.args = saved_args
        if resolved.error or resolved.user_id is None:
            await message.reply_text(
                resolved.error or "Unable to resolve target user.",
                parse_mode=ParseMode.HTML,
            )
            return
        target_id = resolved.user_id
        target_username = resolved.username
        target_full_name = resolved.full_name
    else:
        await message.reply_text(usage_html, parse_mode=ParseMode.HTML)
        return

    assert target_id is not None and amount is not None
    if amount <= 0 or amount > _MAX_ADDCASH_AMOUNT:
        await message.reply_text(
            f"❌ Amount must be between <b>1</b> and <b>{_MAX_ADDCASH_AMOUNT:,}</b> {CURRENCY_SYMBOL}.",
            parse_mode=ParseMode.HTML,
        )
        return

    currency_manager = get_currency_manager(context)
    try:
        new_balance = await currency_manager.add_cash(
            target_id, amount, username=target_username
        )
    except CurrencyError as exc:
        logger.error("Failed adding cash for user_id=%s: %s", target_id, exc)
        await message.reply_text("❌ Database error while updating Counters balance.")
        return

    label = _format_user_label(target_id, target_username, target_full_name)
    await message.reply_text(
        f"✅ Added <b>{format_counters(amount)}</b> Counters to {label}.\n"
        f"💳 New Balance: <code>{format_counters(new_balance)}</code>",
        parse_mode=ParseMode.HTML,
    )


def _format_market_text(
    market: DailyMarket,
    *,
    balance: int,
    purchased_slots: set[int],
    now: datetime | None = None,
) -> str:
    ref = now.astimezone(IST) if now is not None else datetime.now(IST)
    reset_in = format_remaining_duration(seconds_until_ist_midnight(ref))
    date_label = market.market_date.strftime("%d %b %Y")
    lines = [
        f"🏟 <b>Sport Marketplace</b> — <b>{date_label}</b>",
        f"🔄 <i>Daily refresh at 00:00 AM IST (in {html.escape(reset_in)})</i>",
        f"💳 <b>Your Balance:</b> <code>{format_counters(balance)}</code>",
        "",
    ]

    if not market.slots:
        lines.append(
            "<i>No cards are available in the database yet. Ask an admin to add players!</i>"
        )
        return "\n".join(lines)

    for slot in market.slots[:DAILY_MARKET_SLOTS]:
        fmt_label = FORMAT_LABELS.get(slot.format, slot.format.upper())
        status = " ✅ <i>Purchased</i>" if slot.slot_index in purchased_slots else ""
        lines.append(
            f"<b>{slot.slot_index + 1}. {html.escape(slot.player_name)}</b> "
            f"(<b>{html.escape(fmt_label)}</b>) — {html.escape(slot.role_label)}\n"
            f"   💰 Price: <b>{format_counters(slot.price)}</b>{status}"
        )

    lines.extend(["", "<i>Tap a card below to purchase with your Counters!</i>"])
    return "\n".join(lines)


def _build_market_keyboard(
    user_id: int,
    market: DailyMarket,
    *,
    purchased_slots: set[int],
) -> InlineKeyboardMarkup:
    date_iso = market.market_date.isoformat()
    rows: list[list[InlineKeyboardButton]] = []
    for slot in market.slots[:DAILY_MARKET_SLOTS]:
        fmt_label = FORMAT_LABELS.get(slot.format, slot.format.upper())
        if slot.slot_index in purchased_slots:
            label = f"✅ #{slot.slot_index + 1} {slot.player_name} ({fmt_label}) — Bought"
        else:
            label = (
                f"🛒 #{slot.slot_index + 1} {slot.player_name} ({fmt_label}) "
                f"• {slot.price} {CURRENCY_SYMBOL}"
            )
        rows.append(
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=f"mkt:{user_id}:{date_iso}:{slot.slot_index}",
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="🔄 Refresh Marketplace",
                callback_data=f"mkt:{user_id}:{date_iso}:refresh",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


async def market_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/market` and `/marketplace` showing 5 daily cards rotating 00:00 AM IST."""
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return

    cfg = get_settings(context)
    dataset_manager = get_dataset_manager(context)
    market_manager = get_market_manager(context)
    currency_manager = get_currency_manager(context)

    try:
        datasets = await dataset_manager.read_all_formats()
        market = await market_manager.get_daily_market(
            datasets, thresholds=cfg.thresholds
        )
        balance = await currency_manager.get_balance(user.id)
        purchased = await market_manager.get_user_purchased_slots(
            user.id, market.market_date
        )
    except (DatasetError, MarketError, CurrencyError) as exc:
        logger.error("Failed loading /market: %s", exc)
        await message.reply_text("❌ Unable to load the Sport Marketplace right now.")
        return

    text = _format_market_text(market, balance=balance, purchased_slots=purchased)
    markup = _build_market_keyboard(user.id, market, purchased_slots=purchased)
    await message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
    )


async def market_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `mkt:<user_id>:<YYYY-MM-DD>:<slot|refresh>` Sport Marketplace buttons."""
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
        await query.answer("Invalid marketplace action.", show_alert=True)
        return

    _, req_id_str, date_str, action = parts
    try:
        requester_id = int(req_id_str)
    except ValueError:
        await query.answer("Invalid marketplace action.", show_alert=True)
        return

    if clicker.id != requester_id:
        await query.answer(
            "🔒 Run /market yourself to buy cards with your own Counters!",
            show_alert=True,
        )
        return

    today_ist = current_ist_date()
    if date_str != today_ist.isoformat():
        await query.answer(
            "⏰ Today's marketplace refreshed at 00:00 AM IST! Run /market to view the new 5 cards.",
            show_alert=True,
        )
        return

    cfg = get_settings(context)
    dataset_manager = get_dataset_manager(context)
    market_manager = get_market_manager(context)
    currency_manager = get_currency_manager(context)
    collection_manager = get_collection_manager(context)

    try:
        datasets = await dataset_manager.read_all_formats()
        market = await market_manager.get_daily_market(
            datasets, target_date=today_ist, thresholds=cfg.thresholds
        )
        purchased = await market_manager.get_user_purchased_slots(
            clicker.id, today_ist
        )
    except (DatasetError, MarketError) as exc:
        logger.error("Market reload failed on callback: %s", exc)
        await query.answer("Unable to refresh marketplace right now.", show_alert=True)
        return

    answer_msg = ""
    if action != "refresh":
        if not action.isdigit():
            await query.answer("Invalid marketplace slot.", show_alert=True)
            return
        slot_idx = int(action)
        slot = next((s for s in market.slots if s.slot_index == slot_idx), None)
        if slot is None:
            await query.answer("This marketplace slot is unavailable.", show_alert=True)
            return

        if slot_idx in purchased:
            await query.answer("You already bought this card today!", show_alert=True)
            return

        try:
            spend = await currency_manager.try_spend(
                clicker.id, slot.price, username=clicker.username
            )
        except CurrencyError as exc:
            logger.error("Currency deduction failed in /market: %s", exc)
            await query.answer("Failed processing payment.", show_alert=True)
            return

        if not spend.success:
            await query.answer(
                f"❌ Not enough Counters! Need {format_counters(slot.price)}, "
                f"you have {format_counters(spend.balance)}.",
                show_alert=True,
            )
            return

        try:
            recorded = await market_manager.record_purchase(
                clicker.id, today_ist, slot
            )
        except MarketError as exc:
            logger.error("Failed recording purchase; refunding: %s", exc)
            await currency_manager.add_cash(
                clicker.id, slot.price, username=clicker.username
            )
            await query.answer("Database error during purchase.", show_alert=True)
            return

        if not recorded:
            await currency_manager.add_cash(
                clicker.id, slot.price, username=clicker.username
            )
            await query.answer("You already bought this card today!", show_alert=True)
            return

        try:
            await collection_manager.grant_card(
                clicker.id,
                slot.player_name,
                slot.format,
                username=clicker.username,
                source="market",
            )
        except CollectionError as exc:
            logger.error("Failed granting market card after payment: %s", exc)
            await query.answer("Purchased recorded, card grant error.", show_alert=True)
            return

        purchased.add(slot_idx)
        fmt_label = FORMAT_LABELS.get(slot.format, slot.format.upper())
        answer_msg = (
            f"🎉 Bought {slot.player_name} ({fmt_label}) for {format_counters(slot.price)}!"
        )

    balance = await currency_manager.get_balance(clicker.id)
    text = _format_market_text(market, balance=balance, purchased_slots=purchased)
    markup = _build_market_keyboard(clicker.id, market, purchased_slots=purchased)
    try:
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=markup
        )
    except BadRequest as exc:
        if "message is not modified" not in str(exc).casefold():
            logger.warning("Failed updating market message: %s", exc)

    await query.answer(answer_msg or "Marketplace refreshed!")
