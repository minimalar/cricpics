"""Handlers for `/league` / `/tournament` 8-Team Championship & DM lineup prep."""

from __future__ import annotations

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
    get_currency_manager,
    get_dataset_manager,
    get_league_manager,
)
from services.clubhouse_manager import (
    MAX_IMPACT_PLAYERS,
    MAX_STARTING_XI,
    MAX_SUBSTITUTES,
    ClubhouseError,
    ClubhouseSquad,
    SlotType,
)
from services.collection_manager import CollectionError
from services.league_manager import (
    MAX_LEAGUE_TEAMS,
    MIN_HUMAN_PLAYERS,
    LeagueError,
    LeagueLobby,
)

logger = logging.getLogger(__name__)

_PREP_TIMEOUT_SECONDS = 60
_CARDS_PER_PAGE = 6


def _format_lobby_text(lobby: LeagueLobby) -> str:
    prize = settings.league_prize_counters
    lines = [
        f"🏆 <b>8-TEAM CLUBHOUSE CHAMPIONSHIP | Prize: {prize} Counters 💮</b>",
        "",
        f"<b>Roster ({lobby.human_count()}/{MAX_LEAGUE_TEAMS} Managers):</b>",
    ]
    for idx in range(MAX_LEAGUE_TEAMS):
        if idx < len(lobby.teams):
            t = lobby.teams[idx]
            uname = f"@{html.escape(str(t['username']).lstrip('@'))}" if t.get("username") else f"User {t['user_id']}"
            cname = html.escape(str(t.get("clubhouse_name") or "Clubhouse"))
            lines.append(f"{idx + 1}. <b>{cname}</b> ({uname})")
        else:
            lines.append(f"{idx + 1}. <i>Open Slot (AI Franchise if unfilled)</i>")

    lines.extend(
        [
            "",
            f"<i>Starts automatically at {MAX_LEAGUE_TEAMS}/{MAX_LEAGUE_TEAMS}, "
            f"or Group Admin may Force Start once &gt; 4 managers ({MIN_HUMAN_PLAYERS}+) join.</i>",
        ]
    )
    return "\n".join(lines)


def _format_prep_group_text(lobby: LeagueLobby) -> str:
    prep = dict((lobby.state or {}).get("prep") or {})
    confirmed = set(int(x) for x in prep.get("confirmed", []))
    total = lobby.human_count()
    lines = [
        "📋 <b>TOURNAMENT LINEUP SETUP OPEN!</b>",
        "<i>Sent DMs to every manager to adjust Batting Order (1–11), swap Subs/Impact, or add/remove cards!</i>",
        "",
        f"<b>Confirmed Ready ({len(confirmed)}/{total}):</b>",
    ]
    for idx, t in enumerate(lobby.teams, start=1):
        uid = int(t["user_id"])
        tick = "✅" if uid in confirmed else "⏳"
        cname = html.escape(str(t.get("clubhouse_name") or "Clubhouse"))
        lines.append(f"{tick} {idx}. <b>{cname}</b>")
    lines.append("")
    lines.append("<i>Matches kick off once all managers confirm or after 60s (Admin can Launch anytime).</i>")
    return "\n".join(lines)


def _lobby_keyboard(lobby: LeagueLobby) -> InlineKeyboardMarkup:
    lid = lobby.league_id
    if lobby.status == "prep":
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton("🚀 Launch Tournament Now (Admin)", callback_data=f"lg:{lid}:launch")]]
        )
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Join League", callback_data=f"lg:{lid}:join"),
                InlineKeyboardButton("❌ Leave League", callback_data=f"lg:{lid}:leave"),
            ],
            [
                InlineKeyboardButton("⚡ Force Start (Admin)", callback_data=f"lg:{lid}:force"),
            ],
        ]
    )


