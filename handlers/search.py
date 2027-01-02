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
from telegram.error import BadRequest, TelegramError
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
from services.database import PostgresDatabase
from services.dataset_manager import DatasetError, DatasetManager
from services.role_detection import analyze_player
from services.search_manager import (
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
        f"⏳ Results will be delivered here in <b>{html.escape(duration_text)}</b>!",
        parse_mode=ParseMode.HTML,
    )


def _resolve_runtime_deps(
    app_or_ctx: Any,
) -> tuple[Settings, DatasetManager, CollectionManager, SearchManager]:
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

    return cfg, dm, cm, sm


async def process_due_searches(
    app_or_ctx: Any,
    *,
    limit: int = 10,
    rng: random.Random | None = None,
) -> int:
    """Process any completed 1-hour `/search` jobs and deliver results via `bot`."""
    cfg, dm, cm, sm = _resolve_runtime_deps(app_or_ctx)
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

        try:
            if resolution.outcome == "not_found" or not resolution.cards:
                await sm.finalize_search(
                    job.search_id,
                    status="not_found",
                    outcome="not_found",
                )
                await _send_reply_safe(
                    bot,
                    chat_id=job.chat_id,
                    text=(
                        f"🔍 <b>Search Complete ({html.escape(role_label)})</b>\n"
                        f"Sorry {mention}, no matching card was found this time!\n"
                        f"Try <code>/search {html.escape(job.role_filter)}</code> again."
                    ),
                    reply_to_message_id=job.reply_to_message_id,
                )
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
                    f"{mention} found <b>{html.escape(p_name)}</b> "
                    f"(<b>{html.escape(fmt_label)}</b>){copies}!"
                )
                await _send_card_with_spoiler(
                    bot,
                    chat_id=job.chat_id,
                    card=card,
                    header_html=header,
                    cfg=cfg,
                    reply_to_message_id=job.reply_to_message_id,
                )
            else:
                cards = resolution.cards[:2]
                await sm.finalize_search(
                    job.search_id,
                    status="awaiting_choice",
                    outcome="choose_two",
                    offered_cards=[c.to_dict() for c in cards],
                    chosen_index=None,
                )
                for idx, card in enumerate(cards, start=1):
                    await _send_card_with_spoiler(
                        bot,
                        chat_id=job.chat_id,
                        card=card,
                        header_html=f"🃏 <b>Search Option {idx}</b>",
                        cfg=cfg,
                    )

                p0 = html.escape(str(cards[0].player_record.get("name", "")).strip())
                f0 = html.escape(FORMAT_LABELS.get(cards[0].format, cards[0].format.upper()))
                p1 = html.escape(str(cards[1].player_record.get("name", "")).strip())
                f1 = html.escape(FORMAT_LABELS.get(cards[1].format, cards[1].format.upper()))

                choice_text = (
                    f"🔍 <b>Search Complete ({html.escape(role_label)}) for {mention}!</b>\n"
                    f"Two matching cards surfaced — choose <b>ONE</b> to keep:\n\n"
                    f"1️⃣ <b>{p0}</b> ({f0})\n"
                    f"2️⃣ <b>{p1}</b> ({f1})"
                )
                await _send_reply_safe(
                    bot,
                    chat_id=job.chat_id,
                    text=choice_text,
                    reply_markup=build_search_choice_keyboard(job.search_id, cards),
                    reply_to_message_id=job.reply_to_message_id,
                )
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
