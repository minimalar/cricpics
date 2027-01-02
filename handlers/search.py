"""Handler for `/search <role>` 1-hour timed card searches and 2-card choice callbacks."""

from __future__ import annotations

import html
import io
import logging
import random
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import ContextTypes

from config import FORMAT_LABELS, Settings, settings
from handlers import (
    get_callback_dedup,
    get_collection_manager,
    get_database,
    get_dataset_manager,
    get_search_manager,
    get_settings,
)
from services.collection_manager import CollectionError, CollectionManager
from services.currency_manager import (
    CurrencyError,
    CurrencyManager,
    format_counters,
    roll_bonus_counters,
)
from services.database import PostgresDatabase
from services.dataset_manager import DatasetError, DatasetManager
from services.role_detection import analyze_player
from services.search_manager import (
    DUEL_CLUES,
    DUEL_SHOTS,
    SEARCH_ROLE_LABELS,
    MatchedCard,
    PendingSearch,
    SearchManager,
    SearchStorageError,
    format_remaining_duration,
    normalize_search_role,
)
from utils.formatting import format_flex_card

logger = logging.getLogger(__name__)


def _user_mention_html(user: Any) -> str:
    label = (
        getattr(user, "first_name", None)
        or getattr(user, "username", None)
        or getattr(user, "full_name", None)
        or str(getattr(user, "id", "Player"))
    )
    return f'<a href="tg://user?id={user.id}">{html.escape(label)}</a>'


def _job_mention_html(job: PendingSearch) -> str:
    if job.user_mention:
        return job.user_mention
    if job.username:
        return f'<a href="tg://user?id={job.user_id}">@{html.escape(job.username)}</a>'
    return f'<a href="tg://user?id={job.user_id}">User {job.user_id}</a>'


def _is_valid_http_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


async def _fetch_image_bytes(image_url: str) -> bytes | None:
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(image_url)
        if resp.status_code != 200 or not resp.content:
            return None
        content_type = resp.headers.get("content-type", "").casefold()
        if content_type and not (
            content_type.startswith("image/")
            or content_type == "application/octet-stream"
        ):
            return None
        return resp.content
    except httpx.HTTPError as exc:
        logger.warning("Search image fallback fetch failed for '%s': %s", image_url, exc)
        return None


async def _send_reply_safe(
    bot: Bot,
    *,
    chat_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    reply_to_message_id: int | None = None,
) -> None:
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
            reply_to_message_id=reply_to_message_id,
        )
    except BadRequest as exc:
        if reply_to_message_id is not None and "reply" in str(exc).casefold():
            await bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        else:
            raise


async def _send_card_with_spoiler(
    bot: Bot,
    *,
    chat_id: int,
    card: MatchedCard,
    header_html: str,
    cfg: Settings,
    reply_markup: InlineKeyboardMarkup | None = None,
    reply_to_message_id: int | None = None,
) -> None:
    """Send a player flex card image wrapped in Telegram spoiler (`has_spoiler=True`)."""
    analysis = analyze_player(card.player_record, thresholds=cfg.thresholds)
    body = format_flex_card(
        card.player_record,
        card.format,
        analysis,
        image_unavailable=False,
    )
    caption = f"{header_html}\n\n{body}"
    image_url = str(card.player_record.get("image", "")).strip()

    async def _send_url(reply_id: int | None) -> bool:
        await bot.send_photo(
            chat_id=chat_id,
            photo=image_url,
            caption=caption,
            parse_mode=ParseMode.HTML,
            has_spoiler=True,
            reply_markup=reply_markup,
            reply_to_message_id=reply_id,
        )
        return True

    if _is_valid_http_url(image_url):
        try:
            await _send_url(reply_to_message_id)
            return
        except BadRequest as exc:
            if reply_to_message_id is not None and "reply" in str(exc).casefold():
                try:
                    await _send_url(None)
                    return
                except TelegramError:
                    pass
            else:
                logger.warning(
                    "Search send_photo BadRequest for '%s': %s; trying byte fallback",
                    card.player_record.get("name"),
                    exc,
                )
        except TelegramError as exc:
            logger.warning(
                "Search send_photo URL failed for '%s': %s; trying byte fallback",
                card.player_record.get("name"),
                exc,
            )

        image_bytes = await _fetch_image_bytes(image_url)
        if image_bytes:
            try:
                bio = io.BytesIO(image_bytes)
                bio.name = f"search_{card.format}.png"
                await bot.send_photo(
                    chat_id=chat_id,
                    photo=bio,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    has_spoiler=True,
                    reply_markup=reply_markup,
                    reply_to_message_id=reply_to_message_id,
                )
                return
            except TelegramError as fallback_exc:
                logger.warning(
                    "Search send_photo bytes fallback failed for '%s': %s",
                    card.player_record.get("name"),
                    fallback_exc,
                )

    fallback_body = format_flex_card(
        card.player_record,
        card.format,
        analysis,
        image_unavailable=True,
    )
    await _send_reply_safe(
        bot,
        chat_id=chat_id,
        text=f"{header_html}\n\n{fallback_body}",
        reply_markup=reply_markup,
        reply_to_message_id=reply_to_message_id,
    )


