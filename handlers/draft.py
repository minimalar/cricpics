"""Handlers for 1v1 Blind Collection Draft Duel (`/draftduel @opponent`)."""

from __future__ import annotations

import copy
import html
import logging
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import ContextTypes

from config import FORMAT_LABELS, settings
from handlers import (
    get_callback_dedup,
    get_clubhouse_manager,
    get_collection_manager,
    get_dataset_manager,
    get_draft_manager,
)
from handlers.pvp import resolve_opponent_user
from services.cricket_engine import (
    compare_draft_duels,
    evaluate_draft_duel_team,
)
from services.pvp_draft_manager import (
    DRAFT_SLOT_ORDER,
    DraftDuelChallenge,
    DraftSession,
    PvPDraftError,
)
from utils.validators import canonical_name_key

logger = logging.getLogger(__name__)


def _count_unique_players(owned_cards: list[dict[str, Any]]) -> int:
    return len(
        {
            canonical_name_key(str(c.get("name", "")))
            for c in owned_cards
            if str(c.get("name", "")).strip() and str(c.get("format", "")).strip()
        }
    )


def _render_duel_challenge_text(challenge: DraftDuelChallenge) -> str:
    return (
        "⚔️ <b>1v1 BLIND DRAFT DUEL CHALLENGE</b>\n\n"
        f"<b>{html.escape(challenge.p1_username)}</b> challenges "
        f"<b>{html.escape(challenge.p2_username)}</b> to a 60s Blind Draft Points Clash!\n"
        "<i>Only if accepted, secret 11-slot Draft Boards (7 Batting + 2 Pace + 2 Spin) "
        "are sent directly to both players' Bot DMs — highest drafted team points wins!</i>"
    )


def _format_slot_summary_line(draft: DraftSession) -> str:
    parts = []
    for slot in DRAFT_SLOT_ORDER:
        placed = draft.slots.get(slot)
        if placed is not None:
            tag = _SLOT_DISPLAY_LABELS.get(slot, slot)
            parts.append(f"{tag}: {placed['name']} ({str(placed['format']).upper()})")
    return " | ".join(parts)


def _format_draft_duel_result(
    res: dict[str, Any], d1: DraftSession, d2: DraftSession
) -> str:
    a = res["team_a"]
    b = res["team_b"]
    lines = [
        "⚔️ <b>1v1 BLIND DRAFT DUEL RESULT</b>",
        f"<b>{html.escape(str(a['team_name']))}</b> ({html.escape(d1.owner_username)}) vs "
        f"<b>{html.escape(str(b['team_name']))}</b> ({html.escape(d2.owner_username)})",
        "",
        "<b>📊 Points Comparison:</b>",
        f"🏏 Batting (1–7): <b>{a['batting_points']}</b> vs <b>{b['batting_points']}</b>",
        f"⚡ Pace Attack: <b>{a['pace_points']}</b> vs <b>{b['pace_points']}</b>",
        f"🌀 Spin Attack: <b>{a['spin_points']}</b> vs <b>{b['spin_points']}</b>",
        f"🧤 Fielding &amp; Synergy: <b>{a['extra_points']}</b> vs <b>{b['extra_points']}</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"🏅 <b>TOTAL SCORE: {a['total_points']} pts vs {b['total_points']} pts</b>",
        "",
    ]
    if res["is_tie"]:
        lines.append(f"🤝 <b>RESULT: MATCH TIED ({a['total_points']} pts each)!</b>")
    else:
        win_owner = (
            d1.owner_username
            if res["winner_id"] == d1.owner_id
            else d2.owner_username
        )
        lines.append(
            f"🏆 <b>WINNER: {html.escape(str(res['winner_name']))} ({html.escape(win_owner)}) "
            f"wins by +{res['margin']} pts!</b>"
        )

    lines.extend(
        [
            "",
            f"<b>{html.escape(d1.owner_username)} Drafted XI:</b>",
            f"<i>{html.escape(_format_slot_summary_line(d1))}</i>",
            "",
            f"<b>{html.escape(d2.owner_username)} Drafted XI:</b>",
            f"<i>{html.escape(_format_slot_summary_line(d2))}</i>",
        ]
    )
    return "\n".join(lines)


def _duel_challenge_keyboard(challenge_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Accept Duel", callback_data=f"ddch:{challenge_id}:acc"),
                InlineKeyboardButton("❌ Decline", callback_data=f"ddch:{challenge_id}:dec"),
            ]
        ]
    )

_SLOT_DISPLAY_LABELS: dict[str, str] = {
    "PACE1": "⚡ Pace 1",
    "PACE2": "⚡ Pace 2",
    "SPIN1": "🌀 Spin 1",
    "SPIN2": "🌀 Spin 2",
}


