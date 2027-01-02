"""Telegram HTML formatting helpers for flex cards, menus, and rosters."""

from __future__ import annotations

import html
from typing import Any

from config import FORMAT_LABELS, SUPPORTED_FORMATS
from services.role_detection import PlayerRoleAnalysis

_TELEGRAM_TEXT_LIMIT = 4096

ADDPLAYER_TEMPLATE = """Name: Virat Kohli
Format: ODI
Home Ground: Chinnaswamy

Batting:
1: 10
2: 75
3: 100
4: 85
5: 40
6: 10
7: 0
8: 0

Bowling Arm: Right-arm

Bowling:
Fast: 0
Fast-Medium: 0
Medium: 10
Medium-Fast: 0
Off-Spin: 0
Leg-Spin: 0
Left-Arm Orthodox: 0
Chinaman: 0

Wicketkeeping: 0
Fielding: 95"""


def format_welcome_message() -> str:
    """Return the `/start` welcome message showing public user commands only."""
    return (
        "<b>Cricket Player Database &amp; Flex Card Bot</b>\n\n"
        "Explore player profiles, collect cricket cards across formats "
        "(<b>ODI</b>, <b>TEST</b>, <b>T20</b>, <b>IPL</b>), duel in 1-hour searches, "
        "build your Cricket Clubhouse XI, compete in 8-Team Championships, 1v1 Super Overs, "
        "and Blind Collection Drafts!\n\n"
        "<b>Available Commands:</b>\n"
        "• <code>/setclub &lt;name&gt;</code> — Set your custom Clubhouse Name\n"
        "• <code>/flex &lt;player name&gt;</code> — View a flex card you own\n"
        "• <code>/mycards</code> — View all cards you own\n"
        "• <code>/search &lt;role&gt;</code> — Search 1 hour (works in DM too, result sent to DM)\n"
        "• <code>/market</code> — Open the Web Sport Marketplace &amp; Live Auction Room\n"
        "• <code>/bal</code> / <code>/balance</code> — Check your Counters (💮) balance\n"
        "• <code>/clubhouse</code> — Set your Cricket XI (11 + 1 Impact + 4 Subs) &amp; Stadium\n"
        "• <code>/league</code> / <code>/tournament</code> — Host/join 8-Team Championship (+200 💮)\n"
        "• <code>/vs @opponent</code> — Challenge a friend to 1v1 Turn-Based PvP\n"
        "• <code>/draft</code> / <code>/showdown</code> — Blind Collection Draft Gauntlet (+50 💮)\n"
        "• <code>/draftduel @opponent</code> — 60s 1v1 Blind Draft Clash\n"
        "• <code>/contracted</code> — Unpack won auction contracts into 4 random cards\n"
        "• <code>/win &lt;cricketer name&gt;</code> — Claim a group card drop\n\n"
        "<i>Example:</i> <code>/flex Virat Kohli</code>"
    )


