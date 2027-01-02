"""Handlers for `/start` onboarding (Clubhouse Name setup) and `/setclub`."""

from __future__ import annotations

import html
import logging
from urllib.parse import urlencode

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.constants import ChatType, ParseMode
from telegram.ext import ContextTypes, ConversationHandler

from handlers import get_clubhouse_manager, get_settings
from services.clubhouse_manager import ClubhouseError
from utils.formatting import format_welcome_message

logger = logging.getLogger(__name__)

ONBOARD_CLUBHOUSE_NAME = 1


def _build_webapp_url(base_url: str, tab: str | None = None) -> str:
    clean = base_url.strip()
    if not clean or not tab:
        return clean
    sep = "&" if "?" in clean else "?"
    return f"{clean}{sep}{urlencode({'tab': tab})}"


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Display welcome message, Web App button, and prompt first-time Clubhouse Name."""
    message = update.effective_message
    if message is None:
        return ConversationHandler.END

    user = getattr(update, "effective_user", None)
    chat = getattr(update, "effective_chat", None)
    cfg = get_settings(context)
    logger.info("/start invoked by user_id=%s", user.id if user else "unknown")

    deep_arg = context.args[0].strip().casefold() if context.args else ""
    target_tab = (
        deep_arg
        if deep_arg in {"vault", "market", "auction", "clubhouse"}
        else None
    )

    reply_markup = None
    is_private = chat is not None and chat.type == ChatType.PRIVATE
    if is_private and cfg.webapp_url:
        btn_labels = {
            "market": "🏟 Open Sport Marketplace",
            "auction": "🔨 Open Live Auction Room",
            "clubhouse": "🏏 Open Clubhouse",
            "vault": "Open My Cards Web App",
        }
        url = _build_webapp_url(cfg.webapp_url, target_tab)
        label = btn_labels.get(target_tab or "vault", "Open My Cards Web App")
        reply_markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton(label, web_app=WebAppInfo(url=url))]]
        )

    text = format_welcome_message()
    needs_club_name = False
    if user is not None:
        try:
            cm = get_clubhouse_manager(context)
            profile = await cm.get_profile(user.id)
            if profile is None or not profile.clubhouse_name:
                needs_club_name = True
            else:
                text += (
                    f"\n\n🏟 <b>Clubhouse:</b> {html.escape(profile.clubhouse_name)}"
                )
        except Exception as exc:  # pragma: no cover - defensive guard
            logger.debug("Profile lookup skipped during /start: %s", exc)

    if needs_club_name and not deep_arg:
        if is_private:
            text += (
                "\n\n🏟 <b>First-Time Setup:</b> Reply with your custom "
                "<b>Clubhouse Name</b> (3–24 letters, numbers, spaces — <i>permanent once set!</i>) or type /cancel to skip."
            )
        else:
            text += (
                "\n\n🏟 <b>First-Time Setup:</b> Set your unique team identity with "
                "<code>/setclub Your Team Name</code> (<i>permanent once set!</i>) before joining leagues!"
            )

    await message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=reply_markup,
    )

    if needs_club_name and not deep_arg and is_private:
        return ONBOARD_CLUBHOUSE_NAME
    return ConversationHandler.END


async def onboard_clubhouse_name_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Capture first-time Clubhouse Name reply inside `/start` onboarding."""
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return ConversationHandler.END

    raw_name = (message.text or "").strip()
    cm = get_clubhouse_manager(context)
    try:
        profile = await cm.set_clubhouse_name(
            user.id,
            raw_name,
            username=user.username or user.full_name,
        )
    except ClubhouseError as exc:
        await message.reply_text(
            f"❌ {html.escape(str(exc))}\n"
            "Try again (3–24 alphanumeric characters + spaces), or send /cancel.",
            parse_mode=ParseMode.HTML,
        )
        return ONBOARD_CLUBHOUSE_NAME

    await message.reply_text(
        f"✅ Welcome, manager! Your Clubhouse is now registered as "
        f"<b>{html.escape(profile.clubhouse_name or '')}</b>.\n"
        f"Build your 16-card squad with /clubhouse!",
        parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


async def onboard_cancel_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    """Cancel first-time Clubhouse Name prompt gracefully."""
    if update.effective_message:
        await update.effective_message.reply_text(
            "Skipped for now! Set it anytime using <code>/setclub Your Club Name</code>.",
            parse_mode=ParseMode.HTML,
        )
    return ConversationHandler.END


async def setclub_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Allow `/setclub <Clubhouse Name>` to register your permanent Clubhouse Name."""
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return

    cm = get_clubhouse_manager(context)
    profile = await cm.get_profile(user.id)
    if profile and profile.clubhouse_name:
        await message.reply_text(
            f"🔒 <b>Clubhouse Locked:</b> Your Clubhouse name is permanently set to "
            f"<b>{html.escape(profile.clubhouse_name)}</b> and cannot be changed.",
            parse_mode=ParseMode.HTML,
        )
        return

    raw_name = " ".join(context.args).strip() if context.args else ""
    if not raw_name:
        await message.reply_text(
            "🏟 <b>Current Clubhouse:</b> Not set yet\n\n"
            "Usage: <code>/setclub Royal Strikers</code>\n"
            "<i>3–24 letters, numbers, and spaces; permanent once set &amp; unique even ignoring spaces.</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    try:
        profile = await cm.set_clubhouse_name(
            user.id,
            raw_name,
            username=user.username or user.full_name,
        )
    except ClubhouseError as exc:
        await message.reply_text(f"❌ {exc}")
        return

    await message.reply_text(
        f"✅ Clubhouse name updated to <b>{html.escape(profile.clubhouse_name or '')}</b>!",
        parse_mode=ParseMode.HTML,
    )
