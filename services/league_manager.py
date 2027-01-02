"""8-Team Group Chat League Lobby & Championship Tournament Service."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import random
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
from psycopg.types.json import Jsonb

from config import settings
from services.cricket_engine import (
    TeamSpec,
    build_ai_clubhouses,
    build_team_spec_from_squad,
    simulate_t20_match,
)
from services.dataset_manager import write_json_atomic

if TYPE_CHECKING:
    from services.clubhouse_manager import ClubhouseManager
    from services.currency_manager import CurrencyManager
    from services.database import PostgresDatabase
    from services.dataset_manager import DatasetManager

logger = logging.getLogger(__name__)

MAX_LEAGUE_TEAMS = 8
MIN_HUMAN_PLAYERS = 5  # Must be strictly > 4 humans before start / force start.


class LeagueError(RuntimeError):
    """Raised on League lobby validation, concurrency, or persistence errors."""


def _read_leagues_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"leagues": {}}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise LeagueError(f"Unable to read league store '{path.name}': {exc}") from exc
    if not raw.strip():
        return {"leagues": {}}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LeagueError(f"Corrupted JSON in '{path.name}': {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("leagues"), dict):
        return {"leagues": {}}
    return data


@dataclass
class LeagueLobby:
    """Persistent 8-Team League lobby & bracket state."""

    league_id: str
    chat_id: int
    creator_id: int
    message_id: int | None = None
    status: str = "open"  # open | running | finished | cancelled
    teams: list[dict[str, Any]] = field(default_factory=list)
    state: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def has_user(self, user_id: int) -> bool:
        return any(int(t.get("user_id", 0)) == user_id for t in self.teams)

    def human_count(self) -> int:
        return len(self.teams)

    def can_start(self) -> bool:
        return self.status == "open" and len(self.teams) >= MIN_HUMAN_PLAYERS

    def to_dict(self) -> dict[str, Any]:
        return {
            "league_id": self.league_id,
            "chat_id": self.chat_id,
            "creator_id": self.creator_id,
            "message_id": self.message_id,
            "status": self.status,
            "teams": copy.deepcopy(self.teams),
            "state": copy.deepcopy(self.state),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _standings_rows(
    group_teams: list[TeamSpec],
    matches: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    stats: dict[str, dict[str, Any]] = {
        t.team_id: {
            "team_id": t.team_id,
            "team_name": t.team_name,
            "p": 0,
            "w": 0,
            "l": 0,
            "t": 0,
            "pts": 0,
            "rf": 0,
            "bf": 0,
            "ra": 0,
            "ba": 0,
            "nrr": 0.0,
        }
        for t in group_teams
    }
    for m in matches:
        inn1 = m["inn1"]
        inn2 = m["inn2"]
        t1 = stats[inn1["team_id"]]
        t2 = stats[inn2["team_id"]]
        t1["p"] += 1
        t2["p"] += 1
        t1["rf"] += inn1["runs"]
        t1["bf"] += max(1, inn1["balls"])
        t1["ra"] += inn2["runs"]
        t1["ba"] += max(1, inn2["balls"])
        t2["rf"] += inn2["runs"]
        t2["bf"] += max(1, inn2["balls"])
        t2["ra"] += inn1["runs"]
        t2["ba"] += max(1, inn1["balls"])
        if m["is_tie"]:
            t1["t"] += 1
            t2["t"] += 1
            t1["pts"] += 1
            t2["pts"] += 1
        elif m["winner_id"] == t1["team_id"]:
            t1["w"] += 1
            t1["pts"] += 2
            t2["l"] += 1
        else:
            t2["w"] += 1
            t2["pts"] += 2
            t1["l"] += 1

    rows = list(stats.values())
    for row in rows:
        rr_for = row["rf"] / (row["bf"] / 6.0)
        rr_against = row["ra"] / (row["ba"] / 6.0)
        row["nrr"] = round(rr_for - rr_against, 3)

    rows.sort(key=lambda r: (r["pts"], r["nrr"], r["w"], r["rf"]), reverse=True)
    return rows


def _resolve_knockout_match(
    t1: TeamSpec,
    t2: TeamSpec,
    *,
    overs: int,
    rng: random.Random,
) -> dict[str, Any]:
    """Play a knockout fixture; break any tie decisively via a Super Over."""
    res = simulate_t20_match(t1, t2, overs=overs, seed=rng.randint(1, 10**9))
    if not res["is_tie"]:
        return res
    # Tie-breaker Super Over
    for _ in range(3):
        so = simulate_t20_match(t1, t2, overs=1, seed=rng.randint(1, 10**9))
        if not so["is_tie"]:
            res["winner_id"] = so["winner_id"]
            res["winner_name"] = so["winner_name"]
            res["loser_id"] = so["loser_id"]
            res["is_tie"] = False
            res["margin"] = f"via Super Over ({so['inn1']['runs']} vs {so['inn2']['runs']})"
            res["summary_line"] = (
                f"{res['first_bat']} {res['inn1']['runs']}/{res['inn1']['wickets']} vs "
                f"{res['second_bat']} {res['inn2']['runs']}/{res['inn2']['wickets']} — "
                f"{so['winner_name']} won via Super Over!"
            )
            return res
    # Final fallback deterministic edge if 3 Super Overs somehow tied
    res["winner_id"] = t1.team_id
    res["winner_name"] = t1.team_name
    res["loser_id"] = t2.team_id
    res["is_tie"] = False
    res["margin"] = "by boundary countback"
    return res


class LeagueManager:
    """Manages 8-team League lobbies, one-per-user concurrency, and tournament runs."""

    def __init__(
        self,
        *,
        leagues_file: Path | None = None,
        db: PostgresDatabase | None = None,
    ) -> None:
        self.db = db
        self.leagues_file = (leagues_file or settings.leagues_file).resolve()
        self._lock = asyncio.Lock()

    def ensure_initialized(self) -> None:
        if self.db is not None:
            self.db.ensure_schema()
            return
        self.leagues_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.leagues_file.exists():
            write_json_atomic(self.leagues_file, {"leagues": {}})

    def _pg_load_active(self) -> list[LeagueLobby]:
        assert self.db is not None
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT league_id, chat_id, creator_id, message_id, status, teams, state, created_at, updated_at
                    FROM league_lobbies
                    WHERE status IN ('open', 'prep', 'running')
                    ORDER BY created_at DESC
                    """
                )
                rows = cur.fetchall()
        out: list[LeagueLobby] = []
        for r in rows:
            out.append(
                LeagueLobby(
                    league_id=r[0],
                    chat_id=int(r[1]),
                    creator_id=int(r[2]),
                    message_id=int(r[3]) if r[3] is not None else None,
                    status=r[4],
                    teams=list(r[5] or []),
                    state=dict(r[6] or {}),
                    created_at=r[7].isoformat() if r[7] else "",
                    updated_at=r[8].isoformat() if r[8] else "",
                )
            )
        return out

    def _pg_get_league(self, league_id: str) -> LeagueLobby | None:
        assert self.db is not None
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT league_id, chat_id, creator_id, message_id, status, teams, state, created_at, updated_at
                    FROM league_lobbies
                    WHERE league_id = %s
                    """,
                    (league_id,),
                )
                r = cur.fetchone()
        if r is None:
            return None
        return LeagueLobby(
            league_id=r[0],
            chat_id=int(r[1]),
            creator_id=int(r[2]),
            message_id=int(r[3]) if r[3] is not None else None,
            status=r[4],
            teams=list(r[5] or []),
            state=dict(r[6] or {}),
            created_at=r[7].isoformat() if r[7] else "",
            updated_at=r[8].isoformat() if r[8] else "",
        )

    def _pg_save_league(self, lobby: LeagueLobby) -> LeagueLobby:
        assert self.db is not None
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO league_lobbies (
                        league_id, chat_id, creator_id, message_id, status, teams, state, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (league_id) DO UPDATE SET
                        message_id = EXCLUDED.message_id,
                        status = EXCLUDED.status,
                        teams = EXCLUDED.teams,
                        state = EXCLUDED.state,
                        updated_at = NOW()
                    """,
                    (
                        lobby.league_id,
                        lobby.chat_id,
                        lobby.creator_id,
                        lobby.message_id,
                        lobby.status,
                        Jsonb(lobby.teams),
                        Jsonb(lobby.state),
                    ),
                )
            conn.commit()
        return lobby

    async def _all_active_lobbies(self) -> list[LeagueLobby]:
        if self.db is not None:
            return await asyncio.to_thread(self._pg_load_active)
        data = _read_leagues_file(self.leagues_file)
        out: list[LeagueLobby] = []
        for raw in data["leagues"].values():
            if raw.get("status") in {"open", "prep", "running"}:
                out.append(
                    LeagueLobby(
                        league_id=raw["league_id"],
                        chat_id=int(raw["chat_id"]),
                        creator_id=int(raw["creator_id"]),
                        message_id=raw.get("message_id"),
                        status=raw["status"],
                        teams=list(raw.get("teams") or []),
                        state=dict(raw.get("state") or {}),
                        created_at=raw.get("created_at", ""),
                        updated_at=raw.get("updated_at", ""),
                    )
                )
        return out

    async def get_league(self, league_id: str) -> LeagueLobby | None:
        if self.db is not None:
            return await asyncio.to_thread(self._pg_get_league, league_id)
        async with self._lock:
            data = _read_leagues_file(self.leagues_file)
            raw = data["leagues"].get(league_id)
            if not isinstance(raw, dict):
                return None
            return LeagueLobby(**raw)

    async def save_league(self, lobby: LeagueLobby) -> LeagueLobby:
        lobby.updated_at = datetime.now(timezone.utc).isoformat()
        if self.db is not None:
            return await asyncio.to_thread(self._pg_save_league, lobby)
        async with self._lock:
            data = _read_leagues_file(self.leagues_file)
            data["leagues"][lobby.league_id] = lobby.to_dict()
            write_json_atomic(self.leagues_file, data)
            return lobby

    async def get_active_chat_lobby(self, chat_id: int) -> LeagueLobby | None:
        active = await self._all_active_lobbies()
        for lb in active:
            if lb.chat_id == chat_id:
                return lb
        return None

    async def create_lobby(
        self,
        *,
        chat_id: int,
        creator_id: int,
        username: str | None,
        clubhouse_name: str,
    ) -> LeagueLobby:
        """Create an 8-team lobby if neither the chat nor user has an active tournament."""
        active = await self._all_active_lobbies()
        for lb in active:
            if lb.chat_id == chat_id:
                raise LeagueError(
                    "There is already an active league tournament in this group chat!"
                )
            if lb.creator_id == creator_id or lb.has_user(creator_id):
                raise LeagueError(
                    "Only 1 tournament can be started or joined per user at a time! "
                    "Finish or leave your current tournament first."
                )

        league_id = uuid.uuid4().hex[:10]
        lobby = LeagueLobby(
            league_id=league_id,
            chat_id=chat_id,
            creator_id=creator_id,
            status="open",
            teams=[
                {
                    "user_id": creator_id,
                    "username": username or f"user_{creator_id}",
                    "clubhouse_name": clubhouse_name,
                }
            ],
        )
        return await self.save_league(lobby)

    async def join_lobby(
        self,
        *,
        league_id: str,
        user_id: int,
        username: str | None,
        clubhouse_name: str,
    ) -> tuple[LeagueLobby, bool]:
        """Join an open lobby. Returns `(lobby, auto_start_triggered)`."""
        active = await self._all_active_lobbies()
        lobby = next((lb for lb in active if lb.league_id == league_id), None)
        if lobby is None or lobby.status != "open":
            raise LeagueError("This league lobby is no longer open for joining.")
        if lobby.has_user(user_id):
            raise LeagueError("You have already joined this league.")
        for other in active:
            if other.league_id != league_id and (other.creator_id == user_id or other.has_user(user_id)):
                raise LeagueError("You are already participating in another active league.")
        if len(lobby.teams) >= MAX_LEAGUE_TEAMS:
            raise LeagueError("This 8-team league is already full!")

        lobby.teams.append(
            {
                "user_id": user_id,
                "username": username or f"user_{user_id}",
                "clubhouse_name": clubhouse_name,
            }
        )
        auto_start = len(lobby.teams) >= MAX_LEAGUE_TEAMS and len(lobby.teams) >= MIN_HUMAN_PLAYERS
        await self.save_league(lobby)
        return lobby, auto_start

    async def leave_lobby(self, *, league_id: str, user_id: int) -> LeagueLobby:
        lobby = await self.get_league(league_id)
        if lobby is None or lobby.status != "open":
            raise LeagueError("Cannot leave: league is not in an open lobby state.")
        if not lobby.has_user(user_id):
            raise LeagueError("You are not in this league lobby.")
        lobby.teams = [t for t in lobby.teams if int(t.get("user_id", 0)) != user_id]
        if not lobby.teams:
            lobby.status = "cancelled"
        return await self.save_league(lobby)

    async def cancel_lobby(self, *, league_id: str) -> LeagueLobby:
        lobby = await self.get_league(league_id)
        if lobby is None:
            raise LeagueError("League lobby not found.")
        lobby.status = "cancelled"
        return await self.save_league(lobby)

    async def mark_running_for_force_start(self, *, league_id: str) -> LeagueLobby:
        lobby = await self.get_league(league_id)
        if lobby is None or lobby.status not in {"open", "prep"}:
            raise LeagueError("This league is not open.")
        if lobby.human_count() < MIN_HUMAN_PLAYERS:
            raise LeagueError(
                f"Need at least {MIN_HUMAN_PLAYERS} human managers (> 4 players) to start! "
                f"Currently joined: {lobby.human_count()}/{MAX_LEAGUE_TEAMS}."
            )
        lobby.status = "running"
        return await self.save_league(lobby)

    async def begin_prep_phase(self, *, league_id: str) -> LeagueLobby:
        """Transition lobby to `prep` DM lineup-editing phase (requires >= 5 humans)."""
        lobby = await self.get_league(league_id)
        if lobby is None or lobby.status != "open":
            raise LeagueError("This league is not open.")
        if lobby.human_count() < MIN_HUMAN_PLAYERS:
            raise LeagueError(
                f"Need at least {MIN_HUMAN_PLAYERS} human managers (> 4 players) to start! "
                f"Currently joined: {lobby.human_count()}/{MAX_LEAGUE_TEAMS}."
            )
        lobby.status = "prep"
        lobby.state = {
            **dict(lobby.state or {}),
            "prep": {
                "confirmed": [],
                "started_at": datetime.now(timezone.utc).isoformat(),
            },
        }
        return await self.save_league(lobby)

    async def mark_prep_confirmed(
        self, *, league_id: str, user_id: int
    ) -> tuple[LeagueLobby, bool]:
        """Mark `user_id` ready in DM prep phase. Returns `(lobby, all_humans_ready)`."""
        lobby = await self.get_league(league_id)
        if lobby is None or lobby.status != "prep":
            raise LeagueError("Tournament lineup setup is no longer active.")
        if not lobby.has_user(user_id):
            raise LeagueError("You are not participating in this tournament.")
        prep = dict((lobby.state or {}).get("prep") or {})
        confirmed: list[int] = [int(x) for x in prep.get("confirmed", [])]
        if user_id not in confirmed:
            confirmed.append(user_id)
        prep["confirmed"] = confirmed
        lobby.state = {**dict(lobby.state or {}), "prep": prep}
        await self.save_league(lobby)
        human_ids = {int(t["user_id"]) for t in lobby.teams}
        return lobby, human_ids.issubset(set(confirmed))

    async def run_tournament(
        self,
        *,
        league_id: str,
        dataset_manager: DatasetManager,
        clubhouse_manager: ClubhouseManager,
        currency_manager: CurrencyManager,
        overs: int = 20,
        seed: int | None = None,
    ) -> dict[str, Any]:
        """Run the full 8-team Group Stage -> Semis -> Grand Final tournament and pay +200 prize."""
        lobby = await self.get_league(league_id)
        if lobby is None:
            raise LeagueError("League not found.")
        if lobby.human_count() < MIN_HUMAN_PLAYERS:
            raise LeagueError(
                f"Cannot start tournament: need more than 4 human players ({MIN_HUMAN_PLAYERS}+)."
            )

        lobby.status = "running"
        await self.save_league(lobby)

        gen = random.Random(seed)
        datasets = await dataset_manager.read_all_formats()
        team_specs: list[TeamSpec] = []
        for entry in lobby.teams:
            uid = int(entry["user_id"])
            val = await clubhouse_manager.validate_league_squad(
                uid, dataset_manager=dataset_manager, datasets=datasets
            )
            profile = val["profile"]
            team_name = (
                profile.clubhouse_name
                if profile and profile.clubhouse_name
                else str(entry.get("clubhouse_name") or f"Club {uid}")
            )
            team_specs.append(
                build_team_spec_from_squad(
                    team_id=f"u_{uid}",
                    team_name=team_name,
                    owner_id=uid,
                    username=entry.get("username"),
                    xi_records=val["xi_records"],
                    impact_record=val["impact_record"],
                )
            )

        ai_needed = max(0, MAX_LEAGUE_TEAMS - len(team_specs))
        if ai_needed > 0:
            ai_teams = await build_ai_clubhouses(
                dataset_manager=dataset_manager,
                count=ai_needed,
                tier=2,
                rng=gen,
            )
            # Avoid duplicate names with human Clubhouses.
            used_names = {t.team_name.casefold() for t in team_specs}
            for idx, ai in enumerate(ai_teams):
                if ai.team_name.casefold() in used_names:
                    ai.team_name = f"{ai.team_name} XI {idx + 1}"
                used_names.add(ai.team_name.casefold())
            team_specs.extend(ai_teams)

        shuffled = list(team_specs)
        gen.shuffle(shuffled)
        group_a = shuffled[:4]
        group_b = shuffled[4:8]

        def _play_group(g_teams: list[TeamSpec]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            matches: list[dict[str, Any]] = []
            for i in range(len(g_teams)):
                for j in range(i + 1, len(g_teams)):
                    m = simulate_t20_match(
                        g_teams[i],
                        g_teams[j],
                        overs=overs,
                        seed=gen.randint(1, 10**9),
                    )
                    matches.append(m)
            table = _standings_rows(g_teams, matches)
            return matches, table

        ga_matches, ga_table = _play_group(group_a)
        gb_matches, gb_table = _play_group(group_b)

        by_id = {t.team_id: t for t in team_specs}
        sf1 = _resolve_knockout_match(
            by_id[ga_table[0]["team_id"]],
            by_id[gb_table[1]["team_id"]],
            overs=overs,
            rng=gen,
        )
        sf2 = _resolve_knockout_match(
            by_id[gb_table[0]["team_id"]],
            by_id[ga_table[1]["team_id"]],
            overs=overs,
            rng=gen,
        )
        final = _resolve_knockout_match(
            by_id[sf1["winner_id"]],
            by_id[sf2["winner_id"]],
            overs=overs,
            rng=gen,
        )

        # Player of the Tournament across all fixtures
        pott_scores: dict[str, int] = {}
        for m in [*ga_matches, *gb_matches, sf1, sf2, final]:
            for p_name, pts in m.get("player_impacts", {}).items():
                pott_scores[p_name] = pott_scores.get(p_name, 0) + int(pts)
        pott = max(pott_scores, key=lambda k: pott_scores[k]) if pott_scores else final["potm"]

        champion = by_id[final["winner_id"]]
        prize_awarded = 0
        new_balance: int | None = None
        if not champion.is_ai and champion.owner_id is not None:
            prize_awarded = settings.league_prize_counters
            new_balance = await currency_manager.add_cash(
                champion.owner_id,
                prize_awarded,
                username=champion.username,
                instant=True,
            )

        summary = {
            "league_id": lobby.league_id,
            "prize_counters": settings.league_prize_counters,
            "group_a": {"teams": [t.team_name for t in group_a], "table": ga_table, "matches": ga_matches},
            "group_b": {"teams": [t.team_name for t in group_b], "table": gb_table, "matches": gb_matches},
            "sf1": sf1,
            "sf2": sf2,
            "final": final,
            "champion_id": champion.team_id,
            "champion_name": champion.team_name,
            "champion_owner_id": champion.owner_id,
            "champion_username": champion.username,
            "champion_is_ai": champion.is_ai,
            "prize_awarded": prize_awarded,
            "champion_new_balance": new_balance,
            "pott": pott,
        }

        lobby.status = "finished"
        lobby.state = {
            "champion_name": champion.team_name,
            "champion_owner_id": champion.owner_id,
            "pott": pott,
            "prize_awarded": prize_awarded,
        }
        await self.save_league(lobby)
        return summary
