"""Handler for `/start` command."""

from __future__ import annotations

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.constants import ChatType, ParseMode
from telegram.ext import ContextTypes

from handlers import get_settings
from utils.formatting import format_welcome_message

logger = logging.getLogger(__name__)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Display the bot welcome message and command overview."""
    message = update.effective_message
    if message is None:
        return

    user = getattr(update, "effective_user", None)
    chat = getattr(update, "effective_chat", None)
    cfg = get_settings(context)
    logger.info("/start invoked by user_id=%s", user.id if user else "unknown")

    reply_markup = None
    if chat is not None and chat.type == ChatType.PRIVATE and cfg.webapp_url:
        reply_markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Open My Cards Web App", web_app=WebAppInfo(url=cfg.webapp_url))]]
        )

    await message.reply_text(
        format_welcome_message(),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=reply_markup,
    )
