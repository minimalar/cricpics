"""Handlers for 1v1 Turn-Based PvP & Super Over (`/vs @opponent` / `/duel @opponent`)."""

from __future__ import annotations

import html
import json
import logging
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from handlers import (
    get_admin_manager,
    get_callback_dedup,
    get_clubhouse_manager,
    get_dataset_manager,
    get_pvp_manager,
    get_settings,
)
from handlers.admin import _resolve_target_user
from services.clubhouse_manager import get_stadium_meta
from services.cricket_engine import (
    STYLE_LABELS,
    build_team_spec_from_squad,
    detect_team_chemistry,
    get_player_suitable_styles,
)
from services.pvp_draft_manager import PvPDraftError, PvPMatch

logger = logging.getLogger(__name__)

_SHORT_TO_LENGTH = {"y": "yorker", "g": "good", "s": "short"}
_LENGTH_SHORT_LABELS = {"y": "🎯 Yorker", "g": "📏 Good", "s": "⬆️ Short"}


async def resolve_opponent_user(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    command_name: str,
) -> tuple[int | None, str | None, str | None]:
    """Resolve opponent `(user_id, username_label, error_text)` via reply, mention, ID, or DB."""
    admin_manager = get_admin_manager(context)
    res = await _resolve_target_user(
        update, context, command_name=command_name, admin_manager=admin_manager
    )
    if res.user_id is not None:
        label = (
            f"@{res.username.lstrip('@')}"
            if res.username
            else (res.full_name or f"User {res.user_id}")
        )
        return res.user_id, label, None

    # Fallback lookup inside user_profiles when @username wasn't resolved by Bot API
    if context.args:
        clean_u = context.args[0].strip().lstrip("@").casefold()
        cfg = get_settings(context)
        cm = get_clubhouse_manager(context)
        if cm.db is not None:
            with cm.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT user_id, username FROM user_profiles WHERE LOWER(username) = %s LIMIT 1",
                        (clean_u,),
                    )
                    row = cur.fetchone()
            if row is not None:
                return int(row[0]), f"@{row[1].lstrip('@') if row[1] else clean_u}", None
        elif cfg.user_profiles_file.exists():
            try:
                data = json.loads(cfg.user_profiles_file.read_text(encoding="utf-8"))
                for uid_str, entry in (data.get("profiles") or {}).items():
                    if str(entry.get("username") or "").lstrip("@").casefold() == clean_u:
                        return int(uid_str), f"@{clean_u}", None
            except Exception:
                pass

    return None, None, res.error or f"Usage: <code>/{command_name} @opponent</code> (or reply)"


