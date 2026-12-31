"""Persistent owner and promoted-admin authorization service."""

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

from config import settings
from services.dataset_manager import write_json_atomic

if TYPE_CHECKING:
    from services.database import PostgresDatabase

logger = logging.getLogger(__name__)


class AdminStorageError(RuntimeError):
    """Raised when reading or updating the persistent admin registry fails."""


@dataclass(frozen=True)
class AdminActionResult:
    """Result returned by promote/demote operations."""

    status: str  # "promoted", "already_admin", "already_owner", "demoted", "not_admin", "cannot_demote_owner"
    record: dict[str, Any] | None = None


def _read_admins_file(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AdminStorageError(f"Unable to read admins store '{path.name}': {exc}") from exc

    if not raw.strip():
        return []

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AdminStorageError(f"Corrupted JSON in admins store '{path.name}': {exc}") from exc

    if isinstance(data, dict):
        admins = data.get("admins", [])
    elif isinstance(data, list):
        admins = data
    else:
        raise AdminStorageError(f"Invalid format in '{path.name}'.")

    if not isinstance(admins, list):
        raise AdminStorageError(f"Invalid 'admins' list in '{path.name}'.")
    return [entry for entry in admins if isinstance(entry, dict) and "user_id" in entry]


class AdminManager:
    """Manages bot owner checks and persistent promoted administrators."""

    def __init__(
        self,
        *,
        owner_id: int | None = None,
        admins_file: Path | None = None,
        db: PostgresDatabase | None = None,
    ) -> None:
        self.db = db
        self.owner_id = settings.owner_id if owner_id is None else owner_id
        self.admins_file = (admins_file or settings.admins_file).resolve()
        self._lock = asyncio.Lock()

    def ensure_initialized(self) -> None:
        """Ensure PostgreSQL schema exists or create local `admins.json`."""
        if self.db is not None:
            self.db.ensure_schema()
            return
        self.admins_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.admins_file.exists():
            write_json_atomic(self.admins_file, {"admins": []})
            logger.info("Initialized empty admins store: %s", self.admins_file.name)

    def is_owner(self, user_id: int | None) -> bool:
        """Return True only if `user_id` matches the configured `OWNER_ID`."""
        return self.owner_id is not None and user_id is not None and user_id == self.owner_id

    def _pg_is_admin(self, user_id: int) -> bool:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT 1 FROM bot_admins WHERE user_id = %s LIMIT 1",
                        (user_id,),
                    )
                    return cur.fetchone() is not None
        except psycopg.Error as exc:
            raise AdminStorageError(f"Failed checking admin status in DB: {exc}") from exc

    def _pg_list_admins(self) -> list[dict[str, Any]]:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT user_id, username, name, promoted_by, promoted_at
                        FROM bot_admins
                        ORDER BY promoted_at ASC
                        """
                    )
                    return [
                        {
                            "user_id": int(uid),
                            "username": uname,
                            "name": name,
                            "promoted_by": int(pby) if pby is not None else None,
                            "promoted_at": pat.isoformat() if pat else None,
                        }
                        for uid, uname, name, pby, pat in cur.fetchall()
                    ]
        except psycopg.Error as exc:
            raise AdminStorageError(f"Failed listing admins from DB: {exc}") from exc

    def _pg_get_admin_by_username(self, clean: str) -> dict[str, Any] | None:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT user_id, username, name, promoted_by, promoted_at
                        FROM bot_admins
                        WHERE LOWER(COALESCE(username, '')) = %s
                        LIMIT 1
                        """,
                        (clean,),
                    )
                    row = cur.fetchone()
                    if not row:
                        return None
                    uid, uname, name, pby, pat = row
                    return {
                        "user_id": int(uid),
                        "username": uname,
                        "name": name,
                        "promoted_by": int(pby) if pby is not None else None,
                        "promoted_at": pat.isoformat() if pat else None,
                    }
        except psycopg.Error as exc:
            raise AdminStorageError(f"Failed looking up admin in DB: {exc}") from exc

    def _pg_promote(
        self,
        user_id: int,
        clean_username: str | None,
        clean_name: str | None,
        promoted_by: int | None,
    ) -> AdminActionResult:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO bot_admins (user_id, username, name, promoted_by, promoted_at)
                        VALUES (%s, %s, %s, %s, NOW())
                        ON CONFLICT (user_id) DO UPDATE SET
                            username = COALESCE(EXCLUDED.username, bot_admins.username),
                            name = COALESCE(EXCLUDED.name, bot_admins.name)
                        RETURNING user_id, username, name, promoted_by, promoted_at, (xmax = 0) AS inserted
                        """,
                        (user_id, clean_username, clean_name, promoted_by),
                    )
                    uid, uname, name, pby, pat, inserted = cur.fetchone()
                conn.commit()
            record = {
                "user_id": int(uid),
                "username": uname,
                "name": name,
                "promoted_by": int(pby) if pby is not None else None,
                "promoted_at": pat.isoformat() if pat else None,
            }
            if inserted:
                logger.info("Promoted user_id=%s in PostgreSQL", user_id)
                return AdminActionResult(status="promoted", record=record)
            return AdminActionResult(status="already_admin", record=record)
        except psycopg.Error as exc:
            raise AdminStorageError(f"Failed promoting admin in DB: {exc}") from exc

    def _pg_demote(self, user_id: int) -> AdminActionResult:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        DELETE FROM bot_admins
                        WHERE user_id = %s
                        RETURNING user_id, username, name, promoted_by, promoted_at
                        """,
                        (user_id,),
                    )
                    row = cur.fetchone()
                conn.commit()
            if not row:
                return AdminActionResult(status="not_admin")
            uid, uname, name, pby, pat = row
            record = {
                "user_id": int(uid),
                "username": uname,
                "name": name,
                "promoted_by": int(pby) if pby is not None else None,
                "promoted_at": pat.isoformat() if pat else None,
            }
            logger.info("Demoted user_id=%s in PostgreSQL", user_id)
            return AdminActionResult(status="demoted", record=record)
        except psycopg.Error as exc:
            raise AdminStorageError(f"Failed demoting admin in DB: {exc}") from exc

    async def is_admin(self, user_id: int | None) -> bool:
        """Return True if `user_id` is the owner or a currently promoted admin."""
        if user_id is None:
            return False
        if self.is_owner(user_id):
            return True
        if self.db is not None:
            return await asyncio.to_thread(self._pg_is_admin, user_id)
        async with self._lock:
            admins = _read_admins_file(self.admins_file)
            return any(int(entry["user_id"]) == user_id for entry in admins)

    async def list_admins(self) -> list[dict[str, Any]]:
        """Return a copy of all promoted admin records."""
        if self.db is not None:
            return await asyncio.to_thread(self._pg_list_admins)
        async with self._lock:
            return copy.deepcopy(_read_admins_file(self.admins_file))

    async def get_admin_by_username(self, username: str) -> dict[str, Any] | None:
        """Find a promoted admin record by case-insensitive Telegram username."""
        clean = username.lstrip("@").strip().casefold()
        if not clean:
            return None
        if self.db is not None:
            return await asyncio.to_thread(self._pg_get_admin_by_username, clean)
        async with self._lock:
            admins = _read_admins_file(self.admins_file)
            for entry in admins:
                stored_uname = str(entry.get("username") or "").lstrip("@").strip().casefold()
                if stored_uname and stored_uname == clean:
                    return copy.deepcopy(entry)
        return None

    async def promote(
        self,
        user_id: int,
        *,
        username: str | None = None,
        full_name: str | None = None,
        promoted_by: int | None = None,
    ) -> AdminActionResult:
        """Promote a Telegram user ID to administrator and persist atomically."""
        if self.is_owner(user_id):
            return AdminActionResult(status="already_owner")

        clean_username = username.lstrip("@").strip() if username else None
        clean_name = " ".join(full_name.split()) if full_name else None

        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_promote, user_id, clean_username, clean_name, promoted_by
            )

        async with self._lock:
            admins = _read_admins_file(self.admins_file)
            for entry in admins:
                if int(entry["user_id"]) == user_id:
                    updated = False
                    if clean_username and entry.get("username") != clean_username:
                        entry["username"] = clean_username
                        updated = True
                    if clean_name and entry.get("name") != clean_name:
                        entry["name"] = clean_name
                        updated = True
                    if updated:
                        write_json_atomic(self.admins_file, {"admins": admins})
                    return AdminActionResult(
                        status="already_admin", record=copy.deepcopy(entry)
                    )

            record: dict[str, Any] = {
                "user_id": user_id,
                "username": clean_username,
                "name": clean_name,
                "promoted_by": promoted_by,
                "promoted_at": datetime.now(timezone.utc).isoformat(),
            }
            admins.append(record)
            write_json_atomic(self.admins_file, {"admins": admins})
            logger.info("Promoted user_id=%s to admin by owner_id=%s", user_id, promoted_by)
            return AdminActionResult(status="promoted", record=copy.deepcopy(record))

    async def demote(self, user_id: int) -> AdminActionResult:
        """Revoke administrator permissions for a promoted Telegram user ID."""
        if self.is_owner(user_id):
            return AdminActionResult(status="cannot_demote_owner")

        if self.db is not None:
            return await asyncio.to_thread(self._pg_demote, user_id)

        async with self._lock:
            admins = _read_admins_file(self.admins_file)
            remaining: list[dict[str, Any]] = []
            removed: dict[str, Any] | None = None
            for entry in admins:
                if int(entry["user_id"]) == user_id and removed is None:
                    removed = entry
                else:
                    remaining.append(entry)

            if removed is None:
                return AdminActionResult(status="not_admin")

            write_json_atomic(self.admins_file, {"admins": remaining})
            logger.info("Demoted user_id=%s from admin", user_id)
            return AdminActionResult(status="demoted", record=copy.deepcopy(removed))
