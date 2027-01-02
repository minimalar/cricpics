"""Handlers for weekly auction contracts: owner `/addcontract` and player `/contracted`."""

from __future__ import annotations

import html
import logging
import random

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from config import FORMAT_LABELS
from handlers import (
    get_admin_manager,
    get_auction_manager,
    get_callback_dedup,
    get_collection_manager,
    get_dataset_manager,
)
from handlers.admin import _format_user_label, _resolve_target_user
from services.auction_manager import AuctionError, PLAYERS_PER_CONTRACT, UserContract
from services.collection_manager import CollectionError
from services.dataset_manager import DatasetError

logger = logging.getLogger(__name__)


def _build_unpack_keyboard(user_id: int, contracts: list[UserContract]) -> InlineKeyboardMarkup | None:
    sealed = [c for c in contracts if not c.unpacked]
    if not sealed:
        return None
    rows = [
        [
            InlineKeyboardButton(
                text=f"📦 Unpack: {c.title}",
                callback_data=f"ctr:{user_id}:{c.user_contract_id}",
            )
        ]
        for c in sealed[:8]
    ]
    return InlineKeyboardMarkup(rows)


async def addcontract_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Owner-only `/addcontract` to add weekly auction packs or gift a contract."""
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return

    admin_manager = get_admin_manager(context)
    if not admin_manager.is_owner(user.id):
        logger.warning("Unauthorized /addcontract attempt by user_id=%s", user.id)
        await message.reply_text(
            "⛔ Unauthorized: Only the bot owner can add contracts.",
            parse_mode=ParseMode.HTML,
        )
        return

    args = list(context.args or ())
    usage = (
        "<b>Add Contract Pack (Owner Only)</b>\n\n"
        "<b>Weekly Live Auction (up to 10/week, Sun–Sat):</b>\n"
        "• <code>/addcontract Elite Pacers Contract</code> — Add/replace an open slot this week\n"
        "• <code>/addcontract next Mega World XI Pack</code> — Add to next week's auction\n\n"
        "<b>Grant Contract Directly to User (for instant /contracted unpack):</b>\n"
        "• Reply to a user: <code>/addcontract gift Star Pack</code>\n"
        "• By user ID: <code>/addcontract gift 123456789 Star Pack</code>"
    )
    if not args:
        await message.reply_text(usage, parse_mode=ParseMode.HTML)
        return

    auction_manager = get_auction_manager(context)
    mode_token = args[0].strip().casefold()

    if mode_token == "gift":
        rest = args[1:]
        if not rest:
            await message.reply_text(usage, parse_mode=ParseMode.HTML)
            return

        target_id: int | None = None
        target_username: str | None = None
        target_full_name: str | None = None
        title = ""

        if message.reply_to_message and message.reply_to_message.from_user:
            replied = message.reply_to_message.from_user
            if replied.is_bot:
                await message.reply_text("❌ Cannot gift a contract to a bot.")
                return
            target_id = replied.id
            target_username = replied.username
            target_full_name = replied.full_name
            title = " ".join(rest).strip()
        elif len(rest) >= 2 and (rest[0].lstrip("-").isdigit() or rest[0].startswith("@")):
            saved_args = context.args
            context.args = [rest[0]]
            try:
                resolved = await _resolve_target_user(
                    update,
                    context,
                    command_name="addcontract",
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
            title = " ".join(rest[1:]).strip()
        else:
            target_id = user.id
            target_username = user.username
            target_full_name = user.full_name
            title = " ".join(rest).strip()

        if not title:
            await message.reply_text("❌ Please provide a contract title.")
            return

        try:
            uc = await auction_manager.grant_contract(
                target_id,
                title,
                username=target_username,
                source="owner",
            )
        except AuctionError as exc:
            await message.reply_text(f"❌ {html.escape(str(exc))}")
            return

        label = _format_user_label(target_id, target_username, target_full_name)
        await message.reply_text(
            f"📦 Granted contract <b>{html.escape(uc.title)}</b> ({PLAYERS_PER_CONTRACT} random cards) to {label}.\n"
            "They can unpack it using <code>/contracted</code>!",
            parse_mode=ParseMode.HTML,
        )
        return

    next_week = False
    if mode_token == "next":
        next_week = True
        args = args[1:]

    title = " ".join(args).strip()
    if not title:
        await message.reply_text(usage, parse_mode=ParseMode.HTML)
        return

    try:
        contract = await auction_manager.add_owner_contract(
            title,
            next_week=next_week,
            created_by=user.id,
        )
    except AuctionError as exc:
        await message.reply_text(f"❌ {html.escape(str(exc))}")
        return

    when_label = "Next Week" if next_week else "This Week"
    await message.reply_text(
        f"✅ Added Contract <b>#{contract.slot_number}</b> ({when_label} — {contract.week_key.isoformat()}):\n"
        f"📜 <b>{html.escape(contract.title)}</b>\n"
        f"• Base Price: <b>{contract.base_price:,} 💮</b> | Max Bid: <b>{contract.max_bid:,} 💮</b>\n"
        f"• Players Unpacked on Win: <b>{PLAYERS_PER_CONTRACT} random cards</b>",
        parse_mode=ParseMode.HTML,
    )


async def contracted_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle `/contracted` to inspect or unpack won contracts into 4 random player cards."""
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return

    auction_manager = get_auction_manager(context)
    try:
        await auction_manager.settle_ended_auctions()
        contracts = await auction_manager.get_user_contracts(user.id)
    except AuctionError as exc:
        logger.error("Failed loading contracts for user_id=%s: %s", user.id, exc)
        await message.reply_text("❌ Unable to load your contracts right now.")
        return

    if not contracts:
        await message.reply_text(
            "📜 <b>Your Contracts</b>\n\n"
            "You don't own any contracts yet!\n"
            "Bid on weekly 10-contract auctions in the <b>Live Auction Room</b> (Web App via <code>/market</code>).",
            parse_mode=ParseMode.HTML,
        )
        return

    sealed = [c for c in contracts if not c.unpacked]
    unpacked = [c for c in contracts if c.unpacked]

    lines = [f"📜 <b>Your Contracts ({len(contracts)})</b>", ""]
    if sealed:
        lines.append(f"<b>📦 Ready to Unpack ({len(sealed)}):</b>")
        for c in sealed:
            lines.append(f"• <b>{html.escape(c.title)}</b> ({PLAYERS_PER_CONTRACT} players)")
        lines.append("")

    if unpacked:
        lines.append(f"<b>✅ Recently Unpacked ({len(unpacked)}):</b>")
        for c in unpacked[:5]:
            roster = ", ".join(
                f"{card['name']} ({FORMAT_LABELS.get(card['format'], card['format'].upper())})"
                for card in c.unpacked_cards
            )
            lines.append(f"• <b>{html.escape(c.title)}</b>: {html.escape(roster)}")

    markup = _build_unpack_keyboard(user.id, contracts)
    await message.reply_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
    )


