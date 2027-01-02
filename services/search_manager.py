"""Persistent timed role search manager (`/search <role>`) with DB and memory stores."""

from __future__ import annotations

import asyncio
import copy
import logging
import random
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import psycopg
from psycopg.types.json import Jsonb

from config import SUPPORTED_FORMATS, ThresholdConfig
from services.role_detection import analyze_player
from utils.validators import canonical_name_key

if TYPE_CHECKING:
    from services.database import PostgresDatabase

logger = logging.getLogger(__name__)

SEARCH_ROLE_LABELS: dict[str, str] = {
    "wicketkeeper": "Wicketkeeper",
    "bowler": "Bowler",
    "batter": "Batter",
    "all-rounder": "All-Rounder",
}

_SEARCH_ROLE_ALIASES: dict[str, str] = {
    "wicketkeeper": "wicketkeeper",
    "wicketkeepers": "wicketkeeper",
    "wicket-keeper": "wicketkeeper",
    "wicket keeper": "wicketkeeper",
    "wk": "wicketkeeper",
    "keeper": "wicketkeeper",
    "bowler": "bowler",
    "bowlers": "bowler",
    "bowl": "bowler",
    "batter": "batter",
    "batters": "batter",
    "batsman": "batter",
    "batsmen": "batter",
    "bat": "batter",
    "all-rounder": "all-rounder",
    "all rounder": "all-rounder",
    "allrounder": "all-rounder",
    "all-rounders": "all-rounder",
    "all rounders": "all-rounder",
    "allrounders": "all-rounder",
    "ar": "all-rounder",
}


class SearchStorageError(RuntimeError):
    """Raised when reading or updating pending searches fails."""


def normalize_search_role(raw: str) -> str | None:
    """Normalize user input role filter to one of the four supported role keys."""
    if not raw or not raw.strip():
        return None
    cleaned = " ".join(raw.strip().casefold().split())
    return _SEARCH_ROLE_ALIASES.get(cleaned)


