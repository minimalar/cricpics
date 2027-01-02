"""Shared Bot-DM lineup & batting-order editor used by `/league` (`tord:`) and `/vs` (`pord:`)."""

from __future__ import annotations

import html
from collections.abc import Awaitable, Callable
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from config import FORMAT_LABELS
from handlers import get_clubhouse_manager, get_collection_manager
from services.clubhouse_manager import (
    MAX_STARTING_XI,
    MAX_SUBSTITUTES,
    ClubhouseError,
    ClubhouseSquad,
    SlotType,
)
from utils.validators import canonical_name_key

CARDS_PER_PAGE = 6


def format_dm_lineup_text(
    squad: ClubhouseSquad,
    *,
    title: str,
    subtitle: str,
    errors: list[str] | None = None,
) -> str:
    """Format a user's private Bot-DM Batting Order + Impact + Subs setup view (no ratings)."""
    lines = [
        f"<b>{html.escape(title)}</b>",
        f"<i>{html.escape(subtitle)}</i>",
        "",
        f"<b>Batting Order ({len(squad.starting_xi)}/{MAX_STARTING_XI}):</b>",
    ]
    for i, c in enumerate(squad.starting_xi, start=1):
        fmt_l = FORMAT_LABELS.get(c["format"], c["format"].upper())
        lines.append(f"{i}. <b>{html.escape(c['name'])}</b> ({fmt_l})")
    if not squad.starting_xi:
        lines.append("<i>Empty</i>")

    lines.append("")
    if squad.impact_player:
        imp_fmt = FORMAT_LABELS.get(
            squad.impact_player["format"], squad.impact_player["format"].upper()
        )
        lines.append(
            f"<b>⚡ Impact:</b> {html.escape(squad.impact_player['name'])} ({imp_fmt})"
        )
    else:
        lines.append("<b>⚡ Impact:</b> <i>None</i>")

    sub_names = (
        ", ".join(f"{c['name']} ({c['format'].upper()})" for c in squad.substitutes)
        or "None"
    )
    lines.append(
        f"<b>🪑 Subs ({len(squad.substitutes)}/{MAX_SUBSTITUTES}):</b> {html.escape(sub_names)}"
    )

    if errors:
        lines.append("")
        lines.append("⚠️ <b>Fix before confirming:</b> " + html.escape(errors[0]))
    return "\n".join(lines)


