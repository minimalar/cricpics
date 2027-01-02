"""1v1 Turn-Based PvP State Machine & Blind Collection Draft Manager."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import random
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
from psycopg.types.json import Jsonb

from config import settings
from services.cricket_engine import (
    TeamSpec,
    build_ai_clubhouses,
    draft_slots_to_team_spec,
    get_player_suitable_styles,
    pick_random_match_ground,
    resolve_delivery_outcome,
    simulate_t20_match,
)
from services.dataset_manager import write_json_atomic
from services.role_detection import analyze_player
from utils.validators import canonical_name_key

if TYPE_CHECKING:
    from services.currency_manager import CurrencyManager
    from services.database import PostgresDatabase
    from services.dataset_manager import DatasetManager

logger = logging.getLogger(__name__)

DRAFT_SLOT_ORDER: tuple[str, ...] = (
    "1",
    "2",
    "3",
    "4",
    "5",
    "6",
    "7",
    "PACE1",
    "PACE2",
    "SPIN1",
    "SPIN2",
)


def _is_bowler_or_allrounder(rec: dict[str, Any]) -> bool:
    """Return True iff the player's natural role is a Bowler or All-Rounder."""
    role = str(rec.get("_detected_role") or "").strip()
    if not role:
        role = analyze_player(rec).role
    role_l = role.casefold()
    return ("bowler" in role_l) or ("all-rounder" in role_l)


class PvPDraftError(RuntimeError):
    """Raised on PvP or Blind Draft validation / state failures."""