def format_cben_menu(*, is_owner: bool = False) -> str:
    """Return the admin-only `/cben` panel listing bot, admin, and owner commands."""
    lines = [
        "<b>🛠 Control Center (/cben — Admin Only)</b>",
        "",
        "<b>User Bot Commands:</b>",
        "• <code>/start</code> — Welcome overview &amp; Clubhouse onboarding",
        "• <code>/setclub &lt;name&gt;</code> — Register or rename your Clubhouse",
        "• <code>/flex &lt;player name&gt;</code> — View an owned flex card",
        "• <code>/mycards [format]</code> — View your collected cards",
        "• <code>/search &lt;wicketkeeper|bowler|batter|all rounder&gt;</code> — 1-hour role search (DM result)",
        "• <code>/market</code> (<code>/marketplace</code>) — Web Sport Marketplace &amp; Live Auction Room",
        "• <code>/bal</code> / <code>/balance</code> — Check Counters (💮) cash balance",
        "• <code>/clubhouse</code> — Cricket Clubhouse squad (11 + 1 Impact + 4 Subs) &amp; Stadium",
        "• <code>/league</code> (<code>/tournament</code>) — 8-Team Championship lobby (+200 💮)",
        "• <code>/vs</code> (<code>/duel</code>) <code>@opponent</code> — 1v1 Turn-Based PvP Super Over",
        "• <code>/draft</code> (<code>/showdown</code>) — Solo Blind Draft Gauntlet (+50 💮)",
        "• <code>/draftduel @opponent</code> — 60s 1v1 Blind Draft Duel",
        "• <code>/contracted</code> — Unpack contracts into 4 random players",
        "• <code>/win &lt;cricketer name&gt;</code> — Claim a group drop",
        "",
        "<b>Admin Commands:</b>",
        "• <code>/cben</code> — View this admin &amp; bot command panel",
        "• <code>/players [format]</code> — Browse registered players in the database",
        "• <code>/addplayer</code> — Register a player via photo + caption",
        "• <code>/editplayer</code> — Update player photo and/or specific stats",
        "• <code>/removeplayer &lt;player&gt; [format|ALL]</code> — Remove a player record",
        "• <code>/inspect &lt;player name&gt;</code> — Inspect stored ratings &amp; image URL",
        "• <code>/testspawn [gc] [options|win]</code> — Trigger an instant drop in a group",
        "• <code>/admins</code> — View bot owner and promoted administrators",
    ]
    if is_owner:
        lines.extend(
            [
                "",
                "<b>Owner-Only Commands:</b>",
                "• <code>/givecard &lt;player&gt; [format|ALL]</code> — Grant cards to yourself or a replied user",
                "• <code>/addcash &lt;user_id|@user|reply&gt; &lt;amount&gt;</code> — Add Counters (💮) cash",
                "• <code>/addcontract &lt;user_id|@user|reply&gt; [title]</code> — Give a sealed contract to a player",
                "• <code>/promote &lt;user_id|reply&gt;</code> — Promote an administrator",
                "• <code>/demote &lt;user_id|@user|reply&gt;</code> — Demote an administrator",
            ]
        )
    return "\n".join(lines)


def format_addplayer_guide() -> str:
    """Return instructions and copyable caption template for `/addplayer`."""
    escaped_tpl = html.escape(ADDPLAYER_TEMPLATE)
    return (
        "<b>Add a New Player (Admin Only)</b>\n\n"
        "Send a <b>player photo</b> with a structured caption matching the template below "
        "(all ratings from <b>0 to 100</b>). You can either include <code>/addplayer</code> "
        "at the top of the photo caption, or send the photo with this caption next.\n\n"
        "Use <code>/cancel</code> to abort.\n\n"
        f"<pre>{escaped_tpl}</pre>"
    )


def format_editplayer_guide() -> str:
    """Return concise guide and partial-update examples for `/editplayer`."""
    stats_example = html.escape(
        "/editplayer\n"
        "Name: Virat Kohli\n"
        "Format: ODI\n\n"
        "Batting:\n"
        "3: 98\n"
        "4: 88\n\n"
        "Fielding: 96"
    )
    image_example = html.escape(
        "/editplayer\n"
        "Name: Virat Kohli\n"
        "Format: ODI"
    )
    return (
        "<b>Edit an Existing Player (Admin Only)</b>\n\n"
        "Include <b>Name</b>, <b>Format</b>, and only the fields you want to change "
        "(or send a <b>new photo</b> with Name &amp; Format to swap the image).\n"
        "You can send the update directly below or use <code>/cancel</code> to abort.\n\n"
        "<b>1) Update specific stats (send as text):</b>\n"
        f"<pre>{stats_example}</pre>\n\n"
        "<b>2) Swap image only (send as photo caption, or with stats too):</b>\n"
        f"<pre>{image_example}</pre>\n\n"
        "<i>Optional fields:</i> <code>New Name</code>, <code>Home Ground</code>, <code>Batting:</code> (1–8), "
        "<code>Bowling Arm</code>, <code>Bowling:</code> (styles), "
        "<code>Wicketkeeping</code>, <code>Fielding</code>."
    )


