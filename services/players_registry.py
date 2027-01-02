"""Static in-memory Master Player Registry (`MASTER_PLAYERS[(name, format)]`).

CRITICAL ARCHITECTURE & PRIVACY RULES:
- Loaded once into RAM on startup for O(1) read-only hydration.
- Never duplicate hidden stats, home_ground, or image URLs inside user records.
- Hydrated dicts contain hidden 0-100 ratings and must NEVER be printed to users.
"""

from __future__ import annotations

import copy
from typing import Any

from config import ThresholdConfig, settings
from services.role_detection import analyze_player
from utils.validators import normalize_name

MASTER_PLAYERS: dict[tuple[str, str], dict[str, Any]] = {}


def _master_key(name: str, fmt: str) -> tuple[str, str]:
    """Canonical lookup key: `(player_name_lower, FORMAT_UPPER)`."""
    return (normalize_name(str(name or "")).casefold(), str(fmt or "").strip().upper())


def _build_master_entry(
    raw_player: dict[str, Any],
    fmt: str,
    *,
    thresholds: ThresholdConfig | None = None,
) -> dict[str, Any]:
    cfg_thresholds = thresholds or settings.thresholds
    analysis = analyze_player(raw_player, cfg_thresholds)
    name = normalize_name(str(raw_player.get("name", "")))
    fmt_lower = str(fmt).strip().casefold()
    image_url = str(raw_player.get("image") or raw_player.get("image_url") or "").strip()
    home_ground = str(raw_player.get("home_ground") or "Wankhede").strip() or "Wankhede"
    batting_positions = copy.deepcopy(raw_player.get("batting_positions") or raw_player.get("batting") or {})
    bowling = copy.deepcopy(raw_player.get("bowling") or {"arm": "right-arm", "styles": {}})
    return {
        "name": name,
        "format": fmt_lower,
        "format_upper": fmt_lower.upper(),
        "role": analysis.role,
        "suitable_batting_positions": list(analysis.suitable_batting_positions),
        "primary_batting_position": analysis.primary_batting_position,
        "suitable_styles": list(analysis.suitable_bowling_styles),
        "suitable_bowling_styles": list(analysis.suitable_bowling_styles),
        "home_ground": home_ground,
        "image_url": image_url,
        "image": image_url,
        "batting": batting_positions,
        "batting_positions": copy.deepcopy(batting_positions),
        "bowling": bowling,
        "wicketkeeping": raw_player.get("wicketkeeping", 0),
        "fielding": raw_player.get("fielding", 0),
    }


def load_master_players(
    datasets: dict[str, list[dict[str, Any]]],
    *,
    thresholds: ThresholdConfig | None = None,
    clear_existing: bool = True,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Populate `MASTER_PLAYERS` in RAM once from loaded format datasets."""
    if clear_existing:
        MASTER_PLAYERS.clear()
    for fmt, records in datasets.items():
        for raw in records:
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("name", "")).strip()
            if not name:
                continue
            MASTER_PLAYERS[_master_key(name, fmt)] = _build_master_entry(
                raw, fmt, thresholds=thresholds
            )
    return MASTER_PLAYERS


def upsert_master_player(
    fmt: str,
    raw_player: dict[str, Any],
    *,
    previous_name: str | None = None,
    thresholds: ThresholdConfig | None = None,
) -> dict[str, Any]:
    """Refresh one player in `MASTER_PLAYERS` after admin `/addplayer` or `/editplayer`."""
    if previous_name:
        MASTER_PLAYERS.pop(_master_key(previous_name, fmt), None)
    entry = _build_master_entry(raw_player, fmt, thresholds=thresholds)
    MASTER_PLAYERS[_master_key(entry["name"], fmt)] = entry
    return entry


def remove_master_player(fmt: str, name: str) -> None:
    """Remove a deleted player from `MASTER_PLAYERS` after `/removeplayer`."""
    MASTER_PLAYERS.pop(_master_key(name, fmt), None)


def get_full_player(name: str, fmt: str) -> dict[str, Any] | None:
    """O(1) RAM lookup returning the full read-only master player dict or None."""
    return MASTER_PLAYERS.get(_master_key(name, fmt))


def hydrate_card(card_ref: dict[str, Any]) -> dict[str, Any]:
    """Merge a lightweight `{uid?, name, format}` ref with `MASTER_PLAYERS` in RAM."""
    name = str(card_ref.get("name", "")).strip()
    fmt_raw = str(card_ref.get("format", "")).strip()
    master = get_full_player(name, fmt_raw)
    hydrated: dict[str, Any] = copy.deepcopy(master) if master is not None else {
        "name": name,
        "format": fmt_raw.casefold(),
        "format_upper": fmt_raw.upper(),
        "role": "Player",
        "suitable_batting_positions": [],
        "primary_batting_position": None,
        "suitable_styles": [],
        "suitable_bowling_styles": [],
        "home_ground": "Wankhede",
        "image_url": "",
        "image": "",
        "batting": {},
        "batting_positions": {},
        "bowling": {"arm": "right-arm", "styles": {}},
        "wicketkeeping": 0,
        "fielding": 0,
    }
    if "uid" in card_ref and card_ref["uid"] is not None:
        hydrated["uid"] = str(card_ref["uid"])
    return hydrated


def hydrate_squad(squad_refs: dict[str, Any]) -> dict[str, Any]:
    """Hydrate lightweight `clubhouse_squad` refs for PvP / 8-Team League match engine."""
    raw_xi = squad_refs.get("playing_xi") or squad_refs.get("starting_xi") or []
    raw_imp = squad_refs.get("impact_player")
    raw_subs = squad_refs.get("substitutes") or []
    return {
        "playing_xi": [hydrate_card(c) for c in raw_xi if isinstance(c, dict)],
        "impact_player": hydrate_card(raw_imp) if isinstance(raw_imp, dict) else None,
        "substitutes": [hydrate_card(c) for c in raw_subs if isinstance(c, dict)],
    }