async def contracted_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    rng: random.Random | None = None,
) -> None:
    """Handle `ctr:<user_id>:<user_contract_id>` unpacking into 4 random cards."""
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

    parts = query.data.split(":", 2)
    if len(parts) != 3:
        await query.answer("Invalid contract action.", show_alert=True)
        return
    _, req_id_str, uc_id = parts
    try:
        requester_id = int(req_id_str)
    except ValueError:
        await query.answer("Invalid contract action.", show_alert=True)
        return

    if clicker.id != requester_id:
        await query.answer(
            "🔒 Only the owner of this contract can unpack it!", show_alert=True
        )
        return

    dataset_manager = get_dataset_manager(context)
    auction_manager = get_auction_manager(context)
    collection_manager = get_collection_manager(context)

    try:
        datasets = await dataset_manager.read_all_formats()
        unpacked = await auction_manager.unpack_contract(
            clicker.id, uc_id, datasets, rng=rng
        )
    except (DatasetError, AuctionError) as exc:
        logger.error("Failed unpacking contract %s: %s", uc_id, exc)
        await query.answer(str(exc)[:180], show_alert=True)
        return

    if unpacked is None:
        await query.answer("This contract was already unpacked or unavailable!", show_alert=True)
        return

    signed_lines: list[str] = []
    for idx, card in enumerate(unpacked.unpacked_cards, start=1):
        p_name = card["name"]
        fmt = card["format"]
        fmt_label = FORMAT_LABELS.get(fmt, fmt.upper())
        try:
            grant = await collection_manager.grant_card(
                clicker.id,
                p_name,
                fmt,
                username=clicker.username,
                source="contract",
            )
            copies = f" (×{grant.count})" if grant.count > 1 else ""
        except CollectionError:
            copies = ""
        signed_lines.append(
            f"{idx}. <b>{html.escape(p_name)}</b> — <b>{html.escape(fmt_label)}</b>{copies}"
        )

    remaining = await auction_manager.get_user_contracts(clicker.id)
    next_markup = _build_unpack_keyboard(clicker.id, remaining)
    result_text = (
        f"🎉 <b>Contract Unpacked!</b>\n"
        f"📜 <b>{html.escape(unpacked.title)}</b>\n\n"
        f"<b>Signed {len(signed_lines)} Players to Your Vault:</b>\n"
        + "\n".join(signed_lines)
        + "\n\n<i>Inspect them anytime with <code>/flex &lt;player name&gt;</code> or <code>/mycards</code>!</i>"
    )
    try:
        await query.edit_message_text(
            result_text,
            parse_mode=ParseMode.HTML,
            reply_markup=next_markup,
        )
    except BadRequest:
        pass
    await query.answer(f"📦 Unpacked {len(signed_lines)} player cards!")


async def settle_ended_auctions_and_notify(app_or_ctx: object) -> int:
    """Settle ended weekly auctions and DM winners to unpack via `/contracted`."""
    from config import Settings, settings as default_settings
    from services.auction_manager import AuctionManager

    bot_data = getattr(app_or_ctx, "bot_data", {})
    cfg: Settings = bot_data.get("settings") or default_settings
    db = bot_data.get("database")
    am: AuctionManager | None = bot_data.get("auction_manager")
    if am is None:
        am = AuctionManager(auctions_file=cfg.auctions_file, db=db)
        am.ensure_initialized()
        bot_data["auction_manager"] = am

    awarded = await am.settle_ended_auctions()
    if not awarded:
        return 0

    bot = getattr(app_or_ctx, "bot", None)
    if bot is not None:
        for uc in awarded:
            try:
                await bot.send_message(
                    chat_id=uc.user_id,
                    text=(
                        f"🏆 <b>Weekly Auction Won!</b>\n"
                        f"You won contract <b>{html.escape(uc.title)}</b> for "
                        f"<b>{uc.won_bid:,} 💮</b>!\n\n"
                        f"Use <code>/contracted</code> to unpack your {PLAYERS_PER_CONTRACT} random player cards!"
                    ),
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
    return len(awarded)