def render_pvp_message(match: PvPMatch) -> tuple[str, InlineKeyboardMarkup | None]:
    """Format the single edited PvP message & phase-restricted inline buttons (no numeric ratings)."""
    p1_team = match.team_p1
    p2_team = match.team_p2
    st1 = get_stadium_meta(p1_team.get("stadium_key"))
    st2 = get_stadium_meta(p2_team.get("stadium_key"))

    lines = [
        f"⚔️ <b>1v1 SUPER OVER CLASH ({match.total_overs} Over)</b>",
        f"<b>{html.escape(p1_team['team_name'])}</b> ({html.escape(match.p1_username)}) vs "
        f"<b>{html.escape(p2_team['team_name'])}</b> ({html.escape(match.p2_username)})",
        f"🏟️ Grounds: {st1['icon']} {html.escape(st1['short'])} | {st2['icon']} {html.escape(st2['short'])}",
    ]

    p1_chem = p1_team.get("chemistry_perks") or []
    p2_chem = p2_team.get("chemistry_perks") or []
    if p1_chem or p2_chem:
        lines.append(
            f"🔗 Perks: {len(p1_chem)} active vs {len(p2_chem)} active"
        )

    if match.innings == 2 or match.inn1_summary:
        lines.append(f"📋 1st Innings: {html.escape(match.inn1_summary)}")

    if match.phase in {"SELECT_BOWLER", "BATTER_TURN", "BOWLER_TURN", "INNINGS_BREAK", "MATCH_OVER"}:
        bat_t = match.batting_team()
        target_str = f" | Target: <b>{match.target_runs}</b>" if match.target_runs else ""
        lines.extend(
            [
                "",
                f"🏏 <b>{html.escape(bat_t.team_name)}</b>: "
                f"<b>{match.runs}/{match.wickets}</b> ({match.balls // 6}.{match.balls % 6}/{match.total_overs} ov){target_str}",
            ]
        )
        if match.phase in {"SELECT_BOWLER", "BATTER_TURN", "BOWLER_TURN"}:
            batter = match.active_batter()
            non_str = match.non_striker()
            bowler = match.active_bowler()
            ns_txt = f" | Non-striker: {html.escape(str(non_str['name']))}" if non_str else ""
            lines.append(f"Batter: <b>{html.escape(str(batter['name']))}</b>{ns_txt}")
            if bowler:
                lines.append(f"Bowler: <b>{html.escape(str(bowler['name']))}</b>")

    lines.extend(["", html.escape(match.last_commentary)])

    kb: list[list[InlineKeyboardButton]] = []
    mid = match.match_id
    if match.phase == "CHALLENGE":
        kb = [
            [
                InlineKeyboardButton("✅ Accept Challenge", callback_data=f"pvp:{mid}:acc"),
                InlineKeyboardButton("❌ Decline", callback_data=f"pvp:{mid}:dec"),
            ]
        ]
    elif match.phase == "TOSS_CALL":
        kb = [
            [
                InlineKeyboardButton("🪙 Heads", callback_data=f"pvp:{mid}:toss:heads"),
                InlineKeyboardButton("🪙 Tails", callback_data=f"pvp:{mid}:toss:tails"),
            ]
        ]
    elif match.phase == "TOSS_DECISION":
        kb = [
            [
                InlineKeyboardButton("🏏 Bat First", callback_data=f"pvp:{mid}:choose:bat"),
                InlineKeyboardButton("⚾ Bowl First", callback_data=f"pvp:{mid}:choose:bowl"),
            ]
        ]
    elif match.phase == "SELECT_BOWLER":
        row: list[InlineKeyboardButton] = []
        for idx, rec in match.eligible_bowlers():
            row.append(
                InlineKeyboardButton(
                    f"⚾ {rec['name']}",
                    callback_data=f"pvp:{mid}:bwl:{idx}",
                )
            )
            if len(row) == 2:
                kb.append(row)
                row = []
        if row:
            kb.append(row)
    elif match.phase == "BATTER_TURN":
        kb = [
            [
                InlineKeyboardButton("🏏 Attack", callback_data=f"pvp:{mid}:bat:attack"),
                InlineKeyboardButton("🏃 Rotate Strike", callback_data=f"pvp:{mid}:bat:rotate"),
                InlineKeyboardButton("🛡️ Defend", callback_data=f"pvp:{mid}:bat:defend"),
            ]
        ]
    elif match.phase == "BOWLER_TURN":
        bowler = match.active_bowler()
        styles = get_player_suitable_styles(bowler) if bowler else ["medium"]
        for s_idx, style in enumerate(styles[:2]):
            s_short = STYLE_LABELS.get(style, style.title())
            kb.append(
                [
                    InlineKeyboardButton(
                        f"{s_short} • {_LENGTH_SHORT_LABELS[lc]}",
                        callback_data=f"pvp:{mid}:del:{s_idx}:{lc}",
                    )
                    for lc in ("y", "g", "s")
                ]
            )
    elif match.phase == "INNINGS_BREAK":
        kb = [[InlineKeyboardButton("🔥 Start 2nd Innings", callback_data=f"pvp:{mid}:inn2")]]

    return "\n".join(lines), (InlineKeyboardMarkup(kb) if kb else None)


async def _validate_pvp_team(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_id: int,
    username: str,
) -> tuple[Any, str | None]:
    cm = get_clubhouse_manager(context)
    dm = get_dataset_manager(context)
    val = await cm.validate_league_squad(user_id, dataset_manager=dm)
    profile = val["profile"]
    squad = val["squad"]
    # Allow PvP if user has at least 3 XI players (or full 11 XI) and 1 bowler in DB
    if not val["xi_records"] or len(squad.starting_xi) < 3:
        return (
            None,
            f"{html.escape(username)} needs at least 3 cards in their Clubhouse Starting XI (/clubhouse) to battle!",
        )
    team_name = (
        profile.clubhouse_name
        if profile and profile.clubhouse_name
        else f"{username.lstrip('@')}'s XI"
    )
    stad_key = profile.stadium_meta["key"] if profile else "wankhede"
    spec = build_team_spec_from_squad(
        team_id=f"u_{user_id}",
        team_name=team_name,
        owner_id=user_id,
        username=username,
        xi_records=val["xi_records"],
        impact_record=val["impact_record"],
        stadium_key=stad_key,
    )
    return spec, None