def build_dm_lineup_keyboard(
    prefix: str,
    scope_id: str,
    *,
    confirm_label: str = "✅ Confirm Lineup Ready",
) -> InlineKeyboardMarkup:
    """Build the main Bot-DM lineup controls for League or PvP."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "↕ Reorder Batting XI",
                    callback_data=f"{prefix}:{scope_id}:order",
                ),
            ],
            [
                InlineKeyboardButton(
                    "➕ Add / Swap XI",
                    callback_data=f"{prefix}:{scope_id}:pick:xi:0",
                ),
                InlineKeyboardButton(
                    "⚡ Change Impact",
                    callback_data=f"{prefix}:{scope_id}:pick:impact:0",
                ),
            ],
            [
                InlineKeyboardButton(
                    "🪑 Add Sub",
                    callback_data=f"{prefix}:{scope_id}:pick:sub:0",
                ),
                InlineKeyboardButton(
                    "➖ Remove Card",
                    callback_data=f"{prefix}:{scope_id}:rem",
                ),
            ],
            [
                InlineKeyboardButton(
                    confirm_label,
                    callback_data=f"{prefix}:{scope_id}:ready",
                ),
            ],
        ]
    )


def _reorder_keyboard(
    prefix: str, scope_id: str, squad: ClubhouseSquad
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for idx, c in enumerate(squad.starting_xi):
        fmt_l = FORMAT_LABELS.get(c["format"], c["format"].upper())
        row = [
            InlineKeyboardButton(
                f"#{idx + 1} {c['name']} ({fmt_l})",
                callback_data=f"{prefix}:{scope_id}:view",
            )
        ]
        if idx > 0:
            row.append(
                InlineKeyboardButton(
                    "⬆", callback_data=f"{prefix}:{scope_id}:mv:{idx}:up"
                )
            )
        if idx + 1 < len(squad.starting_xi):
            row.append(
                InlineKeyboardButton(
                    "⬇", callback_data=f"{prefix}:{scope_id}:mv:{idx}:dn"
                )
            )
        rows.append(row)
    rows.append(
        [
            InlineKeyboardButton(
                "⬅ Done Ordering", callback_data=f"{prefix}:{scope_id}:view"
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


async def _safe_edit(query: Any, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
    try:
        await query.edit_message_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
        )
    except BadRequest:
        pass


async def handle_dm_lineup_action(
    *,
    query: Any,
    context: ContextTypes.DEFAULT_TYPE,
    clicker_id: int,
    prefix: str,
    scope_id: str,
    parts: list[str],
    title: str,
    subtitle: str,
    confirm_label: str,
    validate_fn: Callable[[int], Awaitable[tuple[ClubhouseSquad, list[str]]]],
    on_confirm: Callable[[], Awaitable[None]],
) -> None:
    """Process one DM lineup editor callback (`view|order|mv|pick|add|swxi|rem|del|ready`)."""
    action = parts[2]
    cm = get_clubhouse_manager(context)
    col = get_collection_manager(context)

    if action == "view":
        squad, errors = await validate_fn(clicker_id)
        await _safe_edit(
            query,
            format_dm_lineup_text(squad, title=title, subtitle=subtitle, errors=errors),
            build_dm_lineup_keyboard(prefix, scope_id, confirm_label=confirm_label),
        )
        await query.answer()
        return

    if action == "order":
        squad = await cm.get_squad(clicker_id)
        await _safe_edit(
            query,
            f"<b>↕ Reorder Batting Order — {html.escape(title)}</b>",
            _reorder_keyboard(prefix, scope_id, squad),
        )
        await query.answer()
        return

    if action == "mv" and len(parts) == 5 and parts[3].isdigit() and parts[4] in {"up", "dn"}:
        try:
            squad = await cm.move_xi_slot(
                clicker_id,
                from_index=int(parts[3]),
                direction="up" if parts[4] == "up" else "down",
            )
        except ClubhouseError as exc:
            await query.answer(str(exc)[:180], show_alert=True)
            return
        await _safe_edit(
            query,
            f"<b>↕ Reorder Batting Order — {html.escape(title)}</b>",
            _reorder_keyboard(prefix, scope_id, squad),
        )
        await query.answer("Moved!")
        return

    if action == "pick" and len(parts) == 5 and parts[3] in {"xi", "impact", "sub"}:
        slot_type: SlotType = parts[3]  # type: ignore[assignment]
        page = int(parts[4]) if parts[4].isdigit() else 0
        owned = await col.get_user_cards(clicker_id)
        squad = await cm.get_squad(clicker_id)
        selected_keys = squad.all_keys()
        total = len(owned)
        total_pages = max(1, (total + CARDS_PER_PAGE - 1) // CARDS_PER_PAGE)
        safe_page = max(0, min(page, total_pages - 1))
        chunk = owned[safe_page * CARDS_PER_PAGE : (safe_page + 1) * CARDS_PER_PAGE]
        rows: list[list[InlineKeyboardButton]] = []
        for off, card in enumerate(chunk):
            idx = safe_page * CARDS_PER_PAGE + off
            name = str(card.get("name", "Player")).strip()
            fmt = str(card.get("format", "")).casefold()
            fmt_l = FORMAT_LABELS.get(fmt, fmt.upper())
            key = (canonical_name_key(name), fmt)
            other_fmt = squad.player_format_in_squad(name)
            prefix_icon = "✓ " if key in selected_keys else ("🔒 " if other_fmt is not None else "")
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{prefix_icon}{name} ({fmt_l})",
                        callback_data=f"{prefix}:{scope_id}:add:{slot_type}:{idx}:{safe_page}",
                    )
                ]
            )
        nav: list[InlineKeyboardButton] = []
        if safe_page > 0:
            nav.append(
                InlineKeyboardButton(
                    "◀ Prev",
                    callback_data=f"{prefix}:{scope_id}:pick:{slot_type}:{safe_page - 1}",
                )
            )
        nav.append(InlineKeyboardButton("⬅ Lineup", callback_data=f"{prefix}:{scope_id}:view"))
        if safe_page + 1 < total_pages:
            nav.append(
                InlineKeyboardButton(
                    "Next ▶",
                    callback_data=f"{prefix}:{scope_id}:pick:{slot_type}:{safe_page + 1}",
                )
            )
        rows.append(nav)
        await _safe_edit(
            query,
            format_dm_lineup_text(squad, title=title, subtitle=subtitle),
            InlineKeyboardMarkup(rows),
        )
        await query.answer()
        return

    if action == "add" and len(parts) == 6 and parts[3] in {"xi", "impact", "sub"}:
        slot_type = parts[3]  # type: ignore[assignment]
        idx = int(parts[4]) if parts[4].isdigit() else -1
        safe_page = int(parts[5]) if parts[5].isdigit() else 0
        owned = await col.get_user_cards(clicker_id)
        if not (0 <= idx < len(owned)):
            await query.answer("Card not found.", show_alert=True)
            return
        picked = owned[idx]
        picked_name = str(picked.get("name", "Player")).strip()
        picked_fmt = str(picked.get("format", "")).casefold()
        squad = await cm.get_squad(clicker_id)

        # If XI is already full (11/11) and picked card is not yet in XI, let user swap cleanly!
        in_xi = any(
            canonical_name_key(c["name"]) == canonical_name_key(picked_name) and c["format"] == picked_fmt
            for c in squad.starting_xi
        )
        if slot_type == "xi" and len(squad.starting_xi) >= MAX_STARTING_XI and not in_xi:
            rows = [
                [
                    InlineKeyboardButton(
                        f"Swap with #{xi_i + 1} {c['name']} ({c['format'].upper()})",
                        callback_data=f"{prefix}:{scope_id}:swxi:{idx}:{xi_i}",
                    )
                ]
                for xi_i, c in enumerate(squad.starting_xi)
            ]
            rows.append(
                [
                    InlineKeyboardButton(
                        "⬅ Back to Cards",
                        callback_data=f"{prefix}:{scope_id}:pick:xi:{safe_page}",
                    )
                ]
            )
            await _safe_edit(
                query,
                (
                    f"<b>🔄 Swap Into Starting XI</b>\n"
                    f"Starting XI is 11/11. Pick which slot <b>{html.escape(picked_name)}</b> "
                    f"({FORMAT_LABELS.get(picked_fmt, picked_fmt.upper())}) should replace:"
                ),
                InlineKeyboardMarkup(rows),
            )
            await query.answer()
            return

        try:
            await cm.assign_card(
                clicker_id,
                slot_type=slot_type,
                player_name=picked_name,
                fmt=picked_fmt,
                owned_cards=owned,
            )
        except ClubhouseError as exc:
            await query.answer(str(exc)[:180], show_alert=True)
            return

        squad, errors = await validate_fn(clicker_id)
        await _safe_edit(
            query,
            format_dm_lineup_text(squad, title=title, subtitle=subtitle, errors=errors),
            build_dm_lineup_keyboard(prefix, scope_id, confirm_label=confirm_label),
        )
        await query.answer(f"Added {picked_name}!")
        return

    if action == "swxi" and len(parts) == 5 and parts[3].isdigit() and parts[4].isdigit():
        owned_idx = int(parts[3])
        xi_idx = int(parts[4])
        owned = await col.get_user_cards(clicker_id)
        if not (0 <= owned_idx < len(owned)):
            await query.answer("Card not found.", show_alert=True)
            return
        picked = owned[owned_idx]
        picked_name = str(picked.get("name", "Player")).strip()
        picked_fmt = str(picked.get("format", "")).casefold()
        try:
            await cm.swap_xi_slot(
                clicker_id,
                xi_index=xi_idx,
                player_name=picked_name,
                fmt=picked_fmt,
                owned_cards=owned,
            )
        except ClubhouseError as exc:
            await query.answer(str(exc)[:180], show_alert=True)
            return
        squad, errors = await validate_fn(clicker_id)
        await _safe_edit(
            query,
            format_dm_lineup_text(squad, title=title, subtitle=subtitle, errors=errors),
            build_dm_lineup_keyboard(prefix, scope_id, confirm_label=confirm_label),
        )
        await query.answer(f"Swapped {picked_name} into #{xi_idx + 1}!")
        return

    if action == "rem":
        squad = await cm.get_squad(clicker_id)
        assigned = (
            [("XI", c) for c in squad.starting_xi]
            + ([("Imp", squad.impact_player)] if squad.impact_player else [])
            + [("Sub", c) for c in squad.substitutes]
        )
        rows = [
            [
                InlineKeyboardButton(
                    f"✕ [{tag}] {card['name']} ({card['format'].upper()})",
                    callback_data=f"{prefix}:{scope_id}:del:{i}",
                )
            ]
            for i, (tag, card) in enumerate(assigned)
        ]
        rows.append([InlineKeyboardButton("⬅ Lineup", callback_data=f"{prefix}:{scope_id}:view")])
        await _safe_edit(
            query,
            f"<b>➖ Remove Card — {html.escape(title)}</b>",
            InlineKeyboardMarkup(rows),
        )
        await query.answer()
        return

    if action == "del" and len(parts) == 4 and parts[3].isdigit():
        pos = int(parts[3])
        squad = await cm.get_squad(clicker_id)
        assigned = (
            list(squad.starting_xi)
            + ([squad.impact_player] if squad.impact_player else [])
            + list(squad.substitutes)
        )
        if not (0 <= pos < len(assigned)):
            await query.answer("Card not found.", show_alert=True)
            return
        target = assigned[pos]
        await cm.remove_card(clicker_id, player_name=target["name"], fmt=target["format"])
        squad, errors = await validate_fn(clicker_id)
        await _safe_edit(
            query,
            format_dm_lineup_text(squad, title=title, subtitle=subtitle, errors=errors),
            build_dm_lineup_keyboard(prefix, scope_id, confirm_label=confirm_label),
        )
        await query.answer(f"Removed {target['name']}")
        return

    if action == "ready":
        await on_confirm()
        return

    await query.answer("Unsupported lineup action.", show_alert=True)
