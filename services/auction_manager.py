"""Weekly 10-Contract Live Multiplayer Auction & /contracted unpacking service."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import random
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
from psycopg.types.json import Jsonb

from config import FORMAT_LABELS, SUPPORTED_FORMATS, settings
from services.dataset_manager import write_json_atomic
from services.market_manager import IST
from utils.validators import canonical_name_key, normalize_format, normalize_name

if TYPE_CHECKING:
    from services.database import PostgresDatabase

logger = logging.getLogger(__name__)

WEEKLY_CONTRACT_COUNT = 10
PLAYERS_PER_CONTRACT = 4
MIN_BID_AMOUNT = 1000
MAX_BID_AMOUNT = 10000
MAX_USER_CONTRACTS_PER_WEEK = 4

_DEFAULT_CONTRACT_TITLES: tuple[str, ...] = (
    "Marquee Franchise Contract",
    "Powerplay Destroyer Pack",
    "Death-Over Express Pack",
    "Spin Wizard Contract",
    "World-Class All-Rounder Pack",
    "Clutch Finisher Contract",
    "Test Match Titans Pack",
    "T20 Superstars Contract",
    "IPL Mega Auction Pack",
    "Hall of Fame Legends Contract",
)


class AuctionError(RuntimeError):
    """Raised on auction or contract storage/validation failures."""


def current_auction_week(now: datetime | None = None) -> tuple[date, datetime, datetime]:
    """Return `(week_key_sunday_date, starts_at_ist, ends_at_ist)` for Sun–Sat IST week."""
    ref = now.astimezone(IST) if now is not None else datetime.now(IST)
    days_since_sunday = (ref.weekday() + 1) % 7
    sunday_date = ref.date() - timedelta(days=days_since_sunday)
    starts_at = datetime.combine(sunday_date, datetime.min.time(), tzinfo=IST)
    ends_at = starts_at + timedelta(days=7)
    return sunday_date, starts_at, ends_at


def next_auction_week(now: datetime | None = None) -> tuple[date, datetime, datetime]:
    """Return `(week_key, starts_at_ist, ends_at_ist)` for the upcoming Sunday–Saturday week."""
    _, starts_at, _ = current_auction_week(now)
    next_start = starts_at + timedelta(days=7)
    return next_start.date(), next_start, next_start + timedelta(days=7)


def _read_auctions_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"contracts": [], "bids": [], "user_contracts": []}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AuctionError(f"Unable to read auctions store '{path.name}': {exc}") from exc

    if not raw.strip():
        return {"contracts": [], "bids": [], "user_contracts": []}

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AuctionError(f"Corrupted JSON in '{path.name}': {exc}") from exc

    if not isinstance(data, dict):
        return {"contracts": [], "bids": [], "user_contracts": []}
    data.setdefault("contracts", [])
    data.setdefault("bids", [])
    data.setdefault("user_contracts", [])
    return data


@dataclass(frozen=True)
class AuctionContract:
    """Weekly auctionable contract pack containing 4 signed players upon win."""

    contract_id: str
    week_key: date
    slot_number: int
    title: str
    description: str
    preset_cards: list[dict[str, str]]
    base_price: int
    max_bid: int
    current_bid: int
    highest_bidder_id: int | None
    highest_bidder_name: str | None
    bid_count: int
    status: str  # "active" | "settled" | "expired"
    starts_at: datetime
    ends_at: datetime
    created_by: int | None = None
    is_auto: bool = False

    def to_public_dict(self, *, viewer_id: int | None = None) -> dict[str, Any]:
        return {
            "contract_id": self.contract_id,
            "week_key": self.week_key.isoformat(),
            "slot_number": self.slot_number,
            "title": self.title,
            "description": self.description,
            "players_count": PLAYERS_PER_CONTRACT,
            "base_price": self.base_price,
            "max_bid": self.max_bid,
            "current_bid": self.current_bid,
            "min_next_bid": (
                self.base_price
                if self.highest_bidder_id is None
                else min(self.max_bid, self.current_bid + 100)
            ),
            "highest_bidder_id": self.highest_bidder_id,
            "highest_bidder_name": self.highest_bidder_name,
            "is_winning": viewer_id is not None and self.highest_bidder_id == viewer_id,
            "bid_count": self.bid_count,
            "status": self.status,
            "starts_at": self.starts_at.isoformat(),
            "ends_at": self.ends_at.isoformat(),
            "is_auto": self.is_auto,
        }


@dataclass(frozen=True)
class UserContract:
    """Owned contract won at auction (or gifted by owner) ready to unpack via `/contracted`."""

    user_contract_id: str
    user_id: int
    username: str | None
    contract_id: str | None
    title: str
    preset_cards: list[dict[str, str]]
    unpacked: bool
    unpacked_cards: list[dict[str, str]]
    won_bid: int
    source: str
    acquired_at: datetime
    unpacked_at: datetime | None = None


@dataclass(frozen=True)
class BidOutcome:
    """Outcome of attempting to place a live multiplayer auction bid."""

    success: bool
    error: str | None = None
    contract: AuctionContract | None = None
    new_balance: int | None = None
    user_bid_contracts_count: int = 0


def _row_to_contract(row: tuple[Any, ...]) -> AuctionContract:
    return AuctionContract(
        contract_id=str(row[0]),
        week_key=row[1] if isinstance(row[1], date) else date.fromisoformat(str(row[1])),
        slot_number=int(row[2]),
        title=str(row[3]),
        description=str(row[4] or ""),
        preset_cards=list(row[5]) if isinstance(row[5], list) else [],
        base_price=int(row[6]),
        max_bid=int(row[7]),
        current_bid=int(row[8]),
        highest_bidder_id=int(row[9]) if row[9] is not None else None,
        highest_bidder_name=row[10],
        bid_count=int(row[11]),
        status=str(row[12]),
        starts_at=row[13],
        ends_at=row[14],
        created_by=int(row[15]) if row[15] is not None else None,
        is_auto=bool(row[16]),
    )


def _row_to_user_contract(row: tuple[Any, ...]) -> UserContract:
    return UserContract(
        user_contract_id=str(row[0]),
        user_id=int(row[1]),
        username=row[2],
        contract_id=row[3],
        title=str(row[4]),
        preset_cards=list(row[5]) if isinstance(row[5], list) else [],
        unpacked=bool(row[6]),
        unpacked_cards=list(row[7]) if isinstance(row[7], list) else [],
        won_bid=int(row[8]),
        source=str(row[9]),
        acquired_at=row[10],
        unpacked_at=row[11],
    )


_CONTRACT_COLS = """
    contract_id, week_key, slot_number, title, description, preset_cards,
    base_price, max_bid, current_bid, highest_bidder_id, highest_bidder_name,
    bid_count, status, starts_at, ends_at, created_by, is_auto