def _format_prep_dm_text(
    lobby: LeagueLobby,
    squad: ClubhouseSquad,
    *,
    clubhouse_name: str,
    errors: list[str] | None = None,
) -> str:
    lines = [
        f"🏆 <b>Tournament Lineup Prep — {html.escape(clubhouse_name)}</b>",
        "<i>Set your 1–11 batting order or edit players before matches kick off!</i>",
        "",
        f"<b>Batting Order ({len(squad.starting_xi)}/{MAX_STARTING_XI}):</b>",
    ]
    for i, c in enumerate(squad.starting_xi, start=1):
        lines.append(f"{i}. <b>{html.escape(c['name'])}</b> ({FORMAT_LABELS.get(c['format'], c['format'].upper())})")
    if not squad.starting_xi:
        lines.append("<i>Empty</i>")

    lines.append("")
    if squad.impact_player:
        lines.append(
            f"<b>⚡ Impact:</b> {html.escape(squad.impact_player['name'])} "
            f"({FORMAT_LABELS.get(squad.impact_player['format'], squad.impact_player['format'].upper())})"
        )
    else:
        lines.append("<b>⚡ Impact:</b> <i>None</i>")

    sub_names = ", ".join(
        f"{c['name']} ({c['format'].upper()})" for c in squad.substitutes
    ) or "None"
    lines.append(f"<b>🪑 Subs ({len(squad.substitutes)}/{MAX_SUBSTITUTES}):</b> {html.escape(sub_names)}")

    if errors:
        lines.append("")
        lines.append("⚠️ <b>Fix before confirming:</b> " + html.escape(errors[0]))
    return "\n".join(lines)


def _prep_dm_keyboard(league_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("↕ Reorder Batting XI", callback_data=f"tord:{league_id}:order"),
            ],
            [
                InlineKeyboardButton("➕ Add / Swap XI", callback_data=f"tord:{league_id}:pick:xi:0"),
                InlineKeyboardButton("⚡ Change Impact", callback_data=f"tord:{league_id}:pick:impact:0"),
            ],
            [
                InlineKeyboardButton("🪑 Add Sub", callback_data=f"tord:{league_id}:pick:sub:0"),
                InlineKeyboardButton("➖ Remove Card", callback_data=f"tord:{league_id}:rem"),
            ],
            [
                InlineKeyboardButton("✅ Confirm Lineup Ready", callback_data=f"tord:{league_id}:ready"),
            ],
        ]
    )


def _format_standings_block(group_label: str, table: list[dict[str, Any]]) -> str:
    lines = [f"<b>📊 {group_label} Standings</b>", "<pre>Clubhouse          | P | W | L |Pts| NRR"]
    lines.append("-------------------+---+---+---+---+------")
    for row in table:
        name = str(row["team_name"])[:18].ljust(18)
        nrr_str = f"{row['nrr']:+.2f}"
        lines.append(
            f"{name} | {row['p']} | {row['w']} | {row['l']} | {row['pts']:>2}| {nrr_str:>5}"
        )
    lines.append("</pre>")
    return "\n".join(lines)


