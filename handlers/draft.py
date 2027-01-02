"""Handlers for Blind Collection Draft (`/draft`, `/showdown`) and 1v1 `/draftduel`."""

from __future__ import annotations

import copy
import html
import logging
import uuid
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from config import FORMAT_LABELS, settings
from handlers import (
    get_callback_dedup,
    get_clubhouse_manager,
    get_collection_manager,
    get_currency_manager,
    get_dataset_manager,
    get_draft_manager,
    get_pvp_manager,
)
from handlers.pvp import render_pvp_message, resolve_opponent_user
from services.cricket_engine import draft_slots_to_team_spec
from services.pvp_draft_manager import DRAFT_SLOT_ORDER, DraftSession, PvPDraftError
from services.role_detection import analyze_player
from utils.validators import canonical_name_key

logger = logging.getLogger(__name__)


async def _describe_drawn_card_no_stats(
    context: ContextTypes.DEFAULT_TYPE, card: dict[str, str]
) -> str:
    """Format drawn card header cleanly without exposing 0-100 ratings."""
    dm = get_dataset_manager(context)
    cfg = settings
    rec = await dm.get_player(card["format"], card["name"])
    fmt_label = FORMAT_LABELS.get(card["format"], card["format"].upper())
    if rec is None:
        return f"🃏 <b>{html.escape(card['name'])}</b> ({fmt_label})"
    analysis = analyze_player(rec, cfg.thresholds)
    pos_txt = (
        ", ".join(f"No.{p}" for p in analysis.suitable_batting_positions)
        if analysis.suitable_batting_positions
        else "Tail"
    )
    bowl_txt = (
        " | ".join(analysis.suitable_bowling_styles)
        if analysis.suitable_bowling_styles
        else "Non-bowler"
    )
    return (
        f"🃏 <b>{html.escape(card['name'])}</b> ({fmt_label}) — <i>{html.escape(analysis.role)}</i>\n"
        f"   Bats: {pos_txt} • Bowls: {html.escape(bowl_txt)}"
    )


def _format_draft_board(
    draft: DraftSession,
    *,
    current_card_desc: str | None = None,
) -> str:
    title = (
        "⚔️ <b>1v1 BLIND DRAFT DUEL</b>"
        if draft.mode == "duel"
        else "🎴 <b>BLIND COLLECTION DRAFT</b>"
    )
    lines = [
        f"{title} — <b>{html.escape(draft.owner_username)}</b> ({draft.filled_count()}/11)",
        "",
    ]
    if current_card_desc and draft.status == "drafting":
        lines.append("<b>Current Drawn Card:</b>")
        lines.append(current_card_desc)
        lines.append("")

    lines.append("<b>Draft Board (11 Slots):</b>")
    for slot in DRAFT_SLOT_ORDER:
        label = (
            "🧤 WK"
            if slot == "WK"
            else ("⚡ Pace" if slot == "PACE" else ("🌀 Spin" if slot == "SPIN" else slot))
        )
        placed = draft.slots.get(slot)
        if placed is not None:
            fmt_label = FORMAT_LABELS.get(placed["format"], placed["format"].upper())
            val = f"<b>{html.escape(placed['name'])}</b> ({fmt_label})"
        else:
            val = "<i>Empty</i>"
        lines.append(f"{label}: {val}")

    if draft.status == "drafting":
        lines.append("")
        lines.append("<i>Tap an empty slot button below to lock this card!</i>")
    return "\n".join(lines)


def _draft_slot_keyboard(draft: DraftSession) -> InlineKeyboardMarkup | None:
    empty = draft.empty_slots()
    if not empty or draft.status != "drafting":
        return None
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for slot in empty:
        btn_txt = (
            "🧤 WK"
            if slot == "WK"
            else ("⚡ Pace" if slot == "PACE" else ("🌀 Spin" if slot == "SPIN" else f"No. {slot}"))
        )
        row.append(InlineKeyboardButton(btn_txt, callback_data=f"drft:{draft.draft_id}:{slot}"))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


async def _duel_timeout_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """After 60 seconds in `/draftduel`, auto-fill incomplete drafts and launch the PvP match."""
    job = context.job
    if job is None or not isinstance(job.data, dict):
        return
    duel_id = str(job.data.get("duel_id", ""))
    chat_id = int(job.data.get("chat_id", 0))
    if not duel_id or not chat_id:
        return
    dm_mgr = get_draft_manager(context)
    pair = await dm_mgr.find_duel_pair(duel_id)
    if len(pair) != 2 or all(d.status != "drafting" for d in pair):
        return
    for d in pair:
        if d.status == "drafting":
            await dm_mgr.autofill_remaining(d.draft_id)
    await _maybe_launch_duel_pvp(context, duel_id=duel_id, chat_id=chat_id)


