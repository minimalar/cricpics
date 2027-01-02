"""Handler for `/clubhouse` interactive Cricket squad builder (11 XI + 1 Impact + 3 Subs)."""

from __future__ import annotations

import html
import logging
from typing import Any
from urllib.parse import urlencode

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from config import FORMAT_LABELS
from handlers import (
    get_callback_dedup,
    get_clubhouse_manager,
    get_collection_manager,
    get_settings,
)
from services.clubhouse_manager import (
    MAX_IMPACT_PLAYERS,
    MAX_STARTING_XI,
    MAX_SUBSTITUTES,
    ClubhouseError,
    ClubhouseManager,
    ClubhouseSquad,
    SlotType,
)
from services.collection_manager import CollectionError
from utils.validators import canonical_name_key

logger = logging.getLogger(__name__)

_CARDS_PER_PAGE = 6


def _clubhouse_home_markup(user_id: int, *, webapp_url: str, is_private: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("🏏 Cricket", callback_data=f"ch:{user_id}:view")]
    ]
    if is_private and webapp_url:
        sep = "&" if "?" in webapp_url else "?"
        url = f"{webapp_url}{sep}{urlencode({'tab': 'clubhouse'})}"
        rows.append([InlineKeyboardButton("🌐 Open Clubhouse in Web App", web_app=WebAppInfo(url=url))])
    return InlineKeyboardMarkup(rows)


def _format_squad_text(squad: ClubhouseSquad) -> str:
    xi_count = len(squad.starting_xi)
    imp_count = 1 if squad.impact_player else 0
    sub_count = len(squad.substitutes)
    lines = [
        "🏟 <b>Clubhouse — 🏏 Cricket Squad</b>",
        f"<i>Starting XI ({xi_count}/{MAX_STARTING_XI}) • Impact Player ({imp_count}/{MAX_IMPACT_PLAYERS}) • Substitutes ({sub_count}/{MAX_SUBSTITUTES})</i>",
        "",
        f"<b>Starting XI ({xi_count}/{MAX_STARTING_XI}):</b>",
    ]
    if squad.starting_xi:
        for i, c in enumerate(squad.starting_xi, start=1):
            fmt_label = FORMAT_LABELS.get(c["format"], c["format"].upper())
            lines.append(f"{i}. <b>{html.escape(c['name'])}</b> ({fmt_label})")
    else:
        lines.append("<i>Empty — add up to 11 cards</i>")

    lines.append("")
    lines.append(f"<b>⚡ Impact Player ({imp_count}/{MAX_IMPACT_PLAYERS}):</b>")
    if squad.impact_player:
        fmt_label = FORMAT_LABELS.get(
            squad.impact_player["format"], squad.impact_player["format"].upper()
        )
        lines.append(f"• <b>{html.escape(squad.impact_player['name'])}</b> ({fmt_label})")
    else:
        lines.append("<i>None set</i>")

    lines.append("")
    lines.append(f"<b>🪑 Substitutes ({sub_count}/{MAX_SUBSTITUTES}):</b>")
    if squad.substitutes:
        for i, c in enumerate(squad.substitutes, start=1):
            fmt_label = FORMAT_LABELS.get(c["format"], c["format"].upper())
            lines.append(f"{i}. <b>{html.escape(c['name'])}</b> ({fmt_label})")
    else:
        lines.append("<i>Empty — add up to 3 cards</i>")

    return "\n".join(lines)


def _build_squad_keyboard(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("➕ Starting XI (11)", callback_data=f"ch:{user_id}:pick:xi:0"),
                InlineKeyboardButton("⚡ Impact Player (1)", callback_data=f"ch:{user_id}:pick:impact:0"),
            ],
            [
                InlineKeyboardButton("🪑 Substitutes (3)", callback_data=f"ch:{user_id}:pick:sub:0"),
                InlineKeyboardButton("🧹 Remove / Clear", callback_data=f"ch:{user_id}:rem:0"),
            ],
        ]
    )