async def _publish_tournament_results(
    bot: Any,
    chat_id: int,
    summary: dict[str, Any],
) -> None:
    """Post clean Group Standings, Semis, Grand Final scorecard, and Champion banner."""
    subs_all = []
    for m in [*summary["group_a"]["matches"], *summary["group_b"]["matches"], summary["sf1"], summary["sf2"], summary["final"]]:
        subs_all.extend(m.get("tactical_subs", []))

    stage1 = [
        "🏁 <b>8-TEAM CLUBHOUSE CHAMPIONSHIP — GROUP STAGE</b>",
        "",
        _format_standings_block("Group A", summary["group_a"]["table"]),
        _format_standings_block("Group B", summary["group_b"]["table"]),
        "<b>Key Group Highlights:</b>",
        f"• {html.escape(summary['group_a']['matches'][0]['summary_line'])}",
        f"• {html.escape(summary['group_b']['matches'][0]['summary_line'])}",
    ]
    if subs_all:
        stage1.append("")
        stage1.append(html.escape(subs_all[0]))
    await bot.send_message(chat_id=chat_id, text="\n".join(stage1), parse_mode=ParseMode.HTML)

    sf1 = summary["sf1"]
    sf2 = summary["sf2"]
    fin = summary["final"]
    knockouts = [
        "⚔️ <b>KNOCKOUTS &amp; GRAND FINAL</b>",
        "",
        f"<b>Semi-Final 1:</b> {html.escape(sf1['summary_line'])} <i>(POTM: {html.escape(sf1['potm'])})</i>",
        f"<b>Semi-Final 2:</b> {html.escape(sf2['summary_line'])} <i>(POTM: {html.escape(sf2['potm'])})</i>",
        "",
        f"<b>🏟️ Grand Final ({html.escape(fin['stadium'])}):</b>",
        f"• {html.escape(fin['inn1']['team_name'])}: <b>{fin['inn1']['runs']}/{fin['inn1']['wickets']}</b> ({fin['inn1']['overs_text']} ov) — Top: {html.escape(fin['inn1']['top_batter'])}",
        f"• {html.escape(fin['inn2']['team_name'])}: <b>{fin['inn2']['runs']}/{fin['inn2']['wickets']}</b> ({fin['inn2']['overs_text']} ov) — Top: {html.escape(fin['inn2']['top_batter'])}",
        f"• <b>Final Result:</b> {html.escape(fin['winner_name'] or 'Draw')} won {html.escape(fin['margin'])}!",
    ]
    for sub_line in fin.get("tactical_subs", [])[:2]:
        knockouts.append(html.escape(sub_line))

    if summary["champion_is_ai"]:
        owner_line = "<i>AI Franchise claimed the trophy this season!</i>"
        prize_line = "Prize Pool: Unclaimed (AI Winner)"
    else:
        uname = (
            f"@{html.escape(str(summary['champion_username']).lstrip('@'))}"
            if summary.get("champion_username")
            else f"Manager {summary['champion_owner_id']}"
        )
        owner_line = f"Manager: {uname}"
        prize_line = (
            f"💰 <b>+{summary['prize_awarded']} Counters 💮</b> credited! "
            f"(New Balance: {summary['champion_new_balance']} 💮)"
        )

    knockouts.extend(
        [
            "",
            "🏆 <b>CHAMPIONS: " + html.escape(summary["champion_name"]).upper() + "</b>",
            owner_line,
            f"🌟 <b>Player of the Tournament:</b> {html.escape(summary['pott'])}",
            f"🥇 <b>Final POTM:</b> {html.escape(fin['potm'])}",
            prize_line,
        ]
    )
    await bot.send_message(chat_id=chat_id, text="\n".join(knockouts), parse_mode=ParseMode.HTML)