"""

_USER_CONTRACT_COLS = """
    user_contract_id, user_id, username, contract_id, title, preset_cards,
    unpacked, unpacked_cards, won_bid, source, acquired_at, unpacked_at
"""


def _draw_random_contract_cards(
    datasets: dict[str, list[dict[str, Any]]],
    *,
    preset_cards: list[dict[str, str]] | None = None,
    count: int = PLAYERS_PER_CONTRACT,
    rng: random.Random | None = None,
) -> list[dict[str, str]]:
    """Select `count` players `{name, format}` from datasets (using `preset_cards` first)."""
    rand = rng or random
    pool: list[dict[str, str]] = []
    for fmt in SUPPORTED_FORMATS:
        for rec in datasets.get(fmt, []):
            p_name = normalize_name(str(rec.get("name", "")))
            if p_name:
                pool.append({"name": p_name, "format": fmt})

    selected: list[dict[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for preset in preset_cards or []:
        if not isinstance(preset, dict):
            continue
        p_name = normalize_name(str(preset.get("name", "")))
        try:
            fmt = normalize_format(str(preset.get("format", "")))
        except Exception:
            continue
        pair = (canonical_name_key(p_name), fmt)
        if p_name and pair not in seen_pairs:
            seen_pairs.add(pair)
            selected.append({"name": p_name, "format": fmt})
        if len(selected) >= count:
            return selected[:count]

    remaining = [
        item
        for item in pool
        if (canonical_name_key(item["name"]), item["format"]) not in seen_pairs
    ]
    rand.shuffle(remaining)
    for item in remaining:
        selected.append(dict(item))
        if len(selected) >= count:
            return selected[:count]

    # If database currently has fewer than 4 cards, allow duplicates from available pool.
    while pool and len(selected) < count:
        selected.append(dict(rand.choice(pool)))

    return selected[:count]


class AuctionManager:
    """Manages weekly 10-contract auctions, multiplayer escrow bidding, and `/contracted`."""

    def __init__(
        self,
        *,
        auctions_file: Path | None = None,
        db: PostgresDatabase | None = None,
    ) -> None:
        self.db = db
        self.auctions_file = (auctions_file or settings.auctions_file).resolve()
        self._lock = asyncio.Lock()

    def ensure_initialized(self) -> None:
        """Ensure PostgreSQL tables exist or create local `auctions.json`."""
        if self.db is not None:
            self.db.ensure_schema()
            return
        self.auctions_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.auctions_file.exists():
            write_json_atomic(
                self.auctions_file,
                {"contracts": [], "bids": [], "user_contracts": []},
            )

    def _pg_ensure_weekly_contracts(
        self, week_key: date, starts_at: datetime, ends_at: datetime
    ) -> list[AuctionContract]:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT {_CONTRACT_COLS} FROM auction_contracts WHERE week_key = %s ORDER BY slot_number ASC",
                        (week_key,),
                    )
                    existing_rows = cur.fetchall()
                    used_slots = {int(r[2]) for r in existing_rows}

                    for slot in range(1, WEEKLY_CONTRACT_COUNT + 1):
                        if slot in used_slots:
                            continue
                        cid = uuid.uuid4().hex[:12]
                        title = _DEFAULT_CONTRACT_TITLES[slot - 1]
                        desc = f"Week {week_key.isoformat()} Mystery Contract (#{slot}) — Unpacks {PLAYERS_PER_CONTRACT} random player cards."
                        cur.execute(
                            """
                            INSERT INTO auction_contracts (
                                contract_id, week_key, slot_number, title, description,
                                preset_cards, base_price, max_bid, current_bid,
                                status, starts_at, ends_at, is_auto
                            )
                            VALUES (%s, %s, %s, %s, %s, '[]'::jsonb, %s, %s, 0, 'active', %s, %s, TRUE)
                            ON CONFLICT (week_key, slot_number) DO NOTHING
                            """,
                            (
                                cid,
                                week_key,
                                slot,
                                title,
                                desc,
                                MIN_BID_AMOUNT,
                                MAX_BID_AMOUNT,
                                starts_at,
                                ends_at,
                            ),
                        )

                    cur.execute(
                        f"SELECT {_CONTRACT_COLS} FROM auction_contracts WHERE week_key = %s ORDER BY slot_number ASC",
                        (week_key,),
                    )
                    rows = cur.fetchall()
                conn.commit()
            return [_row_to_contract(r) for r in rows]
        except psycopg.Error as exc:
            raise AuctionError(f"Failed loading weekly contracts from DB: {exc}") from exc

    async def get_weekly_contracts(
        self, *, now: datetime | None = None
    ) -> tuple[date, datetime, datetime, list[AuctionContract]]:
        """Ensure 10 weekly contracts exist for the current Sunday–Saturday IST week and return them."""
        week_key, starts_at, ends_at = current_auction_week(now)
        if self.db is not None:
            contracts = await asyncio.to_thread(
                self._pg_ensure_weekly_contracts, week_key, starts_at, ends_at
            )
            return week_key, starts_at, ends_at, contracts

        wk_str = week_key.isoformat()
        async with self._lock:
            data = _read_auctions_file(self.auctions_file)
            week_items = [c for c in data["contracts"] if c.get("week_key") == wk_str]
            used_slots = {int(c["slot_number"]) for c in week_items}
            changed = False
            for slot in range(1, WEEKLY_CONTRACT_COUNT + 1):
                if slot in used_slots:
                    continue
                changed = True
                week_items.append(
                    {
                        "contract_id": uuid.uuid4().hex[:12],
                        "week_key": wk_str,
                        "slot_number": slot,
                        "title": _DEFAULT_CONTRACT_TITLES[slot - 1],
                        "description": f"Week {wk_str} Mystery Contract (#{slot}) — Unpacks {PLAYERS_PER_CONTRACT} random player cards.",
                        "preset_cards": [],
                        "base_price": MIN_BID_AMOUNT,
                        "max_bid": MAX_BID_AMOUNT,
                        "current_bid": 0,
                        "highest_bidder_id": None,
                        "highest_bidder_name": None,
                        "bid_count": 0,
                        "status": "active",
                        "starts_at": starts_at.isoformat(),
                        "ends_at": ends_at.isoformat(),
                        "created_by": None,
                        "is_auto": True,
                    }
                )
            if changed:
                others = [c for c in data["contracts"] if c.get("week_key") != wk_str]
                week_items.sort(key=lambda c: int(c["slot_number"]))
                data["contracts"] = [*others, *week_items]
                write_json_atomic(self.auctions_file, data)

            week_items.sort(key=lambda c: int(c["slot_number"]))
            return (
                week_key,
                starts_at,
                ends_at,
                [self._dict_to_contract(item) for item in week_items],
            )

    @staticmethod
    def _dict_to_contract(item: dict[str, Any]) -> AuctionContract:
        return AuctionContract(
            contract_id=str(item["contract_id"]),
            week_key=date.fromisoformat(str(item["week_key"])),
            slot_number=int(item["slot_number"]),
            title=str(item["title"]),
            description=str(item.get("description", "")),
            preset_cards=list(item.get("preset_cards", [])),
            base_price=int(item.get("base_price", MIN_BID_AMOUNT)),
            max_bid=int(item.get("max_bid", MAX_BID_AMOUNT)),
            current_bid=int(item.get("current_bid", 0)),
            highest_bidder_id=(
                int(item["highest_bidder_id"])
                if item.get("highest_bidder_id") is not None
                else None
            ),
            highest_bidder_name=item.get("highest_bidder_name"),
            bid_count=int(item.get("bid_count", 0)),
            status=str(item.get("status", "active")),
            starts_at=datetime.fromisoformat(str(item["starts_at"])),
            ends_at=datetime.fromisoformat(str(item["ends_at"])),
            created_by=(
                int(item["created_by"]) if item.get("created_by") is not None else None
            ),
            is_auto=bool(item.get("is_auto", False)),
        )

    @staticmethod
    def _contract_to_dict(c: AuctionContract) -> dict[str, Any]:
        return {
            "contract_id": c.contract_id,
            "week_key": c.week_key.isoformat(),
            "slot_number": c.slot_number,
            "title": c.title,
            "description": c.description,
            "preset_cards": copy.deepcopy(c.preset_cards),
            "base_price": c.base_price,
            "max_bid": c.max_bid,
            "current_bid": c.current_bid,
            "highest_bidder_id": c.highest_bidder_id,
            "highest_bidder_name": c.highest_bidder_name,
            "bid_count": c.bid_count,
            "status": c.status,
            "starts_at": c.starts_at.isoformat(),
            "ends_at": c.ends_at.isoformat(),
            "created_by": c.created_by,
            "is_auto": c.is_auto,
        }

    def _pg_add_owner_contract(
        self,
        *,
        title: str,
        description: str,
        preset_cards: list[dict[str, str]],
        week_key: date,
        starts_at: datetime,
        ends_at: datetime,
        created_by: int | None,
    ) -> AuctionContract:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT {_CONTRACT_COLS} FROM auction_contracts WHERE week_key = %s ORDER BY slot_number ASC FOR UPDATE",
                        (week_key,),
                    )
                    rows = cur.fetchall()
                    existing = [_row_to_contract(r) for r in rows]
                    used_slots = {c.slot_number for c in existing}

                    # Prefer first unused slot 1..10; else replace first unbid auto-generated slot.
                    target_slot: int | None = None
                    replace_auto: AuctionContract | None = None
                    for s in range(1, WEEKLY_CONTRACT_COUNT + 1):
                        if s not in used_slots:
                            target_slot = s
                            break
                    if target_slot is None:
                        replace_auto = next(
                            (c for c in existing if c.is_auto and c.bid_count == 0),
                            None,
                        )
                        if replace_auto is None:
                            raise AuctionError(
                                f"All {WEEKLY_CONTRACT_COUNT} contract slots for week {week_key.isoformat()} are custom or already have bids."
                            )
                        target_slot = replace_auto.slot_number

                    if replace_auto is not None:
                        cur.execute(
                            f"""
                            UPDATE auction_contracts
                            SET title = %s,
                                description = %s,
                                preset_cards = %s,
                                created_by = %s,
                                is_auto = FALSE,
                                updated_at = NOW()
                            WHERE contract_id = %s
                            RETURNING {_CONTRACT_COLS}
                            """,
                            (
                                title,
                                description,
                                Jsonb(preset_cards),
                                created_by,
                                replace_auto.contract_id,
                            ),
                        )
                    else:
                        cid = uuid.uuid4().hex[:12]
                        cur.execute(
                            f"""
                            INSERT INTO auction_contracts (
                                contract_id, week_key, slot_number, title, description,
                                preset_cards, base_price, max_bid, current_bid,
                                status, starts_at, ends_at, created_by, is_auto
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 0, 'active', %s, %s, %s, FALSE)
                            RETURNING {_CONTRACT_COLS}
                            """,
                            (
                                cid,
                                week_key,
                                target_slot,
                                title,
                                description,
                                Jsonb(preset_cards),
                                MIN_BID_AMOUNT,
                                MAX_BID_AMOUNT,
                                starts_at,
                                ends_at,
                                created_by,
                            ),
                        )
                    saved_row = cur.fetchone()
                conn.commit()
            assert saved_row is not None
            return _row_to_contract(saved_row)
        except AuctionError:
            raise
        except psycopg.Error as exc:
            raise AuctionError(f"Failed adding owner contract: {exc}") from exc

    async def add_owner_contract(
        self,
        title: str,
        *,
        description: str = "",
        preset_cards: list[dict[str, str]] | None = None,
        next_week: bool = False,
        created_by: int | None = None,
        now: datetime | None = None,
    ) -> AuctionContract:
        """Owner-only helper to add/customize a weekly auction contract (up to 10/week)."""
        clean_title = title.strip()[:160]
        if not clean_title:
            raise AuctionError("Contract title cannot be empty.")
        clean_desc = (
            description.strip()
            or f"Custom Owner Contract — Unpacks {PLAYERS_PER_CONTRACT} signed player cards."
        )
        cards_payload = list(preset_cards or [])[:PLAYERS_PER_CONTRACT]
        week_key, starts_at, ends_at = (
            next_auction_week(now) if next_week else current_auction_week(now)
        )

        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_add_owner_contract,
                title=clean_title,
                description=clean_desc,
                preset_cards=cards_payload,
                week_key=week_key,
                starts_at=starts_at,
                ends_at=ends_at,
                created_by=created_by,
            )

        wk_str = week_key.isoformat()
        async with self._lock:
            data = _read_auctions_file(self.auctions_file)
            week_items = [c for c in data["contracts"] if c.get("week_key") == wk_str]
            used_slots = {int(c["slot_number"]) for c in week_items}

            target_slot: int | None = None
            replace_idx: int | None = None
            for s in range(1, WEEKLY_CONTRACT_COUNT + 1):
                if s not in used_slots:
                    target_slot = s
                    break
            if target_slot is None:
                for idx, item in enumerate(data["contracts"]):
                    if (
                        item.get("week_key") == wk_str
                        and item.get("is_auto")
                        and int(item.get("bid_count", 0)) == 0
                    ):
                        replace_idx = idx
                        target_slot = int(item["slot_number"])
                        break
                if replace_idx is None:
                    raise AuctionError(
                        f"All {WEEKLY_CONTRACT_COUNT} contract slots for week {wk_str} are custom or already have bids."
                    )

            if replace_idx is not None:
                item = data["contracts"][replace_idx]
                item["title"] = clean_title
                item["description"] = clean_desc
                item["preset_cards"] = cards_payload
                item["created_by"] = created_by
                item["is_auto"] = False
                saved = self._dict_to_contract(item)
            else:
                contract = AuctionContract(
                    contract_id=uuid.uuid4().hex[:12],
                    week_key=week_key,
                    slot_number=target_slot,
                    title=clean_title,
                    description=clean_desc,
                    preset_cards=cards_payload,
                    base_price=MIN_BID_AMOUNT,
                    max_bid=MAX_BID_AMOUNT,
                    current_bid=0,
                    highest_bidder_id=None,
                    highest_bidder_name=None,
                    bid_count=0,
                    status="active",
                    starts_at=starts_at,
                    ends_at=ends_at,
                    created_by=created_by,
                    is_auto=False,
                )
                data["contracts"].append(self._contract_to_dict(contract))
                saved = contract

            write_json_atomic(self.auctions_file, data)
            return saved

    def _pg_get_user_bid_contracts(self, user_id: int, week_key: date) -> set[str]:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT DISTINCT contract_id
                        FROM auction_bids
                        WHERE bidder_id = %s AND week_key = %s
                        """,
                        (user_id, week_key),
                    )
                    return {str(r[0]) for r in cur.fetchall()}
        except psycopg.Error as exc:
            raise AuctionError(f"Failed loading user auction bids: {exc}") from exc

    async def get_user_bid_contracts(self, user_id: int, week_key: date) -> set[str]:
        """Return distinct contract IDs `user_id` has bid on during `week_key`."""
        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_get_user_bid_contracts, user_id, week_key
            )

        wk_str = week_key.isoformat()
        async with self._lock:
            data = _read_auctions_file(self.auctions_file)
            return {
                str(b["contract_id"])
                for b in data["bids"]
                if int(b["bidder_id"]) == user_id and b.get("week_key") == wk_str
            }

    def _pg_place_bid(
        self,
        contract_id: str,
        bidder_id: int,
        bid_amount: int,
        bidder_name: str | None,
        now_utc: datetime,
    ) -> BidOutcome:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT {_CONTRACT_COLS} FROM auction_contracts WHERE contract_id = %s FOR UPDATE",
                        (contract_id,),
                    )
                    c_row = cur.fetchone()
                    if c_row is None:
                        conn.rollback()
                        return BidOutcome(success=False, error="Contract not found.")

                    contract = _row_to_contract(c_row)
                    if contract.status != "active" or now_utc >= contract.ends_at.astimezone(timezone.utc):
                        conn.rollback()
                        return BidOutcome(
                            success=False, error="This weekly contract auction has ended."
                        )

                    if bid_amount < contract.base_price or bid_amount > contract.max_bid:
                        conn.rollback()
                        return BidOutcome(
                            success=False,
                            error=f"Bid must be between {contract.base_price:,} 💮 and {contract.max_bid:,} 💮.",
                        )

                    if contract.highest_bidder_id == bidder_id:
                        conn.rollback()
                        return BidOutcome(
                            success=False,
                            error="You already hold the highest bid on this contract!",
                        )

                    if contract.highest_bidder_id is not None and bid_amount <= contract.current_bid:
                        conn.rollback()
                        return BidOutcome(
                            success=False,
                            error=f"Your bid must beat the current bid ({contract.current_bid:,} 💮).",
                        )

                    cur.execute(
                        """
                        SELECT DISTINCT contract_id
                        FROM auction_bids
                        WHERE bidder_id = %s AND week_key = %s
                        """,
                        (bidder_id, contract.week_key),
                    )
                    user_cids = {str(r[0]) for r in cur.fetchall()}
                    if contract_id not in user_cids and len(user_cids) >= MAX_USER_CONTRACTS_PER_WEEK:
                        conn.rollback()
                        return BidOutcome(
                            success=False,
                            error=f"Limit reached: each player can bid on up to {MAX_USER_CONTRACTS_PER_WEEK} contracts per week.",
                            user_bid_contracts_count=len(user_cids),
                        )

                    # Atomically check and lock bidder's Counters balance in escrow.
                    cur.execute(
                        """
                        UPDATE user_balances
                        SET balance = balance - %s,
                            username = COALESCE(%s, username),
                            updated_at = NOW()
                        WHERE user_id = %s AND balance >= %s
                        RETURNING balance
                        """,
                        (bid_amount, bidder_name, bidder_id, bid_amount),
                    )
                    bal_row = cur.fetchone()
                    if bal_row is None:
                        cur.execute(
                            "SELECT balance FROM user_balances WHERE user_id = %s",
                            (bidder_id,),
                        )
                        cur_bal = cur.fetchone()
                        avail = int(cur_bal[0]) if cur_bal else 0
                        conn.rollback()
                        return BidOutcome(
                            success=False,
                            error=f"Insufficient Counters! Need {bid_amount:,} 💮 (you have {avail:,} 💮).",
                            new_balance=avail,
                            user_bid_contracts_count=len(user_cids),
                        )

                    new_balance = int(bal_row[0])

                    # Refund the previous highest bidder cleanly when outbid!
                    if contract.highest_bidder_id is not None and contract.current_bid > 0:
                        cur.execute(
                            """
                            INSERT INTO user_balances (user_id, balance, updated_at)
                            VALUES (%s, %s, NOW())
                            ON CONFLICT (user_id) DO UPDATE SET
                                balance = user_balances.balance + EXCLUDED.balance,
                                updated_at = NOW()
                            """,
                            (contract.highest_bidder_id, contract.current_bid),
                        )

                    cur.execute(
                        f"""
                        UPDATE auction_contracts
                        SET current_bid = %s,
                            highest_bidder_id = %s,
                            highest_bidder_name = %s,
                            bid_count = bid_count + 1,
                            updated_at = NOW()
                        WHERE contract_id = %s
                        RETURNING {_CONTRACT_COLS}
                        """,
                        (bid_amount, bidder_id, bidder_name, contract_id),
                    )
                    updated_row = cur.fetchone()

                    cur.execute(
                        """
                        INSERT INTO auction_bids (contract_id, week_key, bidder_id, bidder_name, amount)
                        VALUES (%s, %s, %s, %s, %s)
                        """,
                        (contract_id, contract.week_key, bidder_id, bidder_name, bid_amount),
                    )
                conn.commit()

            assert updated_row is not None
            updated = _row_to_contract(updated_row)
            user_cids.add(contract_id)
            return BidOutcome(
                success=True,
                contract=updated,
                new_balance=new_balance,
                user_bid_contracts_count=len(user_cids),
            )
        except psycopg.Error as exc:
            raise AuctionError(f"Failed placing auction bid: {exc}") from exc

    async def place_bid(
        self,
        contract_id: str,
        bidder_id: int,
        bid_amount: int,
        *,
        bidder_name: str | None = None,
        currency_manager: Any = None,
        now: datetime | None = None,
    ) -> BidOutcome:
        """Place a live multiplayer bid (1,000–10,000 💮, max 4 contracts/week) with escrow."""
        now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        clean_name = (bidder_name or "").lstrip("@").strip() or None
        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_place_bid,
                contract_id,
                bidder_id,
                int(bid_amount),
                clean_name,
                now_utc,
            )

        if currency_manager is None:
            raise AuctionError("CurrencyManager is required for local auction bidding.")

        async with self._lock:
            data = _read_auctions_file(self.auctions_file)
            c_idx = next(
                (i for i, c in enumerate(data["contracts"]) if c.get("contract_id") == contract_id),
                None,
            )
            if c_idx is None:
                return BidOutcome(success=False, error="Contract not found.")

            contract = self._dict_to_contract(data["contracts"][c_idx])
            if contract.status != "active" or now_utc >= contract.ends_at.astimezone(timezone.utc):
                return BidOutcome(success=False, error="This weekly contract auction has ended.")

            if bid_amount < contract.base_price or bid_amount > contract.max_bid:
                return BidOutcome(
                    success=False,
                    error=f"Bid must be between {contract.base_price:,} 💮 and {contract.max_bid:,} 💮.",
                )

            if contract.highest_bidder_id == bidder_id:
                return BidOutcome(
                    success=False,
                    error="You already hold the highest bid on this contract!",
                )

            if contract.highest_bidder_id is not None and bid_amount <= contract.current_bid:
                return BidOutcome(
                    success=False,
                    error=f"Your bid must beat the current bid ({contract.current_bid:,} 💮).",
                )

            wk_str = contract.week_key.isoformat()
            user_cids = {
                str(b["contract_id"])
                for b in data["bids"]
                if int(b["bidder_id"]) == bidder_id and b.get("week_key") == wk_str
            }
            if contract_id not in user_cids and len(user_cids) >= MAX_USER_CONTRACTS_PER_WEEK:
                return BidOutcome(
                    success=False,
                    error=f"Limit reached: each player can bid on up to {MAX_USER_CONTRACTS_PER_WEEK} contracts per week.",
                    user_bid_contracts_count=len(user_cids),
                )

            spend = await currency_manager.try_spend(
                bidder_id, int(bid_amount), username=clean_name
            )
            if not spend.success:
                return BidOutcome(
                    success=False,
                    error=f"Insufficient Counters! Need {bid_amount:,} 💮 (you have {spend.balance:,} 💮).",
                    new_balance=spend.balance,
                    user_bid_contracts_count=len(user_cids),
                )

            if contract.highest_bidder_id is not None and contract.current_bid > 0:
                await currency_manager.add_cash(
                    contract.highest_bidder_id, contract.current_bid
                )

            raw_item = data["contracts"][c_idx]
            raw_item["current_bid"] = int(bid_amount)
            raw_item["highest_bidder_id"] = bidder_id
            raw_item["highest_bidder_name"] = clean_name or f"User {bidder_id}"
            raw_item["bid_count"] = int(raw_item.get("bid_count", 0)) + 1
            data["bids"].append(
                {
                    "contract_id": contract_id,
                    "week_key": wk_str,
                    "bidder_id": bidder_id,
                    "bidder_name": clean_name,
                    "amount": int(bid_amount),
                    "created_at": now_utc.isoformat(),
                }
            )
            write_json_atomic(self.auctions_file, data)
            user_cids.add(contract_id)
            return BidOutcome(
                success=True,
                contract=self._dict_to_contract(raw_item),
                new_balance=spend.balance,
                user_bid_contracts_count=len(user_cids),
            )

    def _pg_settle_ended_auctions(self, now_utc: datetime) -> list[UserContract]:
        assert self.db is not None
        awarded: list[UserContract] = []
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT {_CONTRACT_COLS}
                        FROM auction_contracts
                        WHERE status = 'active' AND ends_at <= %s
                        FOR UPDATE SKIP LOCKED
                        """,
                        (now_utc,),
                    )
                    rows = cur.fetchall()
                    for row in rows:
                        contract = _row_to_contract(row)
                        if contract.highest_bidder_id is not None:
                            cur.execute(
                                "UPDATE auction_contracts SET status = 'settled', updated_at = NOW() WHERE contract_id = %s",
                                (contract.contract_id,),
                            )
                            uc_id = uuid.uuid4().hex[:12]
                            cur.execute(
                                f"""
                                INSERT INTO user_contracts (
                                    user_contract_id, user_id, username, contract_id,
                                    title, preset_cards, unpacked, unpacked_cards, won_bid, source
                                )
                                VALUES (%s, %s, %s, %s, %s, %s, FALSE, '[]'::jsonb, %s, 'auction')
                                RETURNING {_USER_CONTRACT_COLS}
                                """,
                                (
                                    uc_id,
                                    contract.highest_bidder_id,
                                    contract.highest_bidder_name,
                                    contract.contract_id,
                                    contract.title,
                                    Jsonb(contract.preset_cards),
                                    contract.current_bid,
                                ),
                            )
                            uc_row = cur.fetchone()
                            if uc_row is not None:
                                awarded.append(_row_to_user_contract(uc_row))
                        else:
                            cur.execute(
                                "UPDATE auction_contracts SET status = 'expired', updated_at = NOW() WHERE contract_id = %s",
                                (contract.contract_id,),
                            )
                conn.commit()
            return awarded
        except psycopg.Error as exc:
            raise AuctionError(f"Failed settling ended auctions: {exc}") from exc

    async def settle_ended_auctions(
        self, *, now: datetime | None = None
    ) -> list[UserContract]:
        """Settle all ended weekly contracts (`ends_at <= now`) and issue won UserContracts."""
        now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if self.db is not None:
            return await asyncio.to_thread(self._pg_settle_ended_auctions, now_utc)

        awarded: list[UserContract] = []
        async with self._lock:
            data = _read_auctions_file(self.auctions_file)
            changed = False
            for raw in data["contracts"]:
                if raw.get("status") != "active":
                    continue
                ends_dt = datetime.fromisoformat(str(raw["ends_at"])).astimezone(timezone.utc)
                if ends_dt > now_utc:
                    continue
                changed = True
                if raw.get("highest_bidder_id") is not None:
                    raw["status"] = "settled"
                    uc = UserContract(
                        user_contract_id=uuid.uuid4().hex[:12],
                        user_id=int(raw["highest_bidder_id"]),
                        username=raw.get("highest_bidder_name"),
                        contract_id=str(raw["contract_id"]),
                        title=str(raw["title"]),
                        preset_cards=list(raw.get("preset_cards", [])),
                        unpacked=False,
                        unpacked_cards=[],
                        won_bid=int(raw.get("current_bid", 0)),
                        source="auction",
                        acquired_at=now_utc,
                        unpacked_at=None,
                    )
                    data["user_contracts"].append(self._user_contract_to_dict(uc))
                    awarded.append(uc)
                else:
                    raw["status"] = "expired"
            if changed:
                write_json_atomic(self.auctions_file, data)
            return awarded

    @staticmethod
    def _user_contract_to_dict(uc: UserContract) -> dict[str, Any]:
        return {
            "user_contract_id": uc.user_contract_id,
            "user_id": uc.user_id,
            "username": uc.username,
            "contract_id": uc.contract_id,
            "title": uc.title,
            "preset_cards": copy.deepcopy(uc.preset_cards),
            "unpacked": uc.unpacked,
            "unpacked_cards": copy.deepcopy(uc.unpacked_cards),
            "won_bid": uc.won_bid,
            "source": uc.source,
            "acquired_at": uc.acquired_at.isoformat(),
            "unpacked_at": uc.unpacked_at.isoformat() if uc.unpacked_at else None,
        }

    @staticmethod
    def _dict_to_user_contract(item: dict[str, Any]) -> UserContract:
        return UserContract(
            user_contract_id=str(item["user_contract_id"]),
            user_id=int(item["user_id"]),
            username=item.get("username"),
            contract_id=item.get("contract_id"),
            title=str(item["title"]),
            preset_cards=list(item.get("preset_cards", [])),
            unpacked=bool(item.get("unpacked", False)),
            unpacked_cards=list(item.get("unpacked_cards", [])),
            won_bid=int(item.get("won_bid", 0)),
            source=str(item.get("source", "auction")),
            acquired_at=datetime.fromisoformat(str(item["acquired_at"])),
            unpacked_at=(
                datetime.fromisoformat(str(item["unpacked_at"]))
                if item.get("unpacked_at")
                else None
            ),
        )

    def _pg_grant_contract(
        self,
        user_id: int,
        title: str,
        username: str | None,
        preset_cards: list[dict[str, str]],
        source: str,
    ) -> UserContract:
        assert self.db is not None
        try:
            uc_id = uuid.uuid4().hex[:12]
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        INSERT INTO user_contracts (
                            user_contract_id, user_id, username, contract_id,
                            title, preset_cards, unpacked, unpacked_cards, won_bid, source
                        )
                        VALUES (%s, %s, %s, NULL, %s, %s, FALSE, '[]'::jsonb, 0, %s)
                        RETURNING {_USER_CONTRACT_COLS}
                        """,
                        (uc_id, user_id, username, title, Jsonb(preset_cards), source),
                    )
                    row = cur.fetchone()
                conn.commit()
            assert row is not None
            return _row_to_user_contract(row)
        except psycopg.Error as exc:
            raise AuctionError(f"Failed granting contract: {exc}") from exc

    async def grant_contract(
        self,
        user_id: int,
        title: str,
        *,
        username: str | None = None,
        preset_cards: list[dict[str, str]] | None = None,
        source: str = "owner",
    ) -> UserContract:
        """Directly grant a sealed contract to `user_id` (for owner gifting/testing)."""
        clean_title = title.strip()[:160] or "Special Signed Contract"
        cards_payload = list(preset_cards or [])[:PLAYERS_PER_CONTRACT]
        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_grant_contract,
                user_id,
                clean_title,
                username,
                cards_payload,
                source,
            )

        now_utc = datetime.now(timezone.utc)
        uc = UserContract(
            user_contract_id=uuid.uuid4().hex[:12],
            user_id=user_id,
            username=username,
            contract_id=None,
            title=clean_title,
            preset_cards=cards_payload,
            unpacked=False,
            unpacked_cards=[],
            won_bid=0,
            source=source,
            acquired_at=now_utc,
            unpacked_at=None,
        )
        async with self._lock:
            data = _read_auctions_file(self.auctions_file)
            data["user_contracts"].append(self._user_contract_to_dict(uc))
            write_json_atomic(self.auctions_file, data)
            return uc

    def _pg_get_user_contracts(self, user_id: int) -> list[UserContract]:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT {_USER_CONTRACT_COLS}
                        FROM user_contracts
                        WHERE user_id = %s
                        ORDER BY unpacked ASC, acquired_at DESC
                        """,
                        (user_id,),
                    )
                    return [_row_to_user_contract(r) for r in cur.fetchall()]
        except psycopg.Error as exc:
            raise AuctionError(f"Failed listing user contracts: {exc}") from exc

    async def get_user_contracts(self, user_id: int) -> list[UserContract]:
        """Return all contracts owned by `user_id` (sealed first, then unpacked)."""
        if self.db is not None:
            return await asyncio.to_thread(self._pg_get_user_contracts, user_id)

        async with self._lock:
            data = _read_auctions_file(self.auctions_file)
            items = [
                self._dict_to_user_contract(item)
                for item in data["user_contracts"]
                if int(item["user_id"]) == user_id
            ]
            items.sort(key=lambda c: (c.unpacked, -c.acquired_at.timestamp()))
            return items

    def _pg_unpack_contract(
        self,
        user_id: int,
        user_contract_id: str,
        datasets: dict[str, list[dict[str, Any]]],
        rng: random.Random | None,
    ) -> UserContract | None:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT {_USER_CONTRACT_COLS}
                        FROM user_contracts
                        WHERE user_contract_id = %s AND user_id = %s
                        FOR UPDATE
                        """,
                        (user_contract_id, user_id),
                    )
                    row = cur.fetchone()
                    if row is None:
                        conn.rollback()
                        return None
                    existing = _row_to_user_contract(row)
                    if existing.unpacked:
                        conn.rollback()
                        return None

                    drawn = _draw_random_contract_cards(
                        datasets,
                        preset_cards=existing.preset_cards,
                        count=PLAYERS_PER_CONTRACT,
                        rng=rng,
                    )
                    if not drawn:
                        conn.rollback()
                        raise AuctionError(
                            "No players exist in the database to unpack this contract yet."
                        )

                    cur.execute(
                        f"""
                        UPDATE user_contracts
                        SET unpacked = TRUE,
                            unpacked_cards = %s,
                            unpacked_at = NOW()
                        WHERE user_contract_id = %s AND user_id = %s AND unpacked = FALSE
                        RETURNING {_USER_CONTRACT_COLS}
                        """,
                        (Jsonb(drawn), user_contract_id, user_id),
                    )
                    updated_row = cur.fetchone()
                conn.commit()
            return _row_to_user_contract(updated_row) if updated_row else None
        except AuctionError:
            raise
        except psycopg.Error as exc:
            raise AuctionError(f"Failed unpacking contract: {exc}") from exc

    async def unpack_contract(
        self,
        user_id: int,
        user_contract_id: str,
        datasets: dict[str, list[dict[str, Any]]],
        *,
        rng: random.Random | None = None,
    ) -> UserContract | None:
        """Atomically unpack a sealed contract into 4 random player cards."""
        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_unpack_contract, user_id, user_contract_id, datasets, rng
            )

        now_utc = datetime.now(timezone.utc)
        async with self._lock:
            data = _read_auctions_file(self.auctions_file)
            for item in data["user_contracts"]:
                if (
                    item.get("user_contract_id") == user_contract_id
                    and int(item["user_id"]) == user_id
                ):
                    if item.get("unpacked"):
                        return None
                    drawn = _draw_random_contract_cards(
                        datasets,
                        preset_cards=item.get("preset_cards"),
                        count=PLAYERS_PER_CONTRACT,
                        rng=rng,
                    )
                    if not drawn:
                        raise AuctionError(
                            "No players exist in the database to unpack this contract yet."
                        )
                    item["unpacked"] = True
                    item["unpacked_cards"] = drawn
                    item["unpacked_at"] = now_utc.isoformat()
                    write_json_atomic(self.auctions_file, data)
                    return self._dict_to_user_contract(item)
            return None