def build_search_choice_keyboard(
    search_id: str, cards: list[MatchedCard]
) -> InlineKeyboardMarkup:
    """Build two-option inline keyboard allowing the searcher to claim ONE card."""
    rows: list[list[InlineKeyboardButton]] = []
    icons = ("1️⃣", "2️⃣")
    for idx, card in enumerate(cards[:2]):
        p_name = str(card.player_record.get("name", "Player")).strip()
        fmt_label = FORMAT_LABELS.get(card.format, card.format.upper())
        prefix = icons[idx] if idx < len(icons) else f"{idx + 1}."
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{prefix} {p_name} ({fmt_label})",
                    callback_data=f"srch:{search_id}:{idx}",
                )
            ]
        )
    return InlineKeyboardMarkup(rows)


async def search_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/search <wicketkeeper|bowler|batter|all rounder>` 1-hour card search."""
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None:
        return

    raw_query = " ".join(context.args or ()).strip()
    role_filter = normalize_search_role(raw_query)
    if role_filter is None:
        await message.reply_text(
            "<b>🔍 1-Hour Card Search</b>\n\n"
            "<b>Usage:</b> <code>/search &lt;role&gt;</code>\n\n"
            "<b>Supported Roles:</b>\n"
            "• <code>/search wicketkeeper</code>\n"
            "• <code>/search bowler</code>\n"
            "• <code>/search batter</code>\n"
            "• <code>/search all rounder</code>\n\n"
            "<i>Each search runs for 1 hour and may uncover a card, two cards to choose from, or nothing at all!</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    search_manager = get_search_manager(context)
    cfg = get_settings(context)
    mention = _user_mention_html(user)

    try:
        job, created = await search_manager.start_search(
            chat_id=chat.id,
            user_id=user.id,
            role_filter=role_filter,
            user_mention=mention,
            username=user.username,
            reply_to_message_id=message.message_id,
        )
    except SearchStorageError as exc:
        logger.error("Failed starting /search for user_id=%s: %s", user.id, exc)
        await message.reply_text("❌ Unable to start card search right now. Please try again.")
        return

    if not created:
        active_label = SEARCH_ROLE_LABELS.get(job.role_filter, job.role_filter.title())
        remaining = max(
            0.0, (job.complete_at - datetime.now(timezone.utc)).total_seconds()
        )
        await message.reply_text(
            f"⏳ {mention}, you already have an active <b>{html.escape(active_label)}</b> "
            f"search in progress!\n"
            f"Time remaining: <b>{format_remaining_duration(remaining)}</b>.",
            parse_mode=ParseMode.HTML,
        )
        return

    role_label = SEARCH_ROLE_LABELS[role_filter]
    duration_text = format_remaining_duration(cfg.search_duration_seconds)
    await message.reply_text(
        f"🔍 <b>Search Started!</b>\n"
        f"{mention} is searching for a <b>{html.escape(role_label)}</b> card.\n"
        f"⏳ Result will be sent to your <b>DM</b> in <b>{html.escape(duration_text)}</b>!",
        parse_mode=ParseMode.HTML,
    )


def _resolve_runtime_deps(
    app_or_ctx: Any,
) -> tuple[Settings, DatasetManager, CollectionManager, SearchManager, CurrencyManager]:
    bot_data = app_or_ctx.bot_data
    cfg: Settings = bot_data.get("settings") or settings
    db: PostgresDatabase | None = bot_data.get("database")
    if db is None and cfg.database_url:
        db = PostgresDatabase(cfg.database_url)
        db.ensure_schema()
        bot_data["database"] = db

    dm: DatasetManager | None = bot_data.get("dataset_manager")
    if dm is None:
        dm = DatasetManager(datasets_dir=cfg.datasets_dir, db=db)
        dm.ensure_datasets_exist()
        bot_data["dataset_manager"] = dm

    cm: CollectionManager | None = bot_data.get("collection_manager")
    if cm is None:
        cm = CollectionManager(cards_file=cfg.user_cards_file, db=db)
        cm.ensure_initialized()
        bot_data["collection_manager"] = cm

    sm: SearchManager | None = bot_data.get("search_manager")
    if sm is None:
        sm = SearchManager(duration_seconds=cfg.search_duration_seconds, db=db)
        sm.ensure_initialized()
        bot_data["search_manager"] = sm

    cur: CurrencyManager | None = bot_data.get("currency_manager")
    if cur is None:
        cur = CurrencyManager(balances_file=cfg.user_balances_file, db=db)
        cur.ensure_initialized()
        bot_data["currency_manager"] = cur

    return cfg, dm, cm, sm, cur


def build_search_duel_keyboard(
    search_id: str, round_idx: int
) -> InlineKeyboardMarkup:
    """Build inline batting-shot buttons (`Lofted Drive`, `Defend`, `Sweep`) for 3-Ball Over duel."""
    icons = ("🏏", "🛡", "🧹")
    buttons = [
        InlineKeyboardButton(
            text=f"{icons[idx]} {shot}",
            callback_data=f"sduel:{search_id}:{round_idx}:{idx}",
        )
        for idx, shot in enumerate(DUEL_SHOTS)
    ]
    return InlineKeyboardMarkup([buttons])


def _render_duel_text(
    mention: str,
    card: MatchedCard,
    duel_state: dict[str, Any],
    *,
    role_filter: str,
    cfg: Settings,
    copies_count: int | None = None,
) -> str:
    """Format single-message 3-Ball Over duel commentary, scorecard, and outcome."""
    p_name = str(card.player_record.get("name", "Player")).strip()
    fmt_label = FORMAT_LABELS.get(card.format, card.format.upper())
    role_label = SEARCH_ROLE_LABELS.get(role_filter, role_filter.title())
    analysis = analyze_player(card.player_record, thresholds=cfg.thresholds)

    round_num = int(duel_state.get("round", 0))
    wins = int(duel_state.get("wins", 0))
    history: list[dict[str, Any]] = list(duel_state.get("history", []))
    result_status = duel_state.get("result_status")

    lines = [
        f"🏏 <b>3-Ball Over Duel!</b> ({mention})",
        f"<b>Search ({html.escape(role_label)}):</b> <b>{html.escape(card.role_label)}</b>",
    ]

    if result_status is not None or round_num >= 3:
        lines.append(
            f"<b>Player:</b> {html.escape(p_name)} (<b>{html.escape(fmt_label)}</b>)"
        )

    lines.append("")
    if history:
        for entry in history:
            b_num = int(entry.get("ball", 1))
            delivery = html.escape(str(entry.get("delivery", "")))
            shot = html.escape(str(entry.get("shot", "")))
            mark = "✅ Won!" if entry.get("won") else "❌ Missed!"
            lines.append(f"<b>Ball {b_num}:</b> {delivery} vs {shot} → {mark}")
        lines.append("")

    if round_num < 3 and result_status is None:
        clue_idx = int(duel_state.get("clue_idx", 0)) % len(DUEL_CLUES)
        clue_text = html.escape(str(DUEL_CLUES[clue_idx]["cue"]))
        lines.extend(
            [
                f"🎯 <b>Facing Ball {round_num + 1}/3</b> | <b>Wins:</b> {wins}/3",
                f"👀 <i>{clue_text}</i>",
                "<i>Win 3/3 = 100% sign • 2/3 = 50% sign • &lt;2 = Walk away</i>",
                "",
                "Choose your shot below:",
            ]
        )
        return "\n".join(lines)

    copies = f" (×{copies_count})" if copies_count and copies_count > 1 else ""
    pos_text = (
        ", ".join(f"No. {p}" for p in analysis.suitable_batting_positions)
        if analysis.suitable_batting_positions
        else "Lower order"
    )
    bowl_text = (
        ", ".join(analysis.suitable_bowling_styles)
        if analysis.suitable_bowling_styles
        else ""
    )

    if result_status == "signed_100":
        lines.extend(
            [
                f"🎉 <b>3/3 CLEAN SWEEP! (100% Sign)</b>",
                f"Signed <b>{html.escape(p_name)}</b> (<b>{html.escape(fmt_label)}</b>){copies}!",
                f"<b>Role:</b> {html.escape(analysis.role)} | <b>Bat:</b> {html.escape(pos_text)}",
            ]
        )
        if bowl_text:
            lines.append(f"<b>Bowl:</b> {html.escape(bowl_text)}")
        lines.append(f"View with <code>/flex {html.escape(p_name)}</code> or <code>/mycards</code>.")
    elif result_status == "signed_50":
        lines.extend(
            [
                f"🎉 <b>2/3 IMPRESSED! (50% Signing Roll Won!)</b>",
                f"Signed <b>{html.escape(p_name)}</b> (<b>{html.escape(fmt_label)}</b>){copies}!",
                f"<b>Role:</b> {html.escape(analysis.role)} | <b>Bat:</b> {html.escape(pos_text)}",
            ]
        )
        if bowl_text:
            lines.append(f"<b>Bowl:</b> {html.escape(bowl_text)}")
        lines.append(f"View with <code>/flex {html.escape(p_name)}</code> or <code>/mycards</code>.")
    elif result_status == "missed_50":
        lines.extend(
            [
                "💔 <b>So Close! 2/3 Won — 50% Signing Roll Missed</b>",
                f"<b>{html.escape(p_name)}</b> wasn't convinced this time.",
                "Build up your form and try <code>/search</code> again!",
            ]
        )
    else:
        lines.extend(
            [
                f"❌ <b>Duel Lost ({wins}/3)</b>",
                f"<b>{html.escape(p_name)}</b> wasn't impressed and walked away — you earn nothing.",
                "Build up your form and try <code>/search</code> again!",
            ]
        )

    return "\n".join(lines)


async def _send_duel_message(
    bot: Bot,
    *,
    chat_id: int,
    card: MatchedCard,
    text: str,
    reply_markup: InlineKeyboardMarkup,
    reply_to_message_id: int | None = None,
) -> None:
    """Send initial duel photo (`has_spoiler=True`) or text fallback for single-message edits."""
    image_url = str(card.player_record.get("image", "")).strip()
    if _is_valid_http_url(image_url):
        try:
            await bot.send_photo(
                chat_id=chat_id,
                photo=image_url,
                caption=text,
                parse_mode=ParseMode.HTML,
                has_spoiler=True,
                reply_markup=reply_markup,
                reply_to_message_id=reply_to_message_id,
            )
            return
        except BadRequest as exc:
            if reply_to_message_id is not None and "reply" in str(exc).casefold():
                try:
                    await bot.send_photo(
                        chat_id=chat_id,
                        photo=image_url,
                        caption=text,
                        parse_mode=ParseMode.HTML,
                        has_spoiler=True,
                        reply_markup=reply_markup,
                    )
                    return
                except TelegramError:
                    pass
        except TelegramError:
            pass

        image_bytes = await _fetch_image_bytes(image_url)
        if image_bytes:
            try:
                bio = io.BytesIO(image_bytes)
                bio.name = f"duel_{card.format}.png"
                await bot.send_photo(
                    chat_id=chat_id,
                    photo=bio,
                    caption=text,
                    parse_mode=ParseMode.HTML,
                    has_spoiler=True,
                    reply_markup=reply_markup,
                    reply_to_message_id=reply_to_message_id,
                )
                return
            except TelegramError:
                pass

    await _send_reply_safe(
        bot,
        chat_id=chat_id,
        text=text,
        reply_markup=reply_markup,
        reply_to_message_id=reply_to_message_id,
    )


async def _deliver_with_dm_fallback(
    bot: Bot,
    job: PendingSearch,
    sender: Any,
) -> bool:
    """Deliver search result to the user's DM (`job.user_id`), falling back to `job.chat_id` if DM fails."""
    same_chat = job.chat_id == job.user_id
    dm_reply = job.reply_to_message_id if same_chat else None
    try:
        await sender(job.user_id, dm_reply)
        return True
    except (Forbidden, BadRequest) as exc:
        if same_chat:
            raise
        logger.info(
            "Could not DM user_id=%s for search %s (%s); delivering to origin chat %s",
            job.user_id,
            job.search_id,
            exc,
            job.chat_id,
        )
        await sender(job.chat_id, job.reply_to_message_id)
        return False


async def process_due_searches(
    app_or_ctx: Any,
    *,
    limit: int = 10,
    rng: random.Random | None = None,
) -> int:
    """Process any completed 1-hour `/search` jobs and deliver results to user DM."""
    cfg, dm, cm, sm, cur = _resolve_runtime_deps(app_or_ctx)
    bot: Bot = app_or_ctx.bot

    due_jobs = await sm.claim_due_searches(limit=limit)
    if not due_jobs:
        return 0

    try:
        datasets = await dm.read_all_formats()
    except DatasetError as exc:
        logger.error("Failed reading datasets while processing due searches: %s", exc)
        return 0

    delivered = 0
    for job in due_jobs:
        role_label = SEARCH_ROLE_LABELS.get(job.role_filter, job.role_filter.title())
        mention = _job_mention_html(job)
        resolution = sm.resolve_outcome(
            datasets, job.role_filter, thresholds=cfg.thresholds, rng=rng
        )

        bonus_cash = roll_bonus_counters(
            probability=0.35, min_amount=20, max_amount=50, rng=rng
        )
        if bonus_cash is not None:
            try:
                await cur.add_cash(job.user_id, bonus_cash, username=job.username)
            except CurrencyError as exc:
                logger.warning("Failed crediting search bonus Counters: %s", exc)
                bonus_cash = None

        bonus_note = (
            f"\n💰 <b>Bonus Counters:</b> +{format_counters(bonus_cash)}!"
            if bonus_cash
            else ""
        )

        try:
            sent_to_dm = False
            if resolution.outcome == "not_found" or not resolution.cards:
                await sm.finalize_search(
                    job.search_id,
                    status="not_found",
                    outcome="not_found",
                )

                async def _send_not_found(target_chat: int, reply_id: int | None) -> None:
                    await _send_reply_safe(
                        bot,
                        chat_id=target_chat,
                        text=(
                            f"🔍 <b>Search Complete ({html.escape(role_label)})</b>\n"
                            f"Sorry {mention}, no matching card was found this time!{bonus_note}\n"
                            f"Try <code>/search {html.escape(job.role_filter)}</code> again."
                        ),
                        reply_to_message_id=reply_id,
                    )

                sent_to_dm = await _deliver_with_dm_fallback(bot, job, _send_not_found)
            elif resolution.outcome == "single":
                card = resolution.cards[0]
                p_name = str(card.player_record.get("name", "Player")).strip()
                fmt_label = FORMAT_LABELS.get(card.format, card.format.upper())
                grant = await cm.grant_card(
                    job.user_id,
                    p_name,
                    card.format,
                    username=job.username,
                    source="search",
                )
                await sm.finalize_search(
                    job.search_id,
                    status="completed",
                    outcome="single",
                    offered_cards=[card.to_dict()],
                    chosen_index=0,
                )
                copies = f" (×{grant.count})" if grant.count > 1 else ""
                header = (
                    f"🎉 🔍 <b>Search Complete ({html.escape(role_label)})!</b>\n"
                    f"Found card: <b>{html.escape(p_name)}</b> "
                    f"(<b>{html.escape(fmt_label)}</b>){copies}!{bonus_note}"
                )

                async def _send_single(target_chat: int, reply_id: int | None) -> None:
                    await _send_card_with_spoiler(
                        bot,
                        chat_id=target_chat,
                        card=card,
                        header_html=header,
                        cfg=cfg,
                        reply_to_message_id=reply_id,
                    )

                sent_to_dm = await _deliver_with_dm_fallback(bot, job, _send_single)
            elif resolution.outcome == "duel":
                card = resolution.cards[0]
                duel_state = sm.create_initial_duel_state(card, rng=rng)
                await sm.finalize_search(
                    job.search_id,
                    status="awaiting_duel",
                    outcome="duel",
                    offered_cards=[card.to_dict()],
                    chosen_index=None,
                    duel_state=duel_state,
                )
                duel_text = _render_duel_text(
                    mention,
                    card,
                    duel_state,
                    role_filter=job.role_filter,
                    cfg=cfg,
                ) + (bonus_note if bonus_note else "")

                async def _send_duel(target_chat: int, reply_id: int | None) -> None:
                    await _send_duel_message(
                        bot,
                        chat_id=target_chat,
                        card=card,
                        text=duel_text,
                        reply_markup=build_search_duel_keyboard(job.search_id, 0),
                        reply_to_message_id=reply_id,
                    )

                sent_to_dm = await _deliver_with_dm_fallback(bot, job, _send_duel)
            else:
                cards = resolution.cards[:2]
                await sm.finalize_search(
                    job.search_id,
                    status="awaiting_choice",
                    outcome="choose_two",
                    offered_cards=[c.to_dict() for c in cards],
                    chosen_index=None,
                )

                p0 = html.escape(str(cards[0].player_record.get("name", "")).strip())
                f0 = html.escape(FORMAT_LABELS.get(cards[0].format, cards[0].format.upper()))
                p1 = html.escape(str(cards[1].player_record.get("name", "")).strip())
                f1 = html.escape(FORMAT_LABELS.get(cards[1].format, cards[1].format.upper()))

                choice_text = (
                    f"🔍 <b>Search Complete ({html.escape(role_label)}) for {mention}!</b>{bonus_note}\n"
                    f"Two matching cards surfaced — choose <b>ONE</b> to keep:\n\n"
                    f"1️⃣ <b>{p0}</b> ({f0})\n"
                    f"2️⃣ <b>{p1}</b> ({f1})"
                )

                async def _send_choice(target_chat: int, reply_id: int | None) -> None:
                    for idx, card in enumerate(cards, start=1):
                        await _send_card_with_spoiler(
                            bot,
                            chat_id=target_chat,
                            card=card,
                            header_html=f"🃏 <b>Search Option {idx}</b>",
                            cfg=cfg,
                        )
                    await _send_reply_safe(
                        bot,
                        chat_id=target_chat,
                        text=choice_text,
                        reply_markup=build_search_choice_keyboard(job.search_id, cards),
                        reply_to_message_id=reply_id,
                    )

                sent_to_dm = await _deliver_with_dm_fallback(bot, job, _send_choice)

            if sent_to_dm and job.chat_id != job.user_id:
                try:
                    await _send_reply_safe(
                        bot,
                        chat_id=job.chat_id,
                        text=f"📬 {mention}, your 1-hour <b>{html.escape(role_label)}</b> search finished — check your DM!",
                        reply_to_message_id=job.reply_to_message_id,
                    )
                except TelegramError:
                    pass
            delivered += 1
        except (TelegramError, CollectionError, SearchStorageError) as exc:
            logger.exception(
                "Error delivering search result %s (user=%s): %s",
                job.search_id,
                job.user_id,
                exc,
            )

    return delivered


async def search_choice_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle `srch:<search_id>:<0|1>` inline selection from 2-card `/search` results."""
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

    parts = query.data.split(":", 2)
    if len(parts) != 3 or not parts[2].isdigit():
        await query.answer("Invalid selection.", show_alert=True)
        return
    _, search_id, idx_str = parts
    chosen_idx = int(idx_str)

    search_manager = get_search_manager(context)
    collection_manager = get_collection_manager(context)

    try:
        outcome = await search_manager.choose_card(search_id, clicker.id, chosen_idx)
    except SearchStorageError as exc:
        logger.error("Failed claiming search choice %s: %s", search_id, exc)
        await query.answer("Unable to process your choice right now.", show_alert=True)
        return

    if outcome.status in {"not_found", "invalid"}:
        await query.answer("This search result is no longer available.", show_alert=True)
        return
    if outcome.status == "not_owner":
        await query.answer(
            "🔒 Only the user who started this search can pick a card!",
            show_alert=True,
        )
        return
    if outcome.status == "already_claimed":
        await query.answer("You already selected a card from this search!", show_alert=True)
        return

    assert outcome.chosen_card is not None and outcome.search is not None
    card = outcome.chosen_card
    player_name = str(card.player_record.get("name", "Player")).strip()
    fmt_label = FORMAT_LABELS.get(card.format, card.format.upper())

    try:
        grant = await collection_manager.grant_card(
            clicker.id,
            player_name,
            card.format,
            username=clicker.username,
            source="search_choice",
        )
    except CollectionError as exc:
        logger.error("Failed saving chosen search card: %s", exc)
        await query.answer("Database error while saving card.", show_alert=True)
        return

    other_idx = 1 - chosen_idx
    other_note = ""
    if 0 <= other_idx < len(outcome.search.offered_cards):
        other_card = MatchedCard.from_dict(outcome.search.offered_cards[other_idx])
        other_name = html.escape(str(other_card.player_record.get("name", "")).strip())
        other_fmt = html.escape(
            FORMAT_LABELS.get(other_card.format, other_card.format.upper())
        )
        other_note = f"\n<i>{other_name} ({other_fmt}) was released.</i>"

    role_label = SEARCH_ROLE_LABELS.get(
        outcome.search.role_filter, outcome.search.role_filter.title()
    )
    copies = f" (×{grant.count})" if grant.count > 1 else ""
    confirm_text = (
        f"🎉 {_user_mention_html(clicker)} claimed <b>{html.escape(player_name)}</b> "
        f"(<b>{html.escape(fmt_label)}</b>){copies} from the "
        f"<b>{html.escape(role_label)}</b> search!{other_note}\n"
        f"View with <code>/flex {html.escape(player_name)}</code> or <code>/mycards</code>."
    )
    try:
        await query.edit_message_text(confirm_text, parse_mode=ParseMode.HTML)
    except BadRequest:
        pass
    await query.answer(f"Claimed {player_name} ({fmt_label})!")


async def search_duel_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    rng: random.Random | None = None,
) -> None:
    """Handle `sduel:<search_id>:<round_idx>:<shot_idx>` turns inside a single edited message."""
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

    parts = query.data.split(":", 3)
    if len(parts) != 4 or not parts[2].isdigit() or not parts[3].isdigit():
        await query.answer("Invalid duel move.", show_alert=True)
        return

    _, search_id, r_str, s_str = parts
    round_idx = int(r_str)
    shot_idx = int(s_str)

    cfg = get_settings(context)
    search_manager = get_search_manager(context)
    collection_manager = get_collection_manager(context)

    try:
        outcome = await search_manager.play_duel_ball(
            search_id, clicker.id, round_idx, shot_idx, rng=rng
        )
    except SearchStorageError as exc:
        logger.error("Failed advancing search duel %s: %s", search_id, exc)
        await query.answer("Unable to process duel ball right now.", show_alert=True)
        return

    if outcome.status in {"not_found", "invalid"}:
        await query.answer("This duel is no longer available.", show_alert=True)
        return
    if outcome.status == "not_owner":
        await query.answer(
            "🔒 Only the user who started this search can play the duel!",
            show_alert=True,
        )
        return
    if outcome.status == "already_finished":
        await query.answer("This duel has already finished!", show_alert=True)
        return
    if outcome.status == "stale_round":
        await query.answer("This ball was already played!", show_alert=True)
        return

    assert outcome.search is not None and outcome.duel_state is not None and outcome.card is not None
    card = outcome.card
    p_name = str(card.player_record.get("name", "Player")).strip()

    copies_count: int | None = None
    if outcome.signed:
        try:
            grant = await collection_manager.grant_card(
                clicker.id,
                p_name,
                card.format,
                username=clicker.username,
                source="search_duel",
            )
            copies_count = grant.count
        except CollectionError as exc:
            logger.error("Failed saving duel card '%s': %s", p_name, exc)
            await query.answer("Database error while signing card.", show_alert=True)
            return

    rendered = _render_duel_text(
        _user_mention_html(clicker),
        card,
        outcome.duel_state,
        role_filter=outcome.search.role_filter,
        cfg=cfg,
        copies_count=copies_count,
    )
    next_round = int(outcome.duel_state.get("round", 3))
    next_markup = (
        build_search_duel_keyboard(search_id, next_round)
        if outcome.status == "in_progress"
        else None
    )

    has_photo = bool(getattr(query.message, "photo", None)) if query.message else False
    try:
        if has_photo:
            await query.edit_message_caption(
                caption=rendered,
                parse_mode=ParseMode.HTML,
                reply_markup=next_markup,
            )
        else:
            await query.edit_message_text(
                text=rendered,
                parse_mode=ParseMode.HTML,
                reply_markup=next_markup,
            )
    except BadRequest as exc:
        if "message is not modified" not in str(exc).casefold():
            logger.warning("Failed editing duel message: %s", exc)

    last_ball = outcome.last_ball or {}
    if outcome.status == "in_progress":
        ball_toast = (
            f"Ball {last_ball.get('ball')}: ✅ Won! ({last_ball.get('delivery')})"
            if last_ball.get("won")
            else f"Ball {last_ball.get('ball')}: ❌ Bowled by {last_ball.get('delivery')}!"
        )
        await query.answer(ball_toast)
    elif outcome.signed:
        await query.answer(f"🎉 Signed {p_name}!")
    else:
        await query.answer("Duel ended — no card signed.")
