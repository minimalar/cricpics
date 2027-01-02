"""Clubhouse squad manager (Cricket: up to 11 Starting XI + 1 Impact Player + 3 Substitutes)."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import psycopg
from psycopg.types.json import Jsonb

from config import settings
from services.dataset_manager import write_json_atomic
from utils.validators import canonical_name_key, normalize_format, normalize_name

if TYPE_CHECKING:
    from services.database import PostgresDatabase

logger = logging.getLogger(__name__)

MAX_STARTING_XI = 11
MAX_IMPACT_PLAYERS = 1
MAX_SUBSTITUTES = 3

SlotType = Literal["xi", "impact", "sub"]


class ClubhouseError(RuntimeError):
    """Raised on Clubhouse squad persistence or validation failures."""


def _read_clubhouse_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"squads": {}}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ClubhouseError(f"Unable to read clubhouse store '{path.name}': {exc}") from exc

    if not raw.strip():
        return {"squads": {}}

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ClubhouseError(f"Corrupted JSON in '{path.name}': {exc}") from exc

    if not isinstance(data, dict) or not isinstance(data.get("squads"), dict):
        return {"squads": {}}
    return data


@dataclass
class ClubhouseSquad:
    """User's Cricket Clubhouse roster (11 XI + 1 Impact Player + 3 Subs)."""

    user_id: int
    sport: str = "cricket"
    starting_xi: list[dict[str, str]] = field(default_factory=list)
    impact_player: dict[str, str] | None = None
    substitutes: list[dict[str, str]] = field(default_factory=list)

    def all_keys(self) -> set[tuple[str, str]]:
        keys = {
            (canonical_name_key(item["name"]), item["format"])
            for item in [*self.starting_xi, *self.substitutes]
        }
        if self.impact_player is not None:
            keys.add(
                (canonical_name_key(self.impact_player["name"]), self.impact_player["format"])
            )
        return keys

    def player_format_in_squad(self, player_name: str) -> str | None:
        """Return the format currently assigned for `player_name`, or None if absent."""
        target_key = canonical_name_key(player_name)
        for item in [*self.starting_xi, *self.substitutes]:
            if canonical_name_key(item["name"]) == target_key:
                return item["format"]
        if (
            self.impact_player is not None
            and canonical_name_key(self.impact_player["name"]) == target_key
        ):
            return self.impact_player["format"]
        return None

    def total_selected(self) -> int:
        return (
            len(self.starting_xi)
            + (1 if self.impact_player is not None else 0)
            + len(self.substitutes)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "sport": self.sport,
            "starting_xi": copy.deepcopy(self.starting_xi),
            "impact_player": copy.deepcopy(self.impact_player),
            "substitutes": copy.deepcopy(self.substitutes),
            "limits": {
                "starting_xi": MAX_STARTING_XI,
                "impact_player": MAX_IMPACT_PLAYERS,
                "substitutes": MAX_SUBSTITUTES,
            },
        }