async def _maybe_launch_duel_pvp(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    duel_id: str,
    chat_id: int,
) -> bool:
    """Start 1v1 PvP Super Over immediately once both `/draftduel` boards reach 11/11."""
    draft_mgr = get_draft_manager(context)
    pair = await draft_mgr.find_duel_pair(duel_id)
    if len(pair) != 2 or any(d.status == "drafting" for d in pair):
        return False
    if any(d.status == "rewarded" for d in pair):
        return False

    ds = get_dataset_manager(context)
    all_by_fmt = await ds.read_all_formats()
    lookup: dict[tuple[str, str], dict[str, Any]] = {}
    for fmt, players in all_by_fmt.items():
        for p in players:
            copy_p = copy.deepcopy(p)
            copy_p["format"] = fmt
            lookup[(canonical_name_key(str(p.get("name", ""))), fmt)] = copy_p

    cm = get_clubhouse_manager(context)
    d1, d2 = pair[0], pair[1]
    prof1 = await cm.get_profile(d1.owner_id)
    prof2 = await cm.get_profile(d2.owner_id)

    spec1 = draft_slots_to_team_spec(
        team_id=f"u_{d1.owner_id}",
        team_name=(prof1.clubhouse_name if prof1 and prof1.clubhouse_name else f"{d1.owner_username} Draft"),
        owner_id=d1.owner_id,
        username=d1.owner_username,
        slots={k: v for k, v in d1.slots.items() if v is not None},
        dataset_lookup=lookup,
        stadium_key=prof1.home_stadium if prof1 else "wankhede",
    )
    spec2 = draft_slots_to_team_spec(
        team_id=f"u_{d2.owner_id}",
        team_name=(prof2.clubhouse_name if prof2 and prof2.clubhouse_name else f"{d2.owner_username} Draft"),
        owner_id=d2.owner_id,
        username=d2.owner_username,
        slots={k: v for k, v in d2.slots.items() if v is not None},
        dataset_lookup=lookup,
        stadium_key=prof2.home_stadium if prof2 else "wankhede",
    )

    d1.status = "rewarded"
    d2.status = "rewarded"
    await draft_mgr.save_draft(d1)
    await draft_mgr.save_draft(d2)

    pvp_mgr = get_pvp_manager(context)
    match = await pvp_mgr.create_challenge(
        chat_id=chat_id,
        p1_id=d1.owner_id,
        p2_id=d2.owner_id,
        p1_username=d1.owner_username,
        p2_username=d2.owner_username,
        team_p1=spec1,
        team_p2=spec2,
        total_overs=1,
        auto_accept_to_toss=True,
    )
    text, markup = render_pvp_message(match)
    sent = await context.bot.send_message(
        chat_id=chat_id,
        text=text,
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
    )
    sent_id = getattr(sent, "message_id", None)
    match.message_id = int(sent_id) if isinstance(sent_id, int) else None
    await pvp_mgr.save_match(match)
    return True