def format_remaining_duration(seconds: float) -> str:
    """Render remaining wait duration in human-readable form (e.g., `59m 12s`)."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


@dataclass(frozen=True)
class MatchedCard:
    """A player card matched by a role filter across formats."""

    format: str
    player_record: dict[str, Any]
    role_label: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "player_record": copy.deepcopy(self.player_record),
            "role_label": self.role_label,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MatchedCard":
        return cls(
            format=str(data.get("format", "")).strip().casefold(),
            player_record=copy.deepcopy(data.get("player_record", {})),
            role_label=str(data.get("role_label", "")).strip(),
        )


@dataclass(frozen=True)
class SearchResolution:
    """Resolved outcome when a 1-hour search finishes."""

    outcome: str  # "not_found" | "single" | "choose_two" | "duel"
    cards: list[MatchedCard] = field(default_factory=list)


DUEL_DELIVERIES: tuple[str, ...] = ("Yorker", "Bouncer", "Slower Ball")
DUEL_SHOTS: tuple[str, ...] = ("Lofted Drive", "Defend", "Sweep")
_SHOT_BEATS_DELIVERY: dict[str, str] = {
    "Lofted Drive": "Yorker",
    "Defend": "Bouncer",
    "Sweep": "Slower Ball",
}
DUEL_CLUES: tuple[dict[str, Any], ...] = (
    {
        "cue": "Seam upright — Yorker or Bouncer incoming!",
        "candidates": ("Yorker", "Bouncer"),
    },
    {
        "cue": "Wrist roll — Slower Ball or Yorker incoming!",
        "candidates": ("Slower Ball", "Yorker"),
    },
    {
        "cue": "Shoulder dip — Bouncer or Slower Ball incoming!",
        "candidates": ("Bouncer", "Slower Ball"),
    },
)


@dataclass
class PendingSearch:
    """Tracked timed `/search` job (persisted in PostgreSQL or memory)."""

    search_id: str
    chat_id: int
    user_id: int
    user_mention: str | None
    username: str | None
    role_filter: str
    reply_to_message_id: int | None
    status: str  # "pending" | "processing" | "awaiting_choice" | "awaiting_duel" | "completed" | "not_found"
    outcome: str | None
    offered_cards: list[dict[str, Any]]
    chosen_index: int | None
    created_at: datetime
    complete_at: datetime
    duel_state: dict[str, Any] | None = None
    completed_at: datetime | None = None


@dataclass(frozen=True)
class DuelTurnOutcome:
    """Result of playing one ball in a 3-Ball Over `/search` duel."""

    status: str  # "in_progress" | "signed_100" | "signed_50" | "missed_50" | "lost" | "not_found" | "not_owner" | "already_finished" | "stale_round" | "invalid"
    search: PendingSearch | None = None
    duel_state: dict[str, Any] | None = None
    card: MatchedCard | None = None
    signed: bool = False
    last_ball: dict[str, Any] | None = None


@dataclass(frozen=True)
class SearchChoiceOutcome:
    """Result of a user picking one of the two cards offered by `/search`."""

    status: str  # "claimed" | "not_found" | "not_owner" | "already_claimed" | "invalid"
    search: PendingSearch | None = None
    chosen_card: MatchedCard | None = None


def _matches_role_filter(
    role_filter: str,
    *,
    is_wicketkeeper: bool,
    is_batter: bool,
    is_bowler: bool,
) -> bool:
    if role_filter == "wicketkeeper":
        return is_wicketkeeper
    if role_filter == "bowler":
        return is_bowler and not is_batter
    if role_filter == "batter":
        return is_batter and not is_bowler
    if role_filter == "all-rounder":
        return is_batter and is_bowler
    return False


def find_matching_cards(
    datasets: dict[str, list[dict[str, Any]]],
    role_filter: str,
    *,
    thresholds: ThresholdConfig | None = None,
) -> list[MatchedCard]:
    """Return every `(format, player_record)` across datasets matching `role_filter`."""
    normalized_role = normalize_search_role(role_filter)
    if normalized_role is None:
        return []

    matches: list[MatchedCard] = []
    for fmt in SUPPORTED_FORMATS:
        for record in datasets.get(fmt, []):
            analysis = analyze_player(record, thresholds=thresholds)
            if _matches_role_filter(
                normalized_role,
                is_wicketkeeper=analysis.is_wicketkeeper,
                is_batter=analysis.is_batter,
                is_bowler=analysis.is_bowler,
            ):
                matches.append(
                    MatchedCard(
                        format=fmt,
                        player_record=copy.deepcopy(record),
                        role_label=analysis.role,
                    )
                )
    return matches


def _row_to_pending_search(row: tuple[Any, ...]) -> PendingSearch:
    offered = list(row[9]) if isinstance(row[9], list) else []
    duel_state = copy.deepcopy(row[14]) if isinstance(row[14], dict) else None
    return PendingSearch(
        search_id=str(row[0]),
        chat_id=int(row[1]),
        user_id=int(row[2]),
        user_mention=row[3],
        username=row[4],
        role_filter=str(row[5]),
        reply_to_message_id=int(row[6]) if row[6] is not None else None,
        status=str(row[7]),
        outcome=row[8],
        offered_cards=copy.deepcopy(offered),
        chosen_index=int(row[10]) if row[10] is not None else None,
        created_at=row[11],
        complete_at=row[12],
        completed_at=row[13],
        duel_state=duel_state,
    )


_SEARCH_SELECT_COLS = """
    search_id, chat_id, user_id, user_mention, username,
    role_filter, reply_to_message_id, status, outcome,
    offered_cards, chosen_index, created_at, complete_at, completed_at, duel_state
