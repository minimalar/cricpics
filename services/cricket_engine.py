"""Unified hidden-rating Cricket Simulation Engine, Chemistry, Stadiums, and AI teams.

CRITICAL PRIVACY RULE:
- Numeric 0-100 ratings must NEVER appear in user-facing text, summaries,
  scorecards, commentary, lobby displays, or callback_data.
"""

from __future__ import annotations

import copy
import random
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from services.clubhouse_manager import (
    DEFAULT_STADIUM_KEY,
    MAX_STARTING_XI,
    ClubhouseSquad,
    STADIUM_CARDS,
    get_stadium_meta,
)
from services.role_detection import analyze_player
from utils.validators import canonical_name_key

if TYPE_CHECKING:
    from services.dataset_manager import DatasetManager

PACE_STYLES: tuple[str, ...] = ("fast", "fast-medium", "medium-fast", "medium")
SPIN_STYLES: tuple[str, ...] = ("off-spin", "leg-spin", "left-arm orthodox", "chinaman")
ALL_BOWLING_STYLES: tuple[str, ...] = (*PACE_STYLES, *SPIN_STYLES)

STYLE_LABELS: dict[str, str] = {
    "fast": "Fast",
    "fast-medium": "Fast-Medium",
    "medium-fast": "Medium-Fast",
    "medium": "Medium",
    "off-spin": "Off-Spin",
    "leg-spin": "Leg-Spin",
    "left-arm orthodox": "Left-Arm Orthodox",
    "chinaman": "Chinaman",
}

SHOT_LABELS: dict[str, str] = {
    "attack": "🏏 Attack",
    "rotate": "🏃 Rotate Strike",
    "defend": "🛡️ Defend",
}

LENGTH_LABELS: dict[str, str] = {
    "yorker": "🎯 Yorker",
    "good": "📏 Good Length",
    "short": "⬆️ Short",
}

AI_FRANCHISES: list[dict[str, str]] = [
    {"name": "Melbourne Mavericks", "stadium": "perth"},
    {"name": "Mumbai Titans", "stadium": "wankhede"},
    {"name": "London Knights", "stadium": "lords"},
    {"name": "Chennai Super Spinners", "stadium": "chepauk"},
    {"name": "Bengaluru Blasters", "stadium": "chinnaswamy"},
    {"name": "Cape Town Royals", "stadium": "perth"},
    {"name": "Kolkata Chargers", "stadium": "chepauk"},
    {"name": "Auckland Aces", "stadium": "lords"},
]

_FALLBACK_AI_TEMPLATES: list[dict[str, Any]] = [
    {"name": "A. Sharma", "format": "t20", "pos": "1", "bat": 82, "bowl": {}, "wk": 10, "fld": 80},
    {"name": "D. Conway", "format": "ipl", "pos": "2", "bat": 84, "bowl": {}, "wk": 75, "fld": 82},
    {"name": "K. Williamson", "format": "odi", "pos": "3", "bat": 86, "bowl": {"off-spin": 35}, "wk": 0, "fld": 84},
    {"name": "J. Root", "format": "test", "pos": "4", "bat": 85, "bowl": {"off-spin": 52}, "wk": 0, "fld": 82},
    {"name": "G. Maxwell", "format": "t20", "pos": "5", "bat": 81, "bowl": {"off-spin": 66}, "wk": 0, "fld": 88},
    {"name": "B. Stokes", "format": "test", "pos": "6", "bat": 79, "bowl": {"fast-medium": 74}, "wk": 0, "fld": 85},
    {"name": "M. Santner", "format": "odi", "pos": "7", "bat": 64, "bowl": {"left-arm orthodox": 80}, "wk": 0, "fld": 84},
    {"name": "P. Cummins", "format": "test", "pos": "8", "bat": 58, "bowl": {"fast": 88}, "wk": 0, "fld": 80},
    {"name": "M. Starc", "format": "odi", "pos": "8", "bat": 42, "bowl": {"fast": 89}, "wk": 0, "fld": 76},
    {"name": "A. Zampa", "format": "t20", "pos": "8", "bat": 28, "bowl": {"leg-spin": 84}, "wk": 0, "fld": 75},
    {"name": "T. Boult", "format": "ipl", "pos": "8", "bat": 25, "bowl": {"fast-medium": 87}, "wk": 0, "fld": 79},
    {"name": "M. Stoinis", "format": "ipl", "pos": "5", "bat": 78, "bowl": {"medium-fast": 68}, "wk": 0, "fld": 82},
]


@dataclass
class TeamSpec:
    """Resolved internal team specification for match/tournament simulation."""

    team_id: str
    team_name: str
    owner_id: int | None
    username: str | None = None
    is_ai: bool = False
    stadium_key: str = DEFAULT_STADIUM_KEY
    batting_order: list[dict[str, Any]] = field(default_factory=list)
    impact_player: dict[str, Any] | None = None
    wk_penalty: bool = False
    chemistry_perks: list[str] = field(default_factory=list)
    chemistry_mods: dict[str, float] = field(default_factory=dict)


def _bat_rating_for_slot(player: dict[str, Any], slot_1_based: int) -> float:
    """Return hidden batting rating for `slot_1_based` (1..11)."""
    if "_slot_bat_override" in player:
        return float(player["_slot_bat_override"])
    batting = player.get("batting_positions") or {}
    if slot_1_based <= 8:
        return float(batting.get(str(slot_1_based), 0))
    # Tail slots 9..11 inherit discounted slot-8 batting unless draft override specified.
    return float(batting.get("8", 0)) * (0.85 if slot_1_based <= 10 else 0.75)