def _read_store(path: Path, root_key: str) -> dict[str, Any]:
    if not path.exists():
        return {root_key: {}}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PvPDraftError(f"Unable to read '{path.name}': {exc}") from exc
    if not raw.strip():
        return {root_key: {}}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PvPDraftError(f"Corrupted JSON in '{path.name}': {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get(root_key), dict):
        return {root_key: {}}
    return data


def _team_spec_to_json(spec: TeamSpec) -> dict[str, Any]:
    return {
        "team_id": spec.team_id,
        "team_name": spec.team_name,
        "owner_id": spec.owner_id,
        "username": spec.username,
        "is_ai": spec.is_ai,
        "stadium_key": spec.stadium_key,
        "batting_order": copy.deepcopy(spec.batting_order),
        "impact_player": copy.deepcopy(spec.impact_player),
        "wk_penalty": spec.wk_penalty,
        "chemistry_perks": list(spec.chemistry_perks),
        "chemistry_mods": dict(spec.chemistry_mods),
    }


def _team_spec_from_json(raw: dict[str, Any]) -> TeamSpec:
    return TeamSpec(
        team_id=raw["team_id"],
        team_name=raw["team_name"],
        owner_id=raw.get("owner_id"),
        username=raw.get("username"),
        is_ai=bool(raw.get("is_ai", False)),
        stadium_key=raw.get("stadium_key", "wankhede"),
        batting_order=list(raw.get("batting_order") or []),
        impact_player=raw.get("impact_player"),
        wk_penalty=bool(raw.get("wk_penalty", False)),
        chemistry_perks=list(raw.get("chemistry_perks") or []),
        chemistry_mods=dict(raw.get("chemistry_mods") or {}),
    )


@dataclass
class PvPMatch:
    """Turn-based 1v1 PvP Match (`CHALLENGE -> TOSS_CALL -> ... -> MATCH_OVER`)."""

    match_id: str
    chat_id: int
    p1_id: int
    p2_id: int
    p1_username: str
    p2_username: str
    team_p1: dict[str, Any]
    team_p2: dict[str, Any]
    message_id: int | None = None
    phase: str = "CHALLENGE"
    match_ground: str = "Wankhede"
    is_draft_duel: bool = False
    prep_confirmed: list[int] = field(default_factory=list)
    dm_blocked: list[int] = field(default_factory=list)
    total_overs: int = 1  # Super Over by default; supports 1..5
    toss_winner_id: int | None = None
    toss_call_text: str = ""
    batting_id: int | None = None
    bowling_id: int | None = None
    innings: int = 1
    target_runs: int | None = None
    inn1_summary: str = ""
    inn1_runs: int = 0
    runs: int = 0
    wickets: int = 0
    balls: int = 0
    bat_idx: int = 0
    non_striker_idx: int = 1
    current_bowler_idx: int | None = None
    last_bowler_idx: int | None = None
    current_shot: str | None = None
    last_commentary: str = "Waiting for challenge response..."
    winner_id: int | None = None
    winner_name: str | None = None
    result_text: str = ""
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return {
            "match_id": self.match_id,
            "chat_id": self.chat_id,
            "p1_id": self.p1_id,
            "p2_id": self.p2_id,
            "p1_username": self.p1_username,
            "p2_username": self.p2_username,
            "team_p1": copy.deepcopy(self.team_p1),
            "team_p2": copy.deepcopy(self.team_p2),
            "message_id": self.message_id,
            "phase": self.phase,
            "match_ground": self.match_ground,
            "is_draft_duel": self.is_draft_duel,
            "prep_confirmed": list(self.prep_confirmed),
            "dm_blocked": list(self.dm_blocked),
            "total_overs": self.total_overs,
            "toss_winner_id": self.toss_winner_id,
            "toss_call_text": self.toss_call_text,
            "batting_id": self.batting_id,
            "bowling_id": self.bowling_id,
            "innings": self.innings,
            "target_runs": self.target_runs,
            "inn1_summary": self.inn1_summary,
            "inn1_runs": self.inn1_runs,
            "runs": self.runs,
            "wickets": self.wickets,
            "balls": self.balls,
            "bat_idx": self.bat_idx,
            "non_striker_idx": self.non_striker_idx,
            "current_bowler_idx": self.current_bowler_idx,
            "last_bowler_idx": self.last_bowler_idx,
            "current_shot": self.current_shot,
            "last_commentary": self.last_commentary,
            "winner_id": self.winner_id,
            "winner_name": self.winner_name,
            "result_text": self.result_text,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "PvPMatch":
        return cls(**raw)

    def batting_team(self) -> TeamSpec:
        return _team_spec_from_json(
            self.team_p1 if self.batting_id == self.p1_id else self.team_p2
        )

    def bowling_team(self) -> TeamSpec:
        return _team_spec_from_json(
            self.team_p1 if self.bowling_id == self.p1_id else self.team_p2
        )

    def batting_manager_label(self) -> str:
        return self.p1_username if self.batting_id == self.p1_id else self.p2_username

    def bowling_manager_label(self) -> str:
        return self.p1_username if self.bowling_id == self.p1_id else self.p2_username

    def active_batter(self) -> dict[str, Any]:
        order = self.batting_team().batting_order
        idx = min(self.bat_idx, max(0, len(order) - 1))
        return order[idx]

    def non_striker(self) -> dict[str, Any] | None:
        order = self.batting_team().batting_order
        if len(order) < 2:
            return None
        idx = min(self.non_striker_idx, len(order) - 1)
        return order[idx]

    def active_bowler(self) -> dict[str, Any] | None:
        if self.current_bowler_idx is None:
            return None
        order = self.bowling_team().batting_order
        if 0 <= self.current_bowler_idx < len(order):
            return order[self.current_bowler_idx]
        return None

    def eligible_bowlers(self) -> list[tuple[int, dict[str, Any]]]:
        """In Draft Duel: ONLY bowlers or all-rounders at any slot 1..11 may bowl."""
        order = self.bowling_team().batting_order
        exclude = self.last_bowler_idx if self.total_overs > 1 else None
        out: list[tuple[int, dict[str, Any]]] = []
        if self.is_draft_duel:
            for idx, rec in enumerate(order):
                if exclude is not None and idx == exclude:
                    continue
                if _is_bowler_or_allrounder(rec):
                    out.append((idx, rec))
            if not out and exclude is not None:
                for idx, rec in enumerate(order):
                    if _is_bowler_or_allrounder(rec):
                        out.append((idx, rec))
        else:
            for idx, rec in enumerate(order):
                if exclude is not None and idx == exclude:
                    continue
                if get_player_suitable_styles(rec, min_rating=20.0):
                    out.append((idx, rec))
            if not out:
                for idx, rec in enumerate(order):
                    if get_player_suitable_styles(rec, min_rating=1.0):
                        out.append((idx, rec))
        if not out and order:
            out = [(max(0, len(order) - 1), order[-1])]
        return out[:11]


class PvPManager:
    """Persists and drives turn-based 1v1 PvP matches."""

    def __init__(
        self,
        *,
        pvp_file: Path | None = None,
        db: PostgresDatabase | None = None,
    ) -> None:
        self.db = db
        self.pvp_file = (pvp_file or settings.pvp_matches_file).resolve()
        self._lock = asyncio.Lock()

    def ensure_initialized(self) -> None:
        if self.db is not None:
            self.db.ensure_schema()
            return
        self.pvp_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.pvp_file.exists():
            write_json_atomic(self.pvp_file, {"matches": {}})

    async def get_match(self, match_id: str) -> PvPMatch | None:
        if self.db is not None:
            def _load() -> PvPMatch | None:
                assert self.db is not None
                with self.db.connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT message_id, phase, state FROM pvp_matches WHERE match_id = %s",
                            (match_id,),
                        )
                        row = cur.fetchone()
                if row is None:
                    return None
                st = dict(row[2] or {})
                st["message_id"] = row[0]
                st["phase"] = row[1]
                return PvPMatch.from_dict(st)

            return await asyncio.to_thread(_load)

        async with self._lock:
            data = _read_store(self.pvp_file, "matches")
            raw = data["matches"].get(match_id)
            return PvPMatch.from_dict(raw) if isinstance(raw, dict) else None

    async def save_match(self, match: PvPMatch) -> PvPMatch:
        match.updated_at = datetime.now(timezone.utc).isoformat()
        payload = match.to_dict()
        if self.db is not None:
            def _save() -> PvPMatch:
                assert self.db is not None
                with self.db.connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            INSERT INTO pvp_matches (match_id, chat_id, message_id, phase, state, updated_at)
                            VALUES (%s, %s, %s, %s, %s, NOW())
                            ON CONFLICT (match_id) DO UPDATE SET
                                message_id = EXCLUDED.message_id,
                                phase = EXCLUDED.phase,
                                state = EXCLUDED.state,
                                updated_at = NOW()
                            """,
                            (match.match_id, match.chat_id, match.message_id, match.phase, Jsonb(payload)),
                        )
                    conn.commit()
                return match

            return await asyncio.to_thread(_save)

        async with self._lock:
            data = _read_store(self.pvp_file, "matches")
            data["matches"][match.match_id] = payload
            write_json_atomic(self.pvp_file, data)
            return match

    async def create_challenge(
        self,
        *,
        chat_id: int,
        p1_id: int,
        p2_id: int,
        p1_username: str,
        p2_username: str,
        team_p1: TeamSpec,
        team_p2: TeamSpec,
        total_overs: int = 1,
        auto_accept_to_toss: bool = False,
        is_draft_duel: bool = False,
    ) -> PvPMatch:
        match_ground = pick_random_match_ground(team_p1, team_p2)
        match = PvPMatch(
            match_id=uuid.uuid4().hex[:10],
            chat_id=chat_id,
            p1_id=p1_id,
            p2_id=p2_id,
            p1_username=p1_username,
            p2_username=p2_username,
            team_p1=_team_spec_to_json(team_p1),
            team_p2=_team_spec_to_json(team_p2),
            phase="TOSS_CALL" if auto_accept_to_toss else "CHALLENGE",
            match_ground=match_ground,
            is_draft_duel=is_draft_duel,
            total_overs=total_overs,
            last_commentary=(
                "🪙 Draft complete! Tap Heads or Tails to call the Toss!"
                if auto_accept_to_toss
                else f"⚔️ {p1_username} challenges {p2_username} to a 1v1 Super Over Clash!"
            ),
        )
        return await self.save_match(match)

    async def accept_challenge(self, match_id: str, actor_id: int) -> PvPMatch:
        match = await self.get_match(match_id)
        if match is None or match.phase != "CHALLENGE":
            raise PvPDraftError("This challenge is no longer active.")
        if actor_id != match.p2_id:
            raise PvPDraftError("Only the challenged opponent can accept.")
        match.phase = "LINEUP_PREP"
        match.prep_confirmed = []
        match.dm_blocked = []
        match.last_commentary = (
            f"📋 {match.p2_username} accepted! Check Bot DM to set your Batting Order & Squad before the Toss!"
        )
        return await self.save_match(match)

    async def confirm_prep(
        self,
        match_id: str,
        actor_id: int,
        *,
        updated_team: TeamSpec | None = None,
        match_ground: str | None = None,
        dm_blocked: bool = False,
    ) -> tuple[PvPMatch, bool]:
        """Confirm `actor_id`'s DM lineup prep; moves match to TOSS_CALL once both confirm."""
        match = await self.get_match(match_id)
        if match is None or match.phase != "LINEUP_PREP":
            raise PvPDraftError("Lineup setup is already closed for this match.")
        if actor_id not in {match.p1_id, match.p2_id}:
            raise PvPDraftError("Only match participants can confirm lineups.")

        if updated_team is not None:
            if actor_id == match.p1_id:
                match.team_p1 = _team_spec_to_json(updated_team)
            else:
                match.team_p2 = _team_spec_to_json(updated_team)

        if actor_id not in match.prep_confirmed:
            match.prep_confirmed.append(actor_id)
        if dm_blocked and actor_id not in match.dm_blocked:
            match.dm_blocked.append(actor_id)

        all_ready = {match.p1_id, match.p2_id}.issubset(set(match.prep_confirmed))
        if all_ready:
            if match_ground:
                match.match_ground = match_ground
            match.phase = "TOSS_CALL"
            match.last_commentary = (
                f"🪙 Lineups locked! {match.p2_username}, call Heads or Tails:"
            )
        else:
            ready_label = match.p1_username if actor_id == match.p1_id else match.p2_username
            wait_label = match.p2_username if actor_id == match.p1_id else match.p1_username
            note = " (DM unavailable, using current XI)" if dm_blocked else " locked in DM"
            match.last_commentary = (
                f"✅ {ready_label}{note}! Waiting for {wait_label} in Bot DM..."
            )

        saved = await self.save_match(match)
        return saved, all_ready

    async def finalize_prep_timeout(
        self,
        match_id: str,
        *,
        team_p1: TeamSpec | None = None,
        team_p2: TeamSpec | None = None,
        match_ground: str | None = None,
    ) -> PvPMatch | None:
        """Auto-lock both XIs and advance LINEUP_PREP -> TOSS_CALL on timer expiry."""
        match = await self.get_match(match_id)
        if match is None or match.phase != "LINEUP_PREP":
            return None
        if team_p1 is not None:
            match.team_p1 = _team_spec_to_json(team_p1)
        if team_p2 is not None:
            match.team_p2 = _team_spec_to_json(team_p2)
        if match_ground:
            match.match_ground = match_ground
        match.prep_confirmed = [match.p1_id, match.p2_id]
        match.phase = "TOSS_CALL"
        match.last_commentary = (
            f"⏱ Prep timer finished — lineups locked! {match.p2_username}, call Heads or Tails:"
        )
        return await self.save_match(match)

    async def decline_challenge(self, match_id: str, actor_id: int) -> PvPMatch:
        match = await self.get_match(match_id)
        if match is None or match.phase != "CHALLENGE":
            raise PvPDraftError("This challenge is no longer active.")
        if actor_id not in {match.p1_id, match.p2_id}:
            raise PvPDraftError("Only match participants can cancel or decline.")
        match.phase = "MATCH_OVER"
        match.result_text = f"❌ Challenge cancelled by {'opponent' if actor_id == match.p2_id else 'challenger'}."
        match.last_commentary = match.result_text
        return await self.save_match(match)

    async def resolve_toss_call(
        self, match_id: str, actor_id: int, call: str, *, rng: random.Random | None = None
    ) -> PvPMatch:
        match = await self.get_match(match_id)
        if match is None or match.phase != "TOSS_CALL":
            raise PvPDraftError("Not waiting for a toss call right now.")
        if actor_id != match.p2_id:
            raise PvPDraftError("Only the opponent calls Heads or Tails.")
        gen = rng or random.Random()
        coin = gen.choice(["heads", "tails"])
        p2_won = call.casefold() == coin
        match.toss_winner_id = match.p2_id if p2_won else match.p1_id
        winner_label = match.p2_username if p2_won else match.p1_username
        match.toss_call_text = f"Coin landed on {coin.upper()}! {winner_label} won the toss."
        match.phase = "TOSS_DECISION"
        match.last_commentary = f"🪙 {match.toss_call_text} Choose to Bat or Bowl first:"
        return await self.save_match(match)

    async def choose_toss_decision(
        self, match_id: str, actor_id: int, choice: str
    ) -> PvPMatch:
        match = await self.get_match(match_id)
        if match is None or match.phase != "TOSS_DECISION":
            raise PvPDraftError("Not waiting for toss decision.")
        if actor_id != match.toss_winner_id:
            raise PvPDraftError("Only the toss winner can choose Bat or Bowl.")
        other_id = match.p2_id if actor_id == match.p1_id else match.p1_id
        if choice == "bat":
            match.batting_id = actor_id
            match.bowling_id = other_id
        else:
            match.bowling_id = actor_id
            match.batting_id = other_id
        match.phase = "SELECT_BOWLER"
        match.last_commentary = (
            f"🏏 {match.batting_team().team_name} will bat first! "
            f"{match.bowling_manager_label()}, select your opening bowler:"
        )
        return await self.save_match(match)

    async def select_bowler(
        self, match_id: str, actor_id: int, bowler_idx: int
    ) -> PvPMatch:
        match = await self.get_match(match_id)
        if match is None or match.phase != "SELECT_BOWLER":
            raise PvPDraftError("Not selecting a bowler right now.")
        if actor_id != match.bowling_id:
            raise PvPDraftError("Only the bowling manager can select the bowler.")
        eligible_ids = {idx for idx, _ in match.eligible_bowlers()}
        if bowler_idx not in eligible_ids:
            raise PvPDraftError("That bowler cannot bowl this over.")
        match.current_bowler_idx = bowler_idx
        match.current_shot = None
        match.phase = "BATTER_TURN"
        bowler_name = str(match.active_bowler().get("name", "Bowler"))  # type: ignore[union-attr]
        match.last_commentary = (
            f"⚾ {bowler_name} takes the ball. {match.batting_manager_label()}, lock in your shot!"
        )
        return await self.save_match(match)

    async def submit_batter_shot(
        self, match_id: str, actor_id: int, shot: str
    ) -> PvPMatch:
        match = await self.get_match(match_id)
        if match is None or match.phase != "BATTER_TURN":
            raise PvPDraftError("Not the batter's turn.")
        if actor_id != match.batting_id:
            raise PvPDraftError("Only the batting manager can pick the shot!")
        if shot not in {"attack", "rotate", "defend"}:
            raise PvPDraftError("Invalid batting shot.")
        # Keep shot private inside state, never echoed in message text until bowled!
        match.current_shot = shot
        match.phase = "BOWLER_TURN"
        match.last_commentary = (
            f"🤫 {match.batting_manager_label()} locked in their shot! "
            f"{match.bowling_manager_label()}, choose your delivery:"
        )
        return await self.save_match(match)

    async def submit_bowler_delivery(
        self,
        match_id: str,
        actor_id: int,
        chosen_style: str,
        length: str,
        *,
        rng: random.Random | None = None,
    ) -> PvPMatch:
        match = await self.get_match(match_id)
        if match is None or match.phase != "BOWLER_TURN":
            raise PvPDraftError("Not the bowler's turn.")
        if actor_id != match.bowling_id:
            raise PvPDraftError("Only the bowling manager can deliver this ball!")
        if not match.current_shot:
            raise PvPDraftError("Batter has not locked a shot yet.")
        bowler = match.active_bowler()
        if bowler is None:
            raise PvPDraftError("No active bowler selected.")

        bat_team = match.batting_team()
        bowl_team = match.bowling_team()
        batter = match.active_batter()
        is_pp = (match.balls // 6) == 0

        outcome = resolve_delivery_outcome(
            batter=batter,
            bat_slot_1_based=match.bat_idx + 1,
            bowler=bowler,
            chosen_style=chosen_style,
            shot=match.current_shot,
            length=length,
            stadium_key=match.match_ground,
            batting_chem=bat_team.chemistry_mods,
            bowling_chem=bowl_team.chemistry_mods,
            wk_penalty=bowl_team.wk_penalty,
            is_powerplay=is_pp,
            rng=rng,
        )

        match.balls += 1
        match.current_shot = None

        if outcome["is_wicket"]:
            match.wickets += 1
            next_idx = max(match.bat_idx, match.non_striker_idx) + 1
            if next_idx < len(bat_team.batting_order):
                match.bat_idx = next_idx
        else:
            ball_runs = int(outcome["runs"])
            match.runs += ball_runs
            if ball_runs % 2 == 1 and len(bat_team.batting_order) > 1:
                match.bat_idx, match.non_striker_idx = match.non_striker_idx, match.bat_idx

        max_balls = match.total_overs * 6
        max_wickets = min(10, max(1, len(bat_team.batting_order) - 1))
        if match.total_overs == 1:
            max_wickets = min(2, max_wickets)  # Super Over ends on 2 wickets down!

        target_reached = match.innings == 2 and match.target_runs is not None and match.runs >= match.target_runs
        innings_ended = match.balls >= max_balls or match.wickets >= max_wickets or target_reached

        if innings_ended:
            if match.innings == 1:
                match.inn1_runs = match.runs
                match.inn1_summary = (
                    f"{bat_team.team_name}: {match.runs}/{match.wickets} ({match.balls // 6}.{match.balls % 6} ov)"
                )
                match.target_runs = match.runs + 1
                match.innings = 2
                match.batting_id, match.bowling_id = match.bowling_id, match.batting_id
                match.runs = 0
                match.wickets = 0
                match.balls = 0
                match.bat_idx = 0
                match.non_striker_idx = 1 if len(match.batting_team().batting_order) > 1 else 0
                match.current_bowler_idx = None
                match.last_bowler_idx = None
                match.phase = "INNINGS_BREAK"
                match.last_commentary = (
                    f"{outcome['commentary']}\n\n"
                    f"⏸️ INNINGS BREAK! Target: {match.target_runs} runs in {match.total_overs} over(s)."
                )
            else:
                inn2_team = bat_team
                match.phase = "MATCH_OVER"
                if match.runs >= (match.target_runs or 9999):
                    match.winner_id = inn2_team.owner_id
                    match.winner_name = inn2_team.team_name
                    match.result_text = (
                        f"🏆 {inn2_team.team_name} chased {match.target_runs} to win!"
                    )
                elif match.runs == match.inn1_runs:
                    match.winner_id = None
                    match.winner_name = None
                    match.result_text = f"🤝 Match Tied ({match.runs} vs {match.inn1_runs})!"
                else:
                    inn1_team = bowl_team
                    match.winner_id = inn1_team.owner_id
                    match.winner_name = inn1_team.team_name
                    margin = match.inn1_runs - match.runs
                    match.result_text = (
                        f"🏆 {inn1_team.team_name} defended their total to win by {margin} run(s)!"
                    )
                match.last_commentary = f"{outcome['commentary']}\n\n{match.result_text}"
        elif match.balls % 6 == 0:
            match.last_bowler_idx = match.current_bowler_idx
            match.current_bowler_idx = None
            match.bat_idx, match.non_striker_idx = match.non_striker_idx, match.bat_idx
            match.phase = "SELECT_BOWLER"
            match.last_commentary = (
                f"{outcome['commentary']}\n\n🔔 End of over! {match.bowling_manager_label()}, pick the next bowler:"
            )
        else:
            match.phase = "BATTER_TURN"
            match.last_commentary = (
                f"{outcome['commentary']}\n\n🏏 {match.batting_manager_label()}, pick your next shot:"
            )
        return await self.save_match(match)

    async def start_second_innings(self, match_id: str, actor_id: int) -> PvPMatch:
        match = await self.get_match(match_id)
        if match is None or match.phase != "INNINGS_BREAK":
            raise PvPDraftError("Match is not at innings break.")
        if actor_id not in {match.p1_id, match.p2_id}:
            raise PvPDraftError("Only match players can start the chase.")
        match.phase = "SELECT_BOWLER"
        match.last_commentary = (
            f"🔥 Chase begins! Target {match.target_runs}. "
            f"{match.bowling_manager_label()}, select your bowler:"
        )
        return await self.save_match(match)


@dataclass
class DraftDuelChallenge:
    """Pending `/draftduel` group challenge awaiting opponent Accept/Decline."""

    challenge_id: str
    chat_id: int
    p1_id: int
    p2_id: int
    p1_username: str
    p2_username: str
    message_id: int | None = None
    status: str = "pending"  # pending | accepted | declined
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return {
            "challenge_id": self.challenge_id,
            "chat_id": self.chat_id,
            "p1_id": self.p1_id,
            "p2_id": self.p2_id,
            "p1_username": self.p1_username,
            "p2_username": self.p2_username,
            "message_id": self.message_id,
            "status": self.status,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DraftDuelChallenge":
        return cls(**raw)


@dataclass
class DraftSession:
    """Blind Collection Draft session (`solo` Gauntlet or 1-half of `duel`)."""

    draft_id: str
    owner_id: int
    owner_username: str
    chat_id: int
    mode: str = "solo"  # solo | duel
    status: str = "drafting"  # drafting | completed | rewarded
    message_id: int | None = None
    slots: dict[str, dict[str, Any] | None] = field(
        default_factory=lambda: {k: None for k in DRAFT_SLOT_ORDER}
    )
    pool_remaining: list[dict[str, str]] = field(default_factory=list)
    current_card: dict[str, str] | None = None
    duel_id: str | None = None
    opponent_id: int | None = None
    opponent_username: str | None = None
    expires_at: str = field(
        default_factory=lambda: (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
    )
    gauntlet_results: list[str] = field(default_factory=list)
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def empty_slots(self) -> list[str]:
        return [s for s in DRAFT_SLOT_ORDER if self.slots.get(s) is None]

    def filled_count(self) -> int:
        return sum(1 for s in DRAFT_SLOT_ORDER if self.slots.get(s) is not None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "draft_id": self.draft_id,
            "owner_id": self.owner_id,
            "owner_username": self.owner_username,
            "chat_id": self.chat_id,
            "mode": self.mode,
            "status": self.status,
            "message_id": self.message_id,
            "slots": copy.deepcopy(self.slots),
            "pool_remaining": copy.deepcopy(self.pool_remaining),
            "current_card": copy.deepcopy(self.current_card),
            "duel_id": self.duel_id,
            "opponent_id": self.opponent_id,
            "opponent_username": self.opponent_username,
            "expires_at": self.expires_at,
            "gauntlet_results": list(self.gauntlet_results),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DraftSession":
        return cls(**raw)


class DraftManager:
    """Manages Blind Collection Drafts, 3-match AI Gauntlet (+50 Counters), and DraftDuels."""

    def __init__(
        self,
        *,
        drafts_file: Path | None = None,
        db: PostgresDatabase | None = None,
    ) -> None:
        self.db = db
        self.drafts_file = (drafts_file or settings.draft_sessions_file).resolve()
        self._lock = asyncio.Lock()

    def ensure_initialized(self) -> None:
        if self.db is not None:
            self.db.ensure_schema()
            return
        self.drafts_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.drafts_file.exists():
            write_json_atomic(self.drafts_file, {"drafts": {}})

    async def get_draft(self, draft_id: str) -> DraftSession | None:
        if self.db is not None:
            def _load() -> DraftSession | None:
                assert self.db is not None
                with self.db.connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT status, state FROM draft_sessions WHERE draft_id = %s",
                            (draft_id,),
                        )
                        row = cur.fetchone()
                if row is None:
                    return None
                st = dict(row[1] or {})
                st["status"] = row[0]
                return DraftSession.from_dict(st)

            return await asyncio.to_thread(_load)

        async with self._lock:
            data = _read_store(self.drafts_file, "drafts")
            raw = data["drafts"].get(draft_id)
            return DraftSession.from_dict(raw) if isinstance(raw, dict) else None

    async def save_draft(self, draft: DraftSession) -> DraftSession:
        draft.updated_at = datetime.now(timezone.utc).isoformat()
        payload = draft.to_dict()
        if self.db is not None:
            def _save() -> DraftSession:
                assert self.db is not None
                with self.db.connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            INSERT INTO draft_sessions (draft_id, owner_id, mode, status, state, updated_at)
                            VALUES (%s, %s, %s, %s, %s, NOW())
                            ON CONFLICT (draft_id) DO UPDATE SET
                                status = EXCLUDED.status,
                                state = EXCLUDED.state,
                                updated_at = NOW()
                            """,
                            (draft.draft_id, draft.owner_id, draft.mode, draft.status, Jsonb(payload)),
                        )
                    conn.commit()
                return draft

            return await asyncio.to_thread(_save)

        async with self._lock:
            data = _read_store(self.drafts_file, "drafts")
            data["drafts"][draft.draft_id] = payload
            write_json_atomic(self.drafts_file, data)
            return draft

    async def find_duel_pair(self, duel_id: str) -> list[DraftSession]:
        """Return all DraftSessions belonging to `duel_id`."""
        if self.db is not None:
            def _load() -> list[DraftSession]:
                assert self.db is not None
                with self.db.connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT status, state FROM draft_sessions WHERE mode = 'duel' AND status <> 'cancelled' AND state->>'duel_id' = %s",
                            (duel_id,),
                        )
                        rows = cur.fetchall()
                out = []
                for r in rows:
                    st = dict(r[1] or {})
                    st["status"] = r[0]
                    out.append(DraftSession.from_dict(st))
                return out

            return await asyncio.to_thread(_load)

        async with self._lock:
            data = _read_store(self.drafts_file, "drafts")
            return [
                DraftSession.from_dict(raw)
                for raw in data["drafts"].values()
                if isinstance(raw, dict)
                and raw.get("mode", "duel") == "duel"
                and raw.get("status") != "cancelled"
                and raw.get("duel_id") == duel_id
            ]

    async def get_duel_challenge(self, challenge_id: str) -> DraftDuelChallenge | None:
        if self.db is not None:
            def _load() -> DraftDuelChallenge | None:
                assert self.db is not None
                with self.db.connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT status, state FROM draft_sessions WHERE draft_id = %s AND mode = 'challenge'",
                            (f"ch_{challenge_id}",),
                        )
                        row = cur.fetchone()
                if row is None:
                    return None
                st = dict(row[1] or {})
                st["status"] = row[0]
                return DraftDuelChallenge.from_dict(st)

            return await asyncio.to_thread(_load)

        async with self._lock:
            data = _read_store(self.drafts_file, "drafts")
            raw = data["drafts"].get(f"ch_{challenge_id}")
            return DraftDuelChallenge.from_dict(raw) if isinstance(raw, dict) else None

    async def save_duel_challenge(self, challenge: DraftDuelChallenge) -> DraftDuelChallenge:
        challenge.updated_at = datetime.now(timezone.utc).isoformat()
        payload = challenge.to_dict()
        if self.db is not None:
            def _save() -> DraftDuelChallenge:
                assert self.db is not None
                with self.db.connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            INSERT INTO draft_sessions (draft_id, owner_id, mode, status, state, updated_at)
                            VALUES (%s, %s, 'challenge', %s, %s, NOW())
                            ON CONFLICT (draft_id) DO UPDATE SET
                                status = EXCLUDED.status,
                                state = EXCLUDED.state,
                                updated_at = NOW()
                            """,
                            (f"ch_{challenge.challenge_id}", challenge.p1_id, challenge.status, Jsonb(payload)),
                        )
                    conn.commit()
                return challenge

            return await asyncio.to_thread(_save)

        async with self._lock:
            data = _read_store(self.drafts_file, "drafts")
            data["drafts"][f"ch_{challenge.challenge_id}"] = payload
            write_json_atomic(self.drafts_file, data)
            return challenge

    async def create_duel_challenge(
        self,
        *,
        chat_id: int,
        p1_id: int,
        p2_id: int,
        p1_username: str,
        p2_username: str,
    ) -> DraftDuelChallenge:
        challenge = DraftDuelChallenge(
            challenge_id=uuid.uuid4().hex[:10],
            chat_id=chat_id,
            p1_id=p1_id,
            p2_id=p2_id,
            p1_username=p1_username,
            p2_username=p2_username,
        )
        return await self.save_duel_challenge(challenge)

    async def cancel_draft(self, draft_id: str) -> None:
        """Mark a draft session cancelled if DM delivery fails before drafting begins."""
        draft = await self.get_draft(draft_id)
        if draft is not None and draft.status == "drafting":
            draft.status = "cancelled"
            await self.save_draft(draft)

    async def start_draft(
        self,
        *,
        owner_id: int,
        owner_username: str,
        chat_id: int,
        owned_cards: list[dict[str, Any]],
        mode: str = "duel",
        duel_id: str | None = None,
        opponent_id: int | None = None,
        opponent_username: str | None = None,
        excluded_names: set[str] | None = None,
        rng: random.Random | None = None,
    ) -> DraftSession:
        """Initialize an 11-slot Blind Draft (deduplicated per player across formats)."""
        unique_cards: list[dict[str, str]] = []
        seen_players: set[str] = set()
        for c in owned_cards:
            name = str(c.get("name", "")).strip()
            fmt = str(c.get("format", "")).strip().casefold()
            if not name or not fmt:
                continue
            pkey = canonical_name_key(name)
            if pkey not in seen_players:
                seen_players.add(pkey)
                unique_cards.append({"name": name, "format": fmt})

        if len(unique_cards) < settings.min_draft_cards:
            raise PvPDraftError(
                f"You need at least {settings.min_draft_cards} unique players to enter Draft Duel "
                f"(you currently own {len(unique_cards)})."
            )

        gen = rng or random.Random()
        gen.shuffle(unique_cards)
        excl = excluded_names or set()
        first_idx = next(
            (i for i, c in enumerate(unique_cards) if canonical_name_key(c["name"]) not in excl),
            0,
        )
        first_card = unique_cards.pop(first_idx)
        draft = DraftSession(
            draft_id=uuid.uuid4().hex[:10],
            owner_id=owner_id,
            owner_username=owner_username,
            chat_id=chat_id,
            mode=mode,
            status="drafting",
            pool_remaining=unique_cards,
            current_card=first_card,
            duel_id=duel_id,
            opponent_id=opponent_id,
            opponent_username=opponent_username,
        )
        return await self.save_draft(draft)

    async def _opponent_placed_keys(self, draft: DraftSession) -> set[str]:
        """Return canonical player keys already locked into the opponent's draft slots."""
        if not draft.duel_id:
            return set()
        pair = await self.find_duel_pair(draft.duel_id)
        opp_keys: set[str] = set()
        for other in pair:
            if other.draft_id != draft.draft_id:
                for placed in other.slots.values():
                    if placed is not None and placed.get("name"):
                        opp_keys.add(canonical_name_key(str(placed["name"])))
        return opp_keys

    @staticmethod
    def _draw_non_conflicting(
        pool: list[dict[str, str]],
        excluded: set[str],
        gen: random.Random,
    ) -> dict[str, str] | None:
        while pool:
            idx = gen.randrange(len(pool))
            candidate = pool.pop(idx)
            if canonical_name_key(candidate["name"]) not in excluded:
                return candidate
        return None

    async def pick_slot(
        self,
        *,
        draft_id: str,
        actor_id: int,
        slot: str,
        rng: random.Random | None = None,
    ) -> DraftSession:
        """Lock `current_card` into `slot`, blocking any player already picked by opponent."""
        draft = await self.get_draft(draft_id)
        if draft is None:
            raise PvPDraftError("Draft session not found.")
        if actor_id != draft.owner_id:
            raise PvPDraftError("Only the draft owner can place cards on this board!")
        if draft.status != "drafting" or draft.current_card is None:
            raise PvPDraftError("This draft is already completed.")
        if slot not in DRAFT_SLOT_ORDER or draft.slots.get(slot) is not None:
            raise PvPDraftError("That draft slot is already filled or invalid.")

        gen = rng or random.Random()
        opp_keys = await self._opponent_placed_keys(draft)
        current_key = canonical_name_key(draft.current_card["name"])

        if current_key in opp_keys:
            # Opponent already got this player! Do NOT allow setting them; skip to next unpicked card.
            skipped_name = draft.current_card["name"]
            next_card = self._draw_non_conflicting(draft.pool_remaining, opp_keys, gen)
            if next_card is None:
                raise PvPDraftError(
                    f"Opponent already drafted {skipped_name}, and no non-overlapping cards remain in your deck!"
                )
            draft.current_card = next_card
            saved = await self.save_draft(draft)
            saved._skipped_conflict_name = skipped_name  # type: ignore[attr-defined]
            return saved

        draft.slots[slot] = dict(draft.current_card)
        if draft.empty_slots():
            draft.current_card = self._draw_non_conflicting(
                draft.pool_remaining, opp_keys, gen
            )
            if draft.current_card is None:
                draft.status = "completed"
        else:
            draft.current_card = None
            draft.status = "completed"

        return await self.save_draft(draft)

    async def autofill_remaining(self, draft_id: str) -> DraftSession:
        """Auto-place remaining empty slots on 60s expiry, never picking opponent's players."""
        draft = await self.get_draft(draft_id)
        if draft is None or draft.status != "drafting":
            raise PvPDraftError("Draft cannot be auto-filled.")
        opp_keys = await self._opponent_placed_keys(draft)
        gen = random.Random()
        for slot in draft.empty_slots():
            while (
                draft.current_card is not None
                and canonical_name_key(draft.current_card["name"]) in opp_keys
            ):
                draft.current_card = self._draw_non_conflicting(
                    draft.pool_remaining, opp_keys, gen
                )
            if draft.current_card is None:
                break
            draft.slots[slot] = dict(draft.current_card)
            draft.current_card = self._draw_non_conflicting(
                draft.pool_remaining, opp_keys, gen
            )
        draft.current_card = None
        draft.status = "completed"
        return await self.save_draft(draft)

    async def run_solo_gauntlet(
        self,
        *,
        draft_id: str,
        team_name: str,
        stadium_key: str,
        dataset_manager: DatasetManager,
        currency_manager: CurrencyManager,
        overs: int = 20,
        seed: int | None = None,
    ) -> dict[str, Any]:
        """Pit a completed 11-slot drafted squad against 3 escalating AI Clubhouses."""
        draft = await self.get_draft(draft_id)
        if draft is None or draft.empty_slots():
            raise PvPDraftError("Finish filling all 11 draft slots before entering the Gauntlet.")
        if draft.status == "rewarded":
            raise PvPDraftError("Gauntlet already completed for this draft!")

        all_by_fmt = await dataset_manager.read_all_formats()
        lookup: dict[tuple[str, str], dict[str, Any]] = {}
        for fmt, players in all_by_fmt.items():
            for p in players:
                copy_p = copy.deepcopy(p)
                copy_p["format"] = fmt
                lookup[(canonical_name_key(str(p.get("name", ""))), fmt)] = copy_p

        filled_slots = {k: v for k, v in draft.slots.items() if v is not None}
        user_spec = draft_slots_to_team_spec(
            team_id=f"u_{draft.owner_id}",
            team_name=team_name,
            owner_id=draft.owner_id,
            username=draft.owner_username,
            slots=filled_slots,
            dataset_lookup=lookup,
            stadium_key=stadium_key,
        )

        gen = random.Random(seed)
        tiers = [
            ("Round 1 • Emerging Challengers", 1),
            ("Round 2 • Premier Contenders", 2),
            ("Round 3 • Champions XI", 3),
        ]
        round_summaries: list[str] = []
        wins = 0
        for label, tier in tiers:
            ai_list = await build_ai_clubhouses(
                dataset_manager=dataset_manager,
                count=1,
                tier=tier,
                custom_names=[label],
                rng=gen,
            )
            res = simulate_t20_match(
                user_spec,
                ai_list[0],
                overs=overs,
                seed=gen.randint(1, 10**9),
            )
            won = res["winner_id"] == user_spec.team_id
            if won:
                wins += 1
            badge = "✅ WON" if won else "❌ LOST"
            round_summaries.append(f"{badge} | {res['summary_line']}")

        swept = wins == 3
        reward = settings.draft_gauntlet_counters if swept else 0
        new_balance: int | None = None
        if swept:
            new_balance = await currency_manager.add_cash(
                draft.owner_id,
                reward,
                username=draft.owner_username,
                instant=True,
            )

        draft.gauntlet_results = round_summaries
        draft.status = "rewarded"
        await self.save_draft(draft)

        return {
            "wins": wins,
            "swept": swept,
            "reward": reward,
            "new_balance": new_balance,
            "team_name": team_name,
            "wk_penalty": user_spec.wk_penalty,
            "chemistry_perks": user_spec.chemistry_perks,
            "rounds": round_summaries,
        }
