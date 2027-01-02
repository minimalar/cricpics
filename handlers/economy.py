"""Economy & Web-only Sport Marketplace handlers: /bal, /balance, /addcash, and /market."""

from __future__ import annotations

import html
import logging
from urllib.parse import urlencode

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.constants import ChatType, ParseMode
from telegram.ext import ContextTypes

from handlers import get_admin_manager, get_currency_manager, get_settings
from handlers.admin import _format_user_label, _resolve_target_user
from services.currency_manager import CURRENCY_SYMBOL, CurrencyError, format_counters

logger = logging.getLogger(__name__)

_MAX_ADDCASH_AMOUNT = 10_000_000


def _tab_webapp_url(base_url: str, tab: str) -> str:
    clean = base_url.strip()
    if not clean:
        return ""
    sep = "&" if "?" in clean else "?"
    return f"{clean}{sep}{urlencode({'tab': tab})}"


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
        "<i>Spend Counters in the Web Sport Marketplace (</i><code>/market</code><i>) or Live Auction Room!</i>",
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


async def market_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/market` and `/marketplace` by directing users to the Web Marketplace."""
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None:
        return

    cfg = get_settings(context)
    currency_manager = get_currency_manager(context)
    try:
        balance = await currency_manager.get_balance(user.id)
    except CurrencyError:
        balance = 0

    is_private = chat is not None and chat.type == ChatType.PRIVATE
    text = (
        "🏟 <b>Sport Marketplace &amp; Live Auction Room (Web Only)</b>\n\n"
        f"💳 <b>Your Balance:</b> <code>{format_counters(balance)}</code>\n\n"
        "• <b>Daily Shop:</b> 5 different cards per day (<b>800–1,500 💮</b>), resets at <b>00:00 AM IST</b>\n"
        "• <b>Reroll Market:</b> Change unbought cards for <b>1,000 💮</b>\n"
        "• <b>Live Auction Room:</b> 10 weekly contracts (Sun–Sat), bid <b>1,000–10,000 💮</b> on up to 4 contracts!"
    )

    if cfg.webapp_url and is_private:
        market_url = _tab_webapp_url(cfg.webapp_url, "market")
        auction_url = _tab_webapp_url(cfg.webapp_url, "auction")
        markup = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🏟 Open Sport Marketplace (Web)", web_app=WebAppInfo(url=market_url))],
                [InlineKeyboardButton("🔨 Open Live Auction Room (Web)", web_app=WebAppInfo(url=auction_url))],
            ]
        )
        await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    bot_username = getattr(context.bot, "username", None)
    if bot_username:
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "🏟 Open Market in Bot DM",
                        url=f"https://t.me/{bot_username}?start=market",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "🔨 Open Live Auction in Bot DM",
                        url=f"https://t.me/{bot_username}?start=auction",
                    )
                ],
            ]
        )
        await message.reply_text(
            text + "\n\n<i>Tap below to launch the Web Marketplace &amp; Auction Room in DM!</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
        return

    await message.reply_text(
        text + "\n\n<i>Open this bot in private DM and send <code>/market</code> to open the Web App!</i>",
        parse_mode=ParseMode.HTML,
    )
