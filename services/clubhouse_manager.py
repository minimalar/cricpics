"""Clubhouse squad manager (Cricket: 11 Starting XI + 1 Impact + 4 Subs = 16 cards) & profiles."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import psycopg
from psycopg.types.json import Jsonb

from config import settings
from services.dataset_manager import write_json_atomic
from services.players_registry import MASTER_PLAYERS, get_full_player
from services.user_store import UserStateStore, get_equipped_uids, new_card_uid
from utils.validators import canonical_name_key, normalize_format, normalize_name

if TYPE_CHECKING:
    from services.database import PostgresDatabase
    from services.dataset_manager import DatasetManager

logger = logging.getLogger(__name__)

MAX_STARTING_XI = 11
MAX_IMPACT_PLAYERS = 1
MAX_SUBSTITUTES = 4
MIN_CLUBHOUSE_NAME_LEN = 3
MAX_CLUBHOUSE_NAME_LEN = 24

MIN_WK_RATING_FOR_LEAGUE = 60
MIN_BOWL_RATING_FOR_LEAGUE = 40
MIN_BOWLERS_IN_XI = 5

SlotType = Literal["xi", "impact", "sub"]

DEFAULT_STADIUM_KEY = "wankhede"

STADIUM_CARDS: dict[str, dict[str, Any]] = {
    "wankhede": {
        "key": "wankhede",
        "name": "Wankhede Flat Track",
        "short": "Wankhede",
        "icon": "🏟️",
        "perk": "Flat Deck: Boosts Batters by +15%",
        "bat_mult": 1.15,
        "pace_mult": 0.96,
        "spin_mult": 0.95,
    },
    "chepauk": {
        "key": "chepauk",
        "name": "Chepauk Dustbowl",
        "short": "Chepauk",
        "icon": "🌀",
        "perk": "Turning Track: Boosts Spinners by +15%",
        "bat_mult": 0.95,
        "pace_mult": 0.98,
        "spin_mult": 1.15,
    },
    "perth": {
        "key": "perth",
        "name": "Perth Pace Arena",
        "short": "Perth",
        "icon": "⚡",
        "perk": "Bounce & Carry: Boosts Pace Bowlers by +15%",
        "bat_mult": 0.96,
        "pace_mult": 1.15,
        "spin_mult": 0.92,
    },
    "chinnaswamy": {
        "key": "chinnaswamy",
        "name": "Chinnaswamy Belter",
        "short": "Chinnaswamy",
        "icon": "💥",
        "perk": "Short Boundaries: Boosts Powerplay & Lofted Hitting (+15% Batters)",
        "bat_mult": 1.15,
        "pace_mult": 0.94,
        "spin_mult": 0.94,
    },
    "lords": {
        "key": "lords",
        "name": "Lord's Slope",
        "short": "Lord's",
        "icon": "🎯",
        "perk": "Seam & Control: Balanced +10% All-Round Discipline",
        "bat_mult": 1.05,
        "pace_mult": 1.10,
        "spin_mult": 1.05,
    },
}

_PROFANITY_TOKENS = frozenset(
    {
        "fuck",
        "fucker",
        "fucking",
        "shit",
        "bitch",
        "asshole",
        "bastard",
        "cunt",
        "dick",
        "cock",
        "pussy",
        "whore",
        "slut",
        "nigger",
        "nigga",
        "faggot",
        "motherfucker",
        "madarchod",
        "behenchod",
        "bhenchod",
        "chutiya",
        "randi",
        "gandu",
        "porn",
        "xxx",
        "rape",
        "penis",
        "vagina",
    }
)
_PROFANITY_SUBSTRINGS = (
    "fuck",
    "bitch",
    "cunt",
    "nigger",
    "nigga",
    "faggot",
    "motherfucker",
    "madarchod",
    "behenchod",
    "chutiya",
    "asshole",
)


class ClubhouseError(RuntimeError):
    """Raised on Clubhouse squad persistence or validation failures."""


def validate_clubhouse_name(raw_name: str) -> str:
    """Validate and normalize a Clubhouse name (3-24 alnum+spaces, profanity-filtered)."""
    cleaned = " ".join(str(raw_name or "").strip().split())
    if not cleaned:
        raise ClubhouseError("Clubhouse name cannot be empty.")
    if len(cleaned) < MIN_CLUBHOUSE_NAME_LEN or len(cleaned) > MAX_CLUBHOUSE_NAME_LEN:
        raise ClubhouseError(
            f"Clubhouse name must be {MIN_CLUBHOUSE_NAME_LEN}-{MAX_CLUBHOUSE_NAME_LEN} characters long."
        )
    if not re.fullmatch(r"[A-Za-z0-9 ]+", cleaned):
        raise ClubhouseError(
            "Clubhouse name can contain only letters, numbers, and spaces."
        )

    lowered = cleaned.casefold()
    tokens = lowered.split()
    compact = lowered.replace(" ", "")
    for token in tokens:
        if token in _PROFANITY_TOKENS:
            raise ClubhouseError(
                "Please choose an appropriate Clubhouse name without offensive words."
            )
    for bad in _PROFANITY_SUBSTRINGS:
        if bad in compact:
            raise ClubhouseError(
                "Please choose an appropriate Clubhouse name without offensive words."
            )
    return cleaned


def clubhouse_compact_key(name: str) -> str:
    """Canonical space-stripped casefolded Clubhouse key so spaced/unspaced names share uniqueness."""
    return re.sub(r"\s+", "", str(name or "")).casefold()


def get_stadium_meta(stadium_key: str | None) -> dict[str, Any]:
    """Return stadium metadata safely, defaulting to Wankhede."""
    key = str(stadium_key or DEFAULT_STADIUM_KEY).strip().casefold()
    return STADIUM_CARDS.get(key, STADIUM_CARDS[DEFAULT_STADIUM_KEY])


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


def _read_profiles_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"profiles": {}}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ClubhouseError(f"Unable to read user profiles store '{path.name}': {exc}") from exc

    if not raw.strip():
        return {"profiles": {}}

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ClubhouseError(f"Corrupted JSON in '{path.name}': {exc}") from exc

    if not isinstance(data, dict) or not isinstance(data.get("profiles"), dict):
        return {"profiles": {}}
    return data


@dataclass
class UserProfile:
    """Persistent manager identity: custom Clubhouse Name + Home Stadium Card."""

    user_id: int
    username: str | None = None
    clubhouse_name: str | None = None
    home_stadium: str = DEFAULT_STADIUM_KEY
    updated_at: str | None = None

    @property
    def stadium_meta(self) -> dict[str, Any]:
        return get_stadium_meta(self.home_stadium)

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "username": self.username,
            "clubhouse_name": self.clubhouse_name,
            "home_stadium": self.stadium_meta["key"],
            "stadium": self.stadium_meta,
            "updated_at": self.updated_at,
        }


@dataclass
class ClubhouseSquad:
    """User's Cricket Clubhouse roster (11 XI + 1 Impact Player + 4 Subs = 16 cards)."""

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

    def equipped_uids(self) -> set[str]:
        """Return all card instance `uid`s currently equipped across XI, Impact, and Subs."""
        return get_equipped_uids(
            {
                "playing_xi": self.starting_xi,
                "impact_player": self.impact_player,
                "substitutes": self.substitutes,
            }
        )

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
    entry: dict[str, str] = {"name": name, "format": fmt}
    if raw.get("uid"):
        entry["uid"] = str(raw["uid"])
    return entry


