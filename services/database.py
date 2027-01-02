"""PostgreSQL connection management and schema bootstrap for Aiven / serverless persistence."""

from __future__ import annotations

import logging
import queue
import socket
import threading
import time
from contextlib import contextmanager
from typing import Iterator
from urllib.parse import urlparse

import psycopg

logger = logging.getLogger(__name__)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS players (
    id BIGSERIAL PRIMARY KEY,
    format VARCHAR(16) NOT NULL,
    name VARCHAR(120) NOT NULL,
    name_key VARCHAR(120) NOT NULL,
    image TEXT NOT NULL DEFAULT '',
    home_ground VARCHAR(64) NOT NULL DEFAULT 'Wankhede',
    batting_positions JSONB NOT NULL,
    bowling JSONB NOT NULL,
    wicketkeeping DOUBLE PRECISION NOT NULL DEFAULT 0,
    fielding DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_players_format_name UNIQUE (format, name_key)
);
ALTER TABLE players
    ADD COLUMN IF NOT EXISTS home_ground VARCHAR(64) NOT NULL DEFAULT 'Wankhede';
CREATE INDEX IF NOT EXISTS idx_players_format ON players (format);

CREATE TABLE IF NOT EXISTS bot_admins (
    user_id BIGINT PRIMARY KEY,
    username VARCHAR(128),
    name VARCHAR(255),
    promoted_by BIGINT,
    promoted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS user_cards (
    user_id BIGINT NOT NULL,
    player_name_key VARCHAR(120) NOT NULL,
    player_name VARCHAR(120) NOT NULL,
    format VARCHAR(16) NOT NULL,
    username VARCHAR(128),
    count INTEGER NOT NULL DEFAULT 1,
    acquired_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_acquired_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    source VARCHAR(64) NOT NULL DEFAULT 'spawn',
    PRIMARY KEY (user_id, player_name_key, format)
);
CREATE INDEX IF NOT EXISTS idx_user_cards_user ON user_cards (user_id);

CREATE TABLE IF NOT EXISTS spawn_user_counters (
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    msg_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS spawn_group_counters (
    chat_id BIGINT PRIMARY KEY,
    msg_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS active_spawns (
    spawn_id VARCHAR(32) PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    player_name VARCHAR(120) NOT NULL,
    format VARCHAR(16) NOT NULL,
    player_record JSONB NOT NULL,
    mode VARCHAR(16) NOT NULL,
    allowed_user_id BIGINT,
    allowed_user_mention TEXT,
    options JSONB NOT NULL DEFAULT '[]'::jsonb,
    correct_index INTEGER,
    wrong_guessers JSONB NOT NULL DEFAULT '[]'::jsonb,
    claimed BOOLEAN NOT NULL DEFAULT FALSE,
    claimed_by BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_active_spawns_chat
    ON active_spawns (chat_id, claimed, expires_at);

CREATE TABLE IF NOT EXISTS pending_searches (
    search_id VARCHAR(32) PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    user_mention TEXT,
    username VARCHAR(120),
    role_filter VARCHAR(32) NOT NULL,
    reply_to_message_id BIGINT,
    status VARCHAR(24) NOT NULL DEFAULT 'pending',
    outcome VARCHAR(24),
    offered_cards JSONB NOT NULL DEFAULT '[]'::jsonb,
    duel_state JSONB,
    chosen_index INTEGER,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    complete_at TIMESTAMPTZ NOT NULL,
    completed_at TIMESTAMPTZ
);
ALTER TABLE pending_searches
    ADD COLUMN IF NOT EXISTS duel_state JSONB;
CREATE INDEX IF NOT EXISTS idx_pending_searches_due
    ON pending_searches (status, complete_at);
CREATE INDEX IF NOT EXISTS idx_pending_searches_user
    ON pending_searches (user_id, status);

CREATE TABLE IF NOT EXISTS user_balances (
    user_id BIGINT PRIMARY KEY,
    username VARCHAR(120),
    balance BIGINT NOT NULL DEFAULT 0 CHECK (balance >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS daily_market (
    market_date DATE PRIMARY KEY,
    items JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS market_purchases (
    user_id BIGINT NOT NULL,
    market_date DATE NOT NULL,
    slot_index INTEGER NOT NULL,
    player_name VARCHAR(120) NOT NULL,
    format VARCHAR(16) NOT NULL,
    price BIGINT NOT NULL,
    purchased_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, market_date, slot_index)
);

CREATE TABLE IF NOT EXISTS user_market_overrides (
    user_id BIGINT NOT NULL,
    market_date DATE NOT NULL,
    items JSONB NOT NULL DEFAULT '[]'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, market_date)
);

CREATE TABLE IF NOT EXISTS auction_contracts (
    contract_id VARCHAR(32) PRIMARY KEY,
    week_key DATE NOT NULL,
    slot_number INTEGER NOT NULL,
    title VARCHAR(160) NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    preset_cards JSONB NOT NULL DEFAULT '[]'::jsonb,
    base_price BIGINT NOT NULL DEFAULT 1000,
    max_bid BIGINT NOT NULL DEFAULT 10000,
    current_bid BIGINT NOT NULL DEFAULT 0,
    highest_bidder_id BIGINT,
    highest_bidder_name VARCHAR(120),
    bid_count INTEGER NOT NULL DEFAULT 0,
    status VARCHAR(24) NOT NULL DEFAULT 'active',
    starts_at TIMESTAMPTZ NOT NULL,
    ends_at TIMESTAMPTZ NOT NULL,
    created_by BIGINT,
    is_auto BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (week_key, slot_number)
);
CREATE INDEX IF NOT EXISTS idx_auction_contracts_week
    ON auction_contracts (week_key, status, slot_number);

CREATE TABLE IF NOT EXISTS auction_bids (
    id BIGSERIAL PRIMARY KEY,
    contract_id VARCHAR(32) NOT NULL,
    week_key DATE NOT NULL,
    bidder_id BIGINT NOT NULL,
    bidder_name VARCHAR(120),
    amount BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_auction_bids_user_week
    ON auction_bids (bidder_id, week_key, contract_id);

CREATE TABLE IF NOT EXISTS user_contracts (
    user_contract_id VARCHAR(32) PRIMARY KEY,
    user_id BIGINT NOT NULL,
    username VARCHAR(120),
    contract_id VARCHAR(32),
    title VARCHAR(160) NOT NULL,
    preset_cards JSONB NOT NULL DEFAULT '[]'::jsonb,
    unpacked BOOLEAN NOT NULL DEFAULT FALSE,
    unpacked_cards JSONB NOT NULL DEFAULT '[]'::jsonb,
    won_bid BIGINT NOT NULL DEFAULT 0,
    source VARCHAR(32) NOT NULL DEFAULT 'auction',
    acquired_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    unpacked_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_user_contracts_user
    ON user_contracts (user_id, unpacked, acquired_at);

CREATE TABLE IF NOT EXISTS user_clubhouse (
    user_id BIGINT NOT NULL,
    sport VARCHAR(32) NOT NULL DEFAULT 'cricket',
    starting_xi JSONB NOT NULL DEFAULT '[]'::jsonb,
    impact_player JSONB,
    substitutes JSONB NOT NULL DEFAULT '[]'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, sport)
);

CREATE TABLE IF NOT EXISTS user_profiles (
    user_id BIGINT PRIMARY KEY,
    username VARCHAR(120),
    clubhouse_name VARCHAR(48),
    home_stadium VARCHAR(48) NOT NULL DEFAULT 'wankhede',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
DROP INDEX IF EXISTS idx_user_profiles_clubhouse_unique;
CREATE UNIQUE INDEX IF NOT EXISTS idx_user_profiles_clubhouse_compact
    ON user_profiles (LOWER(REGEXP_REPLACE(clubhouse_name, E'\\s+', '', 'g')))
    WHERE clubhouse_name IS NOT NULL AND TRIM(clubhouse_name) <> '';

CREATE TABLE IF NOT EXISTS league_lobbies (
    league_id VARCHAR(48) PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    creator_id BIGINT NOT NULL,
    message_id BIGINT,
    status VARCHAR(24) NOT NULL DEFAULT 'open',
    teams JSONB NOT NULL DEFAULT '[]'::jsonb,
    state JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_league_lobbies_chat_status
    ON league_lobbies (chat_id, status, updated_at);

CREATE TABLE IF NOT EXISTS pvp_matches (
    match_id VARCHAR(48) PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    message_id BIGINT,
    phase VARCHAR(32) NOT NULL,
    state JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS draft_sessions (
    draft_id VARCHAR(48) PRIMARY KEY,
    owner_id BIGINT NOT NULL,
    mode VARCHAR(24) NOT NULL DEFAULT 'solo',
    status VARCHAR(24) NOT NULL DEFAULT 'drafting',
    state JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS users (
    user_id BIGINT PRIMARY KEY,
    username VARCHAR(120),
    clubhouse_name VARCHAR(32) UNIQUE,
    counters BIGINT NOT NULL DEFAULT 0,
    cards JSONB NOT NULL DEFAULT '[]'::jsonb,
    clubhouse_squad JSONB NOT NULL DEFAULT '{}'::jsonb,
    stats JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_clubhouse_compact
    ON users (LOWER(REGEXP_REPLACE(clubhouse_name, E'\\s+', '', 'g')))
    WHERE clubhouse_name IS NOT NULL AND TRIM(clubhouse_name) <> '';
"""


class DatabaseError(RuntimeError):
    """Raised when a PostgreSQL operation fails."""


class PostgresDatabase:
    """Thread-safe, thread-free-of-background-workers PostgreSQL connection manager."""

    def __init__(self, database_url: str, *, max_size: int = 12) -> None:
        if not database_url or not database_url.strip():
            raise ValueError("DATABASE_URL must be non-empty.")
        self._database_url = database_url.strip()
        self._idle: queue.LifoQueue[tuple[psycopg.Connection, float]] = queue.LifoQueue(
            maxsize=max(1, max_size)
        )
        self._init_lock = threading.Lock()
        self._schema_ready = False
        self._cached_conn_kwargs: dict[str, object] | None = None

    def _connect_kwargs(self) -> dict[str, object]:
        if self._cached_conn_kwargs is not None:
            return dict(self._cached_conn_kwargs)
        kwargs: dict[str, object] = {"connect_timeout": 30, "gssencmode": "disable"}
        try:
            parsed = urlparse(self._database_url)
            if parsed.hostname:
                infos = socket.getaddrinfo(
                    parsed.hostname, parsed.port or 5432, socket.AF_INET, socket.SOCK_STREAM
                )
                if infos:
                    kwargs["hostaddr"] = infos[0][4][0]
        except OSError:
            pass
        self._cached_conn_kwargs = kwargs
        return dict(kwargs)

    def _borrow_connection(self) -> psycopg.Connection:
        now = time.monotonic()
        while True:
            try:
                conn, last_used = self._idle.get_nowait()
            except queue.Empty:
                return psycopg.connect(self._database_url, **self._connect_kwargs())

            if conn.closed:
                continue
            try:
                if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                    conn.rollback()
                # Skip remote SELECT 1 ping when connection was actively used within 20s.
                if (now - last_used) >= 20.0:
                    conn.execute("SELECT 1")
                    conn.commit()
                return conn
            except psycopg.Error:
                try:
                    conn.close()
                except psycopg.Error:
                    pass

    def _return_connection(self, conn: psycopg.Connection) -> None:
        if conn.closed:
            return
        try:
            if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                conn.rollback()
            self._idle.put_nowait((conn, time.monotonic()))
        except (queue.Full, psycopg.Error):
            try:
                conn.close()
            except psycopg.Error:
                pass

    def ensure_schema(self) -> None:
        """Create required tables and indexes idempotently."""
        if self._schema_ready:
            return
        with self._init_lock:
            if self._schema_ready:
                return
            conn = self._borrow_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute(_SCHEMA_SQL)
                conn.commit()
                self._schema_ready = True
                logger.info("PostgreSQL schema verified/initialized.")
            except psycopg.Error as exc:
                try:
                    conn.close()
                except psycopg.Error:
                    pass
                raise DatabaseError(f"Failed to initialize PostgreSQL schema: {exc}") from exc
            else:
                self._return_connection(conn)

    @contextmanager
    def connection(self) -> Iterator[psycopg.Connection]:
        """Yield a healthy PostgreSQL connection with schema guaranteed."""
        self.ensure_schema()
        conn = self._borrow_connection()
        broken = False
        try:
            yield conn
        except psycopg.OperationalError as exc:
            broken = True
            raise DatabaseError(f"PostgreSQL connection error: {exc}") from exc
        except Exception:
            try:
                if not conn.closed:
                    conn.rollback()
            except psycopg.Error:
                broken = True
            raise
        finally:
            if broken:
                try:
                    conn.close()
                except psycopg.Error:
                    pass
            else:
                self._return_connection(conn)

    def ping(self) -> bool:
        """Verify database reachability."""
        with self.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                row = cur.fetchone()
                return bool(row and row[0] == 1)

    def close(self) -> None:
        """Close all idle pooled connections cleanly."""
        while True:
            try:
                conn, _ = self._idle.get_nowait()
            except queue.Empty:
                break
            try:
                conn.close()
            except psycopg.Error:
                pass