"""


class SearchManager:
    """Manages 1-hour `/search` jobs, randomized outcomes, 2-card pick, and 3-ball duel."""

    def __init__(
        self,
        *,
        duration_seconds: int = 3600,
        not_found_probability: float = 0.20,
        choose_two_probability: float = 0.25,
        duel_probability: float = 0.25,
        db: PostgresDatabase | None = None,
    ) -> None:
        self.db = db
        self.duration_seconds = max(0, int(duration_seconds))
        self.not_found_probability = max(0.0, min(1.0, float(not_found_probability)))
        self.choose_two_probability = max(0.0, min(1.0, float(choose_two_probability)))
        self.duel_probability = max(0.0, min(1.0, float(duel_probability)))
        self._searches: dict[str, PendingSearch] = {}
        self._lock = asyncio.Lock()

    def ensure_initialized(self) -> None:
        """Ensure PostgreSQL tables exist when a database backend is configured."""
        if self.db is not None:
            self.db.ensure_schema()

    def _pg_get_pending_for_user(self, user_id: int) -> PendingSearch | None:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT {_SEARCH_SELECT_COLS}
                        FROM pending_searches
                        WHERE user_id = %s AND status IN ('pending', 'processing')
                        ORDER BY created_at DESC
                        LIMIT 1
                        """,
                        (user_id,),
                    )
                    row = cur.fetchone()
                    return _row_to_pending_search(row) if row else None
        except psycopg.Error as exc:
            raise SearchStorageError(f"Failed reading pending search: {exc}") from exc

    async def get_pending_for_user(self, user_id: int) -> PendingSearch | None:
        """Return the user's active in-progress search, if one exists."""
        if self.db is not None:
            return await asyncio.to_thread(self._pg_get_pending_for_user, user_id)

        async with self._lock:
            for item in self._searches.values():
                if item.user_id == user_id and item.status in {"pending", "processing"}:
                    return copy.deepcopy(item)
            return None

    def _pg_start_search(
        self,
        *,
        chat_id: int,
        user_id: int,
        user_mention: str | None,
        username: str | None,
        role_filter: str,
        reply_to_message_id: int | None,
    ) -> tuple[PendingSearch, bool]:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT {_SEARCH_SELECT_COLS}
                        FROM pending_searches
                        WHERE user_id = %s AND status IN ('pending', 'processing')
                        ORDER BY created_at DESC
                        LIMIT 1
                        """,
                        (user_id,),
                    )
                    existing_row = cur.fetchone()
                    if existing_row is not None:
                        return _row_to_pending_search(existing_row), False

                    search_id = uuid.uuid4().hex[:12]
                    cur.execute(
                        f"""
                        INSERT INTO pending_searches (
                            search_id, chat_id, user_id, user_mention, username,
                            role_filter, reply_to_message_id, status,
                            created_at, complete_at
                        )
                        VALUES (
                            %s, %s, %s, %s, %s,
                            %s, %s, 'pending',
                            NOW(), NOW() + (%s * INTERVAL '1 second')
                        )
                        RETURNING {_SEARCH_SELECT_COLS}
                        """,
                        (
                            search_id,
                            chat_id,
                            user_id,
                            user_mention,
                            username,
                            role_filter,
                            reply_to_message_id,
                            self.duration_seconds,
                        ),
                    )
                    created_row = cur.fetchone()
                conn.commit()
            assert created_row is not None
            return _row_to_pending_search(created_row), True
        except psycopg.Error as exc:
            raise SearchStorageError(f"Failed creating search job: {exc}") from exc

    async def start_search(
        self,
        *,
        chat_id: int,
        user_id: int,
        role_filter: str,
        user_mention: str | None = None,
        username: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> tuple[PendingSearch, bool]:
        """Start a new timed search unless the user already has one pending."""
        normalized_role = normalize_search_role(role_filter)
        if normalized_role is None:
            raise ValueError(f"Unsupported search role: {role_filter!r}")

        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_start_search,
                chat_id=chat_id,
                user_id=user_id,
                user_mention=user_mention,
                username=username,
                role_filter=normalized_role,
                reply_to_message_id=reply_to_message_id,
            )

        async with self._lock:
            for item in self._searches.values():
                if item.user_id == user_id and item.status in {"pending", "processing"}:
                    return copy.deepcopy(item), False

            now = datetime.now(timezone.utc)
            search = PendingSearch(
                search_id=uuid.uuid4().hex[:12],
                chat_id=chat_id,
                user_id=user_id,
                user_mention=user_mention,
                username=username,
                role_filter=normalized_role,
                reply_to_message_id=reply_to_message_id,
                status="pending",
                outcome=None,
                offered_cards=[],
                chosen_index=None,
                created_at=now,
                complete_at=now + timedelta(seconds=self.duration_seconds),
            )
            self._searches[search.search_id] = search
            return copy.deepcopy(search), True

    def _pg_claim_due_searches(self, limit: int) -> list[PendingSearch]:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        WITH due AS (
                            SELECT search_id
                            FROM pending_searches
                            WHERE status = 'pending' AND complete_at <= NOW()
                            ORDER BY complete_at ASC
                            LIMIT %s
                            FOR UPDATE SKIP LOCKED
                        )
                        UPDATE pending_searches p
                        SET status = 'processing'
                        FROM due
                        WHERE p.search_id = due.search_id
                        RETURNING p.search_id, p.chat_id, p.user_id, p.user_mention, p.username,
                                  p.role_filter, p.reply_to_message_id, p.status, p.outcome,
                                  p.offered_cards, p.chosen_index, p.created_at, p.complete_at, p.completed_at, p.duel_state
                        """,
                        (limit,),
                    )
                    rows = cur.fetchall()
                conn.commit()
            return [_row_to_pending_search(r) for r in rows]
        except psycopg.Error as exc:
            raise SearchStorageError(f"Failed claiming due searches: {exc}") from exc

    async def claim_due_searches(self, limit: int = 10) -> list[PendingSearch]:
        """Atomically claim due `'pending'` searches so workers never double-deliver."""
        safe_limit = max(1, int(limit))
        if self.db is not None:
            return await asyncio.to_thread(self._pg_claim_due_searches, safe_limit)

        now = datetime.now(timezone.utc)
        claimed: list[PendingSearch] = []
        async with self._lock:
            due_items = sorted(
                (
                    s
                    for s in self._searches.values()
                    if s.status == "pending" and s.complete_at <= now
                ),
                key=lambda s: s.complete_at,
            )
            for item in due_items[:safe_limit]:
                item.status = "processing"
                claimed.append(copy.deepcopy(item))
        return claimed

    def _pg_finalize_search(
        self,
        search_id: str,
        *,
        status: str,
        outcome: str,
        offered_cards: list[dict[str, Any]],
        chosen_index: int | None,
        duel_state: dict[str, Any] | None,
    ) -> PendingSearch | None:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        UPDATE pending_searches
                        SET status = %s,
                            outcome = %s,
                            offered_cards = %s,
                            chosen_index = %s,
                            duel_state = %s,
                            completed_at = NOW()
                        WHERE search_id = %s
                        RETURNING {_SEARCH_SELECT_COLS}
                        """,
                        (
                            status,
                            outcome,
                            Jsonb(offered_cards),
                            chosen_index,
                            Jsonb(duel_state) if duel_state is not None else None,
                            search_id,
                        ),
                    )
                    row = cur.fetchone()
                conn.commit()
            return _row_to_pending_search(row) if row else None
        except psycopg.Error as exc:
            raise SearchStorageError(f"Failed finalizing search '{search_id}': {exc}") from exc

    async def finalize_search(
        self,
        search_id: str,
        *,
        status: str,
        outcome: str,
        offered_cards: list[dict[str, Any]] | None = None,
        chosen_index: int | None = None,
        duel_state: dict[str, Any] | None = None,
    ) -> PendingSearch | None:
        """Persist finalized outcome (`not_found`, `completed`, `awaiting_choice`, or `awaiting_duel`)."""
        cards_payload = copy.deepcopy(offered_cards) if offered_cards else []
        duel_payload = copy.deepcopy(duel_state) if duel_state is not None else None
        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_finalize_search,
                search_id,
                status=status,
                outcome=outcome,
                offered_cards=cards_payload,
                chosen_index=chosen_index,
                duel_state=duel_payload,
            )

        async with self._lock:
            item = self._searches.get(search_id)
            if item is None:
                return None
            item.status = status
            item.outcome = outcome
            item.offered_cards = cards_payload
            item.chosen_index = chosen_index
            item.duel_state = duel_payload
            item.completed_at = datetime.now(timezone.utc)
            return copy.deepcopy(item)

    def _pg_choose_card(
        self, search_id: str, user_id: int, choice_index: int
    ) -> SearchChoiceOutcome:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT {_SEARCH_SELECT_COLS}
                        FROM pending_searches
                        WHERE search_id = %s
                        FOR UPDATE
                        """,
                        (search_id,),
                    )
                    row = cur.fetchone()
                    if row is None:
                        conn.rollback()
                        return SearchChoiceOutcome(status="not_found")

                    search = _row_to_pending_search(row)
                    if search.user_id != user_id:
                        conn.rollback()
                        return SearchChoiceOutcome(status="not_owner", search=search)
                    if search.status != "awaiting_choice":
                        conn.rollback()
                        return SearchChoiceOutcome(status="already_claimed", search=search)
                    if not (0 <= choice_index < len(search.offered_cards)):
                        conn.rollback()
                        return SearchChoiceOutcome(status="invalid", search=search)

                    cur.execute(
                        f"""
                        UPDATE pending_searches
                        SET status = 'completed',
                            chosen_index = %s,
                            completed_at = NOW()
                        WHERE search_id = %s AND status = 'awaiting_choice'
                        RETURNING {_SEARCH_SELECT_COLS}
                        """,
                        (choice_index, search_id),
                    )
                    updated_row = cur.fetchone()
                conn.commit()
            if updated_row is None:
                return SearchChoiceOutcome(status="already_claimed", search=search)
            updated = _row_to_pending_search(updated_row)
            chosen_card = MatchedCard.from_dict(updated.offered_cards[choice_index])
            return SearchChoiceOutcome(
                status="claimed", search=updated, chosen_card=chosen_card
            )
        except psycopg.Error as exc:
            raise SearchStorageError(f"Failed claiming search choice: {exc}") from exc

    async def choose_card(
        self, search_id: str, user_id: int, choice_index: int
    ) -> SearchChoiceOutcome:
        """Atomically claim one of the two cards offered by a `/search` result."""
        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_choose_card, search_id, user_id, choice_index
            )

        async with self._lock:
            item = self._searches.get(search_id)
            if item is None:
                return SearchChoiceOutcome(status="not_found")
            snapshot = copy.deepcopy(item)
            if item.user_id != user_id:
                return SearchChoiceOutcome(status="not_owner", search=snapshot)
            if item.status != "awaiting_choice":
                return SearchChoiceOutcome(status="already_claimed", search=snapshot)
            if not (0 <= choice_index < len(item.offered_cards)):
                return SearchChoiceOutcome(status="invalid", search=snapshot)

            item.status = "completed"
            item.chosen_index = choice_index
            item.completed_at = datetime.now(timezone.utc)
            chosen_card = MatchedCard.from_dict(item.offered_cards[choice_index])
            return SearchChoiceOutcome(
                status="claimed", search=copy.deepcopy(item), chosen_card=chosen_card
            )

    def create_initial_duel_state(
        self, card: MatchedCard, *, rng: random.Random | None = None
    ) -> dict[str, Any]:
        """Build the initial 3-Ball Over duel state for a surfaced player card."""
        rand = rng or random
        return {
            "card": card.to_dict(),
            "round": 0,
            "wins": 0,
            "clue_idx": rand.randrange(len(DUEL_CLUES)),
            "history": [],
            "result_status": None,
        }

    def _apply_duel_ball(
        self,
        state: dict[str, Any],
        round_idx: int,
        shot_idx: int,
        rand: random.Random | Any,
    ) -> tuple[str, dict[str, Any], bool, dict[str, Any], str]:
        clue_idx = int(state.get("clue_idx", 0)) % len(DUEL_CLUES)
        candidates = DUEL_CLUES[clue_idx]["candidates"]
        delivery = str(rand.choice(candidates))
        shot = DUEL_SHOTS[shot_idx]
        won_ball = _SHOT_BEATS_DELIVERY.get(shot) == delivery

        history = list(state.get("history", []))
        ball_entry = {
            "ball": round_idx + 1,
            "delivery": delivery,
            "shot": shot,
            "won": won_ball,
        }
        history.append(ball_entry)
        wins = int(state.get("wins", 0)) + (1 if won_ball else 0)
        next_round = round_idx + 1

        new_state = {
            **state,
            "round": next_round,
            "wins": wins,
            "history": history,
            "clue_idx": rand.randrange(len(DUEL_CLUES)),
        }

        if next_round < 3:
            new_state["result_status"] = None
            return "in_progress", new_state, False, ball_entry, "awaiting_duel"

        signed = False
        if wins >= 3:
            result_status = "signed_100"
            signed = True
            db_status = "completed"
        elif wins == 2:
            if rand.random() < 0.50:
                result_status = "signed_50"
                signed = True
                db_status = "completed"
            else:
                result_status = "missed_50"
                signed = False
                db_status = "not_found"
        else:
            result_status = "lost"
            signed = False
            db_status = "not_found"

        new_state["result_status"] = result_status
        return result_status, new_state, signed, ball_entry, db_status

    def _pg_play_duel_ball(
        self,
        search_id: str,
        user_id: int,
        round_idx: int,
        shot_idx: int,
        rand: random.Random | Any,
    ) -> DuelTurnOutcome:
        assert self.db is not None
        try:
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT {_SEARCH_SELECT_COLS}
                        FROM pending_searches
                        WHERE search_id = %s
                        FOR UPDATE
                        """,
                        (search_id,),
                    )
                    row = cur.fetchone()
                    if row is None:
                        conn.rollback()
                        return DuelTurnOutcome(status="not_found")

                    search = _row_to_pending_search(row)
                    if search.user_id != user_id:
                        conn.rollback()
                        return DuelTurnOutcome(status="not_owner", search=search)
                    if search.status != "awaiting_duel" or not isinstance(search.duel_state, dict):
                        conn.rollback()
                        return DuelTurnOutcome(status="already_finished", search=search)

                    current_round = int(search.duel_state.get("round", 0))
                    if current_round != round_idx:
                        conn.rollback()
                        return DuelTurnOutcome(
                            status="stale_round",
                            search=search,
                            duel_state=copy.deepcopy(search.duel_state),
                        )
                    if not (0 <= shot_idx < len(DUEL_SHOTS)):
                        conn.rollback()
                        return DuelTurnOutcome(status="invalid", search=search)

                    result_status, new_state, signed, ball_entry, db_status = self._apply_duel_ball(
                        search.duel_state, round_idx, shot_idx, rand
                    )
                    cur.execute(
                        f"""
                        UPDATE pending_searches
                        SET status = %s,
                            duel_state = %s,
                            chosen_index = %s,
                            completed_at = CASE WHEN %s = 'awaiting_duel' THEN completed_at ELSE NOW() END
                        WHERE search_id = %s AND status = 'awaiting_duel'
                        RETURNING {_SEARCH_SELECT_COLS}
                        """,
                        (
                            db_status,
                            Jsonb(new_state),
                            0 if signed else None,
                            db_status,
                            search_id,
                        ),
                    )
                    updated_row = cur.fetchone()
                conn.commit()
            if updated_row is None:
                return DuelTurnOutcome(status="already_finished", search=search)
            updated = _row_to_pending_search(updated_row)
            card = MatchedCard.from_dict(new_state["card"])
            return DuelTurnOutcome(
                status=result_status,
                search=updated,
                duel_state=new_state,
                card=card,
                signed=signed,
                last_ball=ball_entry,
            )
        except psycopg.Error as exc:
            raise SearchStorageError(f"Failed advancing search duel: {exc}") from exc

    async def play_duel_ball(
        self,
        search_id: str,
        user_id: int,
        round_idx: int,
        shot_idx: int,
        *,
        rng: random.Random | None = None,
    ) -> DuelTurnOutcome:
        """Advance one ball of a 3-Ball Over duel atomically inside its locked record."""
        rand = rng or random
        if self.db is not None:
            return await asyncio.to_thread(
                self._pg_play_duel_ball, search_id, user_id, round_idx, shot_idx, rand
            )

        async with self._lock:
            item = self._searches.get(search_id)
            if item is None:
                return DuelTurnOutcome(status="not_found")
            snapshot = copy.deepcopy(item)
            if item.user_id != user_id:
                return DuelTurnOutcome(status="not_owner", search=snapshot)
            if item.status != "awaiting_duel" or not isinstance(item.duel_state, dict):
                return DuelTurnOutcome(status="already_finished", search=snapshot)
            current_round = int(item.duel_state.get("round", 0))
            if current_round != round_idx:
                return DuelTurnOutcome(
                    status="stale_round",
                    search=snapshot,
                    duel_state=copy.deepcopy(item.duel_state),
                )
            if not (0 <= shot_idx < len(DUEL_SHOTS)):
                return DuelTurnOutcome(status="invalid", search=snapshot)

            result_status, new_state, signed, ball_entry, db_status = self._apply_duel_ball(
                item.duel_state, round_idx, shot_idx, rand
            )
            item.status = db_status
            item.duel_state = new_state
            if db_status != "awaiting_duel":
                item.completed_at = datetime.now(timezone.utc)
                item.chosen_index = 0 if signed else None
            card = MatchedCard.from_dict(new_state["card"])
            return DuelTurnOutcome(
                status=result_status,
                search=copy.deepcopy(item),
                duel_state=copy.deepcopy(new_state),
                card=card,
                signed=signed,
                last_ball=ball_entry,
            )

    def resolve_outcome(
        self,
        datasets: dict[str, list[dict[str, Any]]],
        role_filter: str,
        *,
        thresholds: ThresholdConfig | None = None,
        rng: random.Random | None = None,
    ) -> SearchResolution:
        """Pick randomized outcome (`not_found`, `choose_two`, `duel`, or `single`)."""
        matches = find_matching_cards(datasets, role_filter, thresholds=thresholds)
        if not matches:
            return SearchResolution(outcome="not_found", cards=[])

        rand = rng or random
        roll = rand.random()
        cutoff = self.not_found_probability
        if roll < cutoff:
            return SearchResolution(outcome="not_found", cards=[])

        cutoff += self.choose_two_probability
        if len(matches) >= 2 and roll < cutoff:
            first = rand.choice(matches)
            first_key = canonical_name_key(str(first.player_record.get("name", "")))
            other_players = [
                c
                for c in matches
                if canonical_name_key(str(c.player_record.get("name", ""))) != first_key
            ]
            pool = other_players or [c for c in matches if c != first]
            second = rand.choice(pool) if pool else None
            if second is not None:
                return SearchResolution(outcome="choose_two", cards=[first, second])

        cutoff += self.duel_probability
        if roll < cutoff:
            def _peak_rating(rec: dict[str, Any]) -> float:
                bats = rec.get("batting_positions", {})
                bowls = rec.get("bowling", {}).get("styles", {}) if isinstance(rec.get("bowling"), dict) else {}
                mb = max((float(v) for v in bats.values()), default=0.0) if isinstance(bats, dict) else 0.0
                mw = max((float(v) for v in bowls.values()), default=0.0) if isinstance(bowls, dict) else 0.0
                wk = float(rec.get("wicketkeeping", 0))
                return max(mb, mw, wk)

            ranked = sorted(matches, key=lambda c: _peak_rating(c.player_record), reverse=True)
            top_pool = ranked[: max(1, (len(ranked) + 1) // 2)]
            return SearchResolution(outcome="duel", cards=[rand.choice(top_pool)])

        return SearchResolution(outcome="single", cards=[rand.choice(matches)])
