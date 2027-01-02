"""Telegram command and callback handlers with shared runtime helpers."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager
from typing import AsyncIterator

from telegram import CallbackQuery
from telegram.ext import ContextTypes

from config import Settings, settings
from services.admin_manager import AdminManager
from services.auction_manager import AuctionManager
from services.clubhouse_manager import ClubhouseManager
from services.collection_manager import CollectionManager
from services.currency_manager import CurrencyManager
from services.database import PostgresDatabase
from services.dataset_manager import DatasetManager
from services.github_upload import GitHubUploader
from services.league_manager import LeagueManager
from services.market_manager import MarketManager
from services.pvp_draft_manager import DraftManager, PvPManager
from services.search_manager import SearchManager
from services.spawn_manager import SpawnManager
from services.user_store import UserStateStore


class CallbackDeduplicator:
    """Prevents duplicate callback query processing and rapid double-tap races."""

    def __init__(self, max_entries: int = 5000) -> None:
        self._max_entries = max_entries
        self._seen_query_ids: OrderedDict[str, None] = OrderedDict()
        self._processed_actions: OrderedDict[tuple[int, int, str], None] = OrderedDict()
        self._message_locks: OrderedDict[tuple[int, int], asyncio.Lock] = OrderedDict()
        self._guard_lock = asyncio.Lock()

    async def register_query_id(self, query_id: str) -> bool:
        """Return True if `query_id` is new; False if it was already seen."""
        async with self._guard_lock:
            if query_id in self._seen_query_ids:
                return False
            self._seen_query_ids[query_id] = None
            while len(self._seen_query_ids) > self._max_entries:
                self._seen_query_ids.popitem(last=False)
            return True

    async def _get_message_lock(self, chat_id: int, message_id: int) -> asyncio.Lock:
        key = (chat_id, message_id)
        async with self._guard_lock:
            lock = self._message_locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._message_locks[key] = lock
            else:
                self._message_locks.move_to_end(key)
            while len(self._message_locks) > self._max_entries:
                oldest_key, oldest_lock = next(iter(self._message_locks.items()))
                if oldest_lock.locked():
                    break
                self._message_locks.pop(oldest_key)
            return lock

    @asynccontextmanager
    async def lock_message(self, chat_id: int, message_id: int) -> AsyncIterator[None]:
        """Serialize callback handling for a specific Telegram message."""
        lock = await self._get_message_lock(chat_id, message_id)
        async with lock:
            yield

    async def is_action_processed(
        self, chat_id: int, message_id: int, data: str
    ) -> bool:
        """Check whether `(chat_id, message_id, data)` was already handled."""
        async with self._guard_lock:
            return (chat_id, message_id, data) in self._processed_actions

    async def mark_action_processed(
        self, chat_id: int, message_id: int, data: str
    ) -> None:
        """Record `(chat_id, message_id, data)` as completed."""
        key = (chat_id, message_id, data)
        async with self._guard_lock:
            self._processed_actions[key] = None
            self._processed_actions.move_to_end(key)
            while len(self._processed_actions) > self._max_entries:
                self._processed_actions.popitem(last=False)


def button_already_marked(query: CallbackQuery) -> bool:
    """Inspect inline keyboard on the message to see if the pressed button already shows `✓ `."""
    message = query.message
    data = query.data
    if not message or not data or not getattr(message, "reply_markup", None):
        return False
    for row in message.reply_markup.inline_keyboard:
        for button in row:
            if button.callback_data == data and button.text.startswith("✓ "):
                return True
    return False


def get_settings(context: ContextTypes.DEFAULT_TYPE) -> Settings:
    """Retrieve `Settings` from bot_data or fall back to module defaults."""
    cfg = context.bot_data.get("settings")
    if cfg is not None:
        return cfg
    return settings


def get_database(context: ContextTypes.DEFAULT_TYPE) -> PostgresDatabase | None:
    """Retrieve shared `PostgresDatabase` from bot_data or lazily create when DATABASE_URL is set."""
    db = context.bot_data.get("database")
    if db is not None:
        return db
    cfg = get_settings(context)
    if cfg.database_url:
        db = PostgresDatabase(cfg.database_url)
        db.ensure_schema()
        context.bot_data["database"] = db
        return db
    return None


def get_dataset_manager(context: ContextTypes.DEFAULT_TYPE) -> DatasetManager:
    """Retrieve shared `DatasetManager` from bot_data or lazily initialize one."""
    manager = context.bot_data.get("dataset_manager")
    if manager is None:
        cfg = get_settings(context)
        db = get_database(context)
        manager = DatasetManager(datasets_dir=cfg.datasets_dir, db=db)
        manager.ensure_datasets_exist()
        context.bot_data["dataset_manager"] = manager
    return manager


def get_github_uploader(context: ContextTypes.DEFAULT_TYPE) -> GitHubUploader:
    """Retrieve shared `GitHubUploader` from bot_data or lazily initialize one."""
    uploader = context.bot_data.get("github_uploader")
    if uploader is None:
        cfg = get_settings(context)
        uploader = GitHubUploader(app_settings=cfg)
        context.bot_data["github_uploader"] = uploader
    return uploader


def get_callback_dedup(context: ContextTypes.DEFAULT_TYPE) -> CallbackDeduplicator:
    """Retrieve shared `CallbackDeduplicator` from bot_data."""
    dedup = context.bot_data.get("callback_dedup")
    if dedup is None:
        dedup = CallbackDeduplicator()
        context.bot_data["callback_dedup"] = dedup
    return dedup


def get_admin_manager(context: ContextTypes.DEFAULT_TYPE) -> AdminManager:
    """Retrieve shared `AdminManager` from bot_data or lazily initialize one."""
    manager = context.bot_data.get("admin_manager")
    if manager is None:
        cfg = get_settings(context)
        db = get_database(context)
        manager = AdminManager(owner_id=cfg.owner_id, admins_file=cfg.admins_file, db=db)
        manager.ensure_initialized()
        context.bot_data["admin_manager"] = manager
    return manager


def get_collection_manager(context: ContextTypes.DEFAULT_TYPE) -> CollectionManager:
    """Retrieve shared `CollectionManager` from bot_data or lazily initialize one."""
    manager = context.bot_data.get("collection_manager")
    if manager is None:
        cfg = get_settings(context)
        db = get_database(context)
        store = context.bot_data.get("user_store")
        manager = CollectionManager(cards_file=cfg.user_cards_file, db=db, user_store=store)
        manager.ensure_initialized()
        context.bot_data["collection_manager"] = manager
    return manager


def get_spawn_manager(context: ContextTypes.DEFAULT_TYPE) -> SpawnManager:
    """Retrieve shared `SpawnManager` from bot_data or lazily initialize one."""
    manager = context.bot_data.get("spawn_manager")
    if manager is None:
        cfg = get_settings(context)
        db = get_database(context)
        manager = SpawnManager(
            user_threshold=cfg.user_spawn_threshold,
            gc_threshold=cfg.gc_spawn_threshold,
            options_count=cfg.spawn_options_count,
            spawn_timeout_seconds=cfg.spawn_timeout_seconds,
            db=db,
        )
        context.bot_data["spawn_manager"] = manager
    return manager


def get_search_manager(context: ContextTypes.DEFAULT_TYPE) -> SearchManager:
    """Retrieve shared `SearchManager` from bot_data or lazily initialize one."""
    manager = context.bot_data.get("search_manager")
    if manager is None:
        cfg = get_settings(context)
        db = get_database(context)
        manager = SearchManager(
            duration_seconds=cfg.search_duration_seconds,
            db=db,
        )
        manager.ensure_initialized()
        context.bot_data["search_manager"] = manager
    return manager


def get_currency_manager(context: ContextTypes.DEFAULT_TYPE) -> CurrencyManager:
    """Retrieve shared `CurrencyManager` from bot_data or lazily initialize one."""
    manager = context.bot_data.get("currency_manager")
    if manager is None:
        cfg = get_settings(context)
        db = get_database(context)
        store = context.bot_data.get("user_store")
        manager = CurrencyManager(balances_file=cfg.user_balances_file, db=db, user_store=store)
        manager.ensure_initialized()
        context.bot_data["currency_manager"] = manager
    return manager


def get_market_manager(context: ContextTypes.DEFAULT_TYPE) -> MarketManager:
    """Retrieve shared `MarketManager` from bot_data or lazily initialize one."""
    manager = context.bot_data.get("market_manager")
    if manager is None:
        cfg = get_settings(context)
        db = get_database(context)
        manager = MarketManager(market_file=cfg.market_file, db=db)
        manager.ensure_initialized()
        context.bot_data["market_manager"] = manager
    return manager


def get_auction_manager(context: ContextTypes.DEFAULT_TYPE) -> AuctionManager:
    """Retrieve shared `AuctionManager` from bot_data or lazily initialize one."""
    manager = context.bot_data.get("auction_manager")
    if manager is None:
        cfg = get_settings(context)
        db = get_database(context)
        manager = AuctionManager(auctions_file=cfg.auctions_file, db=db)
        manager.ensure_initialized()
        context.bot_data["auction_manager"] = manager
    return manager


def get_clubhouse_manager(context: ContextTypes.DEFAULT_TYPE) -> ClubhouseManager:
    """Retrieve shared `ClubhouseManager` from bot_data or lazily initialize one."""
    manager = context.bot_data.get("clubhouse_manager")
    if manager is None:
        cfg = get_settings(context)
        db = get_database(context)
        store = context.bot_data.get("user_store")
        manager = ClubhouseManager(
            clubhouse_file=cfg.user_clubhouse_file,
            profiles_file=cfg.user_profiles_file,
            db=db,
            user_store=store,
        )
        manager.ensure_initialized()
        context.bot_data["clubhouse_manager"] = manager
    return manager


def get_league_manager(context: ContextTypes.DEFAULT_TYPE) -> LeagueManager:
    """Retrieve shared `LeagueManager` from bot_data or lazily initialize one."""
    manager = context.bot_data.get("league_manager")
    if manager is None:
        cfg = get_settings(context)
        db = get_database(context)
        manager = LeagueManager(leagues_file=cfg.leagues_file, db=db)
        manager.ensure_initialized()
        context.bot_data["league_manager"] = manager
    return manager


def get_pvp_manager(context: ContextTypes.DEFAULT_TYPE) -> PvPManager:
    """Retrieve shared `PvPManager` from bot_data or lazily initialize one."""
    manager = context.bot_data.get("pvp_manager")
    if manager is None:
        cfg = get_settings(context)
        db = get_database(context)
        manager = PvPManager(pvp_file=cfg.pvp_matches_file, db=db)
        manager.ensure_initialized()
        context.bot_data["pvp_manager"] = manager
    return manager


def get_draft_manager(context: ContextTypes.DEFAULT_TYPE) -> DraftManager:
    """Retrieve shared `DraftManager` from bot_data or lazily initialize one."""
    manager = context.bot_data.get("draft_manager")
    if manager is None:
        cfg = get_settings(context)
        db = get_database(context)
        manager = DraftManager(drafts_file=cfg.draft_sessions_file, db=db)
        manager.ensure_initialized()
        context.bot_data["draft_manager"] = manager
    return manager
