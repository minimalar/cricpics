"""Intelligent player lookup across all cricket format datasets."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

from config import SUPPORTED_FORMATS, settings
from utils.validators import canonical_name_key, normalize_name

_NON_ALNUM_SPACE_RE = re.compile(r"[^a-z0-9\s]")


@dataclass(frozen=True)
class PlayerSearchResult:
    """Result of searching all format datasets for a player query."""

    query: str
    exact_matches: dict[str, dict[str, Any]]
    suggestions: list[str]

    @property
    def is_found(self) -> bool:
        return bool(self.exact_matches)


def player_callback_key(player_name: str) -> str:
    """Return a short deterministic 12-char key safe for Telegram 64-byte callback_data."""
    canonical = canonical_name_key(player_name)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def _clean_for_fuzzy(text: str) -> str:
    lowered = _NON_ALNUM_SPACE_RE.sub(" ", text.casefold())
    return " ".join(lowered.split())


def compute_name_similarity(query: str, candidate: str) -> float:
    """Compute bounded [0, 1] similarity between query and candidate while avoiding false matches."""
    q_clean = _clean_for_fuzzy(query)
    c_clean = _clean_for_fuzzy(candidate)

    if len(q_clean) < 2 or not c_clean:
        return 0.0

    if q_clean == c_clean:
        return 1.0

    q_compact = q_clean.replace(" ", "")
    c_compact = c_clean.replace(" ", "")
    if q_compact == c_compact:
        return 0.99

    full_ratio = SequenceMatcher(None, q_clean, c_clean).ratio()
    compact_ratio = SequenceMatcher(None, q_compact, c_compact).ratio()

    sub_score = 0.0
    if len(q_clean) >= 3 and q_clean in c_clean:
        sub_score = 0.84 + 0.14 * (len(q_clean) / len(c_clean))

    q_tokens = q_clean.split()
    c_tokens = c_clean.split()
    token_score = 0.0

    if len(q_tokens) == 1:
        qt = q_tokens[0]
        best_tok = max((SequenceMatcher(None, qt, ct).ratio() for ct in c_tokens), default=0.0)
        if best_tok >= 0.72:
            token_score = best_tok
    else:
        token_ratios: list[float] = []
        for qt in q_tokens:
            if len(qt) == 1:
                best = 0.68 if any(ct.startswith(qt) for ct in c_tokens) else 0.0
            else:
                best = max((SequenceMatcher(None, qt, ct).ratio() for ct in c_tokens), default=0.0)
            token_ratios.append(best)
        token_avg = sum(token_ratios) / len(token_ratios)
        if token_avg >= 0.68 and min(token_ratios) >= 0.50:
            token_score = 0.35 * full_ratio + 0.65 * token_avg

    return max(full_ratio, compact_ratio, sub_score, token_score)


def matches_win_guess(guess: str, player_name: str) -> bool:
    """Return True if a `/win` guess matches the full name or a half/partial player name."""
    q_clean = _clean_for_fuzzy(guess)
    c_clean = _clean_for_fuzzy(player_name)

    if len(q_clean) < 2 or not c_clean:
        return False

    if q_clean == c_clean or q_clean.replace(" ", "") == c_clean.replace(" ", ""):
        return True

    q_tokens = q_clean.split()
    c_tokens = c_clean.split()

    if len(q_tokens) == 1:
        qt = q_tokens[0]
        if qt in c_tokens:
            return True
        if len(qt) >= 4:
            if any(ct.startswith(qt) for ct in c_tokens):
                return True
            if any(SequenceMatcher(None, qt, ct).ratio() >= 0.78 for ct in c_tokens):
                return True
        return False

    return compute_name_similarity(q_clean, c_clean) >= 0.75


def search_player_across_formats(
    datasets: dict[str, list[dict[str, Any]]],
    query: str,
    *,
    fuzzy_threshold: float | None = None,
    max_suggestions: int | None = None,
) -> PlayerSearchResult:
    """Search all four format datasets for exact matches, or return fuzzy suggestions."""
    cleaned_query = normalize_name(query)
    if not cleaned_query:
        return PlayerSearchResult(query="", exact_matches={}, suggestions=[])

    target_key = canonical_name_key(cleaned_query)
    exact_matches: dict[str, dict[str, Any]] = {}
    unique_names: dict[str, str] = {}

    for fmt in SUPPORTED_FORMATS:
        for player in datasets.get(fmt, []):
            raw_name = str(player.get("name", "")).strip()
            if not raw_name:
                continue
            p_key = canonical_name_key(raw_name)
            unique_names.setdefault(p_key, normalize_name(raw_name))
            if p_key == target_key and fmt not in exact_matches:
                exact_matches[fmt] = player

    if exact_matches:
        return PlayerSearchResult(
            query=cleaned_query,
            exact_matches=exact_matches,
            suggestions=[],
        )

    threshold = (
        settings.fuzzy_match_threshold if fuzzy_threshold is None else fuzzy_threshold
    )
    limit = (
        settings.max_search_suggestions if max_suggestions is None else max_suggestions
    )

    scored: list[tuple[float, str]] = []
    for display_name in unique_names.values():
        score = compute_name_similarity(cleaned_query, display_name)
        if score >= threshold:
            scored.append((score, display_name))

    scored.sort(key=lambda item: (-item[0], item[1].casefold()))
    suggestions = [name for _, name in scored[:limit]]

    return PlayerSearchResult(
        query=cleaned_query,
        exact_matches={},
        suggestions=suggestions,
    )


def find_player_by_callback_key(
    datasets: dict[str, list[dict[str, Any]]],
    cb_key: str,
) -> tuple[str | None, dict[str, dict[str, Any]]]:
    """Resolve a 12-char callback key back to `(display_name, {fmt: player_record})`."""
    matches: dict[str, dict[str, Any]] = {}
    display_name: str | None = None

    for fmt in SUPPORTED_FORMATS:
        for player in datasets.get(fmt, []):
            raw_name = str(player.get("name", "")).strip()
            if not raw_name:
                continue
            if player_callback_key(raw_name) == cb_key:
                if display_name is None:
                    display_name = normalize_name(raw_name)
                matches[fmt] = player

    return display_name, matches
