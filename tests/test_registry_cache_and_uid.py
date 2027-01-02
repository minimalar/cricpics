"""Tests for MASTER_PLAYERS registry, RAM-first UserStateStore write-behind sync, card UIDs, and /mycards stacking."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config import Settings
from handlers import CallbackDeduplicator
from handlers.collection import mycards_command, mycards_filter_callback
from services.clubhouse_manager import ClubhouseManager
from services.collection_manager import CollectionError, CollectionManager
from services.currency_manager import CurrencyManager
from services.dataset_manager import DatasetManager
from services.players_registry import (
    MASTER_PLAYERS,
    get_full_player,
    hydrate_card,
    hydrate_squad,
    load_master_players,
)
from services.user_store import UserStateStore, get_equipped_uids


@pytest.fixture(autouse=True)
def _clear_master_registry():
    MASTER_PLAYERS.clear()
    yield
    MASTER_PLAYERS.clear()


def _sample_record(
    name: str,
    *,
    home_ground: str = "The Gabba",
    bat4: int = 75,
    pace: int = 84,
) -> dict:
    return {
        "name": name,
        "image": f"https://example.com/{name.replace(' ', '_').lower()}.png",
        "home_ground": home_ground,
        "batting_positions": {
            "1": 20, "2": 25, "3": 45, "4": bat4,
            "5": 70, "6": 82, "7": 85, "8": 75,
        },
        "bowling": {
            "arm": "right-arm",
            "styles": {
                "fast": 0, "fast-medium": pace, "medium": 0, "medium-fast": 0,
                "off-spin": 0, "leg-spin": 0, "left-arm orthodox": 0, "chinaman": 0,
            },
        },
        "wicketkeeping": 0,
        "fielding": 85,
    }


@pytest.mark.asyncio
async def test_master_registry_lightweight_refs_uid_locking_and_hydration(tmp_path: Path) -> None:
    ds_dir = tmp_path / "datasets"
    dm = DatasetManager(datasets_dir=ds_dir)
    dm.ensure_datasets_exist()
    await dm.add_player("test", _sample_record("Michael Neser", home_ground="The Gabba"))
    await dm.add_player("odi", _sample_record("Virat Kohli", home_ground="Chinnaswamy", bat4=95, pace=0))

    datasets = await dm.read_all_formats()
    load_master_players(datasets)
    neser_master = get_full_player("michael neser", "test")
    assert neser_master is not None
    assert neser_master["home_ground"] == "The Gabba"
    assert neser_master["role"] == "All-Rounder" or "All-Rounder" in neser_master["role"]

    store = UserStateStore(store_file=tmp_path / "user_store.json")
    store.ensure_initialized()
    col = CollectionManager(user_store=store)
    ch = ClubhouseManager(user_store=store)

    uid_user = 5001
    # Award duplicate drops of Michael Neser (TEST) -> distinct 8-char hex uids!
    r1 = await col.grant_card(uid_user, "Michael Neser", "test", username="neserfan")
    r2 = await col.grant_card(uid_user, "Michael Neser", "test", username="neserfan")
    assert r1.uid != r2.uid and len(r1.uid) == 8 and len(r2.uid) == 8
    assert not r2.is_new and r2.count == 2

    # Verify RAM cache contains strictly lightweight refs (NO stats, images, or home_ground!)
    cached_user = await store.get_user(uid_user)
    assert len(cached_user["cards"]) == 2
    for c in cached_user["cards"]:
        assert set(c.keys()) == {"uid", "name", "format"}
        assert c["format"] == "TEST"

    # Hydrate card on demand merges static role, home_ground, image_url, hidden stats
    hyd = hydrate_card(cached_user["cards"][0])
    assert hyd["uid"] == r1.uid
    assert hyd["home_ground"] == "The Gabba"
    assert hyd["batting"]["7"] == 85

    # Equip 1 copy in Clubhouse -> locks r1.uid, leaving r2.uid tradable/sellable!
    grouped_cards = await col.get_user_cards(uid_user)
    await ch.assign_card(
        uid_user, slot_type="xi", player_name="Michael Neser", fmt="test",
        owned_cards=grouped_cards, card_uid=r1.uid,
    )
    equipped = await ch.get_equipped_uids(uid_user)
    assert equipped == {r1.uid}
    assert r2.uid not in equipped

    # Hydrate squad returns ready-to-sim records
    hydrated_sq = hydrate_squad((await store.get_user(uid_user))["clubhouse_squad"])
    assert hydrated_sq["playing_xi"][0]["uid"] == r1.uid
    assert hydrated_sq["playing_xi"][0]["home_ground"] == "The Gabba"

    # Selling/trading equipped uid MUST fail; unequipped uid succeeds!
    with pytest.raises(CollectionError, match="equipped in your Clubhouse"):
        await col.remove_card_instance(uid_user, r1.uid, equipped_uids=equipped)

    removed = await col.remove_card_instance(uid_user, r2.uid, equipped_uids=equipped)
    assert removed["uid"] == r2.uid
    assert len(await col.get_card_instances(uid_user)) == 1


@pytest.mark.asyncio
async def test_grouped_mycards_stacking_filters_pagination_and_security(tmp_path: Path) -> None:
    ds_dir = tmp_path / "datasets"
    dm = DatasetManager(datasets_dir=ds_dir)
    dm.ensure_datasets_exist()

    await dm.add_player("test", _sample_record("Michael Neser"))
    for i in range(11):
        await dm.add_player(("odi", "t20", "ipl", "test")[i % 4], _sample_record(f"Star Player {i:02d}", bat4=85, pace=0))
    load_master_players(await dm.read_all_formats())

    store = UserStateStore(store_file=tmp_path / "user_store.json")
    store.ensure_initialized()
    col = CollectionManager(user_store=store)
    ch = ClubhouseManager(user_store=store)

    owner = SimpleNamespace(id=6001, username="collector", full_name="Collector")
    other = SimpleNamespace(id=6002, username="intruder", full_name="Intruder")

    # 2x Neser (1 equipped), plus 11 other unique players (12 unique grouped entries -> 2 pages of 10!)
    n1 = await col.grant_card(owner.id, "Michael Neser", "test")
    await col.grant_card(owner.id, "Michael Neser", "test")
    for i in range(11):
        await col.grant_card(owner.id, f"Star Player {i:02d}", ("odi", "t20", "ipl", "test")[i % 4])
    await ch.assign_card(
        owner.id, slot_type="xi", player_name="Michael Neser", fmt="test",
        owned_cards=await col.get_user_cards(owner.id), card_uid=n1.uid,
    )

    cfg = Settings(telegram_bot_token="123:TEST", datasets_dir=ds_dir, user_store_file=tmp_path / "user_store.json")
    ctx = SimpleNamespace(
        args=[],
        bot_data={
            "settings": cfg,
            "user_store": store,
            "dataset_manager": dm,
            "collection_manager": col,
            "clubhouse_manager": ch,
            "callback_dedup": CallbackDeduplicator(),
        },
    )

    msg = SimpleNamespace(chat_id=owner.id, message_id=10, reply_text=AsyncMock())
    await mycards_command(
        SimpleNamespace(effective_user=owner, effective_chat=SimpleNamespace(id=owner.id, type="group"), effective_message=msg),
        ctx,
    )
    txt1 = msg.reply_text.call_args.args[0]
    markup1 = msg.reply_text.call_args.kwargs["reply_markup"]
    assert "Michael Neser" in txt1 and "[TEST] (2x)" in txt1 and "🔒 1 Equipped" in txt1
    assert "Page 1/2" in txt1
    # Privacy check: never reveal numeric ratings 85/75/84 in /mycards
    assert "85" not in txt1 and "84" not in txt1

    # Non-owner blocked
    flat_btns = [b for r in markup1.inline_keyboard for b in r]
    next_btn = next(b for b in flat_btns if "Next" in b.text)
    q_int = SimpleNamespace(
        id="myc-int", data=next_btn.callback_data, from_user=other,
        message=SimpleNamespace(chat_id=owner.id, message_id=10, chat=SimpleNamespace(type="group")),
        answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    await mycards_filter_callback(SimpleNamespace(callback_query=q_int), ctx)
    assert q_int.answer.call_args.kwargs["show_alert"] is True

    # Owner goes to Page 2/2, then clicks Duplicates Only
    q_p2 = SimpleNamespace(
        id="myc-p2", data=next_btn.callback_data, from_user=owner,
        message=SimpleNamespace(chat_id=owner.id, message_id=10, chat=SimpleNamespace(type="group")),
        answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    await mycards_filter_callback(SimpleNamespace(callback_query=q_p2), ctx)
    assert "Page 2/2" in q_p2.edit_message_text.call_args.kwargs["text"]

    dup_btn = next(b for b in flat_btns if "Duplicates" in b.text)
    q_dup = SimpleNamespace(
        id="myc-dup", data=dup_btn.callback_data, from_user=owner,
        message=SimpleNamespace(chat_id=owner.id, message_id=10, chat=SimpleNamespace(type="group")),
        answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    await mycards_filter_callback(SimpleNamespace(callback_query=q_dup), ctx)
    dup_txt = q_dup.edit_message_text.call_args.kwargs["text"]
    assert "Michael Neser" in dup_txt and "Star Player 00" not in dup_txt


@pytest.mark.asyncio
async def test_dirty_write_behind_sync_rollback_eviction_and_instant_flush(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = UserStateStore(store_file=tmp_path / "user_store.json")
    store.ensure_initialized()
    cur = CurrencyManager(user_store=store)

    await cur.add_cash(7001, 150, username="fastuser")
    assert 7001 in store.dirty_users

    # Simulate transient DB/disk write error -> batch IDs MUST return to dirty_users!
    monkeypatch.setattr(store, "_fs_batch_upsert", lambda snaps: (_ for _ in ()).throw(RuntimeError("IO blip")))
    flushed_fail = await store.flush_dirty_users()
    assert flushed_fail == 0 and 7001 in store.dirty_users and not store.is_flushing

    # Restore normal upsert -> flush succeeds & clears dirty_users!
    monkeypatch.undo()
    flushed_ok = await store.flush_dirty_users()
    assert flushed_ok == 1 and 7001 not in store.dirty_users

    # Eviction skips dirty users, evicts old clean users!
    await cur.add_cash(7002, 300, username="dirtyuser")
    store.last_access[7001] -= 5000.0
    store.last_access[7002] -= 5000.0
    evicted = await store.evict_inactive_users(max_idle_seconds=1800.0)
    assert evicted == 1
    assert 7001 not in store.user_cache
    assert 7002 in store.user_cache  # Still dirty, preserved!

    # Instant flush persists +200 prize immediately
    await cur.add_cash(7002, 200, instant=True)
    assert 7002 not in store.dirty_users

    # Shutdown force-flushes any remaining dirty user cleanly
    await cur.add_cash(7003, 99)
    assert 7003 in store.dirty_users
    await store.shutdown()
    assert 7003 not in store.dirty_users

    reloaded = UserStateStore(store_file=tmp_path / "user_store.json")
    assert (await reloaded.get_user(7002))["counters"] == 500
    assert (await reloaded.get_user(7003))["counters"] == 99