async def _show_card_picker(
    query: Any,
    user_id: int,
    slot_type: SlotType,
    page: int,
    *,
    clubhouse_manager: ClubhouseManager,
    owned_cards: list[dict[str, Any]],
) -> None:
    squad = await clubhouse_manager.get_squad(user_id)
    selected_keys = squad.all_keys()
    slot_titles = {
        "xi": "➕ Pick Starting XI Card",
        "impact": "⚡ Pick Impact Player Card",
        "sub": "🪑 Pick Substitute Card",
    }

    total = len(owned_cards)
    total_pages = max(1, (total + _CARDS_PER_PAGE - 1) // _CARDS_PER_PAGE)
    safe_page = max(0, min(page, total_pages - 1))
    chunk = owned_cards[safe_page * _CARDS_PER_PAGE : (safe_page + 1) * _CARDS_PER_PAGE]

    rows: list[list[InlineKeyboardButton]] = []
    for offset, card in enumerate(chunk):
        idx = safe_page * _CARDS_PER_PAGE + offset
        name = str(card.get("name", "Player")).strip()
        fmt = str(card.get("format", "")).casefold()
        fmt_label = FORMAT_LABELS.get(fmt, fmt.upper())
        key = (canonical_name_key(name), fmt)
        other_fmt = squad.player_format_in_squad(name)
        if key in selected_keys:
            prefix = "✓ "
        elif other_fmt is not None:
            prefix = f"🔒 "
        else:
            prefix = ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{prefix}{name} ({fmt_label})",
                    callback_data=f"ch:{user_id}:add:{slot_type}:{idx}:{safe_page}",
                )
            ]
        )

    nav_row: list[InlineKeyboardButton] = []
    if safe_page > 0:
        nav_row.append(
            InlineKeyboardButton("◀ Prev", callback_data=f"ch:{user_id}:pick:{slot_type}:{safe_page - 1}")
        )
    nav_row.append(InlineKeyboardButton("⬅ Squad", callback_data=f"ch:{user_id}:view"))
    if safe_page + 1 < total_pages:
        nav_row.append(
            InlineKeyboardButton("Next ▶", callback_data=f"ch:{user_id}:pick:{slot_type}:{safe_page + 1}")
        )
    rows.append(nav_row)

    text = (
        f"<b>{slot_titles[slot_type]}</b> (Page {safe_page + 1}/{total_pages})\n"
        f"{_format_squad_text(squad)}"
        if owned_cards
        else "You don't own any cards yet! Claim drops or use <code>/search</code> first."
    )
    try:
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows)
        )
    except BadRequest:
        pass


async def _show_remove_picker(
    query: Any, user_id: int, squad: ClubhouseSquad
) -> None:
    assigned = [
        ("XI", c) for c in squad.starting_xi
    ] + (
        [("Impact", squad.impact_player)] if squad.impact_player else []
    ) + [
        ("Sub", c) for c in squad.substitutes
    ]
    rows: list[list[InlineKeyboardButton]] = []
    for pos_idx, (role_tag, card) in enumerate(assigned):
        fmt_label = FORMAT_LABELS.get(card["format"], card["format"].upper())
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"✕ [{role_tag}] {card['name']} ({fmt_label})",
                    callback_data=f"ch:{user_id}:del:{pos_idx}",
                )
            ]
        )
    if assigned:
        rows.append([InlineKeyboardButton("🗑 Clear Entire Squad", callback_data=f"ch:{user_id}:clear")])
    rows.append([InlineKeyboardButton("⬅ Back to Squad", callback_data=f"ch:{user_id}:view")])
    try:
        await query.edit_message_text(
            "<b>🧹 Remove Players from Cricket Squad</b>\n\n" + _format_squad_text(squad),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
        )
    except BadRequest:
        pass