def _clean_card_entry(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    name = normalize_name(str(raw.get("name", "")))
    if not name:
        return None
    try:
        fmt = normalize_format(str(raw.get("format", "")))
    except Exception:
        return None
    return {"name": name, "format": fmt}


class ClubhouseManager:
    """Manages persistent Cricket Clubhouse squads (11 XI + 1 Impact + 3 Substitutes)."""

    def __init__(
        self,
        *,
        clubhouse_file: Path | None = None,
        db: PostgresDatabase | None = None,
    ) -> None:
        self.db = db
        self.clubhouse_file = (clubhouse_file or settings.user_clubhouse_file).resolve()
        self._lock = asyncio.Lock()

    def ensure_initialized(self) -> None:
        """Ensure PostgreSQL tables exist or create local `user_clubhouse.json`."""
        if self.db is not None:
            self.db.ensure_schema()
            return
        self.clubhouse_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.clubhouse_file.exists():
            write_json_atomic(self.clubhouse_file, {"squads": {}})

    def _pg_get_squad(self, user_id: int, sport: str) -> ClubhouseSquad:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT starting_xi, impact_player, substitutes
                        FROM user_clubhouse
                        WHERE user_id = %s AND sport = %s
                        """,
                        (user_id, sport),
                    )
                    row = cur.fetchone()
            if row is None:
                return ClubhouseSquad(user_id=user_id, sport=sport)
            xi = [c for c in (_clean_card_entry(x) for x in (row[0] or [])) if c][:MAX_STARTING_XI]
            imp = _clean_card_entry(row[1])
            subs = [c for c in (_clean_card_entry(x) for x in (row[2] or [])) if c][:MAX_SUBSTITUTES]
            return ClubhouseSquad(
                user_id=user_id,
                sport=sport,
                starting_xi=xi,
                impact_player=imp,
                substitutes=subs,
            )
        except psycopg.Error as exc:
            raise ClubhouseError(f"Failed loading Clubhouse squad: {exc}") from exc

    async def get_squad(
        self, user_id: int, *, sport: str = "cricket"
    ) -> ClubhouseSquad:
        """Load `user_id`'s squad for `sport`."""
        clean_sport = sport.strip().casefold() or "cricket"
        if self.db is not None:
            return await asyncio.to_thread(self._pg_get_squad, user_id, clean_sport)

        key = f"{user_id}:{clean_sport}"
        async with self._lock:
            data = _read_clubhouse_file(self.clubhouse_file)
            raw = data["squads"].get(key)
            if not isinstance(raw, dict):
                return ClubhouseSquad(user_id=user_id, sport=clean_sport)
            xi = [
                c
                for c in (_clean_card_entry(x) for x in raw.get("starting_xi", []))
                if c
            ][:MAX_STARTING_XI]
            imp = _clean_card_entry(raw.get("impact_player"))
            subs = [
                c
                for c in (_clean_card_entry(x) for x in raw.get("substitutes", []))
                if c
            ][:MAX_SUBSTITUTES]
            return ClubhouseSquad(
                user_id=user_id,
                sport=clean_sport,
                starting_xi=xi,
                impact_player=imp,
                substitutes=subs,
            )

    def _pg_save_squad(self, squad: ClubhouseSquad) -> ClubhouseSquad:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO user_clubhouse (
                            user_id, sport, starting_xi, impact_player, substitutes, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, NOW())
                        ON CONFLICT (user_id, sport) DO UPDATE SET
                            starting_xi = EXCLUDED.starting_xi,
                            impact_player = EXCLUDED.impact_player,
                            substitutes = EXCLUDED.substitutes,
                            updated_at = NOW()
                        """,
                        (
                            squad.user_id,
                            squad.sport,
                            Jsonb(squad.starting_xi),
                            Jsonb(squad.impact_player) if squad.impact_player is not None else None,
                            Jsonb(squad.substitutes),
                        ),
                    )
                conn.commit()
            return squad
        except psycopg.Error as exc:
            raise ClubhouseError(f"Failed saving Clubhouse squad: {exc}") from exc

    async def save_squad(self, squad: ClubhouseSquad) -> ClubhouseSquad:
        """Persist `squad` changes."""
        if self.db is not None:
            return await asyncio.to_thread(self._pg_save_squad, squad)

        key = f"{squad.user_id}:{squad.sport}"
        async with self._lock:
            data = _read_clubhouse_file(self.clubhouse_file)
            payload = squad.to_dict()
            payload["updated_at"] = datetime.now(timezone.utc).isoformat()
            data["squads"][key] = payload
            write_json_atomic(self.clubhouse_file, data)
            return squad

    async def assign_card(
        self,
        user_id: int,
        *,
        slot_type: SlotType,
        player_name: str,
        fmt: str,
        owned_cards: list[dict[str, Any]],
        sport: str = "cricket",
    ) -> ClubhouseSquad:
        """Assign an owned `(player_name, fmt)` card into Starting XI, Impact Player, or Substitutes."""
        norm_fmt = normalize_format(fmt)
        target_key = canonical_name_key(player_name)

        matched_owned = next(
            (
                card
                for card in owned_cards
                if str(card.get("format", "")).casefold() == norm_fmt
                and canonical_name_key(str(card.get("name", ""))) == target_key
            ),
            None,
        )
        if matched_owned is None:
            raise ClubhouseError("You can only place cards that you own into your Clubhouse.")

        canonical_card = {
            "name": str(matched_owned.get("name", player_name)).strip(),
            "format": norm_fmt,
        }

        squad = await self.get_squad(user_id, sport=sport)
        existing_fmt = squad.player_format_in_squad(canonical_card["name"])
        if existing_fmt is not None and existing_fmt != norm_fmt:
            raise ClubhouseError(
                f"{canonical_card['name']} ({existing_fmt.upper()}) is already in your Clubhouse! "
                f"Only one format per player is allowed — remove {existing_fmt.upper()} first to switch."
            )

        # Remove from any existing role first so moving between XI/Impact/Sub is seamless.
        squad.starting_xi = [
            c
            for c in squad.starting_xi
            if not (canonical_name_key(c["name"]) == target_key and c["format"] == norm_fmt)
        ]
        squad.substitutes = [
            c
            for c in squad.substitutes
            if not (canonical_name_key(c["name"]) == target_key and c["format"] == norm_fmt)
        ]
        if (
            squad.impact_player is not None
            and canonical_name_key(squad.impact_player["name"]) == target_key
            and squad.impact_player["format"] == norm_fmt
        ):
            squad.impact_player = None

        if slot_type == "xi":
            if len(squad.starting_xi) >= MAX_STARTING_XI:
                raise ClubhouseError(
                    f"Starting XI is full ({MAX_STARTING_XI}/{MAX_STARTING_XI}). Remove a player first."
                )
            squad.starting_xi.append(canonical_card)
        elif slot_type == "impact":
            squad.impact_player = canonical_card
        elif slot_type == "sub":
            if len(squad.substitutes) >= MAX_SUBSTITUTES:
                raise ClubhouseError(
                    f"Substitutes bench is full ({MAX_SUBSTITUTES}/{MAX_SUBSTITUTES}). Remove a sub first."
                )
            squad.substitutes.append(canonical_card)
        else:
            raise ClubhouseError(f"Unsupported squad slot: {slot_type!r}")

        return await self.save_squad(squad)

    async def remove_card(
        self,
        user_id: int,
        *,
        player_name: str,
        fmt: str,
        sport: str = "cricket",
    ) -> ClubhouseSquad:
        """Remove a card from any slot in the user's Clubhouse squad."""
        norm_fmt = normalize_format(fmt)
        target_key = canonical_name_key(player_name)
        squad = await self.get_squad(user_id, sport=sport)

        squad.starting_xi = [
            c
            for c in squad.starting_xi
            if not (canonical_name_key(c["name"]) == target_key and c["format"] == norm_fmt)
        ]
        squad.substitutes = [
            c
            for c in squad.substitutes
            if not (canonical_name_key(c["name"]) == target_key and c["format"] == norm_fmt)
        ]
        if (
            squad.impact_player is not None
            and canonical_name_key(squad.impact_player["name"]) == target_key
            and squad.impact_player["format"] == norm_fmt
        ):
            squad.impact_player = None

        return await self.save_squad(squad)

    async def clear_squad(
        self, user_id: int, *, sport: str = "cricket"
    ) -> ClubhouseSquad:
        """Clear all cards from `user_id`'s Clubhouse squad."""
        clean_sport = sport.strip().casefold() or "cricket"
        return await self.save_squad(ClubhouseSquad(user_id=user_id, sport=clean_sport))
