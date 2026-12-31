"""Tests for format-isolated JSON datasets and atomic file writes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from config import FORMAT_FILES
from services.dataset_manager import DatasetError, DatasetManager, DuplicatePlayerError


def _sample_record(name: str = "Virat Kohli", image: str = "https://example.com/vk.png") -> dict:
    return {
        "name": name,
        "image": image,
        "batting_positions": {
            "1": 10,
            "2": 75,
            "3": 100,
            "4": 85,
            "5": 40,
            "6": 10,
            "7": 0,
            "8": 0,
        },
        "bowling": {
            "arm": "right-arm",
            "styles": {
                "fast": 0,
                "fast-medium": 0,
                "medium": 10,
                "medium-fast": 0,
                "off-spin": 0,
                "leg-spin": 0,
                "left-arm orthodox": 0,
                "chinaman": 0,
            },
        },
        "wicketkeeping": 0,
        "fielding": 95,
    }


def test_ensure_datasets_exist_creates_empty_files(tmp_path: Path) -> None:
    manager = DatasetManager(datasets_dir=tmp_path)
    manager.ensure_datasets_exist()

    for filename in FORMAT_FILES.values():
        file_path = tmp_path / filename
        assert file_path.exists()
        assert json.loads(file_path.read_text(encoding="utf-8")) == []


@pytest.mark.asyncio
async def test_add_player_isolated_formats_and_duplicate_prevention(tmp_path: Path) -> None:
    manager = DatasetManager(datasets_dir=tmp_path)
    manager.ensure_datasets_exist()

    await manager.add_player("odi", _sample_record("Virat Kohli", "https://example.com/odi.png"))
    await manager.add_player("test", _sample_record("Virat Kohli", "https://example.com/test.png"))

    assert await manager.player_exists("odi", "virat kohli")
    assert await manager.player_exists("test", "  VIRAT   KOHLI ")
    assert not await manager.player_exists("t20", "Virat Kohli")

    with pytest.raises(DuplicatePlayerError):
        await manager.add_player("odi", _sample_record("  virat   kohli "))

    all_data = await manager.read_all_formats()
    assert len(all_data["odi"]) == 1
    assert len(all_data["test"]) == 1
    assert all_data["odi"][0]["image"] == "https://example.com/odi.png"
    assert all_data["test"][0]["image"] == "https://example.com/test.png"
    assert all_data["t20"] == []
    assert all_data["ipl"] == []


@pytest.mark.asyncio
async def test_concurrent_writes_leave_valid_json(tmp_path: Path) -> None:
    manager = DatasetManager(datasets_dir=tmp_path)
    manager.ensure_datasets_exist()

    names = [f"Player {chr(65 + i)}" for i in range(10)]
    await asyncio.gather(*(manager.add_player("ipl", _sample_record(n)) for n in names))

    ipl_players = await manager.read_players("ipl")
    assert len(ipl_players) == 10
    assert {p["name"] for p in ipl_players} == set(names)
    # Verify no leftover temp files remain
    assert list(tmp_path.glob(".tmp_*")) == []


@pytest.mark.asyncio
async def test_corrupted_json_raises_dataset_error(tmp_path: Path) -> None:
    manager = DatasetManager(datasets_dir=tmp_path)
    manager.ensure_datasets_exist()
    (tmp_path / "odi_players.json").write_text("{broken json", encoding="utf-8")

    with pytest.raises(DatasetError):
        await manager.read_players("odi")