async def vs_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Challenge another manager to a Turn-Based 1v1 PvP clash (`/vs @opponent`)."""
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None:
        return

    if chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await message.reply_text("⚔️ Challenge friends inside a group chat using `/vs @opponent`!")
        return

    opp_id, opp_label, err = await resolve_opponent_user(
        update, context, command_name="vs"
    )
    if err or opp_id is None or opp_label is None:
        await message.reply_text(err or "Mention an opponent.", parse_mode=ParseMode.HTML)
        return
    if opp_id == user.id:
        await message.reply_text("❌ You cannot challenge yourself!")
        return

    p1_label = f"@{user.username}" if user.username else user.full_name
    spec1, err1 = await _validate_pvp_team(context, user_id=user.id, username=p1_label)
    if err1 or spec1 is None:
        await message.reply_text(f"❌ {err1}", parse_mode=ParseMode.HTML)
        return

    spec2, err2 = await _validate_pvp_team(context, user_id=opp_id, username=opp_label)
    if err2 or spec2 is None:
        await message.reply_text(f"❌ {err2}", parse_mode=ParseMode.HTML)
        return

    pvp_mgr = get_pvp_manager(context)
    match = await pvp_mgr.create_challenge(
        chat_id=chat.id,
        p1_id=user.id,
        p2_id=opp_id,
        p1_username=p1_label,
        p2_username=opp_label,
        team_p1=spec1,
        team_p2=spec2,
        total_overs=1,
    )
    text, markup = render_pvp_message(match)
    sent = await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    sent_id = getattr(sent, "message_id", None)
    match.message_id = int(sent_id) if isinstance(sent_id, int) else None
    await pvp_mgr.save_match(match)


async def pvp_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Drive `pvp:<match_id>:...` single-message turn-based PvP callbacks."""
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
    if len(parts) < 3:
        await query.answer("Invalid PvP action.", show_alert=True)
        return

    match_id, action = parts[1], parts[2]
    pvp_mgr = get_pvp_manager(context)

    try:
        if action == "acc":
            match = await pvp_mgr.accept_challenge(match_id, clicker.id)
        elif action == "dec":
            match = await pvp_mgr.decline_challenge(match_id, clicker.id)
        elif action == "toss" and len(parts) == 4:
            match = await pvp_mgr.resolve_toss_call(match_id, clicker.id, parts[3])
        elif action == "choose" and len(parts) == 4:
            match = await pvp_mgr.choose_toss_decision(match_id, clicker.id, parts[3])
        elif action == "bwl" and len(parts) == 4 and parts[3].isdigit():
            match = await pvp_mgr.select_bowler(match_id, clicker.id, int(parts[3]))
        elif action == "bat" and len(parts) == 4:
            match = await pvp_mgr.submit_batter_shot(match_id, clicker.id, parts[3])
        elif action == "del" and len(parts) == 5 and parts[3].isdigit():
            current = await pvp_mgr.get_match(match_id)
            if current is None or current.active_bowler() is None:
                raise PvPDraftError("Active bowler not set.")
            styles = get_player_suitable_styles(current.active_bowler())  # type: ignore[arg-type]
            s_idx = int(parts[3])
            chosen_style = styles[s_idx] if 0 <= s_idx < len(styles) else styles[0]
            length = _SHORT_TO_LENGTH.get(parts[4], "good")
            match = await pvp_mgr.submit_bowler_delivery(
                match_id, clicker.id, chosen_style, length
            )
        elif action == "inn2":
            match = await pvp_mgr.start_second_innings(match_id, clicker.id)
        else:
            await query.answer("Unsupported PvP action.", show_alert=True)
            return
    except PvPDraftError as exc:
        await query.answer(str(exc)[:180], show_alert=True)
        return

    text, markup = render_pvp_message(match)
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except BadRequest:
        pass
    if action == "bat":
        await query.answer("🤫 Shot locked secretly!", show_alert=False)
    else:
        await query.answer()
