"""Tests for intelligent exact and fuzzy player search across formats."""

from __future__ import annotations

from services.player_search import (
    find_player_by_callback_key,
    matches_win_guess,
    player_callback_key,
    search_player_across_formats,
)


def _datasets_fixture() -> dict[str, list[dict]]:
    return {
        "odi": [
            {"name": "Virat Kohli"},
            {"name": "Rohit Sharma"},
            {"name": "MS Dhoni"},
        ],
        "test": [
            {"name": "Virat Kohli"},
            {"name": "Jasprit Bumrah"},
        ],
        "t20": [
            {"name": "Jasprit Bumrah"},
            {"name": "Hardik Pandya"},
        ],
        "ipl": [
            {"name": "Virat Kohli"},
            {"name": "MS Dhoni"},
        ],
    }


def test_exact_case_insensitive_and_whitespace_match() -> None:
    datasets = _datasets_fixture()
    res = search_player_across_formats(datasets, "  virat   kohli ")
    assert res.is_found
    assert list(res.exact_matches.keys()) == ["odi", "test", "ipl"]
    assert res.suggestions == []

    single = search_player_across_formats(datasets, "hardik pandya")
    assert list(single.exact_matches.keys()) == ["t20"]


def test_fuzzy_suggestions_relevant_only() -> None:
    datasets = _datasets_fixture()

    typo = search_player_across_formats(datasets, "Virat Kholi")
    assert not typo.is_found
    assert typo.suggestions == ["Virat Kohli"]

    partial = search_player_across_formats(datasets, "bumra")
    assert partial.suggestions == ["Jasprit Bumrah"]

    surname = search_player_across_formats(datasets, "dhoni")
    assert surname.suggestions == ["MS Dhoni"]

    # Unrelated queries must not return random players.
    unrelated = search_player_across_formats(datasets, "Lionel Messi")
    assert not unrelated.is_found
    assert unrelated.suggestions == []

    single_char = search_player_across_formats(datasets, "a")
    assert single_char.suggestions == []

    empty = search_player_across_formats(datasets, "   ")
    assert not empty.is_found
    assert empty.suggestions == []


def test_single_token_non_match_does_not_leak_unrelated_players() -> None:
    datasets = {"odi": [{"name": "Virat Kohli"}], "test": [], "t20": [], "ipl": []}
    res = search_player_across_formats(datasets, "Rohit")
    assert res.suggestions == []


def test_callback_key_compact_and_reversible() -> None:
    datasets = _datasets_fixture()
    key = player_callback_key("Virat Kohli")
    assert len(f"flx:test:{key}") <= 64

    name, matches = find_player_by_callback_key(datasets, key)
    assert name == "Virat Kohli"
    assert list(matches.keys()) == ["odi", "test", "ipl"]


def test_matches_win_guess_half_and_fuzzy_names() -> None:
    assert matches_win_guess("josh", "Josh Hazlewood")
    assert matches_win_guess("hazlewood", "Josh Hazlewood")
    assert matches_win_guess("josh hazelwood", "Josh Hazlewood")
    assert matches_win_guess("kl", "KL Rahul")
    assert matches_win_guess("kohli", "Virat Kohli")

    assert not matches_win_guess("a", "Josh Hazlewood")
    assert not matches_win_guess("rohit", "Virat Kohli")
    assert not matches_win_guess("josh", "Mitchell Starc")
