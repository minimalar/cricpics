"""Automatic cricket player role, batting position, and bowling style identification."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from config import BOWLING_STYLE_KEYS, ThresholdConfig, settings


@dataclass(frozen=True)
class PlayerRoleAnalysis:
    """Computed player capabilities and role without exposing internal numeric ratings."""

    role: str
    suitable_batting_positions: list[int]
    primary_batting_position: int | None
    bowling_arm: str
    suitable_bowling_styles: list[str]
    is_wicketkeeper: bool
    is_batter: bool
    is_bowler: bool
    allrounder_subtype: str | None = None


def format_bowling_style(arm: str, style_key: str) -> str:
    """Combine bowling arm and canonical style key into a human-readable label."""
    arm_norm = arm.strip().casefold()
    arm_title = "Left-arm" if arm_norm == "left-arm" else "Right-arm"

    if style_key == "left-arm orthodox":
        return "Left-arm orthodox"
    if style_key == "chinaman":
        return "Left-arm wrist spin (chinaman)"
    return f"{arm_title} {style_key}"


def identify_batting_positions(
    batting_positions: dict[str, int | float],
    threshold: int,
) -> tuple[list[int], int | None, float]:
    """Return suitable positions (ascending), primary position (highest rated), and peak rating."""
    suitable: list[int] = []
    best_pos: int | None = None
    best_rating = -1.0

    for pos in range(1, 9):
        rating = float(batting_positions.get(str(pos), 0))
        if rating >= threshold:
            suitable.append(pos)
        if rating > best_rating:
            best_rating = rating
            best_pos = pos

    primary = best_pos if best_rating > 0 else None
    peak = max(best_rating, 0.0)
    return suitable, primary, peak


def identify_bowling_styles(
    bowling: dict[str, Any],
    threshold: int,
) -> tuple[str, list[str], float]:
    """Return normalized arm, suitable formatted bowling styles (desc by rating), and peak rating."""
    arm = str(bowling.get("arm", "right-arm")).strip().casefold()
    if arm not in ("right-arm", "left-arm"):
        arm = "right-arm"

    styles_map = bowling.get("styles", {})
    if not isinstance(styles_map, dict):
        styles_map = {}

    scored_styles: list[tuple[float, int, str]] = []
    peak = 0.0

    for order_idx, style_key in enumerate(BOWLING_STYLE_KEYS):
        rating = float(styles_map.get(style_key, 0))
        if rating > peak:
            peak = rating
        if rating >= threshold:
            scored_styles.append((rating, -order_idx, style_key))

    scored_styles.sort(reverse=True)
    formatted_styles = [
        format_bowling_style(arm, style_key) for _, _, style_key in scored_styles
    ]
    return arm, formatted_styles, peak


def analyze_player(
    player: dict[str, Any],
    thresholds: ThresholdConfig | None = None,
) -> PlayerRoleAnalysis:
    """Automatically determine player role, batting slots, and bowling capabilities."""
    cfg = thresholds or settings.thresholds

    batting_map = player.get("batting_positions", {})
    if not isinstance(batting_map, dict):
        batting_map = {}

    suitable_positions, primary_position, max_batting = identify_batting_positions(
        batting_map, cfg.batting_suitability
    )

    bowling_map = player.get("bowling", {})
    if not isinstance(bowling_map, dict):
        bowling_map = {}

    arm, suitable_bowling_styles, max_bowling = identify_bowling_styles(
        bowling_map, cfg.bowling_suitability
    )

    wicketkeeping_rating = float(player.get("wicketkeeping", 0))
    fielding_rating = float(player.get("fielding", 0))

    ar_threshold = cfg.allrounder_threshold
    has_bat_ar = max_batting >= ar_threshold
    has_bowl_ar = max_bowling >= ar_threshold

    if has_bat_ar and has_bowl_ar:
        is_batter = True
        is_bowler = True
    elif has_bat_ar:
        is_batter = True
        is_bowler = False
    elif has_bowl_ar:
        is_batter = False
        is_bowler = True
    else:
        bat_ok = max_batting >= cfg.batting_suitability
        bowl_ok = max_bowling >= cfg.bowling_suitability
        if bat_ok and bowl_ok:
            # Neither capability reached 80, so classify by stronger specialty (never all-rounder).
            is_batter = max_batting >= max_bowling
            is_bowler = max_bowling > max_batting
        else:
            is_batter = bat_ok
            is_bowler = bowl_ok

    is_wicketkeeper = wicketkeeping_rating >= cfg.wicketkeeping_suitability

    allrounder_subtype: str | None = None
    if is_batter and is_bowler:
        diff = max_batting - max_bowling
        if abs(diff) <= cfg.allrounder_balance_tolerance:
            allrounder_subtype = "All-Rounder"
        elif diff > 0:
            allrounder_subtype = "Batting All-Rounder"
        else:
            allrounder_subtype = "Bowling All-Rounder"

    if is_wicketkeeper:
        if is_batter and is_bowler:
            role = "Wicketkeeper All-Rounder"
        elif is_batter:
            role = "Wicketkeeper-Batter"
        elif is_bowler:
            role = "Wicketkeeper-Bowler"
        else:
            role = "Wicketkeeper"
    else:
        if is_batter and is_bowler:
            assert allrounder_subtype is not None
            role = allrounder_subtype
        elif is_batter:
            role = "Batter"
        elif is_bowler:
            role = "Bowler"
        elif fielding_rating >= cfg.fielding_suitability:
            role = "Specialist Fielder"
        else:
            role = "Utility Player"

    return PlayerRoleAnalysis(
        role=role,
        suitable_batting_positions=suitable_positions,
        primary_batting_position=primary_position,
        bowling_arm=arm,
        suitable_bowling_styles=suitable_bowling_styles,
        is_wicketkeeper=is_wicketkeeper,
        is_batter=is_batter,
        is_bowler=is_bowler,
        allrounder_subtype=allrounder_subtype,
    )