def format_inspect_card(
    player: dict[str, Any],
    fmt: str,
    analysis: PlayerRoleAnalysis,
    *,
    image_unavailable: bool = False,
) -> str:
    """Format full admin inspection view including all stored numeric ratings and image URL."""
    name = html.escape(str(player.get("name", "Unknown Player")).strip().upper())
    format_label = html.escape(FORMAT_LABELS.get(fmt.casefold(), fmt.upper()))
    role_label = html.escape(analysis.role.upper())

    bat = player.get("batting_positions", {})
    bat_row1 = " | ".join(f"{p}: {bat.get(str(p), 0)}" for p in range(1, 5))
    bat_row2 = " | ".join(f"{p}: {bat.get(str(p), 0)}" for p in range(5, 9))

    suitable_pos = (
        ", ".join(f"No. {p}" for p in analysis.suitable_batting_positions)
        if analysis.suitable_batting_positions
        else "Lower order"
    )
    primary_str = (
        f" (Primary: No. {analysis.primary_batting_position})"
        if analysis.primary_batting_position is not None
        else ""
    )

    bowling = player.get("bowling", {})
    arm_raw = str(bowling.get("arm", "right-arm")).strip()
    arm_display = "Left-arm" if arm_raw.casefold() == "left-arm" else "Right-arm"
    styles = bowling.get("styles", {})
    style_row1 = (
        f"Fast: {styles.get('fast', 0)} | Fast-Medium: {styles.get('fast-medium', 0)} | "
        f"Medium: {styles.get('medium', 0)} | Medium-Fast: {styles.get('medium-fast', 0)}"
    )
    style_row2 = (
        f"Off-Spin: {styles.get('off-spin', 0)} | Leg-Spin: {styles.get('leg-spin', 0)} | "
        f"Left-Arm Orthodox: {styles.get('left-arm orthodox', 0)} | Chinaman: {styles.get('chinaman', 0)}"
    )
    suitable_bowl = (
        ", ".join(html.escape(s) for s in analysis.suitable_bowling_styles)
        if analysis.suitable_bowling_styles
        else "None above threshold"
    )

    wk = player.get("wicketkeeping", 0)
    fld = player.get("fielding", 0)
    home_ground = str(player.get("home_ground") or "Wankhede").strip()
    image_url = str(player.get("image", "")).strip()

    lines = [
        f"<b>INSPECT: {name}</b>",
        f"<b>FORMAT:</b> {format_label} | <b>ROLE:</b> {role_label}",
        f"<b>HOME GROUND:</b> {html.escape(home_ground)}",
        "",
        "<b>Batting Ratings (1–8):</b>",
        f"<code>{bat_row1}</code>",
        f"<code>{bat_row2}</code>",
        f"<i>Suitable:</i> {suitable_pos}{primary_str}",
        "",
        f"<b>Bowling Arm:</b> {html.escape(arm_display)}",
        f"<code>{style_row1}</code>",
        f"<code>{style_row2}</code>",
        f"<i>Suitable:</i> {suitable_bowl}",
        "",
        f"<b>Wicketkeeping:</b> {wk} | <b>Fielding:</b> {fld}",
    ]

    if image_url:
        lines.append(f"<b>Image:</b> {html.escape(image_url)}")
    if image_unavailable:
        lines.append("<i>(Player image preview unavailable)</i>")

    return "\n".join(lines)


def format_flex_card(
    player: dict[str, Any],
    fmt: str,
    analysis: PlayerRoleAnalysis,
    *,
    image_unavailable: bool = False,
) -> str:
    """Format a player's flex card cleanly without exposing any internal numeric ratings."""
    name = html.escape(str(player.get("name", "Unknown Player")).strip().upper())
    format_label = html.escape(FORMAT_LABELS.get(fmt.casefold(), fmt.upper()))
    role_label = html.escape(analysis.role.upper())

    lines: list[str] = [
        f"<b>{name}</b>",
        "",
        f"<b>FORMAT:</b> {format_label}",
        "",
        f"<b>ROLE:</b> {role_label}",
    ]

    if analysis.suitable_batting_positions:
        pos_str = " | ".join(f"No. {pos}" for pos in analysis.suitable_batting_positions)
        if analysis.primary_batting_position is not None:
            batting_block = (
                "<b>BATTING POSITIONS:</b>\n"
                f"{pos_str}\n"
                f"Primary: No. {analysis.primary_batting_position}"
            )
        else:
            batting_block = f"<b>BATTING POSITIONS:</b>\n{pos_str}"
    else:
        batting_block = "<b>BATTING POSITIONS:</b>\nLower order"

    bowling_block: str | None = None
    if analysis.suitable_bowling_styles:
        styles_str = "\n".join(html.escape(s) for s in analysis.suitable_bowling_styles)
        bowling_block = f"<b>BOWLING:</b>\n{styles_str}"

    # Match Section 8 examples: specialist bowlers display BOWLING before BATTING POSITIONS.
    is_pure_bowler = analysis.is_bowler and not analysis.is_batter and not analysis.is_wicketkeeper
    if is_pure_bowler and bowling_block:
        lines.extend(["", bowling_block, "", batting_block])
    else:
        lines.extend(["", batting_block])
        if bowling_block:
            lines.extend(["", bowling_block])

    if image_unavailable:
        lines.extend(["", "<i>(Player image unavailable)</i>"])

    return "\n".join(lines)


