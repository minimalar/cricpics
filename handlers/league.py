"""Handlers for `/league` and `/tournament` 8-Team Clubhouse Championship."""

from __future__ import annotations

import html
import logging
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from config import settings
from handlers import (
    get_callback_dedup,
    get_clubhouse_manager,
    get_currency_manager,
    get_dataset_manager,
    get_league_manager,
)
from services.league_manager import (
    MAX_LEAGUE_TEAMS,
    MIN_HUMAN_PLAYERS,
    LeagueError,
    LeagueLobby,
)

logger = logging.getLogger(__name__)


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


def _lobby_keyboard(league_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Join League", callback_data=f"lg:{league_id}:join"),
                InlineKeyboardButton("❌ Leave League", callback_data=f"lg:{league_id}:leave"),
            ],
            [
                InlineKeyboardButton("⚡ Force Start (Admin)", callback_data=f"lg:{league_id}:force"),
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
        reply_markup=_lobby_keyboard(lobby.league_id),
    )
    sent_id = getattr(sent, "message_id", None)
    lobby.message_id = int(sent_id) if isinstance(sent_id, int) else None
    await lm.save_league(lobby)


async def league_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle `lg:<league_id>:<join|leave|force>` callbacks."""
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
    cur = get_currency_manager(context)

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
            try:
                await query.edit_message_text(
                    f"⚡ <b>8/8 Managers Joined! Simulating 8-Team Clubhouse Championship...</b>\n\n"
                    f"{_format_lobby_text(lobby)}",
                    parse_mode=ParseMode.HTML,
                )
            except BadRequest:
                pass
            await query.answer("8/8 Full! Starting championship...")
            summary = await lm.run_tournament(
                league_id=league_id,
                dataset_manager=dm,
                clubhouse_manager=cm,
                currency_manager=cur,
            )
            await _publish_tournament_results(context.bot, lobby.chat_id, summary)
            return

        try:
            await query.edit_message_text(
                _format_lobby_text(lobby),
                parse_mode=ParseMode.HTML,
                reply_markup=_lobby_keyboard(league_id),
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
                    reply_markup=_lobby_keyboard(league_id),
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
            lobby = await lm.mark_running_for_force_start(league_id=league_id)
        except LeagueError as exc:
            await query.answer(str(exc)[:180], show_alert=True)
            return

        try:
            await query.edit_message_text(
                f"⚡ <b>Championship Force Started by Group Admin!</b>\n"
                f"<i>AI Franchises filling remaining open slots...</i>\n\n"
                f"{_format_lobby_text(lobby)}",
                parse_mode=ParseMode.HTML,
            )
        except BadRequest:
            pass
        await query.answer("Tournament started!")
        summary = await lm.run_tournament(
            league_id=league_id,
            dataset_manager=dm,
            clubhouse_manager=cm,
            currency_manager=cur,
        )
        await _publish_tournament_results(context.bot, lobby.chat_id, summary)
        return

    await query.answer("Unsupported league action.", show_alert=True)
