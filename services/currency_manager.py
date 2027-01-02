"""Persistent Counters (💮) currency balance manager (PostgreSQL + JSON fallback)."""

from __future__ import annotations

import asyncio
import json
import logging
import random
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg

from config import settings
from services.dataset_manager import write_json_atomic

if TYPE_CHECKING:
    from services.database import PostgresDatabase
    from services.user_store import UserStateStore

logger = logging.getLogger(__name__)

CURRENCY_NAME = "Counters"
CURRENCY_SYMBOL = "💮"


class CurrencyError(RuntimeError):
    """Raised when reading or updating Counters balances fails."""


@dataclass(frozen=True)
class SpendResult:
    """Outcome of attempting to spend Counters (💮)."""

    success: bool
    balance: int
    amount: int


def format_counters(amount: int) -> str:
    """Format Counters amount nicely with symbol (e.g., `1,250 💮`)."""
    return f"{int(amount):,} {CURRENCY_SYMBOL}"


def roll_bonus_counters(
    *,
    probability: float = 0.35,
    min_amount: int = 20,
    max_amount: int = 50,
    rng: random.Random | Any = None,
) -> int | None:
    """Occasionally award bonus Counters in `[min_amount, max_amount]` (`20–50 💮`)."""
    rand = rng or random
    if rand.random() >= probability:
        return None
    return int(rand.randint(min_amount, max_amount))


def _read_balances_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"users": {}}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CurrencyError(f"Unable to read balances file '{path.name}': {exc}") from exc

    if not raw.strip():
        return {"users": {}}

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CurrencyError(f"Corrupted JSON in '{path.name}': {exc}") from exc

    if not isinstance(data, dict) or not isinstance(data.get("users"), dict):
        raise CurrencyError(f"Invalid structure in '{path.name}'.")
    return data