def format_players_list(
    datasets: dict[str, list[dict[str, Any]]],
    selected_format: str | None = None,
) -> str:
    """Format registered players across all formats or a specific format."""
    formats_to_show = (
        (selected_format,)
        if selected_format and selected_format in SUPPORTED_FORMATS
        else SUPPORTED_FORMATS
    )

    total_entries = sum(len(datasets.get(fmt, [])) for fmt in formats_to_show)
    if total_entries == 0:
        if selected_format:
            label = FORMAT_LABELS.get(selected_format, selected_format.upper())
            return (
                f"<b>Registered Players — {html.escape(label)}</b>\n\n"
                f"No players registered in <b>{html.escape(label)}</b> yet."
            )
        return (
            "<b>Registered Players</b>\n\n"
            "No players have been registered in any format yet.\n"
            "Administrators can register players with <code>/addplayer</code>."
        )

    sections: list[str] = []
    if selected_format:
        header = f"<b>Registered Players — {html.escape(FORMAT_LABELS[selected_format])}</b>"
    else:
        unique_names = {
            str(p.get("name", "")).strip().casefold()
            for fmt in SUPPORTED_FORMATS
            for p in datasets.get(fmt, [])
            if str(p.get("name", "")).strip()
        }
        header = (
            f"<b>Registered Players</b> ({len(unique_names)} unique, "
            f"{total_entries} format records)"
        )
    sections.append(header)

    for fmt in formats_to_show:
        players = datasets.get(fmt, [])
        label = FORMAT_LABELS.get(fmt, fmt.upper())
        names = sorted(
            {
                str(p.get("name", "")).strip()
                for p in players
                if str(p.get("name", "")).strip()
            },
            key=str.casefold,
        )
        if not names:
            sections.append(f"\n<b>{label} (0):</b>\n<i>None</i>")
        else:
            bullet_lines = [f"• {html.escape(name)}" for name in names]
            sections.append(f"\n<b>{label} ({len(names)}):</b>\n" + "\n".join(bullet_lines))

    message = "\n".join(sections)
    if len(message) <= _TELEGRAM_TEXT_LIMIT:
        return message

    # Truncate cleanly if a format grows very large while staying valid HTML.
    lines = message.splitlines()
    truncated: list[str] = []
    current_len = 0
    suffix = "\n\n<i>…list truncated due to Telegram message size limit. Filter by format for more.</i>"
    budget = _TELEGRAM_TEXT_LIMIT - len(suffix)
    for line in lines:
        if current_len + len(line) + 1 > budget:
            break
        truncated.append(line)
        current_len += len(line) + 1
    return "\n".join(truncated) + suffix


def format_mycards_list(
    cards: list[dict[str, Any]],
    *,
    selected_format: str | None = None,
    owner_label: str | None = None,
    equipped_uids: set[str] | None = None,
    page: int = 0,
    per_page: int = 10,
    duplicates_only: bool = False,
    roles_fallback: dict[tuple[str, str], str] | None = None,
) -> str:
    """Format grouped `(name, format)` stacked cards cleanly without exposing ratings."""
    text, _, _ = format_mycards_paginated(
        cards,
        selected_format=selected_format,
        owner_label=owner_label,
        equipped_uids=equipped_uids,
        page=page,
        per_page=per_page,
        duplicates_only=duplicates_only,
        roles_fallback=roles_fallback,
    )
    return text