class ClubhouseManager:
    """Manages Cricket Clubhouse squads (11 XI + 1 Impact + 4 Subs) and manager profiles."""

    def __init__(
        self,
        *,
        clubhouse_file: Path | None = None,
        profiles_file: Path | None = None,
        db: PostgresDatabase | None = None,
        user_store: UserStateStore | None = None,
    ) -> None:
        self.db = db
        self.user_store = user_store
        self.clubhouse_file = (clubhouse_file or settings.user_clubhouse_file).resolve()
        self.profiles_file = (profiles_file or settings.user_profiles_file).resolve()
        self._lock = asyncio.Lock()

    def ensure_initialized(self) -> None:
        """Ensure PostgreSQL tables exist or create local JSON stores."""
        if self.user_store is not None:
            self.user_store.ensure_initialized()
            return
        if self.db is not None:
            self.db.ensure_schema()
            return
        self.clubhouse_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.clubhouse_file.exists():
            write_json_atomic(self.clubhouse_file, {"squads": {}})
        self.profiles_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.profiles_file.exists():
            write_json_atomic(self.profiles_file, {"profiles": {}})

    # --- Profile management (Clubhouse Name) ---

    async def get_equipped_uids(self, user_id: int, *, sport: str = "cricket") -> set[str]:
        """Collect all card `uid`s currently equipped in `user_id`'s Clubhouse."""
        squad = await self.get_squad(user_id, sport=sport)
        return squad.equipped_uids()

    def _pg_get_profile(self, user_id: int) -> UserProfile | None:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT user_id, username, clubhouse_name, home_stadium, updated_at
                        FROM user_profiles
                        WHERE user_id = %s
                        """,
                        (user_id,),
                    )
                    row = cur.fetchone()
            if row is None:
                return None
            return UserProfile(
                user_id=int(row[0]),
                username=row[1],
                clubhouse_name=row[2],
                home_stadium=get_stadium_meta(row[3])["key"],
                updated_at=row[4].isoformat() if row[4] else None,
            )
        except psycopg.Error as exc:
            raise ClubhouseError(f"Failed loading user profile: {exc}") from exc

    async def get_profile(self, user_id: int) -> UserProfile | None:
        """Fetch manager profile (`clubhouse_name`) or None if uninitialized."""
        if self.user_store is not None:
            user_obj = await self.user_store.get_user(user_id)
            if not user_obj.get("clubhouse_name") and not user_obj.get("username"):
                return None
            return UserProfile(
                user_id=user_id,
                username=user_obj.get("username"),
                clubhouse_name=user_obj.get("clubhouse_name"),
            )
        if self.db is not None:
            return await asyncio.to_thread(self._pg_get_profile, user_id)

        async with self._lock:
            data = _read_profiles_file(self.profiles_file)
            raw = data["profiles"].get(str(user_id))
            if not isinstance(raw, dict):
                return None
            return UserProfile(
                user_id=user_id,
                username=raw.get("username"),
                clubhouse_name=raw.get("clubhouse_name"),
                home_stadium=get_stadium_meta(raw.get("home_stadium"))["key"],
                updated_at=raw.get("updated_at"),
            )

    def _pg_set_clubhouse_name(
        self, user_id: int, clubhouse_name: str, username: str | None
    ) -> UserProfile:
        assert self.db is not None
        compact_target = clubhouse_compact_key(clubhouse_name)
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT clubhouse_name FROM user_profiles WHERE user_id = %s",
                        (user_id,),
                    )
                    own_row = cur.fetchone()
                    if own_row is not None and str(own_row[0] or "").strip():
                        raise ClubhouseError(
                            f"Clubhouse name is already locked as '{own_row[0]}' and cannot be changed."
                        )
                    cur.execute(
                        """
                        SELECT user_id FROM user_profiles
                        WHERE LOWER(REGEXP_REPLACE(clubhouse_name, E'\\\\s+', '', 'g')) = %s
                          AND user_id <> %s
                        LIMIT 1
                        """,
                        (compact_target, user_id),
                    )
                    if cur.fetchone() is not None:
                        raise ClubhouseError(
                            f"Clubhouse name '{clubhouse_name}' is already owned! Pick another name."
                        )
                    cur.execute(
                        """
                        INSERT INTO user_profiles (
                            user_id, username, clubhouse_name, home_stadium, updated_at
                        )
                        VALUES (%s, %s, %s, %s, NOW())
                        ON CONFLICT (user_id) DO UPDATE SET
                            username = COALESCE(EXCLUDED.username, user_profiles.username),
                            clubhouse_name = EXCLUDED.clubhouse_name,
                            updated_at = NOW()
                        RETURNING user_id, username, clubhouse_name, home_stadium, updated_at
                        """,
                        (user_id, username, clubhouse_name, DEFAULT_STADIUM_KEY),
                    )
                    row = cur.fetchone()
                conn.commit()
            return UserProfile(
                user_id=int(row[0]),
                username=row[1],
                clubhouse_name=row[2],
                home_stadium=get_stadium_meta(row[3])["key"],
                updated_at=row[4].isoformat() if row[4] else None,
            )
        except ClubhouseError:
            raise
        except psycopg.Error as exc:
            raise ClubhouseError(f"Failed saving Clubhouse name: {exc}") from exc

    async def set_clubhouse_name(
        self,
        user_id: int,
        clubhouse_name: str,
        *,
        username: str | None = None,
    ) -> UserProfile:
        """Set once (immutable thereafter), validating space-insensitive uniqueness."""
        cleaned = validate_clubhouse_name(clubhouse_name)
        compact_target = clubhouse_compact_key(cleaned)
        if self.user_store is not None:
            user_obj = await self.user_store.get_user(user_id)
            existing_own = str(user_obj.get("clubhouse_name") or "").strip()
            if existing_own:
                raise ClubhouseError(
                    f"Clubhouse name is already locked as '{existing_own}' and cannot be changed."
                )
            # Check in RAM cache across loaded users first
            for other_uid, other_obj in self.user_store.user_cache.items():
                if other_uid != user_id:
                    other_c = str(other_obj.get("clubhouse_name") or "").strip()
                    if other_c and clubhouse_compact_key(other_c) == compact_target:
                        raise ClubhouseError(
                            f"Clubhouse name '{cleaned}' is already owned! Pick another name."
                        )
            # Also check persistent DB/table uniqueness so offline users' names are protected
            if self.db is not None:
                def _check_and_write() -> None:
                    assert self.db is not None
                    with self.db.connection() as conn:
                        with conn.cursor() as cur:
                            cur.execute(
                                """
                                SELECT user_id FROM users
                                WHERE LOWER(REGEXP_REPLACE(clubhouse_name, E'\\\\s+', '', 'g')) = %s
                                  AND user_id <> %s
                                UNION
                                SELECT user_id FROM user_profiles
                                WHERE LOWER(REGEXP_REPLACE(clubhouse_name, E'\\\\s+', '', 'g')) = %s
                                  AND user_id <> %s
                                LIMIT 1
                                """,
                                (compact_target, user_id, compact_target, user_id),
                            )
                            if cur.fetchone() is not None:
                                raise ClubhouseError(
                                    f"Clubhouse name '{cleaned}' is already owned! Pick another name."
                                )

                await asyncio.to_thread(_check_and_write)
            user_obj["clubhouse_name"] = cleaned
            if username:
                user_obj["username"] = username
            self.user_store.mark_dirty(user_id)
            await self.user_store.instant_flush_user(user_id)
            return UserProfile(
                user_id=user_id,
                username=user_obj.get("username"),
                clubhouse_name=cleaned,
            )
        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_set_clubhouse_name, user_id, cleaned, username
            )

        async with self._lock:
            data = _read_profiles_file(self.profiles_file)
            existing_entry = data["profiles"].get(str(user_id))
            if isinstance(existing_entry, dict) and str(existing_entry.get("clubhouse_name") or "").strip():
                raise ClubhouseError(
                    f"Clubhouse name is already locked as '{existing_entry['clubhouse_name']}' and cannot be changed."
                )
            for uid_str, entry in data["profiles"].items():
                if int(uid_str) != user_id and isinstance(entry, dict):
                    existing = str(entry.get("clubhouse_name") or "").strip()
                    if existing and clubhouse_compact_key(existing) == compact_target:
                        raise ClubhouseError(
                            f"Clubhouse name '{cleaned}' is already owned! Pick another name."
                        )
            stadium = (
                get_stadium_meta(existing_entry.get("home_stadium"))["key"]
                if isinstance(existing_entry, dict)
                else DEFAULT_STADIUM_KEY
            )
            now_iso = datetime.now(timezone.utc).isoformat()
            prev_user = (
                existing_entry.get("username") if isinstance(existing_entry, dict) else None
            )
            record = {
                "user_id": user_id,
                "username": username or prev_user,
                "clubhouse_name": cleaned,
                "home_stadium": stadium,
                "updated_at": now_iso,
            }
            data["profiles"][str(user_id)] = record
            write_json_atomic(self.profiles_file, data)
            return UserProfile(**record)

    def _pg_set_home_stadium(
        self, user_id: int, stadium_key: str, username: str | None
    ) -> UserProfile:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO user_profiles (
                            user_id, username, home_stadium, updated_at
                        )
                        VALUES (%s, %s, %s, NOW())
                        ON CONFLICT (user_id) DO UPDATE SET
                            username = COALESCE(EXCLUDED.username, user_profiles.username),
                            home_stadium = EXCLUDED.home_stadium,
                            updated_at = NOW()
                        RETURNING user_id, username, clubhouse_name, home_stadium, updated_at
                        """,
                        (user_id, username, stadium_key),
                    )
                    row = cur.fetchone()
                conn.commit()
            return UserProfile(
                user_id=int(row[0]),
                username=row[1],
                clubhouse_name=row[2],
                home_stadium=get_stadium_meta(row[3])["key"],
                updated_at=row[4].isoformat() if row[4] else None,
            )
        except psycopg.Error as exc:
            raise ClubhouseError(f"Failed setting home stadium: {exc}") from exc

    async def set_home_stadium(
        self,
        user_id: int,
        stadium_key: str,
        *,
        username: str | None = None,
    ) -> UserProfile:
        """Equip one of `STADIUM_CARDS` as the manager's Home Ground Card."""
        clean_key = str(stadium_key or "").strip().casefold()
        if clean_key not in STADIUM_CARDS:
            valid = ", ".join(STADIUM_CARDS)
            raise ClubhouseError(f"Unknown stadium card '{stadium_key}'. Valid: {valid}")

        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_set_home_stadium, user_id, clean_key, username
            )

        async with self._lock:
            data = _read_profiles_file(self.profiles_file)
            existing = data["profiles"].get(str(user_id))
            now_iso = datetime.now(timezone.utc).isoformat()
            prev_user = existing.get("username") if isinstance(existing, dict) else None
            club_name = (
                existing.get("clubhouse_name") if isinstance(existing, dict) else None
            )
            record = {
                "user_id": user_id,
                "username": username or prev_user,
                "clubhouse_name": club_name,
                "home_stadium": clean_key,
                "updated_at": now_iso,
            }
            data["profiles"][str(user_id)] = record
            write_json_atomic(self.profiles_file, data)
            return UserProfile(**record)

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
        if self.user_store is not None and clean_sport == "cricket":
            user_obj = await self.user_store.get_user(user_id)
            raw = user_obj.get("clubhouse_squad") or {}
            xi_src = raw.get("playing_xi") if isinstance(raw.get("playing_xi"), list) else raw.get("starting_xi", [])
            xi = [c for c in (_clean_card_entry(x) for x in (xi_src or [])) if c][:MAX_STARTING_XI]
            imp = _clean_card_entry(raw.get("impact_player"))
            subs = [c for c in (_clean_card_entry(x) for x in (raw.get("substitutes") or [])) if c][:MAX_SUBSTITUTES]
            return ClubhouseSquad(
                user_id=user_id,
                sport=clean_sport,
                starting_xi=xi,
                impact_player=imp,
                substitutes=subs,
            )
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
        """Persist `squad` changes (or update RAM `user_cache` + mark dirty in 0ms)."""
        if self.user_store is not None and squad.sport == "cricket":
            user_obj = await self.user_store.get_user(squad.user_id)
            def _to_light(c: dict[str, str]) -> dict[str, str]:
                d: dict[str, str] = {"name": c["name"], "format": str(c["format"]).upper()}
                if c.get("uid"):
                    d["uid"] = str(c["uid"])
                return d
            user_obj["clubhouse_squad"] = {
                "playing_xi": [_to_light(c) for c in squad.starting_xi],
                "impact_player": _to_light(squad.impact_player) if squad.impact_player else None,
                "substitutes": [_to_light(c) for c in squad.substitutes],
            }
            self.user_store.mark_dirty(squad.user_id)
            return squad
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
        card_uid: str | None = None,
    ) -> ClubhouseSquad:
        """Assign an owned `(player_name, fmt)` copy (`uid`) into XI, Impact, or Subs."""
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

        squad = await self.get_squad(user_id, sport=sport)
        existing_fmt = squad.player_format_in_squad(str(matched_owned.get("name", player_name)))
        if existing_fmt is not None and existing_fmt != norm_fmt:
            raise ClubhouseError(
                f"{str(matched_owned.get('name', player_name)).strip()} ({existing_fmt.upper()}) is already in your Clubhouse! "
                f"Only one format per player is allowed — remove {existing_fmt.upper()} first to switch."
            )

        # Preserve existing uid if moving slots, otherwise pick first available uid (or supplied uid).
        existing_entry = next(
            (
                c
                for c in [*squad.starting_xi, *squad.substitutes, *([squad.impact_player] if squad.impact_player else [])]
                if canonical_name_key(c["name"]) == target_key and c["format"] == norm_fmt
            ),
            None,
        )
        chosen_uid = (
            str(card_uid)
            if card_uid
            else (
                str(existing_entry["uid"])
                if existing_entry and existing_entry.get("uid")
                else (
                    str(matched_owned["uid"])
                    if matched_owned.get("uid")
                    else (
                        str(matched_owned["uids"][0])
                        if matched_owned.get("uids")
                        else new_card_uid()
                    )
                )
            )
        )
        canonical_card = {
            "uid": chosen_uid,
            "name": str(matched_owned.get("name", player_name)).strip(),
            "format": norm_fmt,
        }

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

    async def swap_xi_slot(
        self,
        user_id: int,
        *,
        xi_index: int,
        player_name: str,
        fmt: str,
        owned_cards: list[dict[str, Any]],
        sport: str = "cricket",
        card_uid: str | None = None,
    ) -> ClubhouseSquad:
        """Replace/swap an owned card directly into Starting XI slot `xi_index` (0-indexed)."""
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

        squad = await self.get_squad(user_id, sport=sport)
        if xi_index < 0 or xi_index >= len(squad.starting_xi):
            raise ClubhouseError("Invalid Starting XI slot index for swap.")

        current_xi_card = squad.starting_xi[xi_index]
        # Allow swapping in another format of the player currently sitting in `xi_index`,
        # otherwise enforce one-format-per-player across the rest of the squad.
        for idx, c in enumerate(squad.starting_xi):
            if idx != xi_index and canonical_name_key(c["name"]) == target_key and c["format"] != norm_fmt:
                raise ClubhouseError(
                    f"{c['name']} ({c['format'].upper()}) is already in your Clubhouse! Only one format per player is allowed."
                )
        for c in squad.substitutes:
            if canonical_name_key(c["name"]) == target_key and c["format"] != norm_fmt:
                raise ClubhouseError(
                    f"{c['name']} ({c['format'].upper()}) is already in your Clubhouse! Only one format per player is allowed."
                )
        if (
            squad.impact_player is not None
            and canonical_name_key(squad.impact_player["name"]) == target_key
            and squad.impact_player["format"] != norm_fmt
        ):
            raise ClubhouseError(
                f"{squad.impact_player['name']} ({squad.impact_player['format'].upper()}) is already in your Clubhouse! Only one format per player is allowed."
            )

        # If incoming card is already in Starting XI at another index, swap those two XI positions.
        existing_xi_idx = next(
            (
                i
                for i, c in enumerate(squad.starting_xi)
                if canonical_name_key(c["name"]) == target_key and c["format"] == norm_fmt
            ),
            None,
        )
        if existing_xi_idx is not None:
            if existing_xi_idx == xi_index:
                return squad
            squad.starting_xi[xi_index], squad.starting_xi[existing_xi_idx] = (
                squad.starting_xi[existing_xi_idx],
                squad.starting_xi[xi_index],
            )
            return await self.save_squad(squad)

        chosen_uid = (
            str(card_uid)
            if card_uid
            else (
                str(matched_owned["uid"])
                if matched_owned.get("uid")
                else (
                    str(matched_owned["uids"][0])
                    if matched_owned.get("uids")
                    else new_card_uid()
                )
            )
        )
        incoming_card = {
            "uid": chosen_uid,
            "name": str(matched_owned.get("name", player_name)).strip(),
            "format": norm_fmt,
        }

        # If incoming card was a substitute or impact player, swap displaced XI card into that bench slot!
        sub_idx = next(
            (
                i
                for i, c in enumerate(squad.substitutes)
                if canonical_name_key(c["name"]) == target_key and c["format"] == norm_fmt
            ),
            None,
        )
        was_impact = (
            squad.impact_player is not None
            and canonical_name_key(squad.impact_player["name"]) == target_key
            and squad.impact_player["format"] == norm_fmt
        )
        squad.starting_xi[xi_index] = incoming_card
        if sub_idx is not None:
            squad.substitutes[sub_idx] = dict(current_xi_card)
        elif was_impact:
            squad.impact_player = dict(current_xi_card)

        return await self.save_squad(squad)

    async def clear_squad(
        self, user_id: int, *, sport: str = "cricket"
    ) -> ClubhouseSquad:
        """Clear all cards from `user_id`'s Clubhouse squad."""
        clean_sport = sport.strip().casefold() or "cricket"
        return await self.save_squad(ClubhouseSquad(user_id=user_id, sport=clean_sport))

    async def move_xi_slot(
        self,
        user_id: int,
        *,
        from_index: int,
        direction: Literal["up", "down"],
        sport: str = "cricket",
    ) -> ClubhouseSquad:
        """Reorder a Starting XI player up or down in the batting order (0-indexed)."""
        squad = await self.get_squad(user_id, sport=sport)
        if not squad.starting_xi:
            raise ClubhouseError("Starting XI is empty.")
        if from_index < 0 or from_index >= len(squad.starting_xi):
            raise ClubhouseError("Invalid Starting XI slot index.")
        to_index = from_index - 1 if direction == "up" else from_index + 1
        if to_index < 0 or to_index >= len(squad.starting_xi):
            return squad
        squad.starting_xi[from_index], squad.starting_xi[to_index] = (
            squad.starting_xi[to_index],
            squad.starting_xi[from_index],
        )
        return await self.save_squad(squad)

    async def validate_league_squad(
        self,
        user_id: int,
        *,
        dataset_manager: DatasetManager,
        sport: str = "cricket",
        datasets: dict[str, list[dict[str, Any]]] | None = None,
        profile: UserProfile | None = None,
        squad: ClubhouseSquad | None = None,
    ) -> dict[str, Any]:
        """Validate manager profile + 11 XI + Impact + >=1 WK + >=5 Bowlers in one batched lookup."""
        resolved_profile = profile if profile is not None else await self.get_profile(user_id)
        resolved_squad = squad if squad is not None else await self.get_squad(user_id, sport=sport)
        errors: list[str] = []

        if resolved_profile is None or not resolved_profile.clubhouse_name:
            errors.append(
                "Set your custom Clubhouse Name first using /start or /setclub <name>."
            )
        if len(resolved_squad.starting_xi) < MAX_STARTING_XI:
            errors.append(
                f"Starting XI needs {MAX_STARTING_XI} distinct cards ({len(resolved_squad.starting_xi)}/{MAX_STARTING_XI})."
            )
        if resolved_squad.impact_player is None:
            errors.append("Designate 1 Impact Player in your Clubhouse before entering.")

        lookup: dict[tuple[str, str], dict[str, Any]] = {}
        datasets_loaded: dict[str, list[dict[str, Any]]] | None = datasets

        if datasets_loaded is not None:
            for fmt_key, records in datasets_loaded.items():
                for rec in records:
                    lookup[(canonical_name_key(str(rec.get("name", ""))), fmt_key)] = rec

        async def _find_rec(name: str, fmt_str: str) -> dict[str, Any] | None:
            nonlocal datasets_loaded
            if datasets_loaded is None:
                m_rec = get_full_player(name, fmt_str)
                if m_rec is not None:
                    return m_rec
                datasets_loaded = await dataset_manager.read_all_formats()
                for fmt_key, records in datasets_loaded.items():
                    for rec in records:
                        lookup[(canonical_name_key(str(rec.get("name", ""))), fmt_key)] = rec
            return lookup.get((canonical_name_key(name), fmt_str.casefold()))

        xi_records: list[dict[str, Any]] = []
        wk_count = 0
        bowler_count = 0
        for item in resolved_squad.starting_xi:
            rec = await _find_rec(item["name"], item["format"])
            if rec is None:
                errors.append(
                    f"Card {item['name']} ({item['format'].upper()}) was not found in the database."
                )
                continue
            xi_records.append({**rec, "format": item["format"]})
            if float(rec.get("wicketkeeping", 0)) >= MIN_WK_RATING_FOR_LEAGUE:
                wk_count += 1
            styles = (rec.get("bowling") or {}).get("styles") or {}
            if max((float(v) for v in styles.values()), default=0.0) >= MIN_BOWL_RATING_FOR_LEAGUE:
                bowler_count += 1

        impact_record: dict[str, Any] | None = None
        if resolved_squad.impact_player is not None:
            imp_rec = await _find_rec(
                resolved_squad.impact_player["name"], resolved_squad.impact_player["format"]
            )
            if imp_rec is None:
                errors.append(
                    f"Impact card {resolved_squad.impact_player['name']} ({resolved_squad.impact_player['format'].upper()}) was not found."
                )
            else:
                impact_record = {**imp_rec, "format": resolved_squad.impact_player["format"]}

        if len(resolved_squad.starting_xi) == MAX_STARTING_XI:
            if wk_count < 1:
                errors.append(
                    "Starting XI must include at least 1 capable Wicketkeeper."
                )
            if bowler_count < MIN_BOWLERS_IN_XI:
                errors.append(
                    f"Starting XI must include at least {MIN_BOWLERS_IN_XI} players capable of bowling (currently {bowler_count})."
                )

        return {
            "valid": len(errors) == 0,
            "errors": errors,
            "profile": resolved_profile,
            "squad": resolved_squad,
            "xi_records": xi_records,
            "impact_record": impact_record,
        }