def _best_bowl_style_and_rating(player: dict[str, Any]) -> tuple[str, float]:
    """Return `(style_key, hidden_rating)` after any draft constraint overrides."""
    if "_bowl_override_rating" in player and "_bowl_override_style" in player:
        return str(player["_bowl_override_style"]), float(player["_bowl_override_rating"])
    styles = ((player.get("bowling") or {}).get("styles")) or {}
    if not styles:
        return "medium", 0.0
    best_style = max(styles.keys(), key=lambda s: float(styles.get(s, 0)))
    return best_style, float(styles.get(best_style, 0))


def _style_display_name(player: dict[str, Any], style_key: str) -> str:
    arm = ((player.get("bowling") or {}).get("arm") or "right-arm").strip().capitalize()
    label = STYLE_LABELS.get(style_key, style_key.replace("-", " ").title())
    if style_key == "left-arm orthodox" and arm.casefold().startswith("left"):
        return "Left-arm orthodox"
    if style_key == "chinaman" and arm.casefold().startswith("left"):
        return "Left-arm wrist spin"
    return f"{arm} {label.lower()}"


def get_player_suitable_styles(player: dict[str, Any], *, min_rating: float = 20.0) -> list[str]:
    """Return suitable bowling style keys for a card (used in PvP bowler turn buttons)."""
    if "_bowl_allowed_styles" in player:
        return list(player["_bowl_allowed_styles"])
    styles = ((player.get("bowling") or {}).get("styles")) or {}
    suitable = [
        style
        for style, val in sorted(styles.items(), key=lambda kv: -float(kv[1]))
        if float(val) >= min_rating
    ]
    if not suitable and styles:
        best_style = max(styles.keys(), key=lambda s: float(styles.get(s, 0)))
        if float(styles.get(best_style, 0)) > 0:
            suitable = [best_style]
    return suitable[:3]


def detect_team_chemistry(xi_records: list[dict[str, Any]]) -> dict[str, Any]:
    """Detect squad Chemistry Links from format/era/role compositions (zero numeric leaks)."""
    perks: list[str] = []
    mods: dict[str, float] = {
        "powerplay_mult": 1.0,
        "bat_mult": 1.0,
        "pace_mult": 1.0,
        "spin_mult": 1.0,
        "fielding_bonus": 0.0,
    }
    if not xi_records:
        return {"perks": perks, "mods": mods}

    fmt_counts: dict[str, int] = {}
    pace_masters = 0
    spin_masters = 0
    top_keepers = 0
    for rec in xi_records:
        fmt = str(rec.get("format", "")).casefold()
        if fmt:
            fmt_counts[fmt] = fmt_counts.get(fmt, 0) + 1
        styles = ((rec.get("bowling") or {}).get("styles")) or {}
        if max((float(styles.get(s, 0)) for s in PACE_STYLES), default=0.0) >= 60.0:
            pace_masters += 1
        if max((float(styles.get(s, 0)) for s in SPIN_STYLES), default=0.0) >= 60.0:
            spin_masters += 1
        if float(rec.get("wicketkeeping", 0)) >= 65.0:
            top_keepers += 1

    if len(xi_records) >= 2:
        op1, op2 = xi_records[0], xi_records[1]
        if op1.get("format") and op1.get("format") == op2.get("format"):
            perks.append(f"🔥 {str(op1['format']).upper()} Opening Tandem (+10% Powerplay Run Rate)")
            mods["powerplay_mult"] += 0.10

    if fmt_counts.get("ipl", 0) >= 5:
        perks.append("⚡ Franchise Synergy (+8% Batting Tempo)")
        mods["bat_mult"] += 0.08
    elif fmt_counts.get("t20", 0) >= 5:
        perks.append("💥 T20 Firepower Link (+8% Batting Tempo)")
        mods["bat_mult"] += 0.08
    elif fmt_counts.get("odi", 0) >= 5:
        perks.append("🎯 ODI Anchor Link (+8% Batting Control)")
        mods["bat_mult"] += 0.08
    elif fmt_counts.get("test", 0) >= 4:
        perks.append("🛡️ Red-Ball Spine (+8% Bowler Discipline)")
        mods["pace_mult"] += 0.06
        mods["spin_mult"] += 0.06

    if pace_masters >= 3:
        perks.append("🚀 Pace Battery (+8% Seam Attack)")
        mods["pace_mult"] += 0.08
    if spin_masters >= 2:
        perks.append("🌀 Spin Web (+8% Spin Squeeze)")
        mods["spin_mult"] += 0.08
    if top_keepers >= 1:
        perks.append("🧤 Razor Gloves (+6% Fielding Agility)")
        mods["fielding_bonus"] += 0.06

    return {"perks": perks, "mods": mods}


def build_team_spec_from_squad(
    *,
    team_id: str,
    team_name: str,
    owner_id: int,
    username: str | None,
    xi_records: list[dict[str, Any]],
    impact_record: dict[str, Any] | None,
    stadium_key: str = DEFAULT_STADIUM_KEY,
) -> TeamSpec:
    """Create a resolved `TeamSpec` from a manager's verified Clubhouse records."""
    chem = detect_team_chemistry(xi_records)
    annotated_xi = []
    for rec in xi_records[:MAX_STARTING_XI]:
        rec_copy = copy.deepcopy(rec)
        rec_copy["_detected_role"] = analyze_player(rec_copy).role
        annotated_xi.append(rec_copy)
    return TeamSpec(
        team_id=team_id,
        team_name=team_name,
        owner_id=owner_id,
        username=username,
        is_ai=False,
        stadium_key=get_stadium_meta(stadium_key)["key"],
        batting_order=annotated_xi,
        impact_player=copy.deepcopy(impact_record),
        wk_penalty=False,
        chemistry_perks=chem["perks"],
        chemistry_mods=chem["mods"],
    )


