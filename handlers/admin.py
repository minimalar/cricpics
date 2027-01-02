"""Owner-only `/promote`, `/demote`, and admin-visible `/admins` handlers."""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass

from telegram import (
    Bot,
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    MessageEntity,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from handlers import get_admin_manager
from services.admin_manager import AdminManager, AdminStorageError
from utils.formatting import format_cben_menu

logger = logging.getLogger(__name__)

PUBLIC_BOT_COMMANDS: tuple[BotCommand, ...] = (
    BotCommand("start", "Welcome message and bot guide"),
    BotCommand("setclub", "Set or rename your custom Clubhouse Name"),
    BotCommand("flex", "View a flex card you own"),
    BotCommand("mycards", "View all cards in your collection"),
    BotCommand("search", "Search 1 hour for a card by role (DM result)"),
    BotCommand("market", "Open Web Sport Marketplace & Auction Room"),
    BotCommand("bal", "Check your Counters (💮) balance"),
    BotCommand("clubhouse", "Set Cricket XI, Impact, 4 Subs & Stadium"),
    BotCommand("league", "Host or join an 8-Team Clubhouse Championship"),
    BotCommand("vs", "Challenge a player to 1v1 Super Over PvP"),
    BotCommand("draft", "Blind Collection Draft Solo Gauntlet (+50 💮)"),
    BotCommand("draftduel", "1v1 60s Blind Draft & Super Over Clash"),
    BotCommand("contracted", "Unpack auction contracts into 4 cards"),
    BotCommand("win", "Claim an active group card drop"),
)

ADMIN_ONLY_BOT_COMMANDS: tuple[BotCommand, ...] = (
    BotCommand("cben", "Admin & bot command control panel"),
    BotCommand("players", "Browse registered players (admins only)"),
    BotCommand("addplayer", "Register a new player (admins only)"),
    BotCommand("editplayer", "Update player image or stats (admins only)"),
    BotCommand("removeplayer", "Remove a player from dataset (admins only)"),
    BotCommand("inspect", "Inspect stored player ratings (admins only)"),
    BotCommand("testspawn", "Trigger a test drop in a group (admins only)"),
    BotCommand("admins", "View bot owner and promoted admins"),
)

OWNER_ONLY_BOT_COMMANDS: tuple[BotCommand, ...] = (
    BotCommand("givecard", "Grant a player card to a user (owner only)"),
    BotCommand("addcash", "Add Counters (💮) cash to a user (owner only)"),
    BotCommand("addcontract", "Give a contract pack to a player (owner only)"),
    BotCommand("promote", "Promote a user to admin (owner only)"),
    BotCommand("demote", "Demote a promoted admin (owner only)"),
)


async def sync_single_user_command_menu(
    bot: Bot, admin_manager: AdminManager, user_id: int
) -> None:
    """Ensure no admin/owner override leaks into `/` autocomplete in DM for `user_id`."""
    del_cmds = getattr(bot, "delete_my_commands", None)
    if callable(del_cmds):
        try:
            await del_cmds(scope=BotCommandScopeChat(chat_id=user_id))
        except TelegramError:
            pass


async def sync_all_command_menus(bot: Bot, admin_manager: AdminManager) -> None:
    """Publish public `/` commands globally and wipe any stale admin `/` DM menus."""
    await bot.set_my_commands(
        list(PUBLIC_BOT_COMMANDS), scope=BotCommandScopeDefault()
    )
    del_cmds = getattr(bot, "delete_my_commands", None)
    if callable(del_cmds):
        for scope in (BotCommandScopeAllPrivateChats(), BotCommandScopeAllGroupChats()):
            try:
                await del_cmds(scope=scope)
            except TelegramError:
                pass
    if admin_manager.owner_id is not None:
        await sync_single_user_command_menu(bot, admin_manager, admin_manager.owner_id)
    for entry in await admin_manager.list_admins():
        await sync_single_user_command_menu(bot, admin_manager, int(entry["user_id"]))


@dataclass(frozen=True)
class ResolvedTarget:
    """Resolved Telegram user target or resolution error message."""

    user_id: int | None = None
    username: str | None = None
    full_name: str | None = None
    error: str | None = None


def _format_user_label(
    user_id: int, username: str | None = None, full_name: str | None = None
) -> str:
    parts: list[str] = []
    if full_name:
        parts.append(html.escape(full_name))
    if username:
        parts.append(f"@{html.escape(username.lstrip('@'))}")
    label = " ".join(parts)
    if label:
        return f"{label} (<code>{user_id}</code>)"
    return f"<code>{user_id}</code>"


async def _resolve_target_user(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    command_name: str,
    admin_manager: AdminManager,
    check_stored_admins: bool = False,
) -> ResolvedTarget:
    message = update.effective_message
    if message is None:
        return ResolvedTarget(error="No message context available.")

    if message.reply_to_message and message.reply_to_message.from_user:
        target = message.reply_to_message.from_user
        if target.is_bot:
            return ResolvedTarget(error="Bots cannot be promoted or demoted.")
        return ResolvedTarget(
            user_id=target.id,
            username=target.username,
            full_name=target.full_name,
        )

    for entity in message.entities or ():
        if entity.type == MessageEntity.TEXT_MENTION and entity.user is not None:
            if entity.user.is_bot:
                return ResolvedTarget(error="Bots cannot be promoted or demoted.")
            return ResolvedTarget(
                user_id=entity.user.id,
                username=entity.user.username,
                full_name=entity.user.full_name,
            )

    if not context.args:
        return ResolvedTarget(
            error=(
                f"Usage: Reply to a user's message with <code>/{command_name}</code> "
                f"or pass their numeric Telegram user ID:\n"
                f"<code>/{command_name} 123456789</code>"
            )
        )

    token = context.args[0].strip()
    if token.lstrip("-").isdigit():
        target_id = int(token)
        if target_id <= 0:
            return ResolvedTarget(error="Telegram user ID must be a positive integer.")
        username: str | None = None
        full_name: str | None = None
        try:
            chat = await context.bot.get_chat(target_id)
            username = getattr(chat, "username", None)
            first = getattr(chat, "first_name", None) or ""
            last = getattr(chat, "last_name", None) or ""
            full_name = getattr(chat, "full_name", None) or f"{first} {last}".strip() or None
        except TelegramError:
            pass
        return ResolvedTarget(user_id=target_id, username=username, full_name=full_name)

    if token.startswith("@") or token.replace("_", "").isalnum():
        clean_username = token.lstrip("@")
        if check_stored_admins:
            existing = await admin_manager.get_admin_by_username(clean_username)
            if existing is not None:
                return ResolvedTarget(
                    user_id=int(existing["user_id"]),
                    username=existing.get("username"),
                    full_name=existing.get("name"),
                )
        try:
            chat = await context.bot.get_chat(f"@{clean_username}")
            if getattr(chat, "type", None) == "private" and getattr(chat, "id", 0) > 0:
                first = getattr(chat, "first_name", None) or ""
                last = getattr(chat, "last_name", None) or ""
                full_name = getattr(chat, "full_name", None) or f"{first} {last}".strip() or None
                return ResolvedTarget(
                    user_id=int(chat.id),
                    username=getattr(chat, "username", None) or clean_username,
                    full_name=full_name,
                )
        except TelegramError:
            pass
        return ResolvedTarget(
            error=(
                f"Could not resolve <code>@{html.escape(clean_username)}</code> directly. "
                f"Reply to their message with <code>/{command_name}</code> or pass their "
                f"numeric Telegram user ID."
            )
        )

    return ResolvedTarget(
        error=(
            f"Invalid target '{html.escape(token)}'. Reply to a user's message or pass "
            "a valid numeric Telegram user ID."
        )
    )


async def _reject_if_not_owner(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> AdminManager | None:
    admin_manager = get_admin_manager(context)
    user = update.effective_user
    message = update.effective_message

    if admin_manager.owner_id is None:
        if message is not None:
            await message.reply_text(
                "⛔ Owner access is not configured. Set <code>OWNER_ID</code> in <code>.env</code>.",
                parse_mode=ParseMode.HTML,
            )
        return None

    if not admin_manager.is_owner(user.id if user else None):
        logger.warning(
            "Unauthorized owner command attempt by user_id=%s",
            user.id if user else "unknown",
        )
        if message is not None:
            await message.reply_text(
                "⛔ Unauthorized: Only the bot owner can promote or demote administrators.",
                parse_mode=ParseMode.HTML,
            )
        return None

    return admin_manager


async def promote_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Promote a user to administrator (`/promote` — owner only)."""
    admin_manager = await _reject_if_not_owner(update, context)
    if admin_manager is None:
        return

    message = update.effective_message
    if message is None:
        return

    target = await _resolve_target_user(
        update,
        context,
        command_name="promote",
        admin_manager=admin_manager,
    )
    if target.error or target.user_id is None:
        await message.reply_text(
            target.error or "Unable to resolve target user.",
            parse_mode=ParseMode.HTML,
        )
        return

    owner_user = update.effective_user
    try:
        result = await admin_manager.promote(
            target.user_id,
            username=target.username,
            full_name=target.full_name,
            promoted_by=owner_user.id if owner_user else None,
        )
    except AdminStorageError as exc:
        logger.error("Failed saving promoted admin: %s", exc)
        await message.reply_text(
            "❌ Failed to update the administrators store.",
            parse_mode=ParseMode.HTML,
        )
        return

    label = _format_user_label(target.user_id, target.username, target.full_name)
    if result.status == "already_owner":
        await message.reply_text(
            f"ℹ️ {label} is the bot owner and already has full privileges.",
            parse_mode=ParseMode.HTML,
        )
    elif result.status == "already_admin":
        await message.reply_text(
            f"ℹ️ {label} is already a promoted administrator.",
            parse_mode=ParseMode.HTML,
        )
    else:
        await sync_single_user_command_menu(context.bot, admin_manager, target.user_id)
        await message.reply_text(
            f"✅ Promoted {label} to administrator.\n"
            "They can now use <code>/cben</code> and register players with <code>/addplayer</code>.",
            parse_mode=ParseMode.HTML,
        )


async def demote_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Revoke administrator privileges from a promoted user (`/demote` — owner only)."""
    admin_manager = await _reject_if_not_owner(update, context)
    if admin_manager is None:
        return

    message = update.effective_message
    if message is None:
        return

    target = await _resolve_target_user(
        update,
        context,
        command_name="demote",
        admin_manager=admin_manager,
        check_stored_admins=True,
    )
    if target.error or target.user_id is None:
        await message.reply_text(
            target.error or "Unable to resolve target user.",
            parse_mode=ParseMode.HTML,
        )
        return

    try:
        result = await admin_manager.demote(target.user_id)
    except AdminStorageError as exc:
        logger.error("Failed updating admins store on demote: %s", exc)
        await message.reply_text(
            "❌ Failed to update the administrators store.",
            parse_mode=ParseMode.HTML,
        )
        return

    record = result.record or {}
    label = _format_user_label(
        target.user_id,
        target.username or record.get("username"),
        target.full_name or record.get("name"),
    )
    if result.status == "cannot_demote_owner":
        await message.reply_text(
            "⚠️ Cannot demote the bot owner.",
            parse_mode=ParseMode.HTML,
        )
    elif result.status == "not_admin":
        await message.reply_text(
            f"ℹ️ {label} is not currently a promoted administrator.",
            parse_mode=ParseMode.HTML,
        )
    else:
        await sync_single_user_command_menu(context.bot, admin_manager, target.user_id)
        await message.reply_text(
            f"✅ Demoted {label}. Administrator permissions removed.",
            parse_mode=ParseMode.HTML,
        )


async def admins_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Display the bot owner and all promoted administrators."""
    message = update.effective_message
    user = update.effective_user
    if message is None:
        return

    admin_manager = get_admin_manager(context)
    try:
        authorized = await admin_manager.is_admin(user.id if user else None)
    except AdminStorageError as exc:
        logger.error("Failed checking admin list access: %s", exc)
        await message.reply_text("❌ Failed to read administrators store.")
        return

    if not authorized:
        await message.reply_text(
            "⛔ Unauthorized: Only the owner and administrators can view the admin list.",
            parse_mode=ParseMode.HTML,
        )
        return

    admins = await admin_manager.list_admins()
    owner_line = (
        f"<code>{admin_manager.owner_id}</code>"
        if admin_manager.owner_id is not None
        else "<i>Not configured</i>"
    )
    lines = [
        "<b>Bot Administrators</b>",
        "",
        f"<b>Owner:</b> {owner_line}",
        "",
        f"<b>Promoted Admins ({len(admins)}):</b>",
    ]
    if not admins:
        lines.append("<i>None</i>")
    else:
        for entry in admins:
            lines.append(
                "• "
                + _format_user_label(
                    int(entry["user_id"]),
                    entry.get("username"),
                    entry.get("name"),
                )
            )

    await message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def cben_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only `/cben` panel listing admin, owner, and bot commands."""
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None:
        return

    admin_manager = get_admin_manager(context)
    try:
        authorized = await admin_manager.is_admin(user.id)
    except AdminStorageError as exc:
        logger.error("Failed checking admin authorization in /cben: %s", exc)
        await message.reply_text("❌ Failed to verify administrator access.")
        return

    if not authorized:
        logger.warning("Unauthorized /cben attempt by user_id=%s", user.id)
        await message.reply_text(
            "⛔ Unauthorized: <code>/cben</code> is restricted to bot administrators.",
            parse_mode=ParseMode.HTML,
        )
        return

    await sync_single_user_command_menu(context.bot, admin_manager, user.id)
    await message.reply_text(
        format_cben_menu(is_owner=admin_manager.is_owner(user.id)),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