def format_mycards_paginated(
    cards: list[dict[str, Any]],
    *,
    selected_format: str | None = None,
    owner_label: str | None = None,
    equipped_uids: set[str] | None = None,
    page: int = 0,
    per_page: int = 10,
    duplicates_only: bool = False,
    roles_fallback: dict[tuple[str, str], str] | None = None,
) -> tuple[str, int, int]:
    """Return `(html_text, safe_page_0_idx, total_pages)` for `/mycards` stacked view."""
    from services.players_registry import get_full_player

    equipped = equipped_uids or set()
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for card in cards:
        if not isinstance(card, dict):
            continue
        name = " ".join(str(card.get("name", "")).strip().split())
        fmt_l = str(card.get("format", "")).strip().casefold()
        if not name or not fmt_l:
            continue
        key = (name.casefold(), fmt_l)
        entry = grouped.setdefault(
            key, {"name": name, "format": fmt_l, "total_count": 0, "uids": []}
        )
        uids_list = card.get("uids")
        if isinstance(uids_list, list) and uids_list:
            entry["uids"].extend(str(u) for u in uids_list)
            entry["total_count"] += max(1, int(card.get("count", len(uids_list))))
        elif card.get("uid"):
            entry["uids"].append(str(card["uid"]))
            entry["total_count"] += 1
        else:
            cnt = max(1, int(card.get("count", 1)))
            entry["total_count"] += cnt

    items = list(grouped.values())
    if duplicates_only:
        items = [it for it in items if it["total_count"] > 1]
    elif selected_format and selected_format in SUPPORTED_FORMATS:
        items = [it for it in items if it["format"] == selected_format]

    items.sort(key=lambda it: (it["name"].casefold(), it["format"]))

    title_who = f" — {html.escape(owner_label)}" if owner_label else ""
    if not items:
        if duplicates_only:
            empty_msg = f"<b>My Cards{title_who} (Duplicates Only)</b>\n\nYou have no duplicate card copies yet."
        elif selected_format:
            fmt_label = FORMAT_LABELS.get(selected_format, selected_format.upper())
            empty_msg = (
                f"<b>My Cards{title_who} ({html.escape(fmt_label)})</b>\n\n"
                f"You don't own any <b>{html.escape(fmt_label)}</b> cards yet."
            )
        else:
            empty_msg = (
                f"<b>My Cards{title_who}</b>\n\n"
                "You don't own any cricket cards yet.\n"
                "Chat in groups to trigger spawns (every 30 of your messages or 100 group messages) "
                "and claim drops!"
            )
        return empty_msg, 0, 1

    total_entries = len(items)
    total_copies = sum(it["total_count"] for it in items)
    total_pages = max(1, (total_entries + max(1, per_page) - 1) // max(1, per_page))
    safe_page = max(0, min(page, total_pages - 1))
    page_items = items[safe_page * per_page : (safe_page + 1) * per_page]

    if duplicates_only:
        scope_tag = "Duplicates Only"
    elif selected_format:
        scope_tag = FORMAT_LABELS.get(selected_format, selected_format.upper())
    else:
        scope_tag = "All Formats"

    header = (
        f"<b>My Cards{title_who} — {html.escape(scope_tag)}</b> "
        f"({total_entries} unique, {total_copies} total • Page {safe_page + 1}/{total_pages})"
    )
    lines = [header, ""]
    fb_map = roles_fallback or {}
    for it in page_items:
        name = it["name"]
        fmt_upper = it["format"].upper()
        cnt = it["total_count"]
        eq_count = sum(1 for u in it["uids"] if u in equipped)
        master = get_full_player(name, fmt_upper)
        role = (
            str(master["role"])
            if master and master.get("role")
            else fb_map.get((name.casefold(), fmt_upper), "Player")
        )
        stack_str = f" ({cnt}x)" if cnt > 1 else ""
        if eq_count > 0:
            lock_str = f" 🔒 {eq_count} Equipped" if cnt > 1 else " 🔒"
        else:
            lock_str = ""
        lines.append(
            f"• <b>{html.escape(name)}</b> [{html.escape(fmt_upper)}]{stack_str} — "
            f"{html.escape(role)}{lock_str}"
        )

    lines.extend(["", "<i>Tip:</i> Use <code>/flex &lt;player name&gt;</code> to inspect your card."])
    text = "\n".join(lines)
    if len(text) > _TELEGRAM_TEXT_LIMIT:
        text = text[: _TELEGRAM_TEXT_LIMIT - 20] + "…"
    return text, safe_page, total_pages
