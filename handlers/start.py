"""Handler for `/start` command with deep-link support for Web App tabs."""

from __future__ import annotations

import logging
from urllib.parse import urlencode

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.constants import ChatType, ParseMode
from telegram.ext import ContextTypes

from handlers import get_settings
from utils.formatting import format_welcome_message

logger = logging.getLogger(__name__)


def _build_webapp_url(base_url: str, tab: str | None = None) -> str:
    clean = base_url.strip()
    if not clean or not tab:
        return clean
    sep = "&" if "?" in clean else "?"
    return f"{clean}{sep}{urlencode({'tab': tab})}"


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Display the bot welcome message and Web App button in private DMs."""
    message = update.effective_message
    if message is None:
        return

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
    if chat is not None and chat.type == ChatType.PRIVATE and cfg.webapp_url:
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

    await message.reply_text(
        format_welcome_message(),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=reply_markup,
    )
