"""Tests for Weekly Auction Room, /addcontract, /contracted, /clubhouse Cricket squad, and Web APIs."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import httpx
import pytest

from config import Settings
from handlers import CallbackDeduplicator
from handlers.clubhouse import clubhouse_callback, clubhouse_command
from handlers.contracts import (
    addcontract_command,
    contracted_callback,
    contracted_command,
)
from services.admin_manager import AdminManager
from services.auction_manager import (
    MAX_BID_AMOUNT,
    MAX_USER_CONTRACTS_PER_WEEK,
    MIN_BID_AMOUNT,
    PLAYERS_PER_CONTRACT,
    WEEKLY_CONTRACT_COUNT,
    AuctionManager,
    current_auction_week,
)
from services.clubhouse_manager import (
    MAX_IMPACT_PLAYERS,
    MAX_STARTING_XI,
    MAX_SUBSTITUTES,
    ClubhouseError,
    ClubhouseManager,
)
from services.collection_manager import CollectionManager
from services.currency_manager import CurrencyManager
from services.dataset_manager import DatasetManager
from services.market_manager import IST, MARKET_REROLL_COST


def _player(name: str, *, bat3: int = 88) -> dict:
    return {
        "name": name,
        "image": "https://raw.githubusercontent.com/minimalar/cricpics/main/players/p.png",
        "batting_positions": {
            "1": 20,
            "2": 60,
            "3": bat3,
            "4": 40,
            "5": 0,
            "6": 0,
            "7": 0,
            "8": 0,
        },
        "bowling": {
            "arm": "right-arm",
            "styles": {k: 0 for k in ("fast", "fast-medium", "medium", "medium-fast", "off-spin", "leg-spin", "left-arm orthodox", "chinaman")},
        },
        "wicketkeeping": 0,
        "fielding": 85,
    }


def _sign_init_data(bot_token: str, user_id: int, username: str = "tester") -> str:
    payload = {
        "auth_date": "1767350000",
        "user": json.dumps({"id": user_id, "first_name": username.title(), "username": username}),
    }
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(payload.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    sig = hmac.new(secret_key, data_check.encode("utf-8"), hashlib.sha256).hexdigest()
    payload["hash"] = sig
    return urlencode(payload)


def _build_ctx(tmp_path: Path, *, owner_id: int = 7074080974):
    cfg = Settings(
        telegram_bot_token="123456:TESTTOKEN",
        owner_id=owner_id,
        webapp_url="https://cricpics.onrender.com/webapp",
        admins_file=tmp_path / "admins.json",
        user_cards_file=tmp_path / "user_cards.json",
        user_balances_file=tmp_path / "user_balances.json",
        market_file=tmp_path / "daily_market.json",
        auctions_file=tmp_path / "auctions.json",
        user_clubhouse_file=tmp_path / "user_clubhouse.json",
        datasets_dir=tmp_path,
    )
    dm = DatasetManager(datasets_dir=tmp_path)
    dm.ensure_datasets_exist()
    am = AdminManager(owner_id=owner_id, admins_file=cfg.admins_file)
    am.ensure_initialized()
    cm = CollectionManager(cards_file=cfg.user_cards_file)
    cm.ensure_initialized()
    cur = CurrencyManager(balances_file=cfg.user_balances_file)
    cur.ensure_initialized()
    auc = AuctionManager(auctions_file=cfg.auctions_file)
    auc.ensure_initialized()
    ch = ClubhouseManager(clubhouse_file=cfg.user_clubhouse_file)
    ch.ensure_initialized()

    bot = SimpleNamespace(
        send_message=AsyncMock(),
        send_photo=AsyncMock(),
        get_chat=AsyncMock(side_effect=Exception("mock unavailable")),
    )
    return SimpleNamespace(
        bot=bot,
        args=[],
        bot_data={
            "settings": cfg,
            "dataset_manager": dm,
            "admin_manager": am,
            "collection_manager": cm,
            "currency_manager": cur,
            "auction_manager": auc,
            "clubhouse_manager": ch,
            "callback_dedup": CallbackDeduplicator(),
        },
    )


@pytest.mark.asyncio
async def test_weekly_auction_sun_to_sat_limits_escrow_and_contracted(tmp_path: Path) -> None:
    # Verify Sunday -> Saturday IST schedule window
    sat_now = datetime(2027, 1, 2, 18, 0, tzinfo=IST)  # Saturday
    wk_key, starts_at, ends_at = current_auction_week(sat_now)
    assert starts_at.weekday() == 6  # Sunday
    assert (ends_at - starts_at) == timedelta(days=7)
    assert wk_key == starts_at.date()

    ctx = _build_ctx(tmp_path)
    dm: DatasetManager = ctx.bot_data["dataset_manager"]
    cur: CurrencyManager = ctx.bot_data["currency_manager"]
    auc: AuctionManager = ctx.bot_data["auction_manager"]
    cm: CollectionManager = ctx.bot_data["collection_manager"]

    for i in range(8):
        await dm.add_player(("odi", "t20", "ipl", "test")[i % 4], _player(f"Star {i}", bat3=85 + i))

    # Owner gives a contract pack directly to a player (NOT modifying weekly Auction Room);
    # non-owner and promoted admins are BOTH rejected!
    owner = SimpleNamespace(id=7074080974, username="owner", full_name="Owner")
    non_owner = SimpleNamespace(id=222, username="user2", full_name="User2", first_name="User2", is_bot=False)
    promoted = SimpleNamespace(id=333, username="mod", full_name="Mod", is_bot=False)
    await ctx.bot_data["admin_manager"].promote(promoted.id, username="mod", full_name="Mod", promoted_by=owner.id)

    for caller in (non_owner, promoted):
        ctx.args = ["me", "Owner", "Pack"]
        deny_msg = SimpleNamespace(reply_text=AsyncMock(), reply_to_message=None)
        await addcontract_command(SimpleNamespace(effective_user=caller, effective_message=deny_msg), ctx)
        assert "Unauthorized" in deny_msg.reply_text.call_args.args[0]

    # Owner replies to non_owner with /addcontract Star Bonus Pack -> grants sealed contract directly!
    ctx.args = ["Star", "Bonus", "Pack"]
    ok_msg = SimpleNamespace(
        reply_text=AsyncMock(),
        reply_to_message=SimpleNamespace(from_user=non_owner),
        entities=(),
    )
    await addcontract_command(SimpleNamespace(effective_user=owner, effective_message=ok_msg), ctx)
    assert "Star Bonus Pack" in ok_msg.reply_text.call_args.args[0]
    direct_contracts = await auc.get_user_contracts(non_owner.id)
    assert len(direct_contracts) == 1 and not direct_contracts[0].unpacked

    # Meanwhile Live Auction Room still keeps its 10 weekly Sunday-Saturday contracts separate!
    _, _, _, contracts = await auc.get_weekly_contracts(now=sat_now)
    assert len(contracts) == WEEKLY_CONTRACT_COUNT == 10
    assert all(c.is_auto for c in contracts)

    # Multiplayer bidding with 1,000 - 10,000 💮 bounds and max 4 contracts per user
    u1, u2 = 1001, 1002
    await cur.add_cash(u1, 20000, username="u1")
    await cur.add_cash(u2, 20000, username="u2")

    # Below 1k or above 10k rejected
    low = await auc.place_bid(contracts[0].contract_id, u1, 900, bidder_name="u1", currency_manager=cur, now=sat_now)
    assert not low.success and str(MIN_BID_AMOUNT // 1000) in low.error.replace(",", "")
    high = await auc.place_bid(contracts[0].contract_id, u1, 12000, bidder_name="u1", currency_manager=cur, now=sat_now)
    assert not high.success and "10,000" in high.error

    # u1 bids on contracts 0, 1, 2, 3 (4 contracts total) -> 5th contract rejected!
    for i in range(MAX_USER_CONTRACTS_PER_WEEK):
        res = await auc.place_bid(
            contracts[i].contract_id, u1, 1000, bidder_name="u1", currency_manager=cur, now=sat_now
        )
        assert res.success
    assert await cur.get_balance(u1) == 16000  # 4 * 1,000 held in escrow

    fifth = await auc.place_bid(
        contracts[4].contract_id, u1, 1000, bidder_name="u1", currency_manager=cur, now=sat_now
    )
    assert not fifth.success and "up to 4 contracts" in fifth.error

    # u2 outbids u1 on contract 0 -> u1 MUST be refunded 1,000 💮 immediately!
    outbid = await auc.place_bid(
        contracts[0].contract_id, u2, 2500, bidder_name="u2", currency_manager=cur, now=sat_now
    )
    assert outbid.success
    assert await cur.get_balance(u1) == 17000
    assert await cur.get_balance(u2) == 17500

    # Settle after Saturday ends (next Sunday 00:01 AM IST) -> u2 wins contract 0!
    after_end = ends_at + timedelta(minutes=1)
    awarded = await auc.settle_ended_auctions(now=after_end)
    assert any(uc.user_id == u2 and uc.contract_id == contracts[0].contract_id for uc in awarded)

    # /contracted unpacks won contract into 4 random player cards!
    u2_obj = SimpleNamespace(id=u2, username="u2", first_name="U2")
    ctr_msg = SimpleNamespace(reply_text=AsyncMock())
    await contracted_command(SimpleNamespace(effective_user=u2_obj, effective_message=ctr_msg), ctx)
    markup = ctr_msg.reply_text.call_args.kwargs["reply_markup"]
    cb = markup.inline_keyboard[0][0].callback_data

    unpack_q = SimpleNamespace(
        id="ctr-1",
        data=cb,
        from_user=u2_obj,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await contracted_callback(SimpleNamespace(callback_query=unpack_q), ctx)
    assert f"Signed {PLAYERS_PER_CONTRACT} Players" in unpack_q.edit_message_text.call_args.args[0]
    u2_cards = await cm.get_user_cards(u2)
    assert sum(int(c["count"]) for c in u2_cards) == 4


@pytest.mark.asyncio
async def test_clubhouse_cricket_11_plus_1_impact_plus_4_subs(tmp_path: Path) -> None:
    ctx = _build_ctx(tmp_path)
    cm: CollectionManager = ctx.bot_data["collection_manager"]
    ch: ClubhouseManager = ctx.bot_data["clubhouse_manager"]

    user = SimpleNamespace(id=777, username="captain")
    for i in range(17):
        await cm.grant_card(user.id, f"Cricketer {i}", ("odi", "test", "t20", "ipl")[i % 4])
    owned = await cm.get_user_cards(user.id)

    # Unowned card rejected
    with pytest.raises(ClubhouseError):
        await ch.assign_card(user.id, slot_type="xi", player_name="Ghost Player", fmt="odi", owned_cards=owned)

    # Same player across different formats (e.g. Virat Kohli ODI + Virat Kohli T20/TEST/IPL) -> ONLY ONE allowed!
    await cm.grant_card(user.id, "Virat Kohli", "odi")
    await cm.grant_card(user.id, "Virat Kohli", "t20")
    await cm.grant_card(user.id, "Virat Kohli", "test")
    await cm.grant_card(user.id, "Virat Kohli", "ipl")
    owned_with_vk = await cm.get_user_cards(user.id)

    await ch.assign_card(user.id, slot_type="xi", player_name="Virat Kohli", fmt="odi", owned_cards=owned_with_vk)
    for blocked_fmt in ("t20", "test", "ipl"):
        with pytest.raises(ClubhouseError, match="Only one format per player"):
            await ch.assign_card(
                user.id, slot_type="xi", player_name="Virat Kohli", fmt=blocked_fmt, owned_cards=owned_with_vk
            )
    # Moving the SAME format (ODI) from XI -> Sub succeeds cleanly
    await ch.assign_card(user.id, slot_type="sub", player_name="Virat Kohli", fmt="odi", owned_cards=owned_with_vk)
    # Removing ODI unlocks adding T20
    await ch.remove_card(user.id, player_name="Virat Kohli", fmt="odi")
    await ch.assign_card(user.id, slot_type="xi", player_name="Virat Kohli", fmt="t20", owned_cards=owned_with_vk)
    await ch.clear_squad(user.id)

    # Fill 11 XI + 1 Impact + 4 Subs = 16 max; 12th XI and 5th Sub rejected cleanly
    for i in range(MAX_STARTING_XI):
        await ch.assign_card(
            user.id, slot_type="xi", player_name=owned[i]["name"], fmt=owned[i]["format"], owned_cards=owned
        )
    with pytest.raises(ClubhouseError):
        await ch.assign_card(
            user.id, slot_type="xi", player_name=owned[11]["name"], fmt=owned[11]["format"], owned_cards=owned
        )

    await ch.assign_card(
        user.id, slot_type="impact", player_name=owned[11]["name"], fmt=owned[11]["format"], owned_cards=owned
    )
    for j in range(12, 12 + MAX_SUBSTITUTES):
        await ch.assign_card(
            user.id, slot_type="sub", player_name=owned[j]["name"], fmt=owned[j]["format"], owned_cards=owned
        )
    with pytest.raises(ClubhouseError):
        await ch.assign_card(
            user.id, slot_type="sub", player_name=owned[16]["name"], fmt=owned[16]["format"], owned_cards=owned
        )

    squad = await ch.get_squad(user.id)
    assert len(squad.starting_xi) == 11
    assert squad.impact_player is not None
    assert len(squad.substitutes) == 4
    assert squad.total_selected() == 16

    # /clubhouse shows Cricket button and navigates cleanly
    home_msg = SimpleNamespace(reply_text=AsyncMock())
    await clubhouse_command(
        SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=777, type="private"), effective_message=home_msg),
        ctx,
    )
    view_cb = home_msg.reply_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    q_view = SimpleNamespace(
        id="ch-v1",
        data=view_cb,
        from_user=user,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await clubhouse_callback(SimpleNamespace(callback_query=q_view), ctx)
    assert "Starting XI (11/11)" in q_view.edit_message_text.call_args.args[0]


@pytest.mark.asyncio
async def test_webapp_market_reroll_auction_and_clubhouse_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import api.index as api_mod

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN")
    monkeypatch.setenv("OWNER_ID", "7074080974")
    monkeypatch.setenv("DATASETS_DIR", str(tmp_path))
    monkeypatch.setenv("USER_CARDS_FILE", str(tmp_path / "user_cards.json"))
    monkeypatch.setenv("USER_BALANCES_FILE", str(tmp_path / "user_balances.json"))
    monkeypatch.setenv("MARKET_FILE", str(tmp_path / "daily_market.json"))
    monkeypatch.setenv("AUCTIONS_FILE", str(tmp_path / "auctions.json"))
    monkeypatch.setenv("USER_CLUBHOUSE_FILE", str(tmp_path / "user_clubhouse.json"))
    monkeypatch.setenv("USER_PROFILES_FILE", str(tmp_path / "user_profiles.json"))
    monkeypatch.setenv("ADMINS_FILE", str(tmp_path / "admins.json"))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("VERCEL", "")
    monkeypatch.setenv("RENDER", "")
    api_mod._db_instance = None

    dm = DatasetManager(datasets_dir=tmp_path)
    dm.ensure_datasets_exist()
    for i in range(10):
        await dm.add_player(("odi", "t20", "ipl", "test")[i % 4], _player(f"WebStar {i}", bat3=82 + i))

    cur = CurrencyManager(balances_file=tmp_path / "user_balances.json")
    cur.ensure_initialized()
    await cur.add_cash(101, 10000, username="webuser")

    # 0. Verify embedded Web App JavaScript has ZERO syntax errors!
    import re
    import shutil
    import subprocess

    script_match = re.search(r"<script>(.*)</script>", api_mod._WEBAPP_HTML, re.S)
    assert script_match is not None
    assert "btn-xi" in api_mod._WEBAPP_HTML and "btn-impact" in api_mod._WEBAPP_HTML and "btn-sub" in api_mod._WEBAPP_HTML
    if shutil.which("node"):
        js_file = tmp_path / "webapp_syntax.js"
        js_file.write_text(script_match.group(1), encoding="utf-8")
        check = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
        assert check.returncode == 0, f"WebApp JS syntax error: {check.stderr}"

    init_data = _sign_init_data("123456:TESTTOKEN", 101, "webuser")
    transport = httpx.ASGITransport(app=api_mod.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Web Market load + buy + reroll unbought for 1,000 💮
        mkt_resp = await client.post("/api/webapp/market", json={"init_data": init_data})
        assert mkt_resp.status_code == 200
        mkt_data = mkt_resp.json()
        assert len(mkt_data["slots"]) == 5
        slot0 = mkt_data["slots"][0]
        assert 800 <= slot0["price"] <= 1500

        buy_resp = await client.post(
            "/api/webapp/market/buy",
            json={"init_data": init_data, "market_date": mkt_data["date"], "slot_index": 0},
        )
        assert buy_resp.status_code == 200
        bal_after_buy = buy_resp.json()["balance"]
        assert bal_after_buy == 10000 - slot0["price"]

        reroll_resp = await client.post("/api/webapp/market/reroll", json={"init_data": init_data})
        assert reroll_resp.status_code == 200
        rerolled = reroll_resp.json()
        assert rerolled["balance"] == bal_after_buy - MARKET_REROLL_COST
        assert rerolled["slots"][0]["name"] == slot0["name"] and rerolled["slots"][0]["purchased"] is True
        assert rerolled["slots"][1]["name"] != mkt_data["slots"][1]["name"]

        # 2. Pure Web Live Auction Room load & bid
        auc_resp = await client.post("/api/webapp/auction", json={"init_data": init_data})
        assert auc_resp.status_code == 200
        contracts = auc_resp.json()["contracts"]
        assert len(contracts) == 10
        bid_resp = await client.post(
            "/api/webapp/auction/bid",
            json={"init_data": init_data, "contract_id": contracts[0]["contract_id"], "amount": 1500},
        )
        assert bid_resp.status_code == 200
        assert bid_resp.json()["contract"]["current_bid"] == 1500

        # 3. Clubhouse Web endpoint assigns bought card to XI cleanly
        assign_resp = await client.post(
            "/api/webapp/clubhouse/assign",
            json={
                "init_data": init_data,
                "slot_type": "xi",
                "player_name": slot0["name"],
                "format": slot0["format"],
            },
        )
        assert assign_resp.status_code == 200
        assert len(assign_resp.json()["squad"]["starting_xi"]) == 1
        assert "league_errors" in assign_resp.json()

        # Verify permanent lock & space-insensitive uniqueness on Clubhouse Name
        p1_resp = await client.post(
            "/api/webapp/clubhouse/profile",
            json={"init_data": init_data, "clubhouse_name": "Web Strikers"},
        )
        assert p1_resp.status_code == 200
        lock_resp = await client.post(
            "/api/webapp/clubhouse/profile",
            json={"init_data": init_data, "clubhouse_name": "Changed Name"},
        )
        assert lock_resp.status_code == 400 and "cannot be changed" in lock_resp.json()["detail"]

        init_data_2 = _sign_init_data("123456:TESTTOKEN", 202, "webuser2")
        dup_resp = await client.post(
            "/api/webapp/clubhouse/profile",
            json={"init_data": init_data_2, "clubhouse_name": "WebStrikers"},
        )
        assert dup_resp.status_code == 400 and "already owned" in dup_resp.json()["detail"]