def _describe_drawn_card_blind(card: dict[str, str]) -> str:
    """Display ONLY Name and Format during Blind Draft (no role, positions, or stats)."""
    fmt_label = FORMAT_LABELS.get(card["format"], card["format"].upper())
    return f"🃏 <b>{html.escape(card['name'])}</b> ({fmt_label})"


def _format_draft_board(
    draft: DraftSession,
    *,
    current_card_desc: str | None = None,
) -> str:
    lines = [
        f"⚔️ <b>1v1 BLIND DRAFT DUEL</b> — <b>{html.escape(draft.owner_username)}</b> ({draft.filled_count()}/11)",
        "",
    ]
    if current_card_desc and draft.status == "drafting":
        lines.append("<b>Current Drawn Card:</b>")
        lines.append(current_card_desc)
        lines.append("")

    lines.append("<b>Draft Board (11 Slots • 7 Batting + 2 Pace + 2 Spin):</b>")
    for slot in DRAFT_SLOT_ORDER:
        label = _SLOT_DISPLAY_LABELS.get(slot, slot)
        placed = draft.slots.get(slot)
        if placed is not None:
            fmt_label = FORMAT_LABELS.get(placed["format"], placed["format"].upper())
            val = f"<b>{html.escape(placed['name'])}</b> ({fmt_label})"
        else:
            val = "<i>Empty</i>"
        lines.append(f"{label}: {val}")

    if draft.status == "drafting":
        lines.append("")
        lines.append("<i>Tap an empty slot button below to lock this card! Players taken by opponent cannot be picked.</i>")
    return "\n".join(lines)


def _draft_slot_keyboard(draft: DraftSession) -> InlineKeyboardMarkup | None:
    empty = draft.empty_slots()
    if not empty or draft.status != "drafting":
        return None
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for slot in empty:
        btn_txt = _SLOT_DISPLAY_LABELS.get(slot, f"No. {slot}")
        row.append(InlineKeyboardButton(btn_txt, callback_data=f"drft:{draft.draft_id}:{slot}"))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


async def _duel_timeout_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """After 60 seconds in `/draftduel`, auto-fill incomplete DM drafts and launch PvP."""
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
            filled = await dm_mgr.autofill_remaining(d.draft_id)
            if filled.message_id:
                try:
                    await context.bot.edit_message_text(
                        chat_id=filled.owner_id,
                        message_id=filled.message_id,
                        text=_format_draft_board(filled)
                        + "\n\n⏱ <b>60s Complete — Draft Auto-Locked! Comparing points in group chat...</b>",
                        parse_mode=ParseMode.HTML,
                    )
                except TelegramError:
                    pass
    await _maybe_launch_duel_pvp(context, duel_id=duel_id, chat_id=chat_id)


async def _maybe_launch_duel_pvp(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    duel_id: str,
    chat_id: int,
) -> bool:
    """Compare both completed DM `/draftduel` teams by drafted points and post the winner."""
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

    eval1 = evaluate_draft_duel_team(
        team_id=f"u_{d1.owner_id}",
        team_name=(prof1.clubhouse_name if prof1 and prof1.clubhouse_name else f"{d1.owner_username} Draft"),
        owner_id=d1.owner_id,
        username=d1.owner_username,
        slots={k: v for k, v in d1.slots.items() if v is not None},
        dataset_lookup=lookup,
    )
    eval2 = evaluate_draft_duel_team(
        team_id=f"u_{d2.owner_id}",
        team_name=(prof2.clubhouse_name if prof2 and prof2.clubhouse_name else f"{d2.owner_username} Draft"),
        owner_id=d2.owner_id,
        username=d2.owner_username,
        slots={k: v for k, v in d2.slots.items() if v is not None},
        dataset_lookup=lookup,
    )
    res = compare_draft_duels(eval1, eval2)

    d1.status = "rewarded"
    d2.status = "rewarded"
    await draft_mgr.save_draft(d1)
    await draft_mgr.save_draft(d2)

    dm_headline = (
        f"🤝 Draft Duel Tied ({eval1['total_points']} pts each)!"
        if res["is_tie"]
        else f"🏆 {res['winner_name']} won ({eval1['total_points']} vs {eval2['total_points']} pts)!"
    )
    for done_draft in (d1, d2):
        if done_draft.message_id:
            try:
                await context.bot.edit_message_text(
                    chat_id=done_draft.owner_id,
                    message_id=done_draft.message_id,
                    text=_format_draft_board(done_draft)
                    + f"\n\n📊 <b>{html.escape(dm_headline)}</b> (Result posted in group chat!)",
                    parse_mode=ParseMode.HTML,
                )
            except TelegramError:
                pass

    challenge = await draft_mgr.get_duel_challenge(duel_id)
    if challenge and challenge.message_id:
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=challenge.message_id,
                text=(
                    f"✅ <b>BLIND DRAFT COMPLETE!</b> — "
                    f"<b>{html.escape(d1.owner_username)}</b> vs <b>{html.escape(d2.owner_username)}</b>\n"
                    "📊 Points comparison posted below 👇"
                ),
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass

    result_text = _format_draft_duel_result(res, d1, d2)
    await context.bot.send_message(
        chat_id=chat_id,
        text=result_text,
        parse_mode=ParseMode.HTML,
    )
    return True