def draft_slots_to_team_spec(
    *,
    team_id: str,
    team_name: str,
    owner_id: int | None,
    username: str | None,
    slots: dict[str, dict[str, Any]],
    dataset_lookup: dict[tuple[str, str], dict[str, Any]],
    stadium_key: str = DEFAULT_STADIUM_KEY,
) -> TeamSpec:
    """Convert 11 Blind Draft slots (1..7, PACE1, PACE2, SPIN1, SPIN2) into a TeamSpec."""
    batting_order: list[dict[str, Any]] = []
    for pos in range(1, 8):
        ref = slots[str(pos)]
        rec = copy.deepcopy(
            dataset_lookup[(canonical_name_key(ref["name"]), str(ref["format"]).casefold())]
        )
        rec["format"] = str(ref["format"]).casefold()
        rec["_draft_slot"] = str(pos)
        rec["_detected_role"] = analyze_player(rec).role
        batting_order.append(rec)

    specialists: list[tuple[str, dict[str, Any]]] = []
    for slot_key in ("PACE1", "PACE2"):
        ref = slots[slot_key]
        rec = copy.deepcopy(
            dataset_lookup[(canonical_name_key(ref["name"]), str(ref["format"]).casefold())]
        )
        rec["format"] = str(ref["format"]).casefold()
        rec["_draft_slot"] = slot_key
        rec["_detected_role"] = analyze_player(rec).role
        pace_styles = ((rec.get("bowling") or {}).get("styles")) or {}
        best_pace_style = max(PACE_STYLES, key=lambda s: float(pace_styles.get(s, 0)))
        best_pace_val = float(pace_styles.get(best_pace_style, 0))
        if best_pace_val < 40.0:
            rec["_bowl_override_style"] = "medium"
            rec["_bowl_override_rating"] = 10.0
            rec["_bowl_allowed_styles"] = ["medium"]
        else:
            rec["_bowl_override_style"] = best_pace_style
            rec["_bowl_override_rating"] = best_pace_val
            rec["_bowl_allowed_styles"] = [
                s for s in PACE_STYLES if float(pace_styles.get(s, 0)) >= 20.0
            ] or [best_pace_style]
        specialists.append((slot_key, rec))

    for slot_key in ("SPIN1", "SPIN2"):
        ref = slots[slot_key]
        rec = copy.deepcopy(
            dataset_lookup[(canonical_name_key(ref["name"]), str(ref["format"]).casefold())]
        )
        rec["format"] = str(ref["format"]).casefold()
        rec["_draft_slot"] = slot_key
        rec["_detected_role"] = analyze_player(rec).role
        spin_styles = ((rec.get("bowling") or {}).get("styles")) or {}
        best_spin_style = max(SPIN_STYLES, key=lambda s: float(spin_styles.get(s, 0)))
        best_spin_val = float(spin_styles.get(best_spin_style, 0))
        if best_spin_val < 40.0:
            rec["_bowl_override_style"] = "off-spin"
            rec["_bowl_override_rating"] = 10.0
            rec["_bowl_allowed_styles"] = ["off-spin"]
        else:
            rec["_bowl_override_style"] = best_spin_style
            rec["_bowl_override_rating"] = best_spin_val
            rec["_bowl_allowed_styles"] = [
                s for s in SPIN_STYLES if float(spin_styles.get(s, 0)) >= 20.0
            ] or [best_spin_style]
        specialists.append((slot_key, rec))

    # Order batting 8-11 by hidden slot-8 batting rating descending; discount at 85%.
    specialists.sort(
        key=lambda item: float((item[1].get("batting_positions") or {}).get("8", 0)),
        reverse=True,
    )
    for _, s_rec in specialists:
        s_rec["_slot_bat_override"] = (
            float((s_rec.get("batting_positions") or {}).get("8", 0)) * 0.85
        )
        batting_order.append(s_rec)

    chem = detect_team_chemistry(batting_order)
    return TeamSpec(
        team_id=team_id,
        team_name=team_name,
        owner_id=owner_id,
        username=username,
        is_ai=False,
        stadium_key=get_stadium_meta(stadium_key)["key"],
        batting_order=batting_order,
        impact_player=None,
        wk_penalty=False,
        chemistry_perks=chem["perks"],
        chemistry_mods=chem["mods"],
    )


