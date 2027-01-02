"""Daily Sport Marketplace service rotating 5 cards per day at 00:00 AM IST."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import random
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
from psycopg.types.json import Jsonb

from config import SUPPORTED_FORMATS, ThresholdConfig
from services.dataset_manager import write_json_atomic
from services.role_detection import analyze_player
from utils.validators import canonical_name_key

if TYPE_CHECKING:
    from services.database import PostgresDatabase

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
DAILY_MARKET_SLOTS = 5
MARKET_MIN_PRICE = 800
MARKET_MAX_PRICE = 1500
MARKET_REROLL_COST = 1000


class MarketError(RuntimeError):
    """Raised when reading or updating Sport Marketplace data fails."""


def current_ist_date(now: datetime | None = None) -> date:
    """Return the current calendar date in IST (`UTC+05:30`)."""
    ref = now.astimezone(IST) if now is not None else datetime.now(IST)
    return ref.date()


def seconds_until_ist_midnight(now: datetime | None = None) -> int:
    """Return whole seconds remaining until the next `00:00 AM IST` refresh."""
    ref = now.astimezone(IST) if now is not None else datetime.now(IST)
    next_midnight = datetime.combine(
        ref.date() + timedelta(days=1),
        datetime.min.time(),
        tzinfo=IST,
    )
    return max(0, int((next_midnight - ref).total_seconds()))


def compute_card_price(player: dict[str, Any]) -> int:
    """Compute a Counters (💮) price in `[800, 1500]` from internal capabilities."""
    bat_map = player.get("batting_positions", {})
    max_bat = max((float(v) for v in bat_map.values()), default=0.0) if isinstance(bat_map, dict) else 0.0
    bowl_styles = player.get("bowling", {}).get("styles", {}) if isinstance(player.get("bowling"), dict) else {}
    max_bowl = max((float(v) for v in bowl_styles.values()), default=0.0) if isinstance(bowl_styles, dict) else 0.0
    wk = float(player.get("wicketkeeping", 0))
    peak = max(max_bat, max_bowl, wk)

    if (max_bat >= 80 and max_bowl >= 80) or peak >= 96:
        return 1500
    if peak >= 92:
        return 1300
    if peak >= 85:
        return 1100
    if peak >= 75:
        return 950
    return 800


@dataclass(frozen=True)
class MarketSlot:
    """Single daily card offering in the Sport Marketplace."""

    slot_index: int
    format: str
    player_name: str
    role_label: str
    price: int
    player_record: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_index": self.slot_index,
            "format": self.format,
            "player_name": self.player_name,
            "role_label": self.role_label,
            "price": self.price,
            "player_record": copy.deepcopy(self.player_record),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MarketSlot":
        return cls(
            slot_index=int(data.get("slot_index", 0)),
            format=str(data.get("format", "")).strip().casefold(),
            player_name=str(data.get("player_name", "")).strip(),
            role_label=str(data.get("role_label", "")).strip(),
            price=max(MARKET_MIN_PRICE, min(MARKET_MAX_PRICE, int(data.get("price", 950)))),
            player_record=copy.deepcopy(data.get("player_record", {})),
        )


@dataclass(frozen=True)
class DailyMarket:
    """Daily lineup of up to 5 cards for a single IST calendar date."""

    market_date: date
    slots: list[MarketSlot]


def _read_market_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"days": {}, "purchases": {}, "overrides": {}}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise MarketError(f"Unable to read market file '{path.name}': {exc}") from exc

    if not raw.strip():
        return {"days": {}, "purchases": {}, "overrides": {}}

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MarketError(f"Corrupted JSON in '{path.name}': {exc}") from exc

    if not isinstance(data, dict):
        raise MarketError(f"Invalid structure in '{path.name}'.")
    data.setdefault("days", {})
    data.setdefault("purchases", {})
    data.setdefault("overrides", {})
    return data


def _select_daily_slots(
    datasets: dict[str, list[dict[str, Any]]],
    target_date: date,
    *,
    previous_items: list[dict[str, Any]] | None = None,
    thresholds: ThresholdConfig | None = None,
    max_slots: int = DAILY_MARKET_SLOTS,
) -> list[MarketSlot]:
    pool: list[tuple[str, dict[str, Any], str]] = []
    for fmt in SUPPORTED_FORMATS:
        for record in datasets.get(fmt, []):
            analysis = analyze_player(record, thresholds=thresholds)
            pool.append((fmt, record, analysis.role))

    if not pool:
        return []

    prev_keys = {
        (canonical_name_key(str(item.get("player_name", ""))), str(item.get("format", "")).casefold())
        for item in (previous_items or [])
    }

    seed_int = int(hashlib.sha256(target_date.isoformat().encode("utf-8")).hexdigest()[:16], 16)
    rng = random.Random(seed_int)

    fresh_pool = [
        entry
        for entry in pool
        if (canonical_name_key(str(entry[1].get("name", ""))), entry[0]) not in prev_keys
    ]
    remainder_pool = [entry for entry in pool if entry not in fresh_pool]

    rng.shuffle(fresh_pool)
    rng.shuffle(remainder_pool)
    ordered = [*fresh_pool, *remainder_pool]

    chosen: list[MarketSlot] = []
    seen_player_names: set[str] = set()
    # First pass: prefer 5 distinct cricketers across formats.
    for fmt, rec, role_label in ordered:
        n_key = canonical_name_key(str(rec.get("name", "")))
        if n_key in seen_player_names:
            continue
        seen_player_names.add(n_key)
        chosen.append(
            MarketSlot(
                slot_index=len(chosen),
                format=fmt,
                player_name=str(rec.get("name", "")).strip(),
                role_label=role_label,
                price=compute_card_price(rec),
                player_record=copy.deepcopy(rec),
            )
        )
        if len(chosen) >= max_slots:
            return chosen

    # Second pass (if fewer than 5 unique players exist total): allow alternate formats.
    chosen_keys = {(canonical_name_key(s.player_name), s.format) for s in chosen}
    for fmt, rec, role_label in ordered:
        pair_key = (canonical_name_key(str(rec.get("name", ""))), fmt)
        if pair_key in chosen_keys:
            continue
        chosen_keys.add(pair_key)
        chosen.append(
            MarketSlot(
                slot_index=len(chosen),
                format=fmt,
                player_name=str(rec.get("name", "")).strip(),
                role_label=role_label,
                price=compute_card_price(rec),
                player_record=copy.deepcopy(rec),
            )
        )
        if len(chosen) >= max_slots:
            break

    return chosen


class MarketManager:
    """Manages daily 5-card Sport Marketplace generation (00:00 AM IST) and purchases."""

    def __init__(
        self,
        *,
        market_file: Path | None = None,
        db: PostgresDatabase | None = None,
    ) -> None:
        self.db = db
        self.market_file = (market_file or Path("daily_market.json")).resolve()
        self._lock = asyncio.Lock()

    def ensure_initialized(self) -> None:
        """Ensure PostgreSQL tables exist or create local `daily_market.json`."""
        if self.db is not None:
            self.db.ensure_schema()
            return
        self.market_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.market_file.exists():
            write_json_atomic(
                self.market_file, {"days": {}, "purchases": {}, "overrides": {}}
            )

    def _pg_get_or_create_daily_market(
        self,
        datasets: dict[str, list[dict[str, Any]]],
        target_date: date,
        thresholds: ThresholdConfig | None,
        user_id: int | None,
    ) -> DailyMarket:
        assert self.db is not None
        prev_date = target_date - timedelta(days=1)
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    if user_id is not None:
                        cur.execute(
                            """
                            SELECT items
                            FROM user_market_overrides
                            WHERE user_id = %s AND market_date = %s
                            """,
                            (user_id, target_date),
                        )
                        ov_row = cur.fetchone()
                        if ov_row is not None and isinstance(ov_row[0], list) and ov_row[0]:
                            return DailyMarket(
                                market_date=target_date,
                                slots=[MarketSlot.from_dict(item) for item in ov_row[0]],
                            )

                    cur.execute(
                        "SELECT items FROM daily_market WHERE market_date = %s",
                        (target_date,),
                    )
                    row = cur.fetchone()
                    if row is not None and isinstance(row[0], list) and row[0]:
                        slots = [MarketSlot.from_dict(item) for item in row[0]]
                        return DailyMarket(market_date=target_date, slots=slots)

                    cur.execute(
                        "SELECT items FROM daily_market WHERE market_date = %s",
                        (prev_date,),
                    )
                    prev_row = cur.fetchone()
                    prev_items = prev_row[0] if prev_row and isinstance(prev_row[0], list) else []

                    slots = _select_daily_slots(
                        datasets,
                        target_date,
                        previous_items=prev_items,
                        thresholds=thresholds,
                    )
                    if not slots:
                        return DailyMarket(market_date=target_date, slots=[])

                    payload = [s.to_dict() for s in slots]
                    cur.execute(
                        """
                        INSERT INTO daily_market (market_date, items)
                        VALUES (%s, %s)
                        ON CONFLICT (market_date) DO UPDATE
                        SET items = CASE
                            WHEN jsonb_array_length(daily_market.items) = 0 THEN EXCLUDED.items
                            ELSE daily_market.items
                        END
                        RETURNING items
                        """,
                        (target_date, Jsonb(payload)),
                    )
                    saved_row = cur.fetchone()
                conn.commit()
            saved_items = saved_row[0] if saved_row and isinstance(saved_row[0], list) else payload
            return DailyMarket(
                market_date=target_date,
                slots=[MarketSlot.from_dict(item) for item in saved_items],
            )
        except psycopg.Error as exc:
            raise MarketError(f"Failed loading daily market from DB: {exc}") from exc

    async def get_daily_market(
        self,
        datasets: dict[str, list[dict[str, Any]]],
        *,
        target_date: date | None = None,
        thresholds: ThresholdConfig | None = None,
        user_id: int | None = None,
    ) -> DailyMarket:
        """Return today's 5 market cards (applying `user_id` rerolls when present)."""
        day = target_date or current_ist_date()
        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_get_or_create_daily_market, datasets, day, thresholds, user_id
            )

        day_key = day.isoformat()
        prev_key = (day - timedelta(days=1)).isoformat()
        async with self._lock:
            data = _read_market_file(self.market_file)
            if user_id is not None:
                ov_key = f"{user_id}:{day_key}"
                ov_items = data["overrides"].get(ov_key)
                if isinstance(ov_items, list) and ov_items:
                    return DailyMarket(
                        market_date=day,
                        slots=[MarketSlot.from_dict(item) for item in ov_items],
                    )

            existing = data["days"].get(day_key)
            if isinstance(existing, list) and existing:
                return DailyMarket(
                    market_date=day,
                    slots=[MarketSlot.from_dict(item) for item in existing],
                )

            prev_items = data["days"].get(prev_key)
            slots = _select_daily_slots(
                datasets,
                day,
                previous_items=prev_items if isinstance(prev_items, list) else [],
                thresholds=thresholds,
            )
            if slots:
                data["days"][day_key] = [s.to_dict() for s in slots]
                write_json_atomic(self.market_file, data)
            return DailyMarket(market_date=day, slots=slots)

    def _build_rerolled_slots(
        self,
        current: DailyMarket,
        datasets: dict[str, list[dict[str, Any]]],
        purchased_slots: set[int],
        *,
        thresholds: ThresholdConfig | None,
        rng: random.Random | Any,
    ) -> list[MarketSlot]:
        kept_slots: dict[int, MarketSlot] = {
            slot.slot_index: slot
            for slot in current.slots
            if slot.slot_index in purchased_slots
        }
        excluded_pairs = {
            (canonical_name_key(slot.player_name), slot.format)
            for slot in current.slots
        }

        pool: list[tuple[str, dict[str, Any], str]] = []
        for fmt in SUPPORTED_FORMATS:
            for rec in datasets.get(fmt, []):
                analysis = analyze_player(rec, thresholds=thresholds)
                pool.append((fmt, rec, analysis.role))

        if not pool:
            return list(current.slots)

        fresh = [
            entry
            for entry in pool
            if (canonical_name_key(str(entry[1].get("name", ""))), entry[0]) not in excluded_pairs
        ]
        fallback = [entry for entry in pool if entry not in fresh]
        rand = rng or random
        rand.shuffle(fresh)
        rand.shuffle(fallback)

        kept_names = {canonical_name_key(s.player_name) for s in kept_slots.values()}
        candidates = [*fresh, *fallback]

        def _pick_replacement(slot_idx: int) -> MarketSlot | None:
            for idx, (fmt, rec, role_label) in enumerate(candidates):
                n_key = canonical_name_key(str(rec.get("name", "")))
                if n_key in kept_names:
                    continue
                kept_names.add(n_key)
                candidates.pop(idx)
                return MarketSlot(
                    slot_index=slot_idx,
                    format=fmt,
                    player_name=str(rec.get("name", "")).strip(),
                    role_label=role_label,
                    price=compute_card_price(rec),
                    player_record=copy.deepcopy(rec),
                )
            if candidates:
                fmt, rec, role_label = candidates.pop(0)
                return MarketSlot(
                    slot_index=slot_idx,
                    format=fmt,
                    player_name=str(rec.get("name", "")).strip(),
                    role_label=role_label,
                    price=compute_card_price(rec),
                    player_record=copy.deepcopy(rec),
                )
            return None

        result: list[MarketSlot] = []
        for slot in current.slots:
            if slot.slot_index in kept_slots:
                result.append(kept_slots[slot.slot_index])
            else:
                rep = _pick_replacement(slot.slot_index)
                result.append(rep if rep is not None else slot)
        return result

    def _pg_save_user_override(
        self, user_id: int, market_date: date, slots: list[MarketSlot]
    ) -> None:
        assert self.db is not None
        payload = [s.to_dict() for s in slots]
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO user_market_overrides (user_id, market_date, items, updated_at)
                        VALUES (%s, %s, %s, NOW())
                        ON CONFLICT (user_id, market_date) DO UPDATE SET
                            items = EXCLUDED.items,
                            updated_at = NOW()
                        """,
                        (user_id, market_date, Jsonb(payload)),
                    )
                conn.commit()
        except psycopg.Error as exc:
            raise MarketError(f"Failed saving market reroll override: {exc}") from exc

    async def reroll_unbought_slots(
        self,
        user_id: int,
        datasets: dict[str, list[dict[str, Any]]],
        *,
        target_date: date | None = None,
        purchased_slots: set[int] | None = None,
        thresholds: ThresholdConfig | None = None,
        rng: random.Random | None = None,
    ) -> DailyMarket:
        """Replace only unbought slots in today's market for `user_id`."""
        day = target_date or current_ist_date()
        current = await self.get_daily_market(
            datasets, target_date=day, thresholds=thresholds, user_id=user_id
        )
        bought = purchased_slots or set()
        if not current.slots:
            return current

        new_slots = self._build_rerolled_slots(
            current, datasets, bought, thresholds=thresholds, rng=rng
        )
        if self.db is not None:
            await asyncio.to_thread(self._pg_save_user_override, user_id, day, new_slots)
        else:
            ov_key = f"{user_id}:{day.isoformat()}"
            async with self._lock:
                data = _read_market_file(self.market_file)
                data["overrides"][ov_key] = [s.to_dict() for s in new_slots]
                write_json_atomic(self.market_file, data)

        return DailyMarket(market_date=day, slots=new_slots)

    def _pg_get_user_purchased_slots(self, user_id: int, market_date: date) -> set[int]:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT slot_index
                        FROM market_purchases
                        WHERE user_id = %s AND market_date = %s
                        """,
                        (user_id, market_date),
                    )
                    return {int(r[0]) for r in cur.fetchall()}
        except psycopg.Error as exc:
            raise MarketError(f"Failed reading user market purchases: {exc}") from exc

    async def get_user_purchased_slots(
        self, user_id: int, market_date: date
    ) -> set[int]:
        """Return indices of daily market slots `user_id` has already bought today."""
        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_get_user_purchased_slots, user_id, market_date
            )

        key = f"{user_id}:{market_date.isoformat()}"
        async with self._lock:
            data = _read_market_file(self.market_file)
            slots = data["purchases"].get(key, [])
            return {int(x) for x in slots} if isinstance(slots, list) else set()

    def _pg_record_purchase(
        self,
        user_id: int,
        market_date: date,
        slot: MarketSlot,
    ) -> bool:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO market_purchases (
                            user_id, market_date, slot_index, player_name, format, price
                        )
                        VALUES (%s, %s, %s, %s, %s, %s)
                        ON CONFLICT (user_id, market_date, slot_index) DO NOTHING
                        RETURNING slot_index
                        """,
                        (
                            user_id,
                            market_date,
                            slot.slot_index,
                            slot.player_name,
                            slot.format,
                            slot.price,
                        ),
                    )
                    inserted = cur.fetchone() is not None
                conn.commit()
            return inserted
        except psycopg.Error as exc:
            raise MarketError(f"Failed recording market purchase: {exc}") from exc

    async def record_purchase(
        self, user_id: int, market_date: date, slot: MarketSlot
    ) -> bool:
        """Atomically record that `user_id` bought `slot` on `market_date`."""
        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_record_purchase, user_id, market_date, slot
            )

        key = f"{user_id}:{market_date.isoformat()}"
        async with self._lock:
            data = _read_market_file(self.market_file)
            purchased = data["purchases"].setdefault(key, [])
            if slot.slot_index in purchased:
                return False
            purchased.append(slot.slot_index)
            write_json_atomic(self.market_file, data)
            return True
