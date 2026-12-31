"""Persistent per-user card ownership store (PostgreSQL or local JSON fallback)."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg

from config import SUPPORTED_FORMATS, settings
from services.dataset_manager import write_json_atomic
from utils.validators import canonical_name_key, normalize_format, normalize_name

if TYPE_CHECKING:
    from services.database import PostgresDatabase

logger = logging.getLogger(__name__)


class CollectionError(RuntimeError):
    """Raised when reading or updating user card ownership fails."""


@dataclass(frozen=True)
class GrantCardResult:
    """Result of granting a format card to a user."""

    user_id: int
    player_name: str
    format: str
    count: int
    is_new: bool


def _read_collection_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"users": {}}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CollectionError(f"Unable to read card collection '{path.name}': {exc}") from exc

    if not raw.strip():
        return {"users": {}}

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CollectionError(f"Corrupted JSON in card collection '{path.name}': {exc}") from exc

    if not isinstance(data, dict) or not isinstance(data.get("users"), dict):
        raise CollectionError(f"Invalid structure in '{path.name}'.")
    return data


class CollectionManager:
    """Manages persistent per-user, per-format cricket card ownership."""

    def __init__(
        self,
        *,
        cards_file: Path | None = None,
        db: PostgresDatabase | None = None,
    ) -> None:
        self.db = db
        self.cards_file = (cards_file or settings.user_cards_file).resolve()
        self._lock = asyncio.Lock()

    def ensure_initialized(self) -> None:
        """Ensure PostgreSQL tables exist or create local `user_cards.json`."""
        if self.db is not None:
            self.db.ensure_schema()
            return
        self.cards_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.cards_file.exists():
            write_json_atomic(self.cards_file, {"users": {}})
            logger.info("Initialized empty user cards store: %s", self.cards_file.name)

    def _pg_grant_card(
        self,
        user_id: int,
        clean_name: str,
        target_key: str,
        normalized_fmt: str,
        clean_username: str | None,
        source: str,
    ) -> GrantCardResult:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO user_cards (
                            user_id, player_name_key, player_name, format,
                            username, count, acquired_at, last_acquired_at, source
                        )
                        VALUES (%s, %s, %s, %s, %s, 1, NOW(), NOW(), %s)
                        ON CONFLICT (user_id, player_name_key, format) DO UPDATE SET
                            count = user_cards.count + 1,
                            username = COALESCE(EXCLUDED.username, user_cards.username),
                            last_acquired_at = NOW()
                        RETURNING player_name, count, (xmax = 0) AS is_new
                        """,
                        (user_id, target_key, clean_name, normalized_fmt, clean_username, source),
                    )
                    stored_name, count, is_new = cur.fetchone()
                conn.commit()
            return GrantCardResult(
                user_id=user_id,
                player_name=str(stored_name),
                format=normalized_fmt,
                count=int(count),
                is_new=bool(is_new),
            )
        except psycopg.Error as exc:
            raise CollectionError(f"Failed granting card in DB: {exc}") from exc

    def _pg_get_user_cards(self, user_id: int) -> list[dict[str, Any]]:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT player_name, format, count, acquired_at, last_acquired_at, source
                        FROM user_cards
                        WHERE user_id = %s AND count > 0
                        """,
                        (user_id,),
                    )
                    return [
                        {
                            "name": str(name),
                            "format": str(fmt).casefold(),
                            "count": int(count),
                            "acquired_at": acq.isoformat() if acq else None,
                            "last_acquired_at": lacq.isoformat() if lacq else None,
                            "source": str(src or "spawn"),
                        }
                        for name, fmt, count, acq, lacq, src in cur.fetchall()
                    ]
        except psycopg.Error as exc:
            raise CollectionError(f"Failed reading user cards from DB: {exc}") from exc

    async def grant_card(
        self,
        user_id: int,
        player_name: str,
        fmt: str,
        *,
        username: str | None = None,
        source: str = "spawn",
    ) -> GrantCardResult:
        """Grant a `(player_name, format)` card to `user_id` and persist atomically."""
        normalized_fmt = normalize_format(fmt)
        clean_name = normalize_name(player_name)
        target_key = canonical_name_key(clean_name)
        clean_username = username.lstrip("@").strip() if username else None

        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_grant_card,
                user_id,
                clean_name,
                target_key,
                normalized_fmt,
                clean_username,
                source,
            )

        uid_str = str(user_id)
        now_iso = datetime.now(timezone.utc).isoformat()

        async with self._lock:
            store = _read_collection_file(self.cards_file)
            users = store["users"]
            user_entry = users.setdefault(uid_str, {"username": None, "cards": []})
            if clean_username:
                user_entry["username"] = clean_username
            cards: list[dict[str, Any]] = user_entry.setdefault("cards", [])

            for card in cards:
                if (
                    canonical_name_key(str(card.get("name", ""))) == target_key
                    and str(card.get("format", "")).casefold() == normalized_fmt
                ):
                    new_count = int(card.get("count", 1)) + 1
                    card["count"] = new_count
                    card["last_acquired_at"] = now_iso
                    write_json_atomic(self.cards_file, store)
                    return GrantCardResult(
                        user_id=user_id,
                        player_name=str(card.get("name", clean_name)),
                        format=normalized_fmt,
                        count=new_count,
                        is_new=False,
                    )

            cards.append(
                {
                    "name": clean_name,
                    "format": normalized_fmt,
                    "count": 1,
                    "acquired_at": now_iso,
                    "last_acquired_at": now_iso,
                    "source": source,
                }
            )
            write_json_atomic(self.cards_file, store)
            logger.info(
                "Granted %s (%s) to user_id=%s via %s",
                clean_name,
                normalized_fmt.upper(),
                user_id,
                source,
            )
            return GrantCardResult(
                user_id=user_id,
                player_name=clean_name,
                format=normalized_fmt,
                count=1,
                is_new=True,
            )

    async def get_user_cards(self, user_id: int) -> list[dict[str, Any]]:
        """Return all cards owned by `user_id`, sorted by player name and format."""
        fmt_order = {fmt: idx for idx, fmt in enumerate(SUPPORTED_FORMATS)}
        if self.db is not None:
            cards = await asyncio.to_thread(self._pg_get_user_cards, user_id)
        else:
            uid_str = str(user_id)
            async with self._lock:
                store = _read_collection_file(self.cards_file)
                user_entry = store["users"].get(uid_str)
                if not isinstance(user_entry, dict):
                    return []
                raw_cards = user_entry.get("cards", [])
                cards = [
                    copy.deepcopy(c)
                    for c in raw_cards
                    if isinstance(c, dict) and int(c.get("count", 1)) > 0
                ]

        cards.sort(
            key=lambda c: (
                str(c.get("name", "")).casefold(),
                fmt_order.get(str(c.get("format", "")).casefold(), 99),
            )
        )
        return cards

    async def get_owned_formats_for_player(
        self, user_id: int, player_name: str
    ) -> list[str]:
        """Return canonical-ordered formats of `player_name` owned by `user_id`."""
        target_key = canonical_name_key(player_name)
        cards = await self.get_user_cards(user_id)
        owned_set = {
            str(card.get("format", "")).casefold()
            for card in cards
            if canonical_name_key(str(card.get("name", ""))) == target_key
        }
        return [fmt for fmt in SUPPORTED_FORMATS if fmt in owned_set]

    async def get_owned_player_keys(self, user_id: int) -> set[str]:
        """Return canonical name keys of all players for which `user_id` owns >= 1 card."""
        cards = await self.get_user_cards(user_id)
        return {
            canonical_name_key(str(card.get("name", "")))
            for card in cards
            if str(card.get("name", "")).strip()
        }

    async def user_owns_player(self, user_id: int, player_name: str) -> bool:
        """Return True if `user_id` owns at least one format card for `player_name`."""
        return bool(await self.get_owned_formats_for_player(user_id, player_name))