def evaluate_draft_duel_team(
    *,
    team_id: str,
    team_name: str,
    owner_id: int | None,
    username: str | None,
    slots: dict[str, dict[str, Any]],
    dataset_lookup: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    """Compute Draft Duel points from 1..7 batting slots, PACE1/2, SPIN1/2, fielding & synergy."""
    spec = draft_slots_to_team_spec(
        team_id=team_id,
        team_name=team_name,
        owner_id=owner_id,
        username=username,
        slots=slots,
        dataset_lookup=dataset_lookup,
    )

    batting_pts = 0.0
    pace_pts = 0.0
    spin_pts = 0.0
    fielding_sum = 0.0
    has_keeper = False

    for rec in spec.batting_order:
        slot_tag = str(rec.get("_draft_slot", ""))
        fielding_sum += float(rec.get("fielding", 0))
        if float(rec.get("wicketkeeping", 0)) >= 50.0:
            has_keeper = True
        if slot_tag in {"1", "2", "3", "4", "5", "6", "7"}:
            batting_pts += float((rec.get("batting_positions") or {}).get(slot_tag, 0))
        elif slot_tag in {"PACE1", "PACE2"}:
            pace_pts += float(rec.get("_bowl_override_rating", 10.0))
        elif slot_tag in {"SPIN1", "SPIN2"}:
            spin_pts += float(rec.get("_bowl_override_rating", 10.0))

    bat_score = round(batting_pts)
    pace_score = round(pace_pts)
    spin_score = round(spin_pts)
    fielding_score = round(fielding_sum * 0.2)
    wk_bonus = 40 if has_keeper else 0
    chem_bonus = 25 * len(spec.chemistry_perks)
    extra_score = fielding_score + wk_bonus + chem_bonus
    total_points = bat_score + pace_score + spin_score + extra_score

    return {
        "team_id": team_id,
        "team_name": team_name,
        "owner_id": owner_id,
        "username": username,
        "batting_points": bat_score,
        "pace_points": pace_score,
        "spin_points": spin_score,
        "extra_points": extra_score,
        "fielding_points": fielding_score,
        "wk_bonus": wk_bonus,
        "chemistry_bonus": chem_bonus,
        "chemistry_perks": list(spec.chemistry_perks),
        "total_points": total_points,
    }


def compare_draft_duels(
    eval_a: dict[str, Any], eval_b: dict[str, Any]
) -> dict[str, Any]:
    """Compare two evaluated Draft Duel squads by total points and determine the winner."""
    pts_a = int(eval_a["total_points"])
    pts_b = int(eval_b["total_points"])
    if pts_a > pts_b:
        winner_id = eval_a.get("owner_id")
        winner_name = str(eval_a["team_name"])
    elif pts_b > pts_a:
        winner_id = eval_b.get("owner_id")
        winner_name = str(eval_b["team_name"])
    else:
        winner_id = None
        winner_name = None

    return {
        "team_a": eval_a,
        "team_b": eval_b,
        "winner_id": winner_id,
        "winner_name": winner_name,
        "margin": abs(pts_a - pts_b),
        "is_tie": pts_a == pts_b,
    }


def _synthetic_ai_card(tpl: dict[str, Any], *, scale: float, idx_offset: int) -> dict[str, Any]:
    bat_positions = {str(i): 15 for i in range(1, 9)}
    pos_num = int(tpl["pos"])
    base_bat = min(98, max(15, int(tpl["bat"] * scale)))
    bat_positions[str(pos_num)] = base_bat
    if pos_num > 1:
        bat_positions[str(pos_num - 1)] = max(15, base_bat - 12)
    if pos_num < 8:
        bat_positions[str(pos_num + 1)] = max(15, base_bat - 10)

    styles = {s: 0 for s in ALL_BOWLING_STYLES}
    for s_name, s_val in tpl["bowl"].items():
        styles[s_name] = min(98, max(15, int(s_val * scale)))

    return {
        "name": tpl["name"] if idx_offset == 0 else f"{tpl['name']} ({idx_offset})",
        "format": tpl["format"],
        "batting_positions": bat_positions,
        "bowling": {
            "arm": "left-arm" if "left-arm orthodox" in tpl["bowl"] or tpl["name"] in {"M. Starc", "T. Boult", "M. Santner"} else "right-arm",
            "styles": styles,
        },
        "wicketkeeping": min(95, int(tpl["wk"] * scale)),
        "fielding": min(95, int(tpl["fld"] * scale)),
    }


async def build_ai_clubhouses(
    *,
    dataset_manager: DatasetManager | None,
    count: int,
    tier: int = 1,
    custom_names: list[str] | None = None,
    rng: random.Random | None = None,
) -> list[TeamSpec]:
    """Assemble `count` balanced AI Clubhouses (11 XI >=1 WK >=5 Bowlers + 1 Impact)."""
    gen = rng or random.Random()
    scale = {1: 0.92, 2: 1.0, 3: 1.08}.get(tier, 1.0)

    catalog: list[dict[str, Any]] = []
    if dataset_manager is not None:
        all_by_fmt = await dataset_manager.read_all_formats()
        for fmt, players in all_by_fmt.items():
            for p in players:
                copy_p = copy.deepcopy(p)
                copy_p["format"] = fmt
                catalog.append(copy_p)

    teams: list[TeamSpec] = []
    for idx in range(count):
        franchise = AI_FRANCHISES[idx % len(AI_FRANCHISES)]
        name = (
            custom_names[idx]
            if custom_names and idx < len(custom_names)
            else franchise["name"]
        )
        stadium = franchise["stadium"]

        selected: list[dict[str, Any]] = []
        used_names: set[str] = set()
        if len(catalog) >= 12:
            shuffled = list(catalog)
            gen.shuffle(shuffled)
            wks = [p for p in shuffled if float(p.get("wicketkeeping", 0)) >= 60]
            bowlers = [
                p
                for p in shuffled
                if max((float(v) for v in ((p.get("bowling") or {}).get("styles") or {}).values()), default=0.0) >= 40
            ]
            batters = [
                p
                for p in shuffled
                if max((float(v) for v in (p.get("batting_positions") or {}).values()), default=0.0) >= 65
            ]

            for pool in (wks[:1], bowlers[:5], batters):
                for p in pool:
                    k = canonical_name_key(str(p.get("name", "")))
                    if k not in used_names and len(selected) < 12:
                        used_names.add(k)
                        selected.append(copy.deepcopy(p))
            for p in shuffled:
                if len(selected) >= 12:
                    break
                k = canonical_name_key(str(p.get("name", "")))
                if k not in used_names:
                    used_names.add(k)
                    selected.append(copy.deepcopy(p))

        while len(selected) < 12:
            tpl = _FALLBACK_AI_TEMPLATES[len(selected) % len(_FALLBACK_AI_TEMPLATES)]
            selected.append(_synthetic_ai_card(tpl, scale=scale, idx_offset=0 if idx == 0 else idx))

        xi = selected[:MAX_STARTING_XI]
        impact = selected[11]
        chem = detect_team_chemistry(xi)
        teams.append(
            TeamSpec(
                team_id=f"ai_{idx + 1}_{tier}",
                team_name=name,
                owner_id=None,
                username="AI",
                is_ai=True,
                stadium_key=stadium,
                batting_order=xi,
                impact_player=impact,
                wk_penalty=False,
                chemistry_perks=chem["perks"],
                chemistry_mods=chem["mods"],
            )
        )
    return teams


def resolve_ground_modifiers(ground_name: str | None) -> dict[str, Any]:
    """Map a match ground name (from player data) to pitch multipliers & icon."""
    raw = str(ground_name or "").strip()
    lower = raw.casefold()
    if any(k in lower for k in ("wankhede", "chinnaswamy", "bengaluru", "flat", "belter")):
        return {**STADIUM_CARDS["wankhede"], "name": raw or STADIUM_CARDS["wankhede"]["name"]}
    if any(k in lower for k in ("chepauk", "chidambaram", "chennai", "ekana", "lucknow", "mirpur", "galle")):
        return {**STADIUM_CARDS["chepauk"], "name": raw or STADIUM_CARDS["chepauk"]["name"]}
    if any(k in lower for k in ("perth", "optus", "waca", "gabba", "brisbane", "wanderers")):
        return {**STADIUM_CARDS["perth"], "name": raw or STADIUM_CARDS["perth"]["name"]}
    if any(k in lower for k in ("lord", "headingley", "oval", "mcg", "scg", "melbourne", "sydney", "adelaide", "eden", "kotla")):
        return {**STADIUM_CARDS["lords"], "name": raw or STADIUM_CARDS["lords"]["name"]}
    return {
        "key": lower or "neutral",
        "name": raw or "Wankhede",
        "short": raw or "Wankhede",
        "icon": "🏟️",
        "bat_mult": 1.04,
        "pace_mult": 1.02,
        "spin_mult": 1.02,
    }


def pick_random_match_ground(
    team_a: TeamSpec,
    team_b: TeamSpec,
    *,
    rng: random.Random | None = None,
) -> str:
    """Pick a random match ground from the `home_ground` fields on the match players."""
    gen = rng or random.Random()
    pool = [
        str(rec.get("home_ground") or "").strip()
        for rec in [*team_a.batting_order, *team_b.batting_order]
        if str(rec.get("home_ground") or "").strip()
    ]
    if not pool:
        pool = ["Wankhede", "Chepauk", "Perth", "Chinnaswamy", "Lord's", "MCG"]
    return gen.choice(pool)


def resolve_delivery_outcome(
    *,
    batter: dict[str, Any],
    bat_slot_1_based: int,
    bowler: dict[str, Any],
    chosen_style: str,
    shot: str,
    length: str,
    stadium_key: str,
    batting_chem: dict[str, float] | None = None,
    bowling_chem: dict[str, float] | None = None,
    wk_penalty: bool = False,
    is_powerplay: bool = False,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """Resolve one tactical delivery using hidden ratings (never returning raw stats)."""
    gen = rng or random.Random()
    stadium = resolve_ground_modifiers(stadium_key)
    bat_mods = batting_chem or {}
    bowl_mods = bowling_chem or {}

    raw_bat = _bat_rating_for_slot(batter, bat_slot_1_based)
    eff_bat = max(10.0, raw_bat)
    eff_bat *= float(stadium.get("bat_mult", 1.0)) * float(bat_mods.get("bat_mult", 1.0))
    if is_powerplay:
        eff_bat *= float(bat_mods.get("powerplay_mult", 1.0))

    if "_bowl_override_rating" in bowler and str(bowler.get("_bowl_override_style")) == chosen_style:
        raw_bowl = float(bowler["_bowl_override_rating"])
    else:
        styles = ((bowler.get("bowling") or {}).get("styles")) or {}
        raw_bowl = float(styles.get(chosen_style, 0))
    eff_bowl = max(10.0, raw_bowl)
    is_pace = chosen_style in PACE_STYLES
    if is_pace:
        eff_bowl *= float(stadium.get("pace_mult", 1.0)) * float(bowl_mods.get("pace_mult", 1.0))
    else:
        eff_bowl *= float(stadium.get("spin_mult", 1.0)) * float(bowl_mods.get("spin_mult", 1.0))

    # 3x3 Tactical Matrix
    tactical_verdict = "neutral"
    wicket_risk = 0.08
    if shot == "attack":
        if length == "good":
            tactical_verdict = "batter_win"
            wicket_risk = 0.07
        elif length == "yorker":
            tactical_verdict = "bowler_win"
            wicket_risk = 0.24
        else:  # short
            wicket_verdict = "neutral"
            wicket_risk = 0.13
    elif shot == "rotate":
        if length == "yorker":
            tactical_verdict = "batter_win"
            wicket_risk = 0.03
        elif length == "short":
            tactical_verdict = "bowler_win"
            wicket_risk = 0.15
        else:
            tactical_verdict = "neutral"
            wicket_risk = 0.06
    else:  # defend
        if length == "short":
            tactical_verdict = "batter_win"
            wicket_risk = 0.03
        elif length == "good":
            tactical_verdict = "bowler_win"
            wicket_risk = 0.10
        else:
            tactical_verdict = "neutral"
            wicket_risk = 0.05

    oop_penalty = 0.25 if raw_bat < 30.0 else 0.0
    wicket_prob = min(0.75, max(0.02, wicket_risk * (eff_bowl / max(10.0, eff_bat)) + oop_penalty))

    batter_name = str(batter.get("name", "Batter"))
    bowler_name = str(bowler.get("name", "Bowler"))
    style_text = _style_display_name(bowler, chosen_style)
    length_name = {"yorker": "yorker", "good": "good-length ball", "short": "bouncer"}.get(
        length, length
    )

    if gen.random() < wicket_prob:
        # Wicketkeeper penalty: 15% chance keeper drops the catch and concedes 2 runs.
        if wk_penalty and gen.random() < 0.15:
            return {
                "runs": 2,
                "is_wicket": False,
                "saved_boundary": False,
                "wk_drop": True,
                "commentary": (
                    f"🧤 DROPPED! {batter_name} edges {bowler_name}'s {style_text} {length_name}, "
                    "and the stand-in keeper spills it — 2 runs!"
                ),
            }
        if raw_bat < 30.0:
            comm = (
                f"💥 OUT! {batter_name} looks uncomfortable out of natural batting position "
                f"and falls to {bowler_name}'s {style_text} {length_name}!"
            )
        elif tactical_verdict == "bowler_win":
            comm = (
                f"🔥 TIMBER! {bowler_name} outsmarts {batter_name} with a razor-sharp "
                f"{style_text} {length_name}!"
            )
        else:
            comm = (
                f"💥 GONE! {bowler_name} breaks through with a lethal {style_text} "
                f"{length_name}!"
            )
        return {
            "runs": 0,
            "is_wicket": True,
            "saved_boundary": False,
            "wk_drop": False,
            "commentary": comm,
        }

    # Not out -> Roll runs (0, 1, 2, 4, 6)
    ratio = eff_bat / max(10.0, eff_bowl)
    if shot == "attack":
        weights = (
            [10, 14, 14, 34, 28]
            if tactical_verdict == "batter_win"
            else ([32, 24, 16, 18, 10] if tactical_verdict == "bowler_win" else [20, 20, 16, 26, 18])
        )
    elif shot == "rotate":
        weights = (
            [6, 46, 30, 14, 4]
            if tactical_verdict == "batter_win"
            else ([28, 42, 18, 10, 2] if tactical_verdict == "bowler_win" else [18, 46, 24, 10, 2])
        )
    else:  # defend
        weights = (
            [40, 38, 16, 6, 0]
            if tactical_verdict == "batter_win"
            else ([62, 28, 8, 2, 0] if tactical_verdict == "bowler_win" else [52, 34, 10, 4, 0])
        )

    outcomes = [0, 1, 2, 4, 6]
    adj_weights = list(weights)
    if ratio > 1.15:
        adj_weights[3] = int(adj_weights[3] * 1.2)
        adj_weights[4] = int(adj_weights[4] * 1.2)
    elif ratio < 0.85:
        adj_weights[0] = int(adj_weights[0] * 1.25)

    runs = gen.choices(outcomes, weights=adj_weights, k=1)[0]

    # WK penalty: +15% chance single turns into 2 / edge slips past keeper for 4.
    wk_extra = False
    if wk_penalty and runs in (0, 1) and gen.random() < 0.15:
        runs += 1
        wk_extra = True

    # Hidden Fielding Save Check on 4 or 6
    saved_boundary = False
    if runs in (4, 6):
        avg_fielding = min(
            100.0,
            max(20.0, float(bowler.get("fielding", 65)) + float(bowl_mods.get("fielding_bonus", 0.0)) * 100.0),
        )
        save_prob = (avg_fielding / 100.0) * 0.18
        if gen.random() < save_prob:
            runs = 2
            saved_boundary = True

    if saved_boundary:
        comm = (
            f"🤸 BRILLIANT SAVE! {batter_name} cracks {bowler_name}'s {style_text} {length_name}, "
            "but athletic boundary fielding cuts it down to 2 runs!"
        )
    elif wk_extra:
        comm = (
            f"🧤 BYES/SLIP! Fumbled by the stand-in keeper off {bowler_name}'s {style_text} — "
            f"{runs} run(s) stolen!"
        )
    elif runs == 6:
        comm = f"🚀 SIX! {batter_name} deposits {bowler_name}'s {style_text} {length_name} into the stands!"
    elif runs == 4:
        comm = f"⚡ FOUR! {batter_name} threads {bowler_name}'s {style_text} {length_name} to the fence!"
    elif runs == 2:
        comm = f"🏃 Two runs! {batter_name} tucks {bowler_name}'s {style_text} {length_name} into the gap."
    elif runs == 1:
        comm = f"📍 Single pushed off {bowler_name}'s disciplined {style_text} channel."
    else:
        comm = f"🛡️ Dot ball! {bowler_name} keeps it tight with {style_text} {length_name}."

    return {
        "runs": runs,
        "is_wicket": False,
        "saved_boundary": saved_boundary,
        "wk_drop": False,
        "commentary": comm,
    }


def _eligible_bowler_indices(team: TeamSpec) -> list[int]:
    """Return 0-based indices of eligible bowlers in `team.batting_order`."""
    indices = []
    for idx, rec in enumerate(team.batting_order):
        _, rating = _best_bowl_style_and_rating(rec)
        if rating >= 20.0:
            indices.append(idx)
    if not indices and team.batting_order:
        indices = list(range(max(0, len(team.batting_order) - 5), len(team.batting_order)))
    return indices


def _simulate_innings(
    *,
    batting_team: TeamSpec,
    bowling_team: TeamSpec,
    overs: int,
    stadium_key: str,
    target_runs: int | None,
    rng: random.Random,
) -> dict[str, Any]:
    """Simulate a single T20/limited-overs innings with automated Impact Player rules."""
    bat_xi = copy.deepcopy(batting_team.batting_order)
    bowl_xi = copy.deepcopy(bowling_team.batting_order)
    bat_imp = copy.deepcopy(batting_team.impact_player)
    bowl_imp = copy.deepcopy(bowling_team.impact_player)

    bat_imp_used = False
    bowl_imp_used = False
    tactical_subs: list[str] = []

    runs = 0
    wickets = 0
    balls = 0
    bat_idx = 0
    non_striker_idx = 1 if len(bat_xi) > 1 else 0
    last_bowler_idx = -1

    batter_stats: dict[str, dict[str, int]] = {}
    bowler_stats: dict[str, dict[str, int]] = {}
    fielding_saves: dict[str, int] = {}

    def _bat_entry(name: str) -> dict[str, int]:
        return batter_stats.setdefault(name, {"runs": 0, "balls": 0, "out": 0})

    def _bowl_entry(name: str) -> dict[str, int]:
        return bowler_stats.setdefault(name, {"runs": 0, "balls": 0, "wickets": 0})

    max_wickets = max(1, len(bat_xi) - 1)
    for over in range(overs):
        if wickets >= max_wickets or (target_runs is not None and runs >= target_runs):
            break

        # Bowling Impact Trigger: start of Death Overs (Over 16 => 0-based over == 15)
        if overs >= 16 and over == 15 and bowl_imp is not None and not bowl_imp_used:
            _, imp_bowl_val = _best_bowl_style_and_rating(bowl_imp)
            eligible = _eligible_bowler_indices(
                TeamSpec(
                    team_id=bowling_team.team_id,
                    team_name=bowling_team.team_name,
                    owner_id=bowling_team.owner_id,
                    batting_order=bowl_xi,
                )
            )
            weakest_idx = min(
                eligible,
                key=lambda i: _best_bowl_style_and_rating(bowl_xi[i])[1],
            )
            _, weakest_val = _best_bowl_style_and_rating(bowl_xi[weakest_idx])
            if imp_bowl_val > weakest_val:
                replaced_name = str(bowl_xi[weakest_idx].get("name", "Player"))
                imp_name = str(bowl_imp.get("name", "Impact Player"))
                bowl_xi[weakest_idx] = bowl_imp
                bowl_imp_used = True
                tactical_subs.append(
                    f"🔄 Tactical Sub: {bowling_team.team_name} brought in {imp_name} for {replaced_name}"
                )

        # Pick bowler for this over (weighted toward top bowlers, never consecutive if >1 option)
        eligible_bowl = [
            i
            for i in range(len(bowl_xi))
            if _best_bowl_style_and_rating(bowl_xi[i])[1] >= 25.0 and i != last_bowler_idx
        ]
        if not eligible_bowl:
            eligible_bowl = [i for i in range(len(bowl_xi)) if i != last_bowler_idx] or [0]
        bowler_weights = [max(5.0, _best_bowl_style_and_rating(bowl_xi[i])[1]) for i in eligible_bowl]
        bowler_idx = rng.choices(eligible_bowl, weights=bowler_weights, k=1)[0]
        last_bowler_idx = bowler_idx
        bowler = bowl_xi[bowler_idx]
        chosen_style, _ = _best_bowl_style_and_rating(bowler)
        bowler_name = str(bowler.get("name", "Bowler"))

        for _ in range(6):
            if wickets >= max_wickets or (target_runs is not None and runs >= target_runs):
                break

            striker = bat_xi[bat_idx]
            striker_name = str(striker.get("name", "Batter"))

            # Choose intelligent shot/length blend per match phase
            is_pp = over < min(6, max(1, overs // 3))
            if overs >= 15 and over >= 15:
                shot = rng.choices(["attack", "rotate", "defend"], weights=[60, 28, 12], k=1)[0]
            elif is_pp:
                shot = rng.choices(["attack", "rotate", "defend"], weights=[48, 36, 16], k=1)[0]
            else:
                shot = rng.choices(["attack", "rotate", "defend"], weights=[34, 46, 20], k=1)[0]
            length = rng.choice(["yorker", "good", "short"])

            res = resolve_delivery_outcome(
                batter=striker,
                bat_slot_1_based=bat_idx + 1,
                bowler=bowler,
                chosen_style=chosen_style,
                shot=shot,
                length=length,
                stadium_key=stadium_key,
                batting_chem=batting_team.chemistry_mods,
                bowling_chem=bowling_team.chemistry_mods,
                wk_penalty=bowling_team.wk_penalty,
                is_powerplay=is_pp,
                rng=rng,
            )

            balls += 1
            b_stat = _bat_entry(striker_name)
            w_stat = _bowl_entry(bowler_name)
            b_stat["balls"] += 1
            w_stat["balls"] += 1

            if res["saved_boundary"]:
                fielding_saves[bowler_name] = fielding_saves.get(bowler_name, 0) + 1

            if res["is_wicket"]:
                wickets += 1
                b_stat["out"] = 1
                w_stat["wickets"] += 1
                next_idx = max(bat_idx, non_striker_idx) + 1
                if next_idx < len(bat_xi):
                    # Batting Impact Trigger: 4+ wickets down before Over 10
                    if (
                        over < 9
                        and wickets >= 4
                        and bat_imp is not None
                        and not bat_imp_used
                    ):
                        inc_rating = _bat_rating_for_slot(bat_xi[next_idx], next_idx + 1)
                        imp_rating = _bat_rating_for_slot(bat_imp, next_idx + 1)
                        if imp_rating > inc_rating:
                            replaced_name = str(bat_xi[next_idx].get("name", "Batter"))
                            imp_name = str(bat_imp.get("name", "Impact Player"))
                            bat_xi[next_idx] = bat_imp
                            bat_imp_used = True
                            tactical_subs.append(
                                f"🔄 Tactical Sub: {batting_team.team_name} brought in {imp_name} for {replaced_name}"
                            )
                    bat_idx = next_idx
            else:
                ball_runs = int(res["runs"])
                runs += ball_runs
                b_stat["runs"] += ball_runs
                w_stat["runs"] += ball_runs
                if ball_runs % 2 == 1:
                    bat_idx, non_striker_idx = non_striker_idx, bat_idx

        bat_idx, non_striker_idx = non_striker_idx, bat_idx

    top_bat = max(
        batter_stats.items(),
        key=lambda kv: (kv[1]["runs"], -kv[1]["balls"]),
        default=("N/A", {"runs": 0, "balls": 0}),
    )
    top_bowl = max(
        bowler_stats.items(),
        key=lambda kv: (kv[1]["wickets"], -kv[1]["runs"]),
        default=("N/A", {"wickets": 0, "runs": 0}),
    )
    return {
        "team_id": batting_team.team_id,
        "team_name": batting_team.team_name,
        "runs": runs,
        "wickets": wickets,
        "balls": balls,
        "overs_text": f"{balls // 6}.{balls % 6}",
        "batter_stats": batter_stats,
        "bowler_stats": bowler_stats,
        "fielding_saves": fielding_saves,
        "top_batter": f"{top_bat[0]} ({top_bat[1]['runs']} off {top_bat[1]['balls']})",
        "top_bowler": (
            f"{top_bowl[0]} ({top_bowl[1]['wickets']}/{top_bowl[1]['runs']})"
            if top_bowl[0] != "N/A"
            else "N/A"
        ),
        "tactical_subs": tactical_subs,
    }


def simulate_t20_match(
    team_a: TeamSpec,
    team_b: TeamSpec,
    *,
    overs: int = 20,
    seed: int | None = None,
) -> dict[str, Any]:
    """Simulate a full two-innings match (`overs=20` by default) and return safe scorecard."""
    gen = random.Random(seed)
    toss_winner = team_a if gen.random() < 0.5 else team_b
    first_bat = toss_winner
    second_bat = team_b if first_bat is team_a else team_a
    match_ground = pick_random_match_ground(first_bat, second_bat, rng=gen)

    inn1 = _simulate_innings(
        batting_team=first_bat,
        bowling_team=second_bat,
        overs=overs,
        stadium_key=match_ground,
        target_runs=None,
        rng=gen,
    )
    inn2 = _simulate_innings(
        batting_team=second_bat,
        bowling_team=first_bat,
        overs=overs,
        stadium_key=match_ground,
        target_runs=inn1["runs"] + 1,
        rng=gen,
    )

    if inn1["runs"] > inn2["runs"]:
        winner = first_bat
        loser = second_bat
        margin = f"by {inn1['runs'] - inn2['runs']} runs"
        is_tie = False
    elif inn2["runs"] > inn1["runs"]:
        winner = second_bat
        loser = first_bat
        wickets_left = max(1, (len(second_bat.batting_order) - 1) - inn2["wickets"])
        margin = f"by {wickets_left} wkts"
        is_tie = False
    else:
        winner = None
        loser = None
        margin = "Tie"
        is_tie = True

    # Aggregate Player of the Match points: runs + wickets*25 + fielding_saves*10
    impact_scores: dict[str, int] = {}
    for inn in (inn1, inn2):
        for p_name, st in inn["batter_stats"].items():
            impact_scores[p_name] = impact_scores.get(p_name, 0) + st["runs"]
        for p_name, st in inn["bowler_stats"].items():
            impact_scores[p_name] = impact_scores.get(p_name, 0) + st["wickets"] * 25
        for p_name, saves in inn["fielding_saves"].items():
            impact_scores[p_name] = impact_scores.get(p_name, 0) + saves * 10
    potm_name = max(impact_scores, key=lambda n: impact_scores[n]) if impact_scores else "N/A"

    return {
        "team_a_id": team_a.team_id,
        "team_b_id": team_b.team_id,
        "first_bat": first_bat.team_name,
        "second_bat": second_bat.team_name,
        "stadium": match_ground,
        "inn1": inn1,
        "inn2": inn2,
        "winner_id": winner.team_id if winner else None,
        "winner_name": winner.team_name if winner else None,
        "loser_id": loser.team_id if loser else None,
        "margin": margin,
        "is_tie": is_tie,
        "potm": potm_name,
        "player_impacts": impact_scores,
        "tactical_subs": [*inn1["tactical_subs"], *inn2["tactical_subs"]],
        "summary_line": (
            f"{first_bat.team_name} {inn1['runs']}/{inn1['wickets']} ({inn1['overs_text']}) vs "
            f"{second_bat.team_name} {inn2['runs']}/{inn2['wickets']} ({inn2['overs_text']}) — "
            + (f"{winner.team_name} won {margin}" if winner else "Match Tied")
        ),
    }
