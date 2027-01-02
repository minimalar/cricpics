"""Tests for Telegram HTML formatting ensuring no numeric ratings appear on flex cards."""

from __future__ import annotations

import re

from services.role_detection import analyze_player
from utils.formatting import format_flex_card, format_players_list, format_welcome_message


def test_flex_card_hides_all_ratings_and_fielding() -> None:
    kohli = {
        "name": "Virat Kohli",
        "image": "https://raw.githubusercontent.com/minimalar/cricpics/main/players/vk.png",
        "batting_positions": {
            "1": 19,
            "2": 77,
            "3": 99,
            "4": 83,
            "5": 41,
            "6": 17,
            "7": 0,
            "8": 0,
        },
        "bowling": {
            "arm": "right-arm",
            "styles": {
                "fast": 0,
                "fast-medium": 0,
                "medium": 23,
                "medium-fast": 0,
                "off-spin": 0,
                "leg-spin": 0,
                "left-arm orthodox": 0,
                "chinaman": 0,
            },
        },
        "wicketkeeping": 0,
        "fielding": 94,
    }
    analysis = analyze_player(kohli)
    card = format_flex_card(kohli, "odi", analysis)

    assert "VIRAT KOHLI" in card
    assert "ODI" in card
    assert "BATTER" in card
    assert "No. 2 | No. 3 | No. 4" in card
    assert "Primary: No. 3" in card
    assert "BOWLING:" not in card
    assert "FIELDING" not in card.upper()

    # None of the internal rating numbers may appear anywhere in the flex card.
    for rating_num in ("19", "77", "99", "83", "41", "17", "23", "94"):
        assert re.search(rf"\b{rating_num}\b", card) is None


def test_bowler_flex_card_orders_bowling_before_lower_order() -> None:
    bumrah = {
        "name": "Jasprit Bumrah",
        "image": "",
        "batting_positions": {str(i): 0 for i in range(1, 9)},
        "bowling": {
            "arm": "right-arm",
            "styles": {
                "fast": 98,
                "fast-medium": 0,
                "medium": 0,
                "medium-fast": 0,
                "off-spin": 0,
                "leg-spin": 0,
                "left-arm orthodox": 0,
                "chinaman": 0,
            },
        },
        "wicketkeeping": 0,
        "fielding": 78,
    }
    analysis = analyze_player(bumrah)
    card = format_flex_card(bumrah, "t20", analysis, image_unavailable=True)

    assert card.index("BOWLING:") < card.index("BATTING POSITIONS:")
    assert "Right-arm fast" in card
    assert "Lower order" in card
    assert "Player image unavailable" in card
    assert "98" not in card
    assert "78" not in card


def test_players_list_and_welcome_formatting() -> None:
    from utils.formatting import format_cben_menu

    welcome = format_welcome_message()
    assert "/flex" in welcome
    assert "/bal" in welcome
    assert "/market" in welcome
    # Admin & owner commands must stay hidden from /start normal menu!
    for hidden_cmd in ("/players", "/addplayer", "/editplayer", "/removeplayer", "/inspect", "/givecard", "/addcash", "/addcontract", "/cben"):
        assert hidden_cmd not in welcome

    cben_admin = format_cben_menu(is_owner=False)
    assert "/players" in cben_admin
    assert "/addplayer" in cben_admin
    assert "/removeplayer" in cben_admin
    assert "/search" in cben_admin
    assert "/givecard" not in cben_admin
    assert "/addcash" not in cben_admin
    assert "/addcontract" not in cben_admin

    cben_owner = format_cben_menu(is_owner=True)
    assert "/givecard" in cben_owner
    assert "/addcash" in cben_owner
    assert "/addcontract" in cben_owner
    assert "/promote" in cben_owner

    empty = {"odi": [], "test": [], "t20": [], "ipl": []}
    assert "No players have been registered" in format_players_list(empty)

    populated = {
        "odi": [{"name": "Virat Kohli"}, {"name": "Hardik Pandya"}],
        "test": [{"name": "Virat Kohli"}],
        "t20": [],
        "ipl": [{"name": "MS Dhoni"}],
    }
    text_all = format_players_list(populated)
    assert "ODI (2):" in text_all
    assert "Hardik Pandya" in text_all
    assert "Virat Kohli" in text_all
    assert "MS Dhoni" in text_all

    text_ipl = format_players_list(populated, selected_format="ipl")
    assert "IPL" in text_ipl
    assert "MS Dhoni" in text_ipl
    assert "Hardik Pandya" not in text_ipl