async def clubhouse_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle `/clubhouse` displaying sports options (Cricket: 11 XI + 1 Impact + 3 Subs)."""
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None:
        return

    cfg = get_settings(context)
    clubhouse_manager = get_clubhouse_manager(context)
    try:
        squad = await clubhouse_manager.get_squad(user.id)
    except ClubhouseError as exc:
        logger.error("Failed loading /clubhouse: %s", exc)
        await message.reply_text("❌ Unable to load Clubhouse right now.")
        return

    is_private = chat is not None and chat.type == ChatType.PRIVATE
    text = (
        "🏛 <b>Welcome to the Clubhouse</b>\n\n"
        "Choose a sport below to manage your lineup:\n"
        f"• <b>🏏 Cricket:</b> Starting XI ({len(squad.starting_xi)}/{MAX_STARTING_XI}), "
        f"Impact Player ({1 if squad.impact_player else 0}/{MAX_IMPACT_PLAYERS}), "
        f"Substitutes ({len(squad.substitutes)}/{MAX_SUBSTITUTES})"
    )
    await message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=_clubhouse_home_markup(
            user.id, webapp_url=cfg.webapp_url, is_private=is_private
        ),
    )


async def clubhouse_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle `ch:<user_id>:...` Clubhouse Cricket squad builder callbacks."""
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

    parts = query.data.split(":")
    if len(parts) < 3 or not parts[1].isdigit():
        await query.answer("Invalid Clubhouse action.", show_alert=True)
        return

    requester_id = int(parts[1])
    if clicker.id != requester_id:
        await query.answer("🔒 Run /clubhouse to manage your own squad!", show_alert=True)
        return

    action = parts[2]
    clubhouse_manager = get_clubhouse_manager(context)
    collection_manager = get_collection_manager(context)

    if action == "view":
        squad = await clubhouse_manager.get_squad(clicker.id)
        try:
            await query.edit_message_text(
                _format_squad_text(squad),
                parse_mode=ParseMode.HTML,
                reply_markup=_build_squad_keyboard(clicker.id),
            )
        except BadRequest:
            pass
        await query.answer()
        return

    if action == "pick" and len(parts) == 5 and parts[3] in {"xi", "impact", "sub"}:
        slot_type: SlotType = parts[3]  # type: ignore[assignment]
        page = int(parts[4]) if parts[4].isdigit() else 0
        try:
            owned = await collection_manager.get_user_cards(clicker.id)
        except CollectionError:
            await query.answer("Unable to load owned cards.", show_alert=True)
            return
        await _show_card_picker(
            query,
            clicker.id,
            slot_type,
            page,
            clubhouse_manager=clubhouse_manager,
            owned_cards=owned,
        )
        await query.answer()
        return

    if action == "add" and len(parts) == 6 and parts[3] in {"xi", "impact", "sub"}:
        slot_type = parts[3]  # type: ignore[assignment]
        idx = int(parts[4]) if parts[4].isdigit() else -1
        page = int(parts[5]) if parts[5].isdigit() else 0
        try:
            owned = await collection_manager.get_user_cards(clicker.id)
            if not (0 <= idx < len(owned)):
                await query.answer("Card not found.", show_alert=True)
                return
            picked = owned[idx]
            await clubhouse_manager.assign_card(
                clicker.id,
                slot_type=slot_type,
                player_name=str(picked["name"]),
                fmt=str(picked["format"]),
                owned_cards=owned,
            )
        except (CollectionError, ClubhouseError) as exc:
            await query.answer(str(exc)[:180], show_alert=True)
            return

        await _show_card_picker(
            query,
            clicker.id,
            slot_type,
            page,
            clubhouse_manager=clubhouse_manager,
            owned_cards=owned,
        )
        await query.answer("Squad updated!")
        return

    if action == "rem":
        squad = await clubhouse_manager.get_squad(clicker.id)
        await _show_remove_picker(query, clicker.id, squad)
        await query.answer()
        return

    if action == "del" and len(parts) == 4 and parts[3].isdigit():
        pos_idx = int(parts[3])
        squad = await clubhouse_manager.get_squad(clicker.id)
        assigned = (
            list(squad.starting_xi)
            + ([squad.impact_player] if squad.impact_player else [])
            + list(squad.substitutes)
        )
        if not (0 <= pos_idx < len(assigned)):
            await query.answer("Slot already removed.", show_alert=True)
            return
        target = assigned[pos_idx]
        updated = await clubhouse_manager.remove_card(
            clicker.id, player_name=target["name"], fmt=target["format"]
        )
        await _show_remove_picker(query, clicker.id, updated)
        await query.answer(f"Removed {target['name']}")
        return

    if action == "clear":
        updated = await clubhouse_manager.clear_squad(clicker.id)
        try:
            await query.edit_message_text(
                _format_squad_text(updated),
                parse_mode=ParseMode.HTML,
                reply_markup=_build_squad_keyboard(clicker.id),
            )
        except BadRequest:
            pass
        await query.answer("Cleared Cricket squad!")
        return

    await query.answer("Unsupported Clubhouse action.", show_alert=True)