class CurrencyManager:
    """Manages persistent per-user Counters (💮) cash balances."""

    def __init__(
        self,
        *,
        balances_file: Path | None = None,
        db: PostgresDatabase | None = None,
        user_store: UserStateStore | None = None,
    ) -> None:
        self.db = db
        self.user_store = user_store
        self.balances_file = (balances_file or settings.user_balances_file).resolve()
        self._lock = asyncio.Lock()

    def ensure_initialized(self) -> None:
        """Ensure PostgreSQL schema exists or create local `user_balances.json`."""
        if self.user_store is not None:
            self.user_store.ensure_initialized()
            return
        if self.db is not None:
            self.db.ensure_schema()
            return
        self.balances_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.balances_file.exists():
            write_json_atomic(self.balances_file, {"users": {}})

    def _pg_get_balance(self, user_id: int) -> int:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT balance FROM user_balances WHERE user_id = %s",
                        (user_id,),
                    )
                    row = cur.fetchone()
                    return int(row[0]) if row else 0
        except psycopg.Error as exc:
            raise CurrencyError(f"Failed reading balance from DB: {exc}") from exc

    async def get_balance(self, user_id: int) -> int:
        """Return user's current Counters (💮) balance."""
        if self.user_store is not None:
            user_obj = await self.user_store.get_user(user_id)
            return max(0, int(user_obj.get("counters", 0)))
        if self.db is not None:
            return await asyncio.to_thread(self._pg_get_balance, user_id)

        async with self._lock:
            data = _read_balances_file(self.balances_file)
            entry = data["users"].get(str(user_id))
            if not isinstance(entry, dict):
                return 0
            return max(0, int(entry.get("balance", 0)))

    def _pg_add_cash(
        self, user_id: int, amount: int, clean_username: str | None
    ) -> int:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO user_balances (user_id, username, balance, updated_at)
                        VALUES (%s, %s, %s, NOW())
                        ON CONFLICT (user_id) DO UPDATE SET
                            balance = user_balances.balance + EXCLUDED.balance,
                            username = COALESCE(EXCLUDED.username, user_balances.username),
                            updated_at = NOW()
                        RETURNING balance
                        """,
                        (user_id, clean_username, amount),
                    )
                    row = cur.fetchone()
                conn.commit()
            assert row is not None
            return int(row[0])
        except psycopg.Error as exc:
            raise CurrencyError(f"Failed adding cash in DB: {exc}") from exc

    async def add_cash(
        self,
        user_id: int,
        amount: int,
        *,
        username: str | None = None,
        instant: bool = False,
    ) -> int:
        """Add positive `amount` Counters to `user_id` and return the new balance."""
        if amount <= 0:
            raise ValueError("Amount to add must be a positive integer.")
        clean_username = username.lstrip("@").strip() if username else None
        if self.user_store is not None:
            user_obj = await self.user_store.get_user(user_id)
            if clean_username:
                user_obj["username"] = clean_username
            new_bal = max(0, int(user_obj.get("counters", 0))) + int(amount)
            user_obj["counters"] = new_bal
            self.user_store.mark_dirty(user_id)
            if instant:
                await self.user_store.instant_flush_user(user_id)
            return new_bal
        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_add_cash, user_id, int(amount), clean_username
            )

        async with self._lock:
            data = _read_balances_file(self.balances_file)
            uid_str = str(user_id)
            entry = data["users"].setdefault(uid_str, {"balance": 0})
            if clean_username:
                entry["username"] = clean_username
            new_bal = max(0, int(entry.get("balance", 0))) + int(amount)
            entry["balance"] = new_bal
            entry["updated_at"] = datetime.now(timezone.utc).isoformat()
            write_json_atomic(self.balances_file, data)
            return new_bal

    def _pg_try_spend(
        self, user_id: int, amount: int, clean_username: str | None
    ) -> SpendResult:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE user_balances
                        SET balance = balance - %s,
                            username = COALESCE(%s, username),
                            updated_at = NOW()
                        WHERE user_id = %s AND balance >= %s
                        RETURNING balance
                        """,
                        (amount, clean_username, user_id, amount),
                    )
                    row = cur.fetchone()
                    if row is not None:
                        conn.commit()
                        return SpendResult(
                            success=True, balance=int(row[0]), amount=amount
                        )

                    cur.execute(
                        "SELECT balance FROM user_balances WHERE user_id = %s",
                        (user_id,),
                    )
                    bal_row = cur.fetchone()
                    current = int(bal_row[0]) if bal_row else 0
                conn.rollback()
            return SpendResult(success=False, balance=current, amount=amount)
        except psycopg.Error as exc:
            raise CurrencyError(f"Failed spending Counters in DB: {exc}") from exc

    async def try_spend(
        self,
        user_id: int,
        amount: int,
        *,
        username: str | None = None,
    ) -> SpendResult:
        """Atomically deduct `amount` if `user_id` has enough Counters."""
        if amount < 0:
            raise ValueError("Spend amount cannot be negative.")
        clean_username = username.lstrip("@").strip() if username else None
        if amount == 0:
            return SpendResult(
                success=True, balance=await self.get_balance(user_id), amount=0
            )
        if self.user_store is not None:
            user_obj = await self.user_store.get_user(user_id)
            current = max(0, int(user_obj.get("counters", 0)))
            if current < amount:
                return SpendResult(success=False, balance=current, amount=amount)
            new_bal = current - int(amount)
            user_obj["counters"] = new_bal
            if clean_username:
                user_obj["username"] = clean_username
            self.user_store.mark_dirty(user_id)
            return SpendResult(success=True, balance=new_bal, amount=amount)
        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_try_spend, user_id, int(amount), clean_username
            )

        async with self._lock:
            data = _read_balances_file(self.balances_file)
            uid_str = str(user_id)
            entry = data["users"].get(uid_str)
            current = max(0, int(entry.get("balance", 0))) if isinstance(entry, dict) else 0
            if current < amount:
                return SpendResult(success=False, balance=current, amount=amount)
            new_bal = current - amount
            assert isinstance(entry, dict)
            entry["balance"] = new_bal
            if clean_username:
                entry["username"] = clean_username
            entry["updated_at"] = datetime.now(timezone.utc).isoformat()
            write_json_atomic(self.balances_file, data)
            return SpendResult(success=True, balance=new_bal, amount=amount)
