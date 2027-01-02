"""RAM-first user cache (`user_cache`) and 4-second dirty-only write-behind sync to Aiven `users`."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
from psycopg.types.json import Jsonb

from config import settings
from services.dataset_manager import write_json_atomic
from utils.validators import canonical_name_key, normalize_format, normalize_name

if TYPE_CHECKING:
    from services.database import PostgresDatabase

logger = logging.getLogger(__name__)


def new_card_uid() -> str:
    """Generate a unique 8-character hex card instance ID."""
    return uuid.uuid4().hex[:8]


def _lightweight_card_ref(card: dict[str, Any]) -> dict[str, str]:
    """Strip any heavy fields down strictly to `{uid, name, format}`."""
    uid = str(card.get("uid") or "").strip() or new_card_uid()
    name = normalize_name(str(card.get("name", "")))
    fmt = str(card.get("format", "")).strip().upper()
    return {"uid": uid, "name": name, "format": fmt}


def _clean_squad_refs(raw: Any) -> dict[str, Any]:
    """Normalize lightweight `clubhouse_squad` strictly preserving only `{uid?, name, format}`."""
    if not isinstance(raw, dict):
        return {"playing_xi": [], "impact_player": None, "substitutes": []}
    xi_src = raw.get("playing_xi") if isinstance(raw.get("playing_xi"), list) else raw.get("starting_xi", [])
    subs_src = raw.get("substitutes", [])
    imp_src = raw.get("impact_player")

    def _ref(item: Any) -> dict[str, str] | None:
        if not isinstance(item, dict):
            return None
        name = normalize_name(str(item.get("name", "")))
        if not name:
            return None
        fmt = str(item.get("format", "")).strip().upper()
        if not fmt:
            return None
        ref: dict[str, str] = {"name": name, "format": fmt}
        uid = str(item.get("uid") or "").strip()
        if uid:
            ref["uid"] = uid
        return ref

    xi = [c for c in (_ref(x) for x in (xi_src or [])) if c is not None][:11]
    imp = _ref(imp_src)
    subs = [c for c in (_ref(x) for x in (subs_src or [])) if c is not None][:4]
    return {"playing_xi": xi, "impact_player": imp, "substitutes": subs}


def get_equipped_uids(user_or_squad: dict[str, Any]) -> set[str]:
    """Collect all card instance `uid`s equipped across XI (11), Impact (1), and Subs (4)."""
    if "clubhouse_squad" in user_or_squad and isinstance(user_or_squad["clubhouse_squad"], dict):
        squad = user_or_squad["clubhouse_squad"]
    else:
        squad = user_or_squad
    uids: set[str] = set()
    for item in [*(squad.get("playing_xi") or squad.get("starting_xi") or []), *(squad.get("substitutes") or [])]:
        if isinstance(item, dict) and item.get("uid"):
            uids.add(str(item["uid"]))
    imp = squad.get("impact_player")
    if isinstance(imp, dict) and imp.get("uid"):
        uids.add(str(imp["uid"]))
    return uids


class UserStoreError(RuntimeError):
    """Raised when user state validation, locking, or persistence fails."""


def _read_store_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"users": {}}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise UserStoreError(f"Unable to read user store '{path.name}': {exc}") from exc
    if not raw.strip():
        return {"users": {}}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise UserStoreError(f"Corrupted JSON in '{path.name}': {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("users"), dict):
        return {"users": {}}
    return data


class UserStateStore:
    """Lazy-loading RAM user cache + 4s dirty-only batched write-behind sync to Aiven `users`."""

    def __init__(
        self,
        *,
        store_file: Path | None = None,
        db: PostgresDatabase | None = None,
        sync_interval_seconds: float = 4.0,
        eviction_idle_seconds: float = 1800.0,
    ) -> None:
        self.db = db
        self.store_file = (store_file or settings.user_store_file).resolve()
        self.sync_interval_seconds = max(0.5, float(sync_interval_seconds))
        self.eviction_idle_seconds = max(60.0, float(eviction_idle_seconds))

        self.user_cache: dict[int, dict[str, Any]] = {}
        self.dirty_users: set[int] = set()
        self.last_access: dict[int, float] = {}
        self.is_flushing: bool = False
        self._load_lock = asyncio.Lock()

    def ensure_initialized(self) -> None:
        if self.db is not None:
            self.db.ensure_schema()
            return
        self.store_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.store_file.exists():
            write_json_atomic(self.store_file, {"users": {}})

    @staticmethod
    def _default_user(user_id: int) -> dict[str, Any]:
        return {
            "user_id": int(user_id),
            "username": None,
            "clubhouse_name": None,
            "counters": 0,
            "cards": [],
            "clubhouse_squad": {"playing_xi": [], "impact_player": None, "substitutes": []},
            "stats": {},
        }

    def _sanitize_snapshot(self, user_obj: dict[str, Any]) -> dict[str, Any]:
        """Deep-copy user state keeping strictly lightweight `{uid, name, format}` refs."""
        snap = copy.deepcopy(user_obj)
        raw_cards = snap.get("cards") or []
        cards = [_lightweight_card_ref(c) for c in raw_cards if isinstance(c, dict) and str(c.get("name", "")).strip()]
        squad = _clean_squad_refs(snap.get("clubhouse_squad"))
        return {
            "user_id": int(snap["user_id"]),
            "username": str(snap["username"]).strip() if snap.get("username") else None,
            "clubhouse_name": str(snap["clubhouse_name"]).strip() if snap.get("clubhouse_name") else None,
            "counters": max(0, int(snap.get("counters", 0))),
            "cards": cards,
            "clubhouse_squad": squad,
            "stats": copy.deepcopy(snap.get("stats") or {}),
        }

    def _pg_fetch_or_migrate_user(self, user_id: int) -> dict[str, Any]:
        assert self.db is not None
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT user_id, username, clubhouse_name, counters, cards, clubhouse_squad, stats
                    FROM users
                    WHERE user_id = %s
                    """,
                    (user_id,),
                )
                row = cur.fetchone()
                if row is not None:
                    return self._sanitize_snapshot(
                        {
                            "user_id": row[0],
                            "username": row[1],
                            "clubhouse_name": row[2],
                            "counters": row[3],
                            "cards": row[4] or [],
                            "clubhouse_squad": row[5] or {},
                            "stats": row[6] or {},
                        }
                    )

                # Lazy-migrate once from legacy normalized tables if the user already played before.
                user_obj = self._default_user(user_id)
                cur.execute(
                    "SELECT username, clubhouse_name FROM user_profiles WHERE user_id = %s",
                    (user_id,),
                )
                prof_row = cur.fetchone()
                if prof_row is not None:
                    if prof_row[0]:
                        user_obj["username"] = prof_row[0]
                    if prof_row[1]:
                        user_obj["clubhouse_name"] = prof_row[1]

                cur.execute(
                    "SELECT username, balance FROM user_balances WHERE user_id = %s",
                    (user_id,),
                )
                bal_row = cur.fetchone()
                if bal_row is not None:
                    if bal_row[0] and not user_obj["username"]:
                        user_obj["username"] = bal_row[0]
                    user_obj["counters"] = max(0, int(bal_row[1] or 0))

                cur.execute(
                    "SELECT player_name, format, count FROM user_cards WHERE user_id = %s AND count > 0",
                    (user_id,),
                )
                cards_list: list[dict[str, str]] = []
                for p_name, fmt, cnt in cur.fetchall():
                    for _ in range(max(1, int(cnt))):
                        cards_list.append(
                            {
                                "uid": new_card_uid(),
                                "name": normalize_name(str(p_name)),
                                "format": str(fmt).upper(),
                            }
                        )
                user_obj["cards"] = cards_list

                cur.execute(
                    "SELECT starting_xi, impact_player, substitutes FROM user_clubhouse WHERE user_id = %s AND sport = 'cricket'",
                    (user_id,),
                )
                ch_row = cur.fetchone()
                if ch_row is not None:
                    pool_by_kf: dict[tuple[str, str], list[str]] = {}
                    for c in cards_list:
                        pool_by_kf.setdefault(
                            (canonical_name_key(c["name"]), c["format"].casefold()), []
                        ).append(c["uid"])

                    def _attach_uid(item: Any) -> dict[str, str] | None:
                        if not isinstance(item, dict) or not item.get("name"):
                            return None
                        nm = normalize_name(str(item["name"]))
                        fm = str(item.get("format", "")).strip()
                        key = (canonical_name_key(nm), fm.casefold())
                        uids = pool_by_kf.get(key) or []
                        uid = uids.pop(0) if uids else new_card_uid()
                        return {"uid": uid, "name": nm, "format": fm.upper()}

                    xi = [c for c in (_attach_uid(x) for x in (ch_row[0] or [])) if c]
                    imp = _attach_uid(ch_row[1])
                    subs = [c for c in (_attach_uid(x) for x in (ch_row[2] or [])) if c]
                    user_obj["clubhouse_squad"] = _clean_squad_refs(
                        {"playing_xi": xi, "impact_player": imp, "substitutes": subs}
                    )

                sanitized = self._sanitize_snapshot(user_obj)
                if (
                    sanitized["cards"]
                    or sanitized["counters"] > 0
                    or sanitized["clubhouse_name"]
                    or sanitized["clubhouse_squad"]["playing_xi"]
                ):
                    cur.execute(
                        """
                        INSERT INTO users (
                            user_id, username, clubhouse_name, counters, cards, clubhouse_squad, stats, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                        ON CONFLICT (user_id) DO NOTHING
                        """,
                        (
                            sanitized["user_id"],
                            sanitized["username"],
                            sanitized["clubhouse_name"],
                            sanitized["counters"],
                            Jsonb(sanitized["cards"]),
                            Jsonb(sanitized["clubhouse_squad"]),
                            Jsonb(sanitized["stats"]),
                        ),
                    )
                    conn.commit()
                return sanitized

    async def get_user(self, user_id: int) -> dict[str, Any]:
        """Return user dict from RAM `user_cache` (0ms), lazy-loading from DB on cache miss."""
        uid = int(user_id)
        cached = self.user_cache.get(uid)
        if cached is not None:
            self.last_access[uid] = time.monotonic()
            return cached

        async with self._load_lock:
            cached = self.user_cache.get(uid)
            if cached is not None:
                self.last_access[uid] = time.monotonic()
                return cached

            if self.db is not None:
                loaded = await asyncio.to_thread(self._pg_fetch_or_migrate_user, uid)
            else:
                data = _read_store_file(self.store_file)
                raw = data["users"].get(str(uid))
                loaded = (
                    self._sanitize_snapshot({"user_id": uid, **raw})
                    if isinstance(raw, dict)
                    else self._default_user(uid)
                )

            self.user_cache[uid] = loaded
            self.last_access[uid] = time.monotonic()
            return loaded

    def mark_dirty(self, user_id: int) -> None:
        """Flag `user_id` as modified in RAM for the next 4-second batch sync."""
        uid = int(user_id)
        self.dirty_users.add(uid)
        self.last_access[uid] = time.monotonic()

    def _pg_batch_upsert(self, snapshots: list[dict[str, Any]]) -> None:
        assert self.db is not None
        rows = [
            (
                s["user_id"],
                s["username"],
                s["clubhouse_name"],
                s["counters"],
                Jsonb(s["cards"]),
                Jsonb(s["clubhouse_squad"]),
                Jsonb(s["stats"]),
            )
            for s in snapshots
        ]
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO users (
                        user_id, username, clubhouse_name, counters, cards, clubhouse_squad, stats, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (user_id) DO UPDATE SET
                        username = COALESCE(EXCLUDED.username, users.username),
                        clubhouse_name = COALESCE(EXCLUDED.clubhouse_name, users.clubhouse_name),
                        counters = EXCLUDED.counters,
                        cards = EXCLUDED.cards,
                        clubhouse_squad = EXCLUDED.clubhouse_squad,
                        stats = EXCLUDED.stats,
                        updated_at = NOW()
                    """,
                    rows,
                )
            conn.commit()

    def _fs_batch_upsert(self, snapshots: list[dict[str, Any]]) -> None:
        self.store_file.parent.mkdir(parents=True, exist_ok=True)
        data = _read_store_file(self.store_file)
        now_iso = datetime.now(timezone.utc).isoformat()
        for s in snapshots:
            entry = dict(s)
            entry["updated_at"] = now_iso
            data["users"][str(s["user_id"])] = entry
        write_json_atomic(self.store_file, data)

    async def flush_dirty_users(self) -> int:
        """Batch-upsert all modified users into Aiven PostgreSQL `users` safely."""
        if self.is_flushing or not self.dirty_users:
            return 0

        self.is_flushing = True
        batch_ids = list(self.dirty_users)
        self.dirty_users.clear()

        try:
            snapshots = [
                self._sanitize_snapshot(self.user_cache[uid])
                for uid in batch_ids
                if uid in self.user_cache
            ]
            if not snapshots:
                return 0
            if self.db is not None:
                await asyncio.to_thread(self._pg_batch_upsert, snapshots)
            else:
                await asyncio.to_thread(self._fs_batch_upsert, snapshots)
            logger.debug("Flushed %d dirty user record(s) to persistent storage", len(snapshots))
            return len(snapshots)
        except Exception as exc:
            # Re-queue all failed batch IDs so no progress is lost on network glitches.
            self.dirty_users.update(batch_ids)
            logger.warning("Failed flushing dirty users (re-queued %d): %s", len(batch_ids), exc)
            return 0
        finally:
            self.is_flushing = False

    async def instant_flush_user(self, user_id: int) -> None:
        """Immediate direct flush for high-value events (e.g. winning +200 Counters in league)."""
        uid = int(user_id)
        if uid not in self.user_cache:
            return
        snap = self._sanitize_snapshot(self.user_cache[uid])
        self.dirty_users.discard(uid)
        try:
            if self.db is not None:
                await asyncio.to_thread(self._pg_batch_upsert, [snap])
            else:
                await asyncio.to_thread(self._fs_batch_upsert, [snap])
        except Exception as exc:
            self.dirty_users.add(uid)
            logger.warning("Instant flush failed for user_id=%s (re-queued): %s", uid, exc)

    async def evict_inactive_users(self, *, max_idle_seconds: float | None = None) -> int:
        """Evict clean users inactive for >30m (`uid not in dirty_users`) to cap memory."""
        cutoff = time.monotonic() - (
            self.eviction_idle_seconds if max_idle_seconds is None else max_idle_seconds
        )
        evict_ids = [
            uid
            for uid, ts in list(self.last_access.items())
            if ts < cutoff and uid not in self.dirty_users
        ]
        for uid in evict_ids:
            self.user_cache.pop(uid, None)
            self.last_access.pop(uid, None)
        return len(evict_ids)

    async def start_sync_loop(self, stop_event: asyncio.Event | None = None) -> None:
        """Background 4-second dirty-flush + 10-minute inactive eviction loop."""
        ticks = 0
        while stop_event is None or not stop_event.is_set():
            try:
                if stop_event is not None:
                    try:
                        await asyncio.wait_for(
                            stop_event.wait(), timeout=self.sync_interval_seconds
                        )
                        break
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(self.sync_interval_seconds)

                await self.flush_dirty_users()
                ticks += 1
                if ticks % 150 == 0:  # Every ~10 minutes (150 * 4s = 600s)
                    await self.evict_inactive_users()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("UserStore sync loop iteration error: %s", exc)

    async def shutdown(self) -> None:
        """Force-flush every remaining dirty user cleanly before shutdown."""
        while self.is_flushing:
            await asyncio.sleep(0.05)
        if self.dirty_users:
            await self.flush_dirty_users()

    def assert_uid_not_locked(self, user_obj: dict[str, Any], card_uid: str) -> None:
        """Raise UserStoreError if `card_uid` is currently equipped in the user's Clubhouse."""
        if str(card_uid) in get_equipped_uids(user_obj):
            raise UserStoreError(
                "🔒 This card copy is currently equipped in your Clubhouse squad and cannot be traded, sold, or rerolled!"
            )

    async def remove_card_instance(self, user_id: int, card_uid: str) -> dict[str, Any]:
        """Consume/remove a single `uid` instance only if NOT equipped in Clubhouse."""
        user_obj = await self.get_user(user_id)
        self.assert_uid_not_locked(user_obj, card_uid)
        cards: list[dict[str, Any]] = user_obj.get("cards") or []
        idx = next((i for i, c in enumerate(cards) if str(c.get("uid")) == str(card_uid)), None)
        if idx is None:
            raise UserStoreError("Card copy not found in your collection.")
        removed = cards.pop(idx)
        self.mark_dirty(user_id)
        return copy.deepcopy(removed)