async def draftduel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send a `/draftduel @opponent` Accept/Decline challenge before DM drafting."""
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
    min_req = settings.min_draft_cards
    u1_cnt = _count_unique_players(p1_cards)
    u2_cnt = _count_unique_players(p2_cards)
    if u1_cnt < min_req:
        await message.reply_text(
            f"❌ You need at least {min_req} unique players to enter Draft Duel (you currently own {u1_cnt})."
        )
        return
    if u2_cnt < min_req:
        await message.reply_text(
            f"❌ {html.escape(opp_label)} needs at least {min_req} unique players to enter Draft Duel (currently owns {u2_cnt}).",
            parse_mode=ParseMode.HTML,
        )
        return

    p1_label = f"@{user.username}" if user.username else user.full_name
    challenge = await dm.create_duel_challenge(
        chat_id=chat.id,
        p1_id=user.id,
        p2_id=opp_id,
        p1_username=p1_label,
        p2_username=opp_label,
    )
    sent = await message.reply_text(
        _render_duel_challenge_text(challenge),
        parse_mode=ParseMode.HTML,
        reply_markup=_duel_challenge_keyboard(challenge.challenge_id),
    )
    sent_id = getattr(sent, "message_id", None)
    challenge.message_id = int(sent_id) if isinstance(sent_id, int) else None
    await dm.save_duel_challenge(challenge)


async def draftduel_challenge_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle `ddch:<challenge_id>:<acc|dec>`; only send DM boards if opponent accepts."""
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
    if len(parts) != 3 or parts[2] not in {"acc", "dec"}:
        await query.answer("Invalid challenge button.", show_alert=True)
        return

    challenge_id, action = parts[1], parts[2]
    dm = get_draft_manager(context)
    challenge = await dm.get_duel_challenge(challenge_id)
    if challenge is None or challenge.status != "pending":
        await query.answer("This Draft Duel challenge is no longer active.", show_alert=True)
        return

    if action == "dec":
        if clicker.id not in {challenge.p1_id, challenge.p2_id}:
            await query.answer("Only the duel participants can decline or cancel.", show_alert=True)
            return
        challenge.status = "declined"
        await dm.save_duel_challenge(challenge)
        who = (
            challenge.p2_username
            if clicker.id == challenge.p2_id
            else challenge.p1_username
        )
        try:
            await query.edit_message_text(
                f"❌ <b>Blind Draft Duel Declined</b> ({html.escape(who)}).",
                parse_mode=ParseMode.HTML,
            )
        except BadRequest:
            pass
        await query.answer("Challenge declined.")
        return

    # action == "acc": strictly only the challenged opponent can accept!
    if clicker.id != challenge.p2_id:
        await query.answer("Only the challenged opponent can accept this duel!", show_alert=True)
        return

    col = get_collection_manager(context)
    p1_cards = await col.get_user_cards(challenge.p1_id)
    p2_cards = await col.get_user_cards(challenge.p2_id)
    try:
        d1 = await dm.start_draft(
            owner_id=challenge.p1_id,
            owner_username=challenge.p1_username,
            chat_id=challenge.chat_id,
            owned_cards=p1_cards,
            mode="duel",
            duel_id=challenge.challenge_id,
            opponent_id=challenge.p2_id,
            opponent_username=challenge.p2_username,
        )
        initial_excl = (
            {canonical_name_key(d1.current_card["name"])}
            if d1.current_card
            else set()
        )
        d2 = await dm.start_draft(
            owner_id=challenge.p2_id,
            owner_username=challenge.p2_username,
            chat_id=challenge.chat_id,
            owned_cards=p2_cards,
            mode="duel",
            duel_id=challenge.challenge_id,
            opponent_id=challenge.p1_id,
            opponent_username=challenge.p1_username,
            excluded_names=initial_excl,
        )
    except PvPDraftError as exc:
        await query.answer(str(exc)[:180], show_alert=True)
        return

    # Send secret 11-slot Draft Boards strictly to BOTH players' Bot DMs!
    sent_dm_records: list[tuple[DraftSession, int | None]] = []
    failed_user: str | None = None
    for d in (d1, d2):
        desc = _describe_drawn_card_blind(d.current_card) if d.current_card else None
        try:
            dm_msg = await context.bot.send_message(
                chat_id=d.owner_id,
                text=_format_draft_board(d, current_card_desc=desc),
                parse_mode=ParseMode.HTML,
                reply_markup=_draft_slot_keyboard(d),
            )
            dm_mid = getattr(dm_msg, "message_id", None)
            d.message_id = int(dm_mid) if isinstance(dm_mid, int) else None
            sent_dm_records.append((d, d.message_id))
        except (Forbidden, BadRequest, TelegramError) as exc:
            logger.info("Draft Duel DM send failed for %s (%s)", d.owner_username, exc)
            failed_user = d.owner_username
            break

    if failed_user is not None:
        # Roll back started drafts cleanly and keep challenge pending so players can open DM & retry Accept
        await dm.cancel_draft(d1.draft_id)
        await dm.cancel_draft(d2.draft_id)
        for sent_d, sent_mid in sent_dm_records:
            if sent_mid:
                try:
                    await context.bot.edit_message_text(
                        chat_id=sent_d.owner_id,
                        message_id=sent_mid,
                        text="❌ Draft Duel paused — opponent hasn't opened Bot DM yet.",
                        parse_mode=ParseMode.HTML,
                    )
                except TelegramError:
                    pass
        bot_uname = getattr(context.bot, "username", None)
        dm_btn_row = (
            [[InlineKeyboardButton("🤖 Open Bot DM", url=f"https://t.me/{bot_uname}")]]
            if bot_uname
            else []
        )
        dm_btn_row.append(
            [
                InlineKeyboardButton("✅ Accept Duel", callback_data=f"ddch:{challenge.challenge_id}:acc"),
                InlineKeyboardButton("❌ Decline", callback_data=f"ddch:{challenge.challenge_id}:dec"),
            ]
        )
        try:
            await query.edit_message_text(
                f"{_render_duel_challenge_text(challenge)}\n\n"
                f"⚠️ Couldn't message <b>{html.escape(failed_user)}</b> in Bot DM! "
                "Open Bot DM & press <code>/start</code>, then tap <b>✅ Accept Duel</b> again.",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(dm_btn_row),
            )
        except BadRequest:
            pass
        await query.answer(f"{failed_user} must start Bot DM first!", show_alert=True)
        return

    await dm.save_draft(d1)
    await dm.save_draft(d2)
    challenge.status = "accepted"
    await dm.save_duel_challenge(challenge)

    bot_uname = getattr(context.bot, "username", None)
    dm_markup = (
        InlineKeyboardMarkup(
            [[InlineKeyboardButton("📩 Open Bot DM to Draft", url=f"https://t.me/{bot_uname}")]]
        )
        if bot_uname
        else None
    )
    try:
        await query.edit_message_text(
            "✅ <b>BLIND DRAFT DUEL ACCEPTED!</b>\n"
            f"<b>{html.escape(challenge.p1_username)}</b> vs <b>{html.escape(challenge.p2_username)}</b>\n\n"
            "📩 Secret 11-slot Draft Boards sent to both players' <b>Bot DMs</b>!\n"
            "⏱ Draft all 11 slots within 60 seconds — teams are compared by points for the win.",
            parse_mode=ParseMode.HTML,
            reply_markup=dm_markup,
        )
    except BadRequest:
        pass

    if getattr(context, "job_queue", None) is not None:
        context.job_queue.run_once(
            _duel_timeout_job,
            when=60,
            data={"duel_id": challenge.challenge_id, "chat_id": challenge.chat_id},
            name=f"draftduel_{challenge.challenge_id}",
        )
    await query.answer("Duel accepted! Check your Bot DM to draft!")


