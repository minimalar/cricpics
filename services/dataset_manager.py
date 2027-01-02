"""Safe, format-isolated JSON dataset reading and atomic writing utilities."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
from psycopg.types.json import Jsonb

from config import FORMAT_FILES, SUPPORTED_FORMATS, settings
from utils.validators import (
    canonical_name_key,
    normalize_format,
    validate_player_record,
)

if TYPE_CHECKING:
    from services.database import PostgresDatabase

logger = logging.getLogger(__name__)


def _clean_num(val: Any) -> int | float:
    num = float(val)
    return int(num) if num.is_integer() else round(num, 2)


def _row_to_player_record(row: tuple[Any, ...]) -> dict[str, Any]:
    name, image, home_ground, batting_positions, bowling, wicketkeeping, fielding = row
    return {
        "name": str(name),
        "image": str(image or ""),
        "home_ground": str(home_ground or "Wankhede").strip() or "Wankhede",
        "batting_positions": dict(batting_positions),
        "bowling": dict(bowling),
        "wicketkeeping": _clean_num(wicketkeeping),
        "fielding": _clean_num(fielding),
    }


class DatasetError(RuntimeError):
    """Raised when reading or writing a player dataset fails."""


class DuplicatePlayerError(DatasetError):
    """Raised when attempting to add a duplicate player within the same format."""


class PlayerNotFoundError(DatasetError):
    """Raised when a target player does not exist in the specified format."""


def write_json_atomic(path: Path, data: Any) -> None:
    """Write JSON atomically via a temporary file in the same directory + `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".tmp_{path.stem}_{uuid.uuid4().hex[:8]}.json"
    try:
        with tmp_path.open("w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except OSError as exc:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise DatasetError(f"Failed to safely write dataset '{path.name}': {exc}") from exc


def read_json_file(path: Path) -> list[dict[str, Any]]:
    """Read and validate a format JSON dataset file."""
    if not path.exists():
        return []
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise DatasetError(f"Unable to read dataset '{path.name}': {exc}") from exc

    if not raw_text.strip():
        return []

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise DatasetError(f"Corrupted JSON in dataset '{path.name}': {exc}") from exc

    if not isinstance(data, list):
        raise DatasetError(
            f"Dataset '{path.name}' must contain a JSON array of player records."
        )
    return data


class DatasetManager:
    """Manages format-isolated player datasets in PostgreSQL (or local JSON fallback)."""

    def __init__(
        self,
        datasets_dir: Path | None = None,
        *,
        db: PostgresDatabase | None = None,
    ) -> None:
        self.db = db
        self.datasets_dir: Path = (datasets_dir or settings.datasets_dir).resolve()
        self._locks: dict[str, asyncio.Lock] = {
            fmt: asyncio.Lock() for fmt in SUPPORTED_FORMATS
        }

    def get_dataset_path(self, fmt: str) -> Path:
        """Return the dataset file path for a validated cricket format."""
        normalized = normalize_format(fmt)
        return self.datasets_dir / FORMAT_FILES[normalized]

    def ensure_datasets_exist(self) -> None:
        """Ensure PostgreSQL tables exist (when DB configured) or local empty JSON files."""
        if self.db is not None:
            self.db.ensure_schema()
            return
        self.datasets_dir.mkdir(parents=True, exist_ok=True)
        for fmt in SUPPORTED_FORMATS:
            path = self.get_dataset_path(fmt)
            if not path.exists():
                write_json_atomic(path, [])
                logger.info("Initialized empty dataset: %s", path.name)

    def _pg_read_players(self, normalized: str) -> list[dict[str, Any]]:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT name, image, home_ground, batting_positions, bowling, wicketkeeping, fielding
                        FROM players
                        WHERE format = %s
                        ORDER BY id ASC
                        """,
                        (normalized,),
                    )
                    return [_row_to_player_record(row) for row in cur.fetchall()]
        except psycopg.Error as exc:
            raise DatasetError(f"Failed reading {normalized.upper()} players from DB: {exc}") from exc

    def _pg_read_all_formats(self) -> dict[str, list[dict[str, Any]]]:
        assert self.db is not None
        grouped: dict[str, list[dict[str, Any]]] = {fmt: [] for fmt in SUPPORTED_FORMATS}
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT format, name, image, home_ground, batting_positions, bowling, wicketkeeping, fielding
                        FROM players
                        ORDER BY id ASC
                        """
                    )
                    for fmt, name, image, ground, batting, bowling, wk, fld in cur.fetchall():
                        fmt_key = str(fmt).casefold()
                        if fmt_key in grouped:
                            grouped[fmt_key].append(
                                _row_to_player_record((name, image, ground, batting, bowling, wk, fld))
                            )
            return grouped
        except psycopg.Error as exc:
            raise DatasetError(f"Failed reading datasets from DB: {exc}") from exc

    def _pg_get_player(self, normalized: str, target_key: str) -> dict[str, Any] | None:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT name, image, home_ground, batting_positions, bowling, wicketkeeping, fielding
                        FROM players
                        WHERE format = %s AND name_key = %s
                        LIMIT 1
                        """,
                        (normalized, target_key),
                    )
                    row = cur.fetchone()
                    return _row_to_player_record(row) if row else None
        except psycopg.Error as exc:
            raise DatasetError(f"Failed looking up player in DB: {exc}") from exc

    def _pg_add_player(self, normalized: str, validated: dict[str, Any]) -> dict[str, Any]:
        assert self.db is not None
        target_key = canonical_name_key(validated["name"])
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO players (
                            format, name, name_key, image, home_ground,
                            batting_positions, bowling, wicketkeeping, fielding
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            normalized,
                            validated["name"],
                            target_key,
                            validated["image"],
                            validated["home_ground"],
                            Jsonb(validated["batting_positions"]),
                            Jsonb(validated["bowling"]),
                            float(validated["wicketkeeping"]),
                            float(validated["fielding"]),
                        ),
                    )
                conn.commit()
            logger.info("Saved player '%s' (%s) to PostgreSQL", validated["name"], normalized.upper())
            return copy.deepcopy(validated)
        except psycopg.errors.UniqueViolation as exc:
            raise DuplicatePlayerError(
                f"Player '{validated['name']}' already exists in {normalized.upper()}."
            ) from exc
        except psycopg.Error as exc:
            raise DatasetError(f"Failed saving player to DB: {exc}") from exc

    def _pg_update_player(
        self, normalized: str, source_key: str, current_name: str, validated: dict[str, Any]
    ) -> dict[str, Any]:
        assert self.db is not None
        new_key = canonical_name_key(validated["name"])
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE players
                        SET name = %s,
                            name_key = %s,
                            image = %s,
                            home_ground = %s,
                            batting_positions = %s,
                            bowling = %s,
                            wicketkeeping = %s,
                            fielding = %s,
                            updated_at = NOW()
                        WHERE format = %s AND name_key = %s
                        RETURNING id
                        """,
                        (
                            validated["name"],
                            new_key,
                            validated["image"],
                            validated["home_ground"],
                            Jsonb(validated["batting_positions"]),
                            Jsonb(validated["bowling"]),
                            float(validated["wicketkeeping"]),
                            float(validated["fielding"]),
                            normalized,
                            source_key,
                        ),
                    )
                    row = cur.fetchone()
                if row is None:
                    raise PlayerNotFoundError(
                        f"Player '{current_name}' was not found in {normalized.upper()}."
                    )
                conn.commit()
            logger.info(
                "Updated player '%s' -> '%s' (%s) in PostgreSQL",
                current_name,
                validated["name"],
                normalized.upper(),
            )
            return copy.deepcopy(validated)
        except psycopg.errors.UniqueViolation as exc:
            raise DuplicatePlayerError(
                f"Cannot rename to '{validated['name']}': already exists in {normalized.upper()}."
            ) from exc
        except PlayerNotFoundError:
            raise
        except psycopg.Error as exc:
            raise DatasetError(f"Failed updating player in DB: {exc}") from exc

    def _pg_remove_player(
        self, normalized: str, target_key: str, player_name: str
    ) -> dict[str, Any]:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        DELETE FROM players
                        WHERE format = %s AND name_key = %s
                        RETURNING name, image, home_ground, batting_positions, bowling, wicketkeeping, fielding
                        """,
                        (normalized, target_key),
                    )
                    row = cur.fetchone()
                if row is None:
                    raise PlayerNotFoundError(
                        f"Player '{player_name}' was not found in {normalized.upper()}."
                    )
                conn.commit()
            removed = _row_to_player_record(row)
            logger.info(
                "Removed player '%s' (%s) from PostgreSQL",
                removed["name"],
                normalized.upper(),
            )
            return removed
        except PlayerNotFoundError:
            raise
        except psycopg.Error as exc:
            raise DatasetError(f"Failed removing player from DB: {exc}") from exc

    async def read_players(self, fmt: str) -> list[dict[str, Any]]:
        """Read all player records for a given format."""
        normalized = normalize_format(fmt)
        if self.db is not None:
            return await asyncio.to_thread(self._pg_read_players, normalized)
        path = self.get_dataset_path(normalized)
        async with self._locks[normalized]:
            players = read_json_file(path)
            return copy.deepcopy(players)

    async def read_all_formats(self) -> dict[str, list[dict[str, Any]]]:
        """Read player records across all four formats in canonical order."""
        if self.db is not None:
            return await asyncio.to_thread(self._pg_read_all_formats)
        result: dict[str, list[dict[str, Any]]] = {}
        for fmt in SUPPORTED_FORMATS:
            result[fmt] = await self.read_players(fmt)
        return result

    async def get_player(self, fmt: str, player_name: str) -> dict[str, Any] | None:
        """Return a deep copy of a player's record in `fmt`, or None if absent."""
        normalized = normalize_format(fmt)
        target_key = canonical_name_key(player_name)
        if self.db is not None:
            return await asyncio.to_thread(self._pg_get_player, normalized, target_key)
        players = await self.read_players(normalized)
        for existing in players:
            if canonical_name_key(str(existing.get("name", ""))) == target_key:
                return copy.deepcopy(existing)
        return None

    async def player_exists(self, fmt: str, player_name: str) -> bool:
        """Return True if a player with the same normalized name exists in `fmt`."""
        return (await self.get_player(fmt, player_name)) is not None

    async def add_player(self, fmt: str, record: dict[str, Any]) -> dict[str, Any]:
        """Validate, check duplicates, and persist a player record to `fmt`."""
        normalized = normalize_format(fmt)
        validated = validate_player_record(record)
        if self.db is not None:
            return await asyncio.to_thread(self._pg_add_player, normalized, validated)

        target_key = canonical_name_key(validated["name"])
        path = self.get_dataset_path(normalized)

        async with self._locks[normalized]:
            players = read_json_file(path)
            for existing in players:
                if canonical_name_key(str(existing.get("name", ""))) == target_key:
                    raise DuplicatePlayerError(
                        f"Player '{validated['name']}' already exists in {normalized.upper()}."
                    )

            updated = [*players, validated]
            write_json_atomic(path, updated)
            logger.info(
                "Saved player '%s' to %s (%d total records)",
                validated["name"],
                path.name,
                len(updated),
            )
            return copy.deepcopy(validated)

    async def update_player(
        self, fmt: str, current_name: str, updated_record: dict[str, Any]
    ) -> dict[str, Any]:
        """Update an existing player's record in `fmt`."""
        normalized = normalize_format(fmt)
        validated = validate_player_record(updated_record)
        source_key = canonical_name_key(current_name)
        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_update_player, normalized, source_key, current_name, validated
            )

        new_key = canonical_name_key(validated["name"])
        path = self.get_dataset_path(normalized)

        async with self._locks[normalized]:
            players = read_json_file(path)
            target_idx: int | None = None
            for idx, existing in enumerate(players):
                existing_key = canonical_name_key(str(existing.get("name", "")))
                if existing_key == source_key and target_idx is None:
                    target_idx = idx
                elif new_key != source_key and existing_key == new_key:
                    raise DuplicatePlayerError(
                        f"Cannot rename to '{validated['name']}': already exists in {normalized.upper()}."
                    )

            if target_idx is None:
                raise PlayerNotFoundError(
                    f"Player '{current_name}' was not found in {normalized.upper()}."
                )

            new_players = list(players)
            new_players[target_idx] = validated
            write_json_atomic(path, new_players)
            logger.info(
                "Updated player '%s' -> '%s' in %s",
                current_name,
                validated["name"],
                path.name,
            )
            return copy.deepcopy(validated)

    async def remove_player(self, fmt: str, player_name: str) -> dict[str, Any]:
        """Remove a player's record from `fmt` and return a copy of the removed record."""
        normalized = normalize_format(fmt)
        target_key = canonical_name_key(player_name)
        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_remove_player, normalized, target_key, player_name
            )

        path = self.get_dataset_path(normalized)
        async with self._locks[normalized]:
            players = read_json_file(path)
            removed_record: dict[str, Any] | None = None
            remaining: list[dict[str, Any]] = []
            for existing in players:
                if (
                    removed_record is None
                    and canonical_name_key(str(existing.get("name", ""))) == target_key
                ):
                    removed_record = copy.deepcopy(existing)
                else:
                    remaining.append(existing)

            if removed_record is None:
                raise PlayerNotFoundError(
                    f"Player '{player_name}' was not found in {normalized.upper()}."
                )

            write_json_atomic(path, remaining)
            logger.info(
                "Removed player '%s' from %s (%d remaining records)",
                removed_record["name"],
                path.name,
                len(remaining),
            )
            return removed_record
