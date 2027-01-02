"""Tests for automatic role, batting position, and bowling style detection."""

from __future__ import annotations

from config import ThresholdConfig
from services.role_detection import analyze_player, format_bowling_style


def _make_player(
    *,
    name: str = "Test Player",
    batting: dict[str, int] | None = None,
    arm: str = "right-arm",
    styles: dict[str, int] | None = None,
    wicketkeeping: int = 0,
    fielding: int = 70,
) -> dict:
    default_batting = {str(i): 0 for i in range(1, 9)}
    if batting:
        default_batting.update(batting)

    default_styles = {
        "fast": 0,
        "fast-medium": 0,
        "medium": 0,
        "medium-fast": 0,
        "off-spin": 0,
        "leg-spin": 0,
        "left-arm orthodox": 0,
        "chinaman": 0,
    }
    if styles:
        default_styles.update(styles)

    return {
        "name": name,
        "image": "https://raw.githubusercontent.com/minimalar/cricpics/main/players/test.png",
        "batting_positions": default_batting,
        "bowling": {"arm": arm, "styles": default_styles},
        "wicketkeeping": wicketkeeping,
        "fielding": fielding,
    }


def test_specialist_batter_detection() -> None:
    kohli = _make_player(
        name="Virat Kohli",
        batting={"1": 10, "2": 75, "3": 100, "4": 85, "5": 40, "6": 10, "7": 0, "8": 0},
        styles={"medium": 10},
        fielding=95,
    )
    analysis = analyze_player(kohli)
    assert analysis.role == "Batter"
    assert analysis.suitable_batting_positions == [2, 3, 4]
    assert analysis.primary_batting_position == 3
    assert analysis.suitable_bowling_styles == []
    assert not analysis.is_bowler
    assert not analysis.is_wicketkeeper


def test_batting_and_bowling_and_balanced_allrounders() -> None:
    pandya = _make_player(
        name="Hardik Pandya",
        batting={"5": 80, "6": 90, "7": 75},
        arm="right-arm",
        styles={"medium-fast": 82},
    )
    pandya_analysis = analyze_player(pandya)
    assert pandya_analysis.role == "Batting All-Rounder"
    assert pandya_analysis.suitable_batting_positions == [5, 6, 7]
    assert pandya_analysis.primary_batting_position == 6
    assert pandya_analysis.suitable_bowling_styles == ["Right-arm medium-fast"]

    # Batting >= 80 with bowling < 80 -> Batter (NOT All-Rounder)
    batter_only = _make_player(
        name="Not Allrounder Batter",
        batting={"6": 90},
        arm="right-arm",
        styles={"medium-fast": 79},
    )
    assert analyze_player(batter_only).role == "Batter"

    jadeja = _make_player(
        name="Ravindra Jadeja",
        batting={"6": 70, "7": 80},
        arm="left-arm",
        styles={"left-arm orthodox": 92},
    )
    jadeja_analysis = analyze_player(jadeja)
    assert jadeja_analysis.role == "Bowling All-Rounder"
    assert jadeja_analysis.suitable_bowling_styles == ["Left-arm orthodox"]

    # Bowling >= 80 with batting < 80 -> Bowler (NOT All-Rounder)
    bowler_only = _make_player(
        name="Not Allrounder Bowler",
        batting={"7": 79},
        arm="left-arm",
        styles={"left-arm orthodox": 92},
    )
    assert analyze_player(bowler_only).role == "Bowler"

    # Both < 80 -> never All-Rounder
    sub80_both = _make_player(
        name="Sub80 Both",
        batting={"5": 75},
        arm="right-arm",
        styles={"off-spin": 75},
    )
    assert analyze_player(sub80_both).role == "Batter"

    balanced = _make_player(
        name="Balanced Allrounder",
        batting={"5": 82},
        arm="right-arm",
        styles={"off-spin": 82},
    )
    assert analyze_player(balanced).role == "All-Rounder"


def test_wicketkeeper_role_combinations() -> None:
    pure_wk = _make_player(wicketkeeping=90, batting={"7": 30})
    assert analyze_player(pure_wk).role == "Wicketkeeper"

    dhoni = _make_player(
        name="MS Dhoni",
        batting={"5": 85, "6": 95, "7": 80},
        wicketkeeping=95,
    )
    dhoni_analysis = analyze_player(dhoni)
    assert dhoni_analysis.role == "Wicketkeeper-Batter"
    assert dhoni_analysis.suitable_batting_positions == [5, 6, 7]
    assert dhoni_analysis.is_wicketkeeper

    wk_bowler = _make_player(
        wicketkeeping=80,
        arm="right-arm",
        styles={"medium": 75},
    )
    assert analyze_player(wk_bowler).role == "Wicketkeeper-Bowler"

    wk_ar = _make_player(
        wicketkeeping=85,
        batting={"4": 80},
        arm="right-arm",
        styles={"leg-spin": 82},
    )
    assert analyze_player(wk_ar).role == "Wicketkeeper All-Rounder"

    wk_bat_only = _make_player(
        wicketkeeping=85,
        batting={"4": 82},
        arm="right-arm",
        styles={"leg-spin": 78},
    )
    assert analyze_player(wk_bat_only).role == "Wicketkeeper-Batter"


def test_pure_bowler_and_all_twelve_bowling_styles() -> None:
    bumrah = _make_player(
        name="Jasprit Bumrah",
        batting={"8": 15},
        arm="right-arm",
        styles={"fast": 98, "fast-medium": 70, "medium": 20},
    )
    analysis = analyze_player(bumrah)
    assert analysis.role == "Bowler"
    assert analysis.suitable_batting_positions == []
    assert analysis.primary_batting_position == 8
    assert analysis.suitable_bowling_styles == [
        "Right-arm fast",
        "Right-arm fast-medium",
    ]

    expected = [
        ("right-arm", "fast", "Right-arm fast"),
        ("right-arm", "fast-medium", "Right-arm fast-medium"),
        ("right-arm", "medium", "Right-arm medium"),
        ("right-arm", "medium-fast", "Right-arm medium-fast"),
        ("right-arm", "off-spin", "Right-arm off-spin"),
        ("right-arm", "leg-spin", "Right-arm leg-spin"),
        ("left-arm", "fast", "Left-arm fast"),
        ("left-arm", "fast-medium", "Left-arm fast-medium"),
        ("left-arm", "medium", "Left-arm medium"),
        ("left-arm", "medium-fast", "Left-arm medium-fast"),
        ("left-arm", "left-arm orthodox", "Left-arm orthodox"),
        ("left-arm", "chinaman", "Left-arm wrist spin (chinaman)"),
    ]
    for arm, key, label in expected:
        assert format_bowling_style(arm, key) == label


def test_configurable_thresholds_control_detection() -> None:
    player = _make_player(
        batting={"3": 55, "4": 68},
        arm="left-arm",
        styles={"chinaman": 58},
    )
    strict = ThresholdConfig(batting_suitability=70, bowling_suitability=70)
    strict_res = analyze_player(player, thresholds=strict)
    assert strict_res.suitable_batting_positions == []
    assert strict_res.role == "Specialist Fielder"

    lenient = ThresholdConfig(
        batting_suitability=50,
        bowling_suitability=55,
        allrounder_threshold=55,
    )
    lenient_res = analyze_player(player, thresholds=lenient)
    assert lenient_res.suitable_batting_positions == [3, 4]
    assert lenient_res.suitable_bowling_styles == ["Left-arm wrist spin (chinaman)"]
    assert lenient_res.role == "Batting All-Rounder"