async def draft_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Start a Solo Blind Collection Draft (`/draft` or `/showdown`) + 3-AI Gauntlet."""
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None:
        return

    col = get_collection_manager(context)
    dm = get_draft_manager(context)
    owned = await col.get_user_cards(user.id)
    uname = f"@{user.username}" if user.username else user.full_name

    try:
        draft = await dm.start_draft(
            owner_id=user.id,
            owner_username=uname,
            chat_id=chat.id,
            owned_cards=owned,
            mode="solo",
        )
    except PvPDraftError as exc:
        await message.reply_text(f"❌ {exc}")
        return

    desc = (
        await _describe_drawn_card_no_stats(context, draft.current_card)
        if draft.current_card
        else None
    )
    sent = await message.reply_text(
        _format_draft_board(draft, current_card_desc=desc),
        parse_mode=ParseMode.HTML,
        reply_markup=_draft_slot_keyboard(draft),
    )
    sent_id = getattr(sent, "message_id", None)
    draft.message_id = int(sent_id) if isinstance(sent_id, int) else None
    await dm.save_draft(draft)


async def draftduel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Start a parallel 60-second `/draftduel @opponent` Blind Draft 1v1 clash."""
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None:
        return

    if chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await message.reply_text("⚔️ `/draftduel @opponent` works in group chats!")
        return

    opp_id, opp_label, err = await resolve_opponent_user(
        update, context, command_name="draftduel"
    )
    if err or opp_id is None or opp_label is None:
        await message.reply_text(err or "Mention an opponent.", parse_mode=ParseMode.HTML)
        return
    if opp_id == user.id:
        await message.reply_text("❌ You cannot draft-duel yourself!")
        return

    col = get_collection_manager(context)
    dm = get_draft_manager(context)
    p1_cards = await col.get_user_cards(user.id)
    p2_cards = await col.get_user_cards(opp_id)
    p1_label = f"@{user.username}" if user.username else user.full_name
    duel_id = uuid.uuid4().hex[:10]

    try:
        d1 = await dm.start_draft(
            owner_id=user.id,
            owner_username=p1_label,
            chat_id=chat.id,
            owned_cards=p1_cards,
            mode="duel",
            duel_id=duel_id,
            opponent_id=opp_id,
            opponent_username=opp_label,
        )
        d2 = await dm.start_draft(
            owner_id=opp_id,
            owner_username=opp_label,
            chat_id=chat.id,
            owned_cards=p2_cards,
            mode="duel",
            duel_id=duel_id,
            opponent_id=user.id,
            opponent_username=p1_label,
        )
    except PvPDraftError as exc:
        await message.reply_text(f"❌ {exc}")
        return

    for d in (d1, d2):
        desc = (
            await _describe_drawn_card_no_stats(context, d.current_card)
            if d.current_card
            else None
        )
        sent = await message.reply_text(
            _format_draft_board(d, current_card_desc=desc),
            parse_mode=ParseMode.HTML,
            reply_markup=_draft_slot_keyboard(d),
        )
        sent_id = getattr(sent, "message_id", None)
        d.message_id = int(sent_id) if isinstance(sent_id, int) else None
        await dm.save_draft(d)

    if context.job_queue is not None:
        context.job_queue.run_once(
            _duel_timeout_job,
            when=60,
            data={"duel_id": duel_id, "chat_id": chat.id},
            name=f"draftduel_{duel_id}",
        )


async def draft_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `drft:<draft_id>:<slot>` single-message Blind Draft placements."""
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
    if len(parts) != 3:
        await query.answer("Invalid draft selection.", show_alert=True)
        return

    draft_id, slot = parts[1], parts[2]
    dm_mgr = get_draft_manager(context)
    try:
        draft = await dm_mgr.pick_slot(draft_id=draft_id, actor_id=clicker.id, slot=slot)
    except PvPDraftError as exc:
        await query.answer(str(exc)[:180], show_alert=True)
        return

    if draft.status == "drafting" and draft.current_card is not None:
        desc = await _describe_drawn_card_no_stats(context, draft.current_card)
        try:
            await query.edit_message_text(
                _format_draft_board(draft, current_card_desc=desc),
                parse_mode=ParseMode.HTML,
                reply_markup=_draft_slot_keyboard(draft),
            )
        except BadRequest:
            pass
        await query.answer(f"Locked into {slot}!")
        return

    # Draft complete!
    if draft.mode == "solo":
        cm = get_clubhouse_manager(context)
        ds = get_dataset_manager(context)
        cur = get_currency_manager(context)
        prof = await cm.get_profile(draft.owner_id)
        team_name = (
            prof.clubhouse_name
            if prof and prof.clubhouse_name
            else f"{draft.owner_username}'s Draft XI"
        )
        stadium = prof.home_stadium if prof else "wankhede"
        res = await dm_mgr.run_solo_gauntlet(
            draft_id=draft.draft_id,
            team_name=team_name,
            stadium_key=stadium,
            dataset_manager=ds,
            currency_manager=cur,
        )
        board = _format_draft_board(draft)
        extra = [
            "",
            "⚔️ <b>SOLO DRAFT GAUNTLET (3 ESCALATING AI CLUBS)</b>",
            *res["rounds"],
            "",
            (
                f"🏆 <b>GAUNTLET SWEPT (3/3)! +{res['reward']} Counters 💮</b> credited! "
                f"(Balance: {res['new_balance']} 💮)"
                if res["swept"]
                else f"📊 Finished <b>{res['wins']}/3</b> wins — sweep all 3 to win {settings.draft_gauntlet_counters} Counters!"
            ),
        ]
        try:
            await query.edit_message_text(
                board + "\n" + "\n".join(extra), parse_mode=ParseMode.HTML
            )
        except BadRequest:
            pass
        await query.answer("Draft Complete!")
        return

    # Duel half complete!
    try:
        await query.edit_message_text(
            _format_draft_board(draft)
            + "\n\n✅ <b>Draft Locked! Waiting for opponent or launching Super Over...</b>",
            parse_mode=ParseMode.HTML,
        )
    except BadRequest:
        pass
    if draft.duel_id:
        await _maybe_launch_duel_pvp(
            context, duel_id=draft.duel_id, chat_id=draft.chat_id
        )
    await query.answer("Draft squad locked!")
