"""Tests for caption parsing and record validation."""

from __future__ import annotations

import pytest

from utils.validators import (
    ValidationError,
    normalize_format,
    parse_addplayer_caption,
    validate_player_record,
    validate_rating,
)

VALID_CAPTION = """/addplayer
Name: Virat Kohli
Format: ODI
Home Ground: Wankhede

Batting:
1: 10
2: 75
3: 100
4: 85
5: 40
6: 10
7: 0
8: 0

Bowling Arm: Right-arm

Bowling:
Fast: 0
Fast-Medium: 0
Medium: 10
Medium-Fast: 0
Off-Spin: 0
Leg-Spin: 0
Left-Arm Orthodox: 0
Chinaman: 0

Wicketkeeping: 0
Fielding: 95
"""


def test_parse_valid_addplayer_caption() -> None:
    parsed = parse_addplayer_caption(VALID_CAPTION)
    assert parsed.name == "Virat Kohli"
    assert parsed.format == "odi"
    assert parsed.home_ground == "Wankhede"
    assert parsed.bowling_arm == "right-arm"
    assert parsed.batting_positions == {
        "1": 10,
        "2": 75,
        "3": 100,
        "4": 85,
        "5": 40,
        "6": 10,
        "7": 0,
        "8": 0,
    }
    assert parsed.bowling_styles["medium"] == 10
    assert parsed.wicketkeeping == 0
    assert parsed.fielding == 95

    record = parsed.to_record(
        "https://raw.githubusercontent.com/minimalar/cricpics/main/players/vk.png"
    )
    assert record["name"] == "Virat Kohli"
    assert record["bowling"]["arm"] == "right-arm"
    assert "image" in record


def test_parse_caption_without_command_prefix_and_left_arm_aliases() -> None:
    caption = """Name:   Kuldeep   Yadav
Format: test
Home Ground: Eden Gardens
Batting:
1: 0
2: 0
3: 5
4: 5
5: 10
6: 15
7: 25
8: 35
Bowling Arm: Left Arm
Bowling:
Fast: 0
Fast-Medium: 0
Medium: 0
Medium-Fast: 0
Off-Spin: 0
Leg-Spin: 0
Left-Arm Orthodox: 20
Left-Arm Wrist Spin (Chinaman): 92
Wicketkeeping: 0
Fielding: 72"""

    parsed = parse_addplayer_caption(caption)
    assert parsed.name == "Kuldeep Yadav"
    assert parsed.format == "test"
    assert parsed.home_ground == "Eden Gardens"
    assert parsed.bowling_arm == "left-arm"
    assert parsed.bowling_styles["chinaman"] == 92
    assert parsed.bowling_styles["left-arm orthodox"] == 20


def test_parse_caption_rejects_missing_fields_and_invalid_ranges() -> None:
    bad_caption = """/addplayer@cricbot
Name: Test Player
Format: T10
Batting:
1: 120
2: 50
9: 30
Bowling Arm: Ambidextrous
Bowling:
Fast: -5
Wicketkeeping: abc
"""
    with pytest.raises(ValidationError) as exc_info:
        parse_addplayer_caption(bad_caption)

    msg = str(exc_info.value)
    assert "Invalid format" in msg
    assert "between 0 and 100" in msg
    assert "unsupported batting position '9'" in msg
    assert "Invalid Bowling Arm" in msg
    assert "Missing batting position ratings" in msg
    assert "Missing bowling style ratings" in msg
    assert "Missing required field: Home Ground" in msg
    assert "Missing required field: Fielding" in msg


def test_validate_rating_edge_cases() -> None:
    assert validate_rating("0", "x") == 0
    assert validate_rating("100", "x") == 100
    assert validate_rating("85.5", "x") == 85.5
    assert validate_rating(75.0, "x") == 75

    for invalid in (-1, 101, True, False, float("nan"), float("inf"), "", "high"):
        with pytest.raises(ValidationError):
            validate_rating(invalid, "x")


def test_normalize_format_rejects_unknown() -> None:
    assert normalize_format("IPL") == "ipl"
    assert normalize_format("Test") == "test"
    with pytest.raises(ValidationError):
        normalize_format("hundred")


def test_validate_player_record_accepts_complete_schema() -> None:
    parsed = parse_addplayer_caption(VALID_CAPTION)
    record = parsed.to_record("https://example.com/img.png")
    validated = validate_player_record(record)
    assert validated == record