async def _launch_tournament_run(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    league_id: str,
) -> None:
    """Run tournament simulation safely if lobby is in `prep` or `open`."""
    lm = get_league_manager(context)
    dm = get_dataset_manager(context)
    cm = get_clubhouse_manager(context)
    cur = get_currency_manager(context)
    lobby = await lm.get_league(league_id)
    if lobby is None or lobby.status not in {"prep", "open"}:
        return
    if lobby.message_id:
        try:
            await context.bot.edit_message_text(
                chat_id=lobby.chat_id,
                message_id=lobby.message_id,
                text="🔥 <b>All Lineups Locked! Simulating 8-Team Clubhouse Championship...</b>",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass
    summary = await lm.run_tournament(
        league_id=league_id,
        dataset_manager=dm,
        clubhouse_manager=cm,
        currency_manager=cur,
    )
    await _publish_tournament_results(context.bot, lobby.chat_id, summary)


async def _auto_launch_prep_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    job = context.job
    if job is None or not isinstance(job.data, dict):
        return
    lid = str(job.data.get("league_id", ""))
    if lid:
        await _launch_tournament_run(context, league_id=lid)


async def _enter_prep_and_dm_players(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    league_id: str,
) -> LeagueLobby:
    """Transition lobby to `prep`, send DMs to all human players, and update group board."""
    lm = get_league_manager(context)
    cm = get_clubhouse_manager(context)
    dm = get_dataset_manager(context)

    lobby = await lm.begin_prep_phase(league_id=league_id)
    datasets = await dm.read_all_formats()

    for team_entry in lobby.teams:
        uid = int(team_entry["user_id"])
        cname = str(team_entry.get("clubhouse_name") or "Clubhouse")
        val = await cm.validate_league_squad(uid, dataset_manager=dm, datasets=datasets)
        dm_text = _format_prep_dm_text(
            lobby, val["squad"], clubhouse_name=cname, errors=val["errors"]
        )
        try:
            await context.bot.send_message(
                chat_id=uid,
                text=dm_text,
                parse_mode=ParseMode.HTML,
                reply_markup=_prep_dm_keyboard(league_id),
            )
        except (Forbidden, BadRequest, TelegramError) as exc:
            logger.info("Could not DM manager %s for tournament prep (%s); auto-readying", uid, exc)
            lobby, _ = await lm.mark_prep_confirmed(league_id=league_id, user_id=uid)

    if lobby.message_id:
        try:
            await context.bot.edit_message_text(
                chat_id=lobby.chat_id,
                message_id=lobby.message_id,
                text=_format_prep_group_text(lobby),
                parse_mode=ParseMode.HTML,
                reply_markup=_lobby_keyboard(lobby),
            )
        except TelegramError:
            pass

    if getattr(context, "job_queue", None) is not None:
        context.job_queue.run_once(
            _auto_launch_prep_job,
            when=_PREP_TIMEOUT_SECONDS,
            data={"league_id": league_id},
            name=f"league_prep_{league_id}",
        )
    return lobby


async def league_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Start a new 8-Team Clubhouse Championship lobby in a group chat."""
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None:
        return

    if chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await message.reply_text("🏆 `/league` championships can only be hosted in group chats!")
        return

    cm = get_clubhouse_manager(context)
    dm = get_dataset_manager(context)
    lm = get_league_manager(context)

    validation = await cm.validate_league_squad(user.id, dataset_manager=dm)
    if not validation["valid"]:
        errs = "\n".join(f"• {html.escape(e)}" for e in validation["errors"])
        await message.reply_text(
            f"❌ <b>Your Clubhouse is not ready for the League:</b>\n{errs}\n\n"
            "Fix your 11 XI + 1 Impact Player in /clubhouse (and /setclub if needed).",
            parse_mode=ParseMode.HTML,
        )
        return

    club_name = validation["profile"].clubhouse_name
    try:
        lobby = await lm.create_lobby(
            chat_id=chat.id,
            creator_id=user.id,
            username=user.username or user.full_name,
            clubhouse_name=club_name,
        )
    except LeagueError as exc:
        await message.reply_text(f"❌ {exc}")
        return

    sent = await message.reply_text(
        _format_lobby_text(lobby),
        parse_mode=ParseMode.HTML,
        reply_markup=_lobby_keyboard(lobby),
    )
    sent_id = getattr(sent, "message_id", None)
    lobby.message_id = int(sent_id) if isinstance(sent_id, int) else None
    await lm.save_league(lobby)


async def league_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle `lg:<league_id>:<join|leave|force|launch>` callbacks."""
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
        await query.answer("Invalid league button.", show_alert=True)
        return

    league_id, action = parts[1], parts[2]
    lm = get_league_manager(context)
    cm = get_clubhouse_manager(context)
    dm = get_dataset_manager(context)

    lobby = await lm.get_league(league_id)
    if lobby is None:
        await query.answer("League lobby no longer exists.", show_alert=True)
        return

    if action == "join":
        val = await cm.validate_league_squad(clicker.id, dataset_manager=dm)
        if not val["valid"]:
            await query.answer(val["errors"][0][:180], show_alert=True)
            return
        try:
            lobby, auto_start = await lm.join_lobby(
                league_id=league_id,
                user_id=clicker.id,
                username=clicker.username or clicker.full_name,
                clubhouse_name=val["profile"].clubhouse_name,
            )
        except LeagueError as exc:
            await query.answer(str(exc)[:180], show_alert=True)
            return

        if auto_start:
            await query.answer("8/8 Joined! Check your DM to confirm lineup order!")
            await _enter_prep_and_dm_players(context, league_id=league_id)
            return

        try:
            await query.edit_message_text(
                _format_lobby_text(lobby),
                parse_mode=ParseMode.HTML,
                reply_markup=_lobby_keyboard(lobby),
            )
        except BadRequest:
            pass
        await query.answer(f"Joined as {val['profile'].clubhouse_name}!")
        return

    if action == "leave":
        try:
            lobby = await lm.leave_lobby(league_id=league_id, user_id=clicker.id)
        except LeagueError as exc:
            await query.answer(str(exc)[:180], show_alert=True)
            return

        if lobby.status == "cancelled":
            try:
                await query.edit_message_text(
                    "🚫 <b>League Lobby Cancelled</b> (all managers left).",
                    parse_mode=ParseMode.HTML,
                )
            except BadRequest:
                pass
        else:
            try:
                await query.edit_message_text(
                    _format_lobby_text(lobby),
                    parse_mode=ParseMode.HTML,
                    reply_markup=_lobby_keyboard(lobby),
                )
            except BadRequest:
                pass
        await query.answer("Left league lobby.")
        return

    if action == "force":
        try:
            member = await context.bot.get_chat_member(lobby.chat_id, clicker.id)
            if member.status not in {"administrator", "creator"}:
                await query.answer(
                    "🔒 Only Telegram Group Chat Admins can Force Start!",
                    show_alert=True,
                )
                return
        except TelegramError:
            await query.answer("Could not verify group admin permissions.", show_alert=True)
            return

        try:
            lobby = await _enter_prep_and_dm_players(context, league_id=league_id)
        except LeagueError as exc:
            await query.answer(str(exc)[:180], show_alert=True)
            return

        await query.answer("Lineup DM sent to all players! Tournament opens shortly.")
        return

    if action == "launch":
        try:
            member = await context.bot.get_chat_member(lobby.chat_id, clicker.id)
            if member.status not in {"administrator", "creator"}:
                await query.answer(
                    "🔒 Only Group Chat Admins can Launch immediately!",
                    show_alert=True,
                )
                return
        except TelegramError:
            await query.answer("Could not verify group admin permissions.", show_alert=True)
            return

        await query.answer("Launching tournament matches now!")
        await _launch_tournament_run(context, league_id=league_id)
        return

    await query.answer("Unsupported league action.", show_alert=True)


async def tord_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle DM `tord:<league_id>:...` lineup ordering, add, remove, and confirm actions."""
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
        await query.answer("Invalid lineup action.", show_alert=True)
        return

    league_id, action = parts[1], parts[2]
    lm = get_league_manager(context)
    cm = get_clubhouse_manager(context)
    col = get_collection_manager(context)
    dm = get_dataset_manager(context)

    lobby = await lm.get_league(league_id)
    if lobby is None or lobby.status != "prep":
        await query.answer("Tournament lineup setup is already closed.", show_alert=True)
        return
    if not lobby.has_user(clicker.id):
        await query.answer("You are not in this tournament.", show_alert=True)
        return

    team_entry = next(t for t in lobby.teams if int(t["user_id"]) == clicker.id)
    cname = str(team_entry.get("clubhouse_name") or "Clubhouse")

    if action == "view":
        val = await cm.validate_league_squad(clicker.id, dataset_manager=dm)
        await query.edit_message_text(
            _format_prep_dm_text(lobby, val["squad"], clubhouse_name=cname, errors=val["errors"]),
            parse_mode=ParseMode.HTML,
            reply_markup=_prep_dm_keyboard(league_id),
        )
        await query.answer()
        return

    if action == "order":
        squad = await cm.get_squad(clicker.id)
        rows = []
        for idx, c in enumerate(squad.starting_xi):
            fmt_l = FORMAT_LABELS.get(c["format"], c["format"].upper())
            row = [InlineKeyboardButton(f"#{idx + 1} {c['name']} ({fmt_l})", callback_data=f"tord:{league_id}:view")]
            if idx > 0:
                row.append(InlineKeyboardButton("⬆", callback_data=f"tord:{league_id}:mv:{idx}:up"))
            if idx + 1 < len(squad.starting_xi):
                row.append(InlineKeyboardButton("⬇", callback_data=f"tord:{league_id}:mv:{idx}:dn"))
            rows.append(row)
        rows.append([InlineKeyboardButton("⬅ Done Ordering", callback_data=f"tord:{league_id}:view")])
        await query.edit_message_text(
            f"<b>↕ Reorder Batting Order — {html.escape(cname)}</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
        )
        await query.answer()
        return

    if action == "mv" and len(parts) == 5 and parts[3].isdigit() and parts[4] in {"up", "dn"}:
        squad = await cm.move_xi_slot(
            clicker.id,
            from_index=int(parts[3]),
            direction="up" if parts[4] == "up" else "down",
        )
        rows = []
        for idx, c in enumerate(squad.starting_xi):
            fmt_l = FORMAT_LABELS.get(c["format"], c["format"].upper())
            row = [InlineKeyboardButton(f"#{idx + 1} {c['name']} ({fmt_l})", callback_data=f"tord:{league_id}:view")]
            if idx > 0:
                row.append(InlineKeyboardButton("⬆", callback_data=f"tord:{league_id}:mv:{idx}:up"))
            if idx + 1 < len(squad.starting_xi):
                row.append(InlineKeyboardButton("⬇", callback_data=f"tord:{league_id}:mv:{idx}:dn"))
            rows.append(row)
        rows.append([InlineKeyboardButton("⬅ Done Ordering", callback_data=f"tord:{league_id}:view")])
        try:
            await query.edit_message_text(
                f"<b>↕ Reorder Batting Order — {html.escape(cname)}</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(rows),
            )
        except BadRequest:
            pass
        await query.answer("Moved!")
        return

    if action == "pick" and len(parts) == 5 and parts[3] in {"xi", "impact", "sub"}:
        slot_type: SlotType = parts[3]  # type: ignore[assignment]
        page = int(parts[4]) if parts[4].isdigit() else 0
        owned = await col.get_user_cards(clicker.id)
        squad = await cm.get_squad(clicker.id)
        total = len(owned)
        total_pages = max(1, (total + _CARDS_PER_PAGE - 1) // _CARDS_PER_PAGE)
        safe_page = max(0, min(page, total_pages - 1))
        chunk = owned[safe_page * _CARDS_PER_PAGE : (safe_page + 1) * _CARDS_PER_PAGE]
        rows = []
        for off, card in enumerate(chunk):
            idx = safe_page * _CARDS_PER_PAGE + off
            fmt_l = FORMAT_LABELS.get(card["format"], str(card["format"]).upper())
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{card['name']} ({fmt_l})",
                        callback_data=f"tord:{league_id}:add:{slot_type}:{idx}:{safe_page}",
                    )
                ]
            )
        nav = []
        if safe_page > 0:
            nav.append(InlineKeyboardButton("◀ Prev", callback_data=f"tord:{league_id}:pick:{slot_type}:{safe_page - 1}"))
        nav.append(InlineKeyboardButton("⬅ Lineup", callback_data=f"tord:{league_id}:view"))
        if safe_page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Next ▶", callback_data=f"tord:{league_id}:pick:{slot_type}:{safe_page + 1}"))
        rows.append(nav)
        await query.edit_message_text(
            _format_prep_dm_text(lobby, squad, clubhouse_name=cname),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
        )
        await query.answer()
        return

    if action == "add" and len(parts) == 6 and parts[3] in {"xi", "impact", "sub"}:
        slot_type = parts[3]  # type: ignore[assignment]
        idx = int(parts[4]) if parts[4].isdigit() else -1
        owned = await col.get_user_cards(clicker.id)
        if not (0 <= idx < len(owned)):
            await query.answer("Card not found.", show_alert=True)
            return
        picked = owned[idx]
        try:
            await cm.assign_card(
                clicker.id,
                slot_type=slot_type,
                player_name=str(picked["name"]),
                fmt=str(picked["format"]),
                owned_cards=owned,
            )
        except ClubhouseError as exc:
            await query.answer(str(exc)[:180], show_alert=True)
            return
        val = await cm.validate_league_squad(clicker.id, dataset_manager=dm)
        await query.edit_message_text(
            _format_prep_dm_text(lobby, val["squad"], clubhouse_name=cname, errors=val["errors"]),
            parse_mode=ParseMode.HTML,
            reply_markup=_prep_dm_keyboard(league_id),
        )
        await query.answer(f"Added {picked['name']}!")
        return

    if action == "rem":
        squad = await cm.get_squad(clicker.id)
        assigned = (
            [("XI", c) for c in squad.starting_xi]
            + ([("Imp", squad.impact_player)] if squad.impact_player else [])
            + [("Sub", c) for c in squad.substitutes]
        )
        rows = [
            [
                InlineKeyboardButton(
                    f"✕ [{tag}] {card['name']} ({card['format'].upper()})",
                    callback_data=f"tord:{league_id}:del:{i}",
                )
            ]
            for i, (tag, card) in enumerate(assigned)
        ]
        rows.append([InlineKeyboardButton("⬅ Lineup", callback_data=f"tord:{league_id}:view")])
        await query.edit_message_text(
            f"<b>➖ Remove Card — {html.escape(cname)}</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
        )
        await query.answer()
        return

    if action == "del" and len(parts) == 4 and parts[3].isdigit():
        pos = int(parts[3])
        squad = await cm.get_squad(clicker.id)
        assigned = (
            list(squad.starting_xi)
            + ([squad.impact_player] if squad.impact_player else [])
            + list(squad.substitutes)
        )
        if not (0 <= pos < len(assigned)):
            await query.answer("Card not found.", show_alert=True)
            return
        target = assigned[pos]
        await cm.remove_card(clicker.id, player_name=target["name"], fmt=target["format"])
        val = await cm.validate_league_squad(clicker.id, dataset_manager=dm)
        await query.edit_message_text(
            _format_prep_dm_text(lobby, val["squad"], clubhouse_name=cname, errors=val["errors"]),
            parse_mode=ParseMode.HTML,
            reply_markup=_prep_dm_keyboard(league_id),
        )
        await query.answer(f"Removed {target['name']}")
        return

    if action == "ready":
        val = await cm.validate_league_squad(clicker.id, dataset_manager=dm)
        if not val["valid"]:
            await query.answer(val["errors"][0][:180], show_alert=True)
            return
        lobby, all_confirmed = await lm.mark_prep_confirmed(
            league_id=league_id, user_id=clicker.id
        )
        try:
            await query.edit_message_text(
                f"✅ <b>Lineup Confirmed for {html.escape(cname)}!</b>\n"
                + ("🚀 All managers ready — tournament starting now!" if all_confirmed else "⏳ Waiting for remaining managers..."),
                parse_mode=ParseMode.HTML,
            )
        except BadRequest:
            pass

        if all_confirmed:
            await query.answer("All managers confirmed! Starting matches...")
            await _launch_tournament_run(context, league_id=league_id)
            return

        if lobby.message_id:
            try:
                await context.bot.edit_message_text(
                    chat_id=lobby.chat_id,
                    message_id=lobby.message_id,
                    text=_format_prep_group_text(lobby),
                    parse_mode=ParseMode.HTML,
                    reply_markup=_lobby_keyboard(lobby),
                )
            except TelegramError:
                pass
        await query.answer("Lineup confirmed!")
        return

    await query.answer("Unsupported lineup action.", show_alert=True)