async def draft_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `drft:<draft_id>:<slot>` single-message DM Blind Draft Duel placements."""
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

    skipped_name = getattr(draft, "_skipped_conflict_name", None)
    if draft.status == "drafting" and draft.current_card is not None:
        desc = _describe_drawn_card_blind(draft.current_card)
        try:
            await query.edit_message_text(
                _format_draft_board(draft, current_card_desc=desc),
                parse_mode=ParseMode.HTML,
                reply_markup=_draft_slot_keyboard(draft),
            )
        except BadRequest:
            pass
        if skipped_name:
            await query.answer(
                f"⚡ Opponent already got {skipped_name}! Drew your next card.",
                show_alert=True,
            )
        else:
            await query.answer(f"Locked into {_SLOT_DISPLAY_LABELS.get(slot, slot)}!")
        return

    # Draft Duel board complete in DM!
    try:
        await query.edit_message_text(
            _format_draft_board(draft)
            + "\n\n✅ <b>Draft Locked! Comparing points in group chat once both finish...</b>",
            parse_mode=ParseMode.HTML,
        )
    except BadRequest:
        pass
    launched = False
    if draft.duel_id:
        launched = await _maybe_launch_duel_pvp(
            context, duel_id=draft.duel_id, chat_id=draft.chat_id
        )
    await query.answer(
        "Draft locked! Points result posted in group chat!" if launched else "Draft squad locked!"
    )
