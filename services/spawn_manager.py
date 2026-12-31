"""Group-only card spawn counters, active drops, and atomic claiming (PostgreSQL or memory)."""

from __future__ import annotations

import asyncio
import random
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

import psycopg
from psycopg.types.json import Jsonb

from config import SUPPORTED_FORMATS
from utils.validators import canonical_name_key, normalize_name

if TYPE_CHECKING:
    from services.database import PostgresDatabase

SpawnMode = Literal["options", "win"]


@dataclass
class ActiveSpawn:
    """Represents a live spawned card drop in a Telegram group chat."""

    spawn_id: str
    chat_id: int
    player_name: str
    format: str
    player_record: dict[str, Any]
    mode: SpawnMode
    allowed_user_id: int | None
    allowed_user_mention: str | None = None
    options: list[str] = field(default_factory=list)
    correct_index: int | None = None
    created_at: float = field(default_factory=time.monotonic)
    expires_at: float = 0.0
    claimed: bool = False
    claimed_by: int | None = None
    wrong_guessers: set[int] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def is_expired(self, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        return self.expires_at > 0 and current >= self.expires_at


@dataclass(frozen=True)
class SpawnTrigger:
    """Describes a spawn trigger fired by a group message."""

    kind: Literal["personal", "gc"]
    allowed_user_id: int | None


@dataclass(frozen=True)
class ClaimOutcome:
    """Outcome of an option-button or `/win` claim attempt."""

    status: str  # "claimed", "expired", "not_owner", "already_claimed", "already_missed", "wrong", "no_active", "wrong_mode"
    spawn: ActiveSpawn | None = None


class SpawnManager:
    """Tracks per-user (30) and per-group (100) counters and live group card drops."""

    def __init__(
        self,
        *,
        user_threshold: int = 30,
        gc_threshold: int = 100,
        options_count: int = 4,
        spawn_timeout_seconds: int = 300,
        db: PostgresDatabase | None = None,
    ) -> None:
        self.db = db
        self.user_threshold = max(1, user_threshold)
        self.gc_threshold = max(1, gc_threshold)
        self.options_count = max(2, options_count)
        self.spawn_timeout_seconds = max(30, spawn_timeout_seconds)

        self._user_counts: dict[tuple[int, int], int] = {}
        self._gc_counts: dict[int, int] = {}
        self._active_spawns: dict[int, dict[str, ActiveSpawn]] = {}
        self._counter_lock = asyncio.Lock()

    def _pg_record_group_message(self, chat_id: int, user_id: int) -> list[SpawnTrigger]:
        assert self.db is not None
        triggers: list[SpawnTrigger] = []
        initial_user = 0 if self.user_threshold <= 1 else 1
        initial_gc = 0 if self.gc_threshold <= 1 else 1

        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO spawn_user_counters (chat_id, user_id, msg_count)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (chat_id, user_id) DO UPDATE SET
                        msg_count = CASE
                            WHEN spawn_user_counters.msg_count + 1 >= %s THEN 0
                            ELSE spawn_user_counters.msg_count + 1
                        END
                    RETURNING msg_count
                    """,
                    (chat_id, user_id, initial_user, self.user_threshold),
                )
                u_val = int(cur.fetchone()[0])
                if u_val == 0:
                    triggers.append(SpawnTrigger(kind="personal", allowed_user_id=user_id))

                cur.execute(
                    """
                    INSERT INTO spawn_group_counters (chat_id, msg_count)
                    VALUES (%s, %s)
                    ON CONFLICT (chat_id) DO UPDATE SET
                        msg_count = CASE
                            WHEN spawn_group_counters.msg_count + 1 >= %s THEN 0
                            ELSE spawn_group_counters.msg_count + 1
                        END
                    RETURNING msg_count
                    """,
                    (chat_id, initial_gc, self.gc_threshold),
                )
                g_val = int(cur.fetchone()[0])
                if g_val == 0:
                    triggers.append(SpawnTrigger(kind="gc", allowed_user_id=None))
            conn.commit()
        return triggers

    async def record_group_message(self, chat_id: int, user_id: int) -> list[SpawnTrigger]:
        """Increment user & group message counters and return any triggered spawns."""
        if self.db is not None:
            return await asyncio.to_thread(self._pg_record_group_message, chat_id, user_id)

        triggers: list[SpawnTrigger] = []
        async with self._counter_lock:
            u_key = (chat_id, user_id)
            u_next = self._user_counts.get(u_key, 0) + 1
            if u_next >= self.user_threshold:
                self._user_counts[u_key] = 0
                triggers.append(SpawnTrigger(kind="personal", allowed_user_id=user_id))
            else:
                self._user_counts[u_key] = u_next

            gc_next = self._gc_counts.get(chat_id, 0) + 1
            if gc_next >= self.gc_threshold:
                self._gc_counts[chat_id] = 0
                triggers.append(SpawnTrigger(kind="gc", allowed_user_id=None))
            else:
                self._gc_counts[chat_id] = gc_next

        return triggers

    def get_counts(self, chat_id: int, user_id: int) -> tuple[int, int]:
        """Return `(user_count, gc_count)` for inspection/testing."""
        if self.db is not None:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT msg_count FROM spawn_user_counters WHERE chat_id = %s AND user_id = %s",
                        (chat_id, user_id),
                    )
                    u_row = cur.fetchone()
                    cur.execute(
                        "SELECT msg_count FROM spawn_group_counters WHERE chat_id = %s",
                        (chat_id,),
                    )
                    g_row = cur.fetchone()
                    return (int(u_row[0]) if u_row else 0, int(g_row[0]) if g_row else 0)
        return (
            self._user_counts.get((chat_id, user_id), 0),
            self._gc_counts.get(chat_id, 0),
        )

    def _pg_save_spawn(self, spawn: ActiveSpawn) -> None:
        assert self.db is not None
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    DELETE FROM active_spawns
                    WHERE chat_id = %s AND (expires_at <= NOW() OR (claimed = TRUE AND created_at < NOW() - INTERVAL '10 minutes'))
                    """,
                    (spawn.chat_id,),
                )
                cur.execute(
                    """
                    INSERT INTO active_spawns (
                        spawn_id, chat_id, player_name, format, player_record,
                        mode, allowed_user_id, allowed_user_mention, options,
                        correct_index, wrong_guessers, claimed, claimed_by,
                        created_at, expires_at
                    )
                    VALUES (
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, '[]'::jsonb, FALSE, NULL,
                        NOW(), NOW() + (%s * INTERVAL '1 second')
                    )
                    """,
                    (
                        spawn.spawn_id,
                        spawn.chat_id,
                        spawn.player_name,
                        spawn.format,
                        Jsonb(spawn.player_record),
                        spawn.mode,
                        spawn.allowed_user_id,
                        spawn.allowed_user_mention,
                        Jsonb(spawn.options),
                        spawn.correct_index,
                        self.spawn_timeout_seconds,
                    ),
                )
            conn.commit()

    def create_spawn(
        self,
        *,
        chat_id: int,
        datasets: dict[str, list[dict[str, Any]]],
        allowed_user_id: int | None,
        allowed_user_mention: str | None = None,
        mode: SpawnMode | None = None,
        rng: random.Random | None = None,
    ) -> ActiveSpawn | None:
        """Pick a random registered card and register an active drop for `chat_id`."""
        generator = rng or random
        pool: list[tuple[str, dict[str, Any]]] = []
        unique_names_by_key: dict[str, str] = {}

        for fmt in SUPPORTED_FORMATS:
            for player in datasets.get(fmt, []):
                raw_name = str(player.get("name", "")).strip()
                if not raw_name:
                    continue
                clean_name = normalize_name(raw_name)
                unique_names_by_key.setdefault(canonical_name_key(clean_name), clean_name)
                pool.append((fmt, player))

        if not pool:
            return None

        chosen_fmt, chosen_player = generator.choice(pool)
        chosen_name = normalize_name(str(chosen_player["name"]))
        chosen_key = canonical_name_key(chosen_name)
        chosen_mode: SpawnMode = mode or generator.choice(("options", "win"))

        options: list[str] = []
        correct_index: int | None = None
        if chosen_mode == "options":
            distractors = [
                name
                for key, name in unique_names_by_key.items()
                if key != chosen_key
            ]
            sample_k = min(max(0, self.options_count - 1), len(distractors))
            picked_distractors = generator.sample(distractors, sample_k) if sample_k else []
            options = [chosen_name, *picked_distractors]
            generator.shuffle(options)
            correct_index = options.index(chosen_name)

        now = time.monotonic()
        spawn_id = uuid.uuid4().hex[:10]
        spawn = ActiveSpawn(
            spawn_id=spawn_id,
            chat_id=chat_id,
            player_name=chosen_name,
            format=chosen_fmt,
            player_record=chosen_player,
            mode=chosen_mode,
            allowed_user_id=allowed_user_id,
            allowed_user_mention=allowed_user_mention,
            options=options,
            correct_index=correct_index,
            created_at=now,
            expires_at=now + self.spawn_timeout_seconds,
        )

        if self.db is not None:
            self._pg_save_spawn(spawn)
            return spawn

        self._prune_expired(chat_id, now)
        self._active_spawns.setdefault(chat_id, {})[spawn_id] = spawn
        return spawn

    @staticmethod
    def _row_to_spawn(row: tuple[Any, ...]) -> ActiveSpawn:
        (
            spawn_id,
            chat_id,
            player_name,
            fmt,
            player_record,
            mode,
            allowed_user_id,
            allowed_user_mention,
            options,
            correct_index,
            wrong_guessers,
            claimed,
            claimed_by,
        ) = row
        return ActiveSpawn(
            spawn_id=str(spawn_id),
            chat_id=int(chat_id),
            player_name=str(player_name),
            format=str(fmt),
            player_record=dict(player_record),
            mode=mode,
            allowed_user_id=int(allowed_user_id) if allowed_user_id is not None else None,
            allowed_user_mention=allowed_user_mention,
            options=list(options or []),
            correct_index=int(correct_index) if correct_index is not None else None,
            wrong_guessers={int(uid) for uid in (wrong_guessers or [])},
            claimed=bool(claimed),
            claimed_by=int(claimed_by) if claimed_by is not None else None,
            expires_at=0.0,
        )

    def _pg_get_spawn(self, chat_id: int, spawn_id: str) -> ActiveSpawn | None:
        assert self.db is not None
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT spawn_id, chat_id, player_name, format, player_record,
                           mode, allowed_user_id, allowed_user_mention, options,
                           correct_index, wrong_guessers, claimed, claimed_by
                    FROM active_spawns
                    WHERE chat_id = %s AND spawn_id = %s AND expires_at > NOW()
                    LIMIT 1
                    """,
                    (chat_id, spawn_id),
                )
                row = cur.fetchone()
                return self._row_to_spawn(row) if row else None

    def _pg_get_active_spawns(self, chat_id: int) -> list[ActiveSpawn]:
        assert self.db is not None
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT spawn_id, chat_id, player_name, format, player_record,
                           mode, allowed_user_id, allowed_user_mention, options,
                           correct_index, wrong_guessers, claimed, claimed_by
                    FROM active_spawns
                    WHERE chat_id = %s AND claimed = FALSE AND expires_at > NOW()
                    ORDER BY created_at DESC
                    """,
                    (chat_id,),
                )
                return [self._row_to_spawn(row) for row in cur.fetchall()]

    def get_spawn(self, chat_id: int, spawn_id: str) -> ActiveSpawn | None:
        """Retrieve an active spawn in `chat_id` if present and not expired."""
        if self.db is not None:
            return self._pg_get_spawn(chat_id, spawn_id)
        now = time.monotonic()
        self._prune_expired(chat_id, now)
        return self._active_spawns.get(chat_id, {}).get(spawn_id)

    def get_active_spawns(self, chat_id: int) -> list[ActiveSpawn]:
        """Return all active, unclaimed, unexpired spawns in `chat_id` (newest first)."""
        if self.db is not None:
            return self._pg_get_active_spawns(chat_id)
        now = time.monotonic()
        self._prune_expired(chat_id, now)
        spawns = [
            s
            for s in self._active_spawns.get(chat_id, {}).values()
            if not s.claimed and not s.is_expired(now)
        ]
        spawns.sort(key=lambda s: s.created_at, reverse=True)
        return spawns

    def _pg_try_claim_option(
        self, chat_id: int, spawn_id: str, clicker_id: int, chosen_idx: int
    ) -> ClaimOutcome:
        assert self.db is not None
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT spawn_id, chat_id, player_name, format, player_record,
                           mode, allowed_user_id, allowed_user_mention, options,
                           correct_index, wrong_guessers, claimed, claimed_by
                    FROM active_spawns
                    WHERE chat_id = %s AND spawn_id = %s AND expires_at > NOW()
                    FOR UPDATE
                    """,
                    (chat_id, spawn_id),
                )
                row = cur.fetchone()
                if not row:
                    return ClaimOutcome(status="expired")

                spawn = self._row_to_spawn(row)
                if spawn.allowed_user_id is not None and clicker_id != spawn.allowed_user_id:
                    return ClaimOutcome(status="not_owner", spawn=spawn)
                if spawn.claimed:
                    return ClaimOutcome(status="already_claimed", spawn=spawn)
                if spawn.allowed_user_id is None and clicker_id in spawn.wrong_guessers:
                    return ClaimOutcome(status="already_missed", spawn=spawn)

                if chosen_idx != spawn.correct_index:
                    if spawn.allowed_user_id is None:
                        updated_wrong = sorted(spawn.wrong_guessers | {clicker_id})
                        cur.execute(
                            "UPDATE active_spawns SET wrong_guessers = %s WHERE spawn_id = %s",
                            (Jsonb(updated_wrong), spawn_id),
                        )
                        conn.commit()
                    return ClaimOutcome(status="wrong", spawn=spawn)

                cur.execute(
                    "UPDATE active_spawns SET claimed = TRUE, claimed_by = %s WHERE spawn_id = %s",
                    (clicker_id, spawn_id),
                )
                conn.commit()
                spawn.claimed = True
                spawn.claimed_by = clicker_id
                return ClaimOutcome(status="claimed", spawn=spawn)

    async def try_claim_option(
        self, chat_id: int, spawn_id: str, clicker_id: int, chosen_idx: int
    ) -> ClaimOutcome:
        """Atomically verify and claim an inline-options group drop."""
        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_try_claim_option, chat_id, spawn_id, clicker_id, chosen_idx
            )

        spawn = self.get_spawn(chat_id, spawn_id)
        if spawn is None or spawn.is_expired():
            return ClaimOutcome(status="expired")
        if spawn.allowed_user_id is not None and clicker_id != spawn.allowed_user_id:
            return ClaimOutcome(status="not_owner", spawn=spawn)

        async with spawn.lock:
            if spawn.claimed:
                return ClaimOutcome(status="already_claimed", spawn=spawn)
            if spawn.allowed_user_id is None and clicker_id in spawn.wrong_guessers:
                return ClaimOutcome(status="already_missed", spawn=spawn)
            if chosen_idx != spawn.correct_index:
                if spawn.allowed_user_id is None:
                    spawn.wrong_guessers.add(clicker_id)
                return ClaimOutcome(status="wrong", spawn=spawn)
            spawn.claimed = True
            spawn.claimed_by = clicker_id
            return ClaimOutcome(status="claimed", spawn=spawn)

    def _pg_try_claim_win(self, chat_id: int, user_id: int, guess: str) -> ClaimOutcome:
        assert self.db is not None
        guess_key = canonical_name_key(guess)
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT spawn_id, chat_id, player_name, format, player_record,
                           mode, allowed_user_id, allowed_user_mention, options,
                           correct_index, wrong_guessers, claimed, claimed_by
                    FROM active_spawns
                    WHERE chat_id = %s AND claimed = FALSE AND expires_at > NOW()
                    ORDER BY created_at DESC
                    FOR UPDATE
                    """,
                    (chat_id,),
                )
                rows = cur.fetchall()
                if not rows:
                    return ClaimOutcome(status="no_active")

                spawns = [self._row_to_spawn(r) for r in rows]
                eligible_win = [
                    s
                    for s in spawns
                    if s.mode == "win"
                    and (s.allowed_user_id is None or s.allowed_user_id == user_id)
                ]
                if not eligible_win:
                    if any(
                        s.mode == "win"
                        and s.allowed_user_id is not None
                        and s.allowed_user_id != user_id
                        for s in spawns
                    ):
                        return ClaimOutcome(status="not_owner")
                    return ClaimOutcome(status="wrong_mode")

                eligible_win.sort(key=lambda s: 0 if s.allowed_user_id == user_id else 1)
                for spawn in eligible_win:
                    if canonical_name_key(spawn.player_name) != guess_key:
                        continue
                    cur.execute(
                        "UPDATE active_spawns SET claimed = TRUE, claimed_by = %s WHERE spawn_id = %s",
                        (user_id, spawn.spawn_id),
                    )
                    conn.commit()
                    spawn.claimed = True
                    spawn.claimed_by = user_id
                    return ClaimOutcome(status="claimed", spawn=spawn)
                return ClaimOutcome(status="wrong")

    async def try_claim_win(self, chat_id: int, user_id: int, guess: str) -> ClaimOutcome:
        """Atomically verify and claim a `/win` drop matching `guess`."""
        if self.db is not None:
            return await asyncio.to_thread(self._pg_try_claim_win, chat_id, user_id, guess)

        active = self.get_active_spawns(chat_id)
        if not active:
            return ClaimOutcome(status="no_active")

        eligible_win = [
            s
            for s in active
            if s.mode == "win" and (s.allowed_user_id is None or s.allowed_user_id == user_id)
        ]
        if not eligible_win:
            if any(
                s.mode == "win"
                and s.allowed_user_id is not None
                and s.allowed_user_id != user_id
                for s in active
            ):
                return ClaimOutcome(status="not_owner")
            return ClaimOutcome(status="wrong_mode")

        eligible_win.sort(key=lambda s: (0 if s.allowed_user_id == user_id else 1, -s.created_at))
        guess_key = canonical_name_key(guess)
        for spawn in eligible_win:
            if canonical_name_key(spawn.player_name) != guess_key:
                continue
            async with spawn.lock:
                if spawn.claimed:
                    continue
                spawn.claimed = True
                spawn.claimed_by = user_id
                return ClaimOutcome(status="claimed", spawn=spawn)
        return ClaimOutcome(status="wrong")

    def _prune_expired(self, chat_id: int, now: float) -> None:
        group_spawns = self._active_spawns.get(chat_id)
        if not group_spawns:
            return
        stale_ids = [
            sid
            for sid, spawn in group_spawns.items()
            if spawn.is_expired(now) or (spawn.claimed and (now - spawn.created_at) > 60.0)
        ]
        for sid in stale_ids:
            group_spawns.pop(sid, None)
