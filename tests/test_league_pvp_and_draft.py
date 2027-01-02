"""Tests for Clubhouse onboarding, 8-team League, 1v1 PvP, and Blind Draft modes."""

from __future__ import annotations

import random
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from telegram.error import Forbidden

from config import Settings
from handlers import CallbackDeduplicator
from handlers.draft import draft_callback, draftduel_challenge_callback, draftduel_command
from handlers.admin import PUBLIC_BOT_COMMANDS
from handlers.league import league_callback, league_command, tord_callback
from handlers.pvp import pord_callback, pvp_callback, vs_command
from handlers.start import (
    ONBOARD_CLUBHOUSE_NAME,
    onboard_clubhouse_name_handler,
    setclub_command,
    start_command,
)
from services.admin_manager import AdminManager
from services.clubhouse_manager import ClubhouseError, ClubhouseManager
from services.collection_manager import CollectionManager
from services.cricket_engine import (
    compare_draft_duels,
    detect_team_chemistry,
    draft_slots_to_team_spec,
    evaluate_draft_duel_team,
    pick_random_match_ground,
    resolve_delivery_outcome,
    simulate_t20_match,
)
from services.currency_manager import CurrencyManager
from services.dataset_manager import DatasetManager
from services.league_manager import LeagueManager
from services.pvp_draft_manager import DRAFT_SLOT_ORDER, DraftManager, PvPManager


def _make_card(
    name: str,
    *,
    bat_top: int = 80,
    bat_tail: int = 25,
    pace: int = 0,
    spin: int = 0,
    wk: int = 0,
    fielding: int = 80,
    home_ground: str = "MCG",
) -> dict:
    return {
        "name": name,
        "image": "",
        "home_ground": home_ground,
        "batting_positions": {
            "1": bat_top,
            "2": bat_top,
            "3": bat_top,
            "4": max(15, bat_top - 5),
            "5": max(15, bat_top - 10),
            "6": max(15, bat_top - 15),
            "7": bat_tail,
            "8": bat_tail,
        },
        "bowling": {
            "arm": "right-arm",
            "styles": {
                "fast": pace,
                "fast-medium": 0,
                "medium": 0,
                "medium-fast": 0,
                "off-spin": spin,
                "leg-spin": 0,
                "left-arm orthodox": 0,
                "chinaman": 0,
            },
        },
        "wicketkeeping": wk,
        "fielding": fielding,
    }


def _build_env(tmp_path: Path) -> SimpleNamespace:
    datasets_dir = tmp_path / "datasets"
    datasets_dir.mkdir(parents=True, exist_ok=True)
    cfg = Settings(
        telegram_bot_token="123456:TESTTOKEN",
        owner_id=7074080974,
        admins_file=tmp_path / "admins.json",
        user_cards_file=tmp_path / "user_cards.json",
        user_balances_file=tmp_path / "user_balances.json",
        market_file=tmp_path / "daily_market.json",
        auctions_file=tmp_path / "auctions.json",
        user_clubhouse_file=tmp_path / "user_clubhouse.json",
        user_profiles_file=tmp_path / "user_profiles.json",
        leagues_file=tmp_path / "league_lobbies.json",
        pvp_matches_file=tmp_path / "pvp_matches.json",
        draft_sessions_file=tmp_path / "draft_sessions.json",
        datasets_dir=datasets_dir,
        webapp_url="",
        database_url="",
    )
    dm = DatasetManager(datasets_dir=cfg.datasets_dir)
    dm.ensure_datasets_exist()
    am = AdminManager(owner_id=cfg.owner_id, admins_file=cfg.admins_file)
    am.ensure_initialized()
    col = CollectionManager(cards_file=cfg.user_cards_file)
    col.ensure_initialized()
    cur = CurrencyManager(balances_file=cfg.user_balances_file)
    cur.ensure_initialized()
    ch = ClubhouseManager(
        clubhouse_file=cfg.user_clubhouse_file,
        profiles_file=cfg.user_profiles_file,
    )
    ch.ensure_initialized()
    lm = LeagueManager(leagues_file=cfg.leagues_file)
    lm.ensure_initialized()
    pvp = PvPManager(pvp_file=cfg.pvp_matches_file)
    pvp.ensure_initialized()
    draft = DraftManager(drafts_file=cfg.draft_sessions_file)
    draft.ensure_initialized()

    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=9001)),
        edit_message_text=AsyncMock(),
        get_chat=AsyncMock(side_effect=Exception("mock offline")),
        get_chat_member=AsyncMock(),
    )
    return SimpleNamespace(
        bot=bot,
        args=[],
        job_queue=None,
        bot_data={
            "settings": cfg,
            "dataset_manager": dm,
            "admin_manager": am,
            "collection_manager": col,
            "currency_manager": cur,
            "clubhouse_manager": ch,
            "league_manager": lm,
            "pvp_manager": pvp,
            "draft_manager": draft,
            "callback_dedup": CallbackDeduplicator(),
        },
    )


async def _seed_standard_roster(ctx: SimpleNamespace) -> list[tuple[str, str]]:
    """Seed 16 varied players (WK, Batters, Pace, Spin) across formats."""
    dm: DatasetManager = ctx.bot_data["dataset_manager"]
    specs = [
        ("Opener Alpha", "t20", 90, 20, 0, 0, 0),
        ("Opener Beta", "t20", 88, 20, 0, 0, 0),
        ("Anchor Gamma", "odi", 86, 25, 0, 0, 0),
        ("Keeper Delta", "t20", 82, 30, 0, 0, 88),
        ("AllRound Pace1", "ipl", 84, 65, 85, 0, 0),
        ("AllRound Spin1", "t20", 82, 60, 0, 84, 0),
        ("Finisher Zeta", "ipl", 76, 65, 45, 0, 0),
        ("Pace Spearhead1", "odi", 35, 35, 92, 0, 0),
        ("Pace Spearhead2", "test", 30, 30, 90, 0, 0),
        ("Spin Wizard1", "ipl", 28, 28, 0, 89, 0),
        ("Spin Wizard2", "t20", 25, 25, 0, 86, 0),
        ("Impact Crusher", "t20", 92, 85, 82, 0, 0),
        ("Reserve One", "odi", 72, 40, 50, 0, 0),
        ("Reserve Two", "test", 70, 40, 0, 50, 0),
        ("Reserve Three", "ipl", 68, 40, 60, 0, 0),
        ("Reserve Four", "t20", 65, 40, 0, 60, 0),
    ]
    cards = []
    for name, fmt, btop, btail, pace, spin, wk in specs:
        await dm.add_player(
            fmt,
            _make_card(name, bat_top=btop, bat_tail=btail, pace=pace, spin=spin, wk=wk),
        )
        cards.append((name, fmt))
    return cards


async def _give_valid_league_clubhouse(
    ctx: SimpleNamespace, user_id: int, username: str, club_name: str, cards: list[tuple[str, str]]
) -> None:
    col: CollectionManager = ctx.bot_data["collection_manager"]
    ch: ClubhouseManager = ctx.bot_data["clubhouse_manager"]
    for name, fmt in cards:
        await col.grant_card(user_id, name, fmt, username=username)
    owned = await col.get_user_cards(user_id)
    await ch.set_clubhouse_name(user_id, club_name, username=username)
    for name, fmt in cards[:11]:
        await ch.assign_card(user_id, slot_type="xi", player_name=name, fmt=fmt, owned_cards=owned)
    await ch.assign_card(user_id, slot_type="impact", player_name=cards[11][0], fmt=cards[11][1], owned_cards=owned)
    for name, fmt in cards[12:16]:
        await ch.assign_card(user_id, slot_type="sub", player_name=name, fmt=fmt, owned_cards=owned)


@pytest.mark.asyncio
async def test_onboarding_profanity_uniqueness_and_squad_validation(tmp_path: Path) -> None:
    ctx = _build_env(tmp_path)
    ch: ClubhouseManager = ctx.bot_data["clubhouse_manager"]
    dm: DatasetManager = ctx.bot_data["dataset_manager"]
    col: CollectionManager = ctx.bot_data["collection_manager"]

    u1 = SimpleNamespace(id=101, username="alex", full_name="Alex")
    msg1 = SimpleNamespace(reply_text=AsyncMock())
    state = await start_command(
        SimpleNamespace(effective_user=u1, effective_chat=SimpleNamespace(id=101, type="private"), effective_message=msg1),
        ctx,
    )
    assert state == ONBOARD_CLUBHOUSE_NAME
    assert "Clubhouse Name" in msg1.reply_text.call_args.args[0]

    # Reject short, symbol-containing, and profane names
    for bad in ("ab", "Bad!Club#", "Fuck Strikers"):
        bad_msg = SimpleNamespace(text=bad, reply_text=AsyncMock())
        st = await onboard_clubhouse_name_handler(
            SimpleNamespace(effective_user=u1, effective_message=bad_msg), ctx
        )
        assert st == ONBOARD_CLUBHOUSE_NAME
        assert "❌" in bad_msg.reply_text.call_args.args[0]

    ok_msg = SimpleNamespace(text="Royal Strikers", reply_text=AsyncMock())
    st_done = await onboard_clubhouse_name_handler(
        SimpleNamespace(effective_user=u1, effective_message=ok_msg), ctx
    )
    assert st_done != ONBOARD_CLUBHOUSE_NAME
    assert "Royal Strikers" in ok_msg.reply_text.call_args.args[0]

    # Once set, the SAME user CANNOT rename/change their Clubhouse Name!
    rename_msg = SimpleNamespace(reply_text=AsyncMock())
    ctx.args = ["Other", "Kings"]
    await setclub_command(SimpleNamespace(effective_user=u1, effective_message=rename_msg), ctx)
    assert "cannot be changed" in rename_msg.reply_text.call_args.args[0]

    # Another user cannot steal "RoyalStrikers" even WITHOUT spaces -> must say "already owned"
    u2 = SimpleNamespace(id=102, username="bob", full_name="Bob")
    dup_msg = SimpleNamespace(reply_text=AsyncMock())
    ctx.args = ["RoyalStrikers"]
    await setclub_command(SimpleNamespace(effective_user=u2, effective_message=dup_msg), ctx)
    assert "already owned" in dup_msg.reply_text.call_args.args[0]

    # Verify match random ground selection reads from players' home_ground fields
    from services.cricket_engine import build_team_spec_from_squad
    g_team_a = build_team_spec_from_squad(
        team_id="ta", team_name="A", owner_id=1, username="a",
        xi_records=[_make_card("P1", home_ground="Adelaide Oval")], impact_record=None,
    )
    g_team_b = build_team_spec_from_squad(
        team_id="tb", team_name="B", owner_id=2, username="b",
        xi_records=[_make_card("P2", home_ground="SCG")], impact_record=None,
    )
    picked_g = pick_random_match_ground(g_team_a, g_team_b, rng=random.Random(1))
    assert picked_g in {"Adelaide Oval", "SCG"}

    for i in range(12):
        n = f"Bat Only {i}"
        await dm.add_player("t20", _make_card(n, bat_top=80, pace=0, spin=0, wk=0))
        await col.grant_card(u1.id, n, "t20")
    owned = await col.get_user_cards(u1.id)
    for i in range(11):
        await ch.assign_card(u1.id, slot_type="xi", player_name=f"Bat Only {i}", fmt="t20", owned_cards=owned)
    await ch.assign_card(u1.id, slot_type="impact", player_name="Bat Only 11", fmt="t20", owned_cards=owned)
    val_bad = await ch.validate_league_squad(u1.id, dataset_manager=dm)
    assert not val_bad["valid"]
    assert any("Wicketkeeper" in e for e in val_bad["errors"])
    assert any("bowlers" in e.casefold() or "bowling" in e.casefold() for e in val_bad["errors"])
    # Privacy check: never expose numbers 60 or 40 in validation error strings
    assert not any("60" in e or "40" in e for e in val_bad["errors"])


@pytest.mark.asyncio
async def test_cricket_engine_impact_sub_chemistry_and_draft_penalties(tmp_path: Path) -> None:
    ctx = _build_env(tmp_path)
    cards = await _seed_standard_roster(ctx)
    dm: DatasetManager = ctx.bot_data["dataset_manager"]
    all_by_fmt = await dm.read_all_formats()
    lookup = {}
    for fmt, lst in all_by_fmt.items():
        for rec in lst:
            lookup[(rec["name"].casefold(), fmt)] = {**rec, "format": fmt}

    xi_records = [lookup[(n.casefold(), f)] for n, f in cards[:11]]
    chem = detect_team_chemistry(xi_records)
    assert any("Opening Tandem" in p for p in chem["perks"])

    # Draft 7 batting + 2 Pace + 2 Spin slots test:
    # Cards list: Opener Alpha is pure Batter, Spin Wizard1 is non-pace Bowler, Pace Spearhead1 is non-spin Bowler.
    slots = {
        "1": {"name": cards[0][0], "format": cards[0][1]},       # Opener Alpha (Batter)
        "2": {"name": cards[1][0], "format": cards[1][1]},       # Opener Beta (Batter)
        "3": {"name": cards[2][0], "format": cards[2][1]},       # Anchor Gamma (Batter)
        "4": {"name": cards[4][0], "format": cards[4][1]},       # AllRound Pace1 (All-rounder)
        "5": {"name": cards[5][0], "format": cards[5][1]},       # AllRound Spin1 (All-rounder)
        "6": {"name": cards[6][0], "format": cards[6][1]},       # Finisher Zeta (Batter / minor bowl 45)
        "7": {"name": cards[12][0], "format": cards[12][1]},     # Reserve One (All-rounder)
        "PACE1": {"name": cards[9][0], "format": cards[9][1]},   # Spin Wizard1 in PACE1 -> penalized to 10!
        "PACE2": {"name": cards[0][0], "format": cards[0][1]},   # Pure Batter mis-slotted in PACE2 -> blocked from bowling in DraftDuel!
        "SPIN1": {"name": cards[7][0], "format": cards[7][1]},   # Pace Spearhead1 in SPIN1 -> penalized to 10!
        "SPIN2": {"name": cards[10][0], "format": cards[10][1]}, # Spin Wizard2
    }
    team = draft_slots_to_team_spec(
        team_id="u_test",
        team_name="Penalty XI",
        owner_id=99,
        username="tester",
        slots=slots,
        dataset_lookup=lookup,
        stadium_key="perth",
    )
    pace_placed = next(r for r in team.batting_order if r.get("_draft_slot") == "PACE1")
    spin_placed = next(r for r in team.batting_order if r.get("_draft_slot") == "SPIN1")
    assert pace_placed["_bowl_override_rating"] == 10.0
    assert spin_placed["_bowl_override_rating"] == 10.0
    assert len(team.batting_order) == 11
    # Ensure tail 8..11 got 0.85x discounted slot-8 override
    assert "_slot_bat_override" in team.batting_order[7]

    # Verify Draft Duel eligible_bowlers ONLY picks Bowlers/All-Rounders at ANY slot (excluding pure batters!)
    pvp_mgr: PvPManager = ctx.bot_data["pvp_manager"]
    dm_match = await pvp_mgr.create_challenge(
        chat_id=-1, p1_id=1, p2_id=2, p1_username="a", p2_username="b",
        team_p1=team, team_p2=team, is_draft_duel=True, auto_accept_to_toss=True,
    )
    dm_match.bowling_id = 1
    eligible_names = {rec["name"] for _, rec in dm_match.eligible_bowlers()}
    assert "Opener Alpha" not in eligible_names  # Pure Batter in PACE2 excluded!
    assert "AllRound Pace1" in eligible_names    # All-rounder at slot 4 IS allowed!
    assert "Spin Wizard2" in eligible_names      # Bowler at SPIN2 IS allowed!

    # Compare proper Draft Duel placements vs penalized placements strictly by points
    proper_slots = {
        "1": {"name": cards[0][0], "format": cards[0][1]},
        "2": {"name": cards[1][0], "format": cards[1][1]},
        "3": {"name": cards[2][0], "format": cards[2][1]},
        "4": {"name": cards[3][0], "format": cards[3][1]},  # Keeper Delta gives WK bonus too!
        "5": {"name": cards[4][0], "format": cards[4][1]},
        "6": {"name": cards[5][0], "format": cards[5][1]},
        "7": {"name": cards[12][0], "format": cards[12][1]},
        "PACE1": {"name": cards[7][0], "format": cards[7][1]},
        "PACE2": {"name": cards[8][0], "format": cards[8][1]},
        "SPIN1": {"name": cards[9][0], "format": cards[9][1]},
        "SPIN2": {"name": cards[10][0], "format": cards[10][1]},
    }
    eval_pen = evaluate_draft_duel_team(
        team_id="u1", team_name="Penalized XI", owner_id=1, username="u1",
        slots=slots, dataset_lookup=lookup,
    )
    eval_prop = evaluate_draft_duel_team(
        team_id="u2", team_name="Proper XI", owner_id=2, username="u2",
        slots=proper_slots, dataset_lookup=lookup,
    )
    dd_cmp = compare_draft_duels(eval_pen, eval_prop)
    assert dd_cmp["winner_name"] == "Proper XI"
    assert eval_prop["pace_points"] > eval_pen["pace_points"]
    assert eval_prop["spin_points"] > eval_pen["spin_points"]
    assert eval_prop["total_points"] > eval_pen["total_points"]

    # Single ball privacy check: commentary must never contain numeric stat ratings
    out = resolve_delivery_outcome(
        batter=xi_records[0],
        bat_slot_1_based=1,
        bowler=xi_records[7],
        chosen_style="fast",
        shot="attack",
        length="good",
        stadium_key="wankhede",
        rng=random.Random(42),
    )
    assert "90" not in out["commentary"] and "92" not in out["commentary"]

    # Simulate weak collapsing top-order with strong batting Impact Crusher -> verifies Tactical Sub trigger!
    weak_top = [_make_card(f"Collapse {i}", bat_top=12, bat_tail=12, pace=85 if i > 5 else 0, wk=80 if i == 10 else 0) for i in range(11)]
    imp = _make_card("Rescue Hero", bat_top=98, bat_tail=95, pace=92)
    from services.cricket_engine import build_team_spec_from_squad
    t_collapse = build_team_spec_from_squad(
        team_id="c1", team_name="Collapse Club", owner_id=1, username="u1",
        xi_records=weak_top, impact_record=imp, stadium_key="lords",
    )
    t_opp = build_team_spec_from_squad(
        team_id="c2", team_name="Steadfast XI", owner_id=2, username="u2",
        xi_records=xi_records, impact_record=lookup[(cards[11][0].casefold(), cards[11][1])], stadium_key="wankhede",
    )
    mres = simulate_t20_match(t_collapse, t_opp, overs=20, seed=7)
    assert any("🔄 Tactical Sub:" in s for s in mres["tactical_subs"])


@pytest.mark.asyncio
async def test_8_team_league_rules_min_5_humans_one_per_user_and_200_prize(tmp_path: Path) -> None:
    ctx = _build_env(tmp_path)
    cards = await _seed_standard_roster(ctx)
    cur: CurrencyManager = ctx.bot_data["currency_manager"]

    # Prepare 5 human managers with full valid Clubhouses
    humans = []
    for idx in range(1, 6):
        uid = 2000 + idx
        u = SimpleNamespace(id=uid, username=f"mgr{idx}", full_name=f"Mgr {idx}")
        await _give_valid_league_clubhouse(ctx, uid, f"mgr{idx}", f"Franchise {idx}", cards)
        humans.append(u)

    group_chat = SimpleNamespace(id=-100555, type="supergroup")
    start_msg = SimpleNamespace(reply_text=AsyncMock())
    await league_command(
        SimpleNamespace(effective_user=humans[0], effective_chat=group_chat, effective_message=start_msg),
        ctx,
    )
    lobby_text = start_msg.reply_text.call_args.args[0]
    assert "8-TEAM CLUBHOUSE CHAMPIONSHIP | Prize: 200 Counters" in lobby_text
    assert "Franchise 1" in lobby_text
    markup = start_msg.reply_text.call_args.kwargs["reply_markup"]
    join_cb = markup.inline_keyboard[0][0].callback_data
    force_cb = markup.inline_keyboard[1][0].callback_data

    # mgr1 cannot create a second league while active in one (even in another chat)
    other_chat = SimpleNamespace(id=-100999, type="supergroup")
    dup_start_msg = SimpleNamespace(reply_text=AsyncMock())
    await league_command(
        SimpleNamespace(effective_user=humans[0], effective_chat=other_chat, effective_message=dup_start_msg),
        ctx,
    )
    assert "Only 1 tournament" in dup_start_msg.reply_text.call_args.args[0]

    # Join 3 more humans (total 4/8)
    for h in humans[1:4]:
        q_join = SimpleNamespace(id=f"j-{h.id}", data=join_cb, from_user=h, answer=AsyncMock(), edit_message_text=AsyncMock())
        await league_callback(SimpleNamespace(callback_query=q_join), ctx)
        assert "Joined" in q_join.answer.call_args.args[0]

    # Non-admin Force Start rejected
    ctx.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))
    q_nonadm = SimpleNamespace(id="f-non", data=force_cb, from_user=humans[1], answer=AsyncMock(), edit_message_text=AsyncMock())
    await league_callback(SimpleNamespace(callback_query=q_nonadm), ctx)
    assert "Group Chat Admins" in q_nonadm.answer.call_args.args[0]

    # Admin Force Start with only 4 humans (<=4) MUST be rejected!
    ctx.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="administrator"))
    q_4 = SimpleNamespace(id="f-4", data=force_cb, from_user=humans[0], answer=AsyncMock(), edit_message_text=AsyncMock())
    await league_callback(SimpleNamespace(callback_query=q_4), ctx)
    assert "more than 4" in q_4.answer.call_args.args[0] or "at least 5" in q_4.answer.call_args.args[0]

    # 5th human joins -> now 5/8 (>4) -> Force Start sends DM lineup prep to all 5 humans!
    q_j5 = SimpleNamespace(id="j-5", data=join_cb, from_user=humans[4], answer=AsyncMock(), edit_message_text=AsyncMock())
    await league_callback(SimpleNamespace(callback_query=q_j5), ctx)

    q_go = SimpleNamespace(id="f-go", data=force_cb, from_user=humans[0], answer=AsyncMock(), edit_message_text=AsyncMock())
    await league_callback(SimpleNamespace(callback_query=q_go), ctx)

    # Verify DMs were sent to all 5 human managers to edit batting order / subs / confirm
    assert ctx.bot.send_message.call_count == 5
    dm_calls = list(ctx.bot.send_message.call_args_list)
    lid = force_cb.split(":")[1]

    # First human reorders slot #2 -> #1 via DM button!
    ch_mgr: ClubhouseManager = ctx.bot_data["clubhouse_manager"]
    before_xi = (await ch_mgr.get_squad(humans[0].id)).starting_xi
    q_mv = SimpleNamespace(
        id="tord-mv", data=f"tord:{lid}:mv:1:up", from_user=humans[0],
        answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    await tord_callback(SimpleNamespace(callback_query=q_mv), ctx)
    after_xi = (await ch_mgr.get_squad(humans[0].id)).starting_xi
    assert after_xi[0]["name"] == before_xi[1]["name"]

    # First human swaps an owned bench card (owned idx 12) directly into full XI slot #1 via DM!
    col_mgr: CollectionManager = ctx.bot_data["collection_manager"]
    owned_h0 = await col_mgr.get_user_cards(humans[0].id)
    target_sub_idx = next(i for i, c in enumerate(owned_h0) if c["name"] == cards[12][0])
    target_page = target_sub_idx // 6
    q_add_full = SimpleNamespace(
        id="tord-add-full", data=f"tord:{lid}:add:xi:{target_sub_idx}:{target_page}", from_user=humans[0],
        answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    await tord_callback(SimpleNamespace(callback_query=q_add_full), ctx)
    swap_markup = q_add_full.edit_message_text.call_args.kwargs["reply_markup"]
    assert f"tord:{lid}:swxi:{target_sub_idx}:1" in [b.callback_data for r in swap_markup.inline_keyboard for b in r]
    q_sw = SimpleNamespace(
        id="tord-swxi", data=f"tord:{lid}:swxi:{target_sub_idx}:1", from_user=humans[0],
        answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    await tord_callback(SimpleNamespace(callback_query=q_sw), ctx)
    swapped_xi = (await ch_mgr.get_squad(humans[0].id)).starting_xi
    assert len(swapped_xi) == 11 and swapped_xi[1]["name"] == cards[12][0]

    # All 5 humans confirm ready in DM -> auto-launches tournament and posts 2 group messages!
    for idx, h in enumerate(humans):
        q_rdy = SimpleNamespace(
            id=f"rdy-{idx}", data=f"tord:{lid}:ready", from_user=h,
            answer=AsyncMock(), edit_message_text=AsyncMock(),
        )
        await tord_callback(SimpleNamespace(callback_query=q_rdy), ctx)

    assert ctx.bot.send_message.call_count == 7
    group_post = ctx.bot.send_message.call_args_list[5].kwargs["text"]
    final_post = ctx.bot.send_message.call_args_list[6].kwargs["text"]
    assert "Group A" in group_post and "Group B" in group_post and "NRR" in group_post
    assert "CHAMPIONS:" in final_post
    total_human_bal = sum([await cur.get_balance(h.id) for h in humans])
    if "AI Franchise claimed" not in final_post:
        assert total_human_bal == 200


@pytest.mark.asyncio
async def test_1v1_turn_based_pvp_super_over_secret_turns(tmp_path: Path) -> None:
    ctx = _build_env(tmp_path)
    cards = await _seed_standard_roster(ctx)
    p1 = SimpleNamespace(id=3001, username="p1", full_name="Player One", is_bot=False)
    p2 = SimpleNamespace(id=3002, username="p2", full_name="Player Two", is_bot=False)
    await _give_valid_league_clubhouse(ctx, p1.id, "p1", "Alpha XI", cards)
    await _give_valid_league_clubhouse(ctx, p2.id, "p2", "Omega XI", cards)

    group_chat = SimpleNamespace(id=-100777, type="supergroup")
    ctx.args = []
    vs_msg = SimpleNamespace(
        reply_text=AsyncMock(return_value=SimpleNamespace(message_id=7001)),
        reply_to_message=SimpleNamespace(from_user=p2),
        entities=(),
    )
    await vs_command(SimpleNamespace(effective_user=p1, effective_chat=group_chat, effective_message=vs_msg), ctx)
    acc_cb = vs_msg.reply_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    mid = acc_cb.split(":")[1]

    # Wrong user tapping Accept rejected
    q_bad = SimpleNamespace(id="pvp-bad", data=acc_cb, from_user=p1, answer=AsyncMock(), edit_message_text=AsyncMock())
    await pvp_callback(SimpleNamespace(callback_query=q_bad), ctx)
    assert q_bad.answer.call_args.kwargs["show_alert"] is True

    # P2 accepts -> sends DM lineup order prep to BOTH p1 and p2!
    q_acc = SimpleNamespace(id="pvp-acc", data=acc_cb, from_user=p2, answer=AsyncMock(), edit_message_text=AsyncMock())
    await pvp_callback(SimpleNamespace(callback_query=q_acc), ctx)
    assert ctx.bot.send_message.call_count == 2
    dm_chat_ids = {call.kwargs["chat_id"] for call in ctx.bot.send_message.call_args_list}
    assert dm_chat_ids == {p1.id, p2.id}

    pvp_mgr: PvPManager = ctx.bot_data["pvp_manager"]
    m_prep = await pvp_mgr.get_match(mid)
    assert m_prep.phase == "LINEUP_PREP"

    # P1 reorders slot #2 -> #1 in Bot DM via pord:{mid}:mv:1:up!
    ch_mgr: ClubhouseManager = ctx.bot_data["clubhouse_manager"]
    p1_before = (await ch_mgr.get_squad(p1.id)).starting_xi
    q_p1_mv = SimpleNamespace(
        id="pord-mv1", data=f"pord:{mid}:mv:1:up", from_user=p1,
        answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    await pord_callback(SimpleNamespace(callback_query=q_p1_mv), ctx)
    p1_after = (await ch_mgr.get_squad(p1.id)).starting_xi
    assert p1_after[0]["name"] == p1_before[1]["name"]

    # Both players tap Ready in DM -> transitions group message to TOSS_CALL with updated batting order!
    q_p1_rdy = SimpleNamespace(
        id="pord-rdy1", data=f"pord:{mid}:ready", from_user=p1,
        answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    await pord_callback(SimpleNamespace(callback_query=q_p1_rdy), ctx)
    assert (await pvp_mgr.get_match(mid)).phase == "LINEUP_PREP"

    q_p2_rdy = SimpleNamespace(
        id="pord-rdy2", data=f"pord:{mid}:ready", from_user=p2,
        answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    await pord_callback(SimpleNamespace(callback_query=q_p2_rdy), ctx)
    m_toss_ready = await pvp_mgr.get_match(mid)
    assert m_toss_ready.phase == "TOSS_CALL"
    assert m_toss_ready.team_p1["batting_order"][0]["name"] == p1_before[1]["name"]
    toss_cb = ctx.bot.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data

    # P2 calls Heads -> toss_winner chooses Bat
    q_toss = SimpleNamespace(id="pvp-toss", data=toss_cb, from_user=p2, answer=AsyncMock(), edit_message_text=AsyncMock())
    await pvp_callback(SimpleNamespace(callback_query=q_toss), ctx)
    m_after_toss = await pvp_mgr.get_match(mid)
    toss_winner = p1 if m_after_toss.toss_winner_id == p1.id else p2
    choose_cb = q_toss.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data

    q_ch = SimpleNamespace(id="pvp-ch", data=choose_cb, from_user=toss_winner, answer=AsyncMock(), edit_message_text=AsyncMock())
    await pvp_callback(SimpleNamespace(callback_query=q_ch), ctx)

    # Verify ONLY Bowlers and All-Rounders are shown when choosing bowler in /vs (Batter 'Finisher Zeta' excluded!)
    sel_bwl_markup = q_ch.edit_message_text.call_args.kwargs["reply_markup"]
    bwl_btn_labels = [b.text for r in sel_bwl_markup.inline_keyboard for b in r]
    assert not any("Finisher Zeta" in lbl for lbl in bwl_btn_labels)
    assert not any("Opener Alpha" in lbl for lbl in bwl_btn_labels)
    assert not any("Keeper Delta" in lbl for lbl in bwl_btn_labels)
    assert any("AllRound Pace1" in lbl for lbl in bwl_btn_labels)
    assert any("Pace Spearhead1" in lbl for lbl in bwl_btn_labels)
    assert any("Spin Wizard1" in lbl for lbl in bwl_btn_labels)

    # Play through all deliveries across both innings cleanly!
    last_markup = q_ch.edit_message_text.call_args.kwargs["reply_markup"]
    step_num = 0
    while True:
        step_num += 1
        assert step_num < 40
        m = await pvp_mgr.get_match(mid)
        if m.phase == "MATCH_OVER":
            break
        cb = last_markup.inline_keyboard[0][0].callback_data
        actor = p1 if (
            (m.phase in {"SELECT_BOWLER", "BOWLER_TURN"} and m.bowling_id == p1.id)
            or (m.phase == "BATTER_TURN" and m.batting_id == p1.id)
            or (m.phase == "INNINGS_BREAK")
        ) else p2
        q = SimpleNamespace(id=f"step-{step_num}", data=cb, from_user=actor, answer=AsyncMock(), edit_message_text=AsyncMock())
        await pvp_callback(SimpleNamespace(callback_query=q), ctx)
        rendered_text = q.edit_message_text.call_args.args[0]
        last_markup = q.edit_message_text.call_args.kwargs.get("reply_markup")
        # If batter just submitted secret "attack" shot, message MUST NOT reveal "attack" to bowler!
        if cb.startswith(f"pvp:{mid}:bat:"):
            assert "attack" not in rendered_text.casefold()
            assert "locked in their shot" in rendered_text


@pytest.mark.asyncio
async def test_vs_dm_blocked_fallback_advances_to_toss(tmp_path: Path) -> None:
    ctx = _build_env(tmp_path)
    cards = await _seed_standard_roster(ctx)
    p1 = SimpleNamespace(id=3101, username="p1b", full_name="P1B", is_bot=False)
    p2 = SimpleNamespace(id=3102, username="p2b", full_name="P2B", is_bot=False)
    await _give_valid_league_clubhouse(ctx, p1.id, "p1b", "Alpha B XI", cards)
    await _give_valid_league_clubhouse(ctx, p2.id, "p2b", "Omega B XI", cards)

    group_chat = SimpleNamespace(id=-100778, type="supergroup")
    vs_msg = SimpleNamespace(
        reply_text=AsyncMock(return_value=SimpleNamespace(message_id=7101)),
        reply_to_message=SimpleNamespace(from_user=p2),
        entities=(),
    )
    await vs_command(SimpleNamespace(effective_user=p1, effective_chat=group_chat, effective_message=vs_msg), ctx)
    acc_cb = vs_msg.reply_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    mid = acc_cb.split(":")[1]

    # Simulate neither user having opened Bot DM
    ctx.bot.send_message = AsyncMock(side_effect=Forbidden("bot was blocked by the user"))
    q_acc = SimpleNamespace(id="pvp-acc-blk", data=acc_cb, from_user=p2, answer=AsyncMock(), edit_message_text=AsyncMock())
    await pvp_callback(SimpleNamespace(callback_query=q_acc), ctx)
    m = await ctx.bot_data["pvp_manager"].get_match(mid)
    assert m.phase == "TOSS_CALL"


@pytest.mark.asyncio
async def test_draftduel_unique_players_hidden_roles_2_pace_2_spin_and_no_solo_draft(
    tmp_path: Path
) -> None:
    # 1. Verify solo /draft command was removed from PUBLIC_BOT_COMMANDS
    pub_cmds = {c.command for c in PUBLIC_BOT_COMMANDS}
    assert "draft" not in pub_cmds
    assert "draftduel" in pub_cmds

    ctx = _build_env(tmp_path)
    dm: DatasetManager = ctx.bot_data["dataset_manager"]
    col: CollectionManager = ctx.bot_data["collection_manager"]
    dm_mgr: DraftManager = ctx.bot_data["draft_manager"]
    ch: ClubhouseManager = ctx.bot_data["clubhouse_manager"]

    # Seed 25 distinct players (including bowlers, all-rounders, and batters like MS Dhoni)
    extra_cards: list[tuple[str, str]] = [("MS Dhoni", "ipl")]
    await dm.add_player("ipl", _make_card("MS Dhoni", bat_top=88, pace=0, spin=0, wk=95))
    await dm.add_player("odi", _make_card("MS Dhoni", bat_top=85, pace=0, spin=0, wk=95))
    for i in range(1, 25):
        nm = f"Duel Star {i:02d}"
        fmt = ("odi", "test", "t20", "ipl")[i % 4]
        is_p = 84 if i % 3 == 0 else 0
        is_s = 82 if i % 3 == 1 else 0
        await dm.add_player(fmt, _make_card(nm, bat_top=80, pace=is_p, spin=is_s, wk=0))
        extra_cards.append((nm, fmt))

    u1 = SimpleNamespace(id=4001, username="drafter1", full_name="Drafter One", is_bot=False)
    u2 = SimpleNamespace(id=4002, username="drafter2", full_name="Drafter Two", is_bot=False)
    await ch.set_clubhouse_name(u1.id, "Draft Kings", username="drafter1")
    chat = SimpleNamespace(id=-100888, type="supergroup")

    # < 15 cards rejected!
    for n, fmt in extra_cards[:10]:
        await col.grant_card(u1.id, n, fmt, username="drafter1")
    for n, fmt in extra_cards:
        await col.grant_card(u2.id, n, fmt, username="drafter2")
    ctx.args = []
    low_msg = SimpleNamespace(
        reply_text=AsyncMock(),
        reply_to_message=SimpleNamespace(from_user=u2),
        entities=(),
    )
    await draftduel_command(SimpleNamespace(effective_user=u1, effective_chat=chat, effective_message=low_msg), ctx)
    assert "at least 15" in low_msg.reply_text.call_args.args[0]

    # Top up u1 with all 25 unique players (giving MS Dhoni ODI to u1 and MS Dhoni IPL to u2!)
    for n, fmt in extra_cards[10:]:
        await col.grant_card(u1.id, n, fmt, username="drafter1")
    await col.grant_card(u1.id, "MS Dhoni", "odi", username="drafter1")

    # Step A: /draftduel sends ONE Accept/Decline challenge in group chat (NOT drafting in group chat!)
    duel_msg = SimpleNamespace(
        reply_text=AsyncMock(return_value=SimpleNamespace(message_id=501)),
        reply_to_message=SimpleNamespace(from_user=u2),
        entities=(),
    )
    await draftduel_command(SimpleNamespace(effective_user=u1, effective_chat=chat, effective_message=duel_msg), ctx)
    assert duel_msg.reply_text.call_count == 1
    ch_markup = duel_msg.reply_text.call_args.kwargs["reply_markup"]
    acc_cb = ch_markup.inline_keyboard[0][0].callback_data
    dec_cb = ch_markup.inline_keyboard[0][1].callback_data
    assert acc_cb.startswith("ddch:")

    # Challenger (u1) or outsider cannot tap Accept; only challenged opponent (u2) can accept!
    q_wrong_acc = SimpleNamespace(id="dd-wacc", data=acc_cb, from_user=u1, answer=AsyncMock(), edit_message_text=AsyncMock())
    await draftduel_challenge_callback(SimpleNamespace(callback_query=q_wrong_acc), ctx)
    assert q_wrong_acc.answer.call_args.kwargs["show_alert"] is True
    assert ctx.bot.send_message.call_count == 0

    # If opponent hasn't opened Bot DM yet (Forbidden), keep challenge pending & don't leak to group!
    ctx.bot.send_message = AsyncMock(side_effect=[SimpleNamespace(message_id=601), Forbidden("Cannot initiate DM")])
    q_blk = SimpleNamespace(id="dd-blk", data=acc_cb, from_user=u2, answer=AsyncMock(), edit_message_text=AsyncMock())
    await draftduel_challenge_callback(SimpleNamespace(callback_query=q_blk), ctx)
    assert q_blk.answer.call_args.kwargs["show_alert"] is True
    assert "Start Bot DM" in q_blk.answer.call_args.args[0] or "start Bot DM" in q_blk.answer.call_args.args[0]

    # Now opponent (u2) opens DM and taps Accept -> Draft Boards sent to BOTH Bot DMs (u1.id and u2.id)!
    dm_sent_calls = []
    async def _capture_dm(**kwargs):
        dm_sent_calls.append(kwargs)
        return SimpleNamespace(message_id=610 + len(dm_sent_calls))
    ctx.bot.send_message = AsyncMock(side_effect=_capture_dm)

    q_acc = SimpleNamespace(id="dd-acc", data=acc_cb, from_user=u2, answer=AsyncMock(), edit_message_text=AsyncMock())
    await draftduel_challenge_callback(SimpleNamespace(callback_query=q_acc), ctx)
    assert len(dm_sent_calls) == 2
    assert {c["chat_id"] for c in dm_sent_calls} == {u1.id, u2.id}
    assert "Bot DMs" in q_acc.edit_message_text.call_args.args[0]

    # Tapping Decline on an already accepted challenge is rejected cleanly!
    q_dec_late = SimpleNamespace(id="dd-declate", data=dec_cb, from_user=u2, answer=AsyncMock(), edit_message_text=AsyncMock())
    await draftduel_challenge_callback(SimpleNamespace(callback_query=q_dec_late), ctx)
    assert q_dec_late.answer.call_args.kwargs["show_alert"] is True

    txt1 = dm_sent_calls[0]["text"]
    m1_markup = dm_sent_calls[0]["reply_markup"]
    m2_markup = dm_sent_calls[1]["reply_markup"]

    # Check 7 Batting + 2 Pace + 2 Spin slots (no WK!), AND zero roles/positions exposed!
    btn_texts = [b.text for row in m1_markup.inline_keyboard for b in row]
    assert len(btn_texts) == 11
    assert "⚡ Pace 1" in btn_texts and "⚡ Pace 2" in btn_texts
    assert "🌀 Spin 1" in btn_texts and "🌀 Spin 2" in btn_texts
    assert not any("WK" in t for t in btn_texts)
    assert "Role" not in txt1 and "All-rounder" not in txt1 and "Bats:" not in txt1 and "Bowls:" not in txt1

    # Another user cannot tap someone else's board button!
    intruder = SimpleNamespace(id=4999, username="intruder", full_name="Intruder")
    q_int = SimpleNamespace(id="drft-int", data=m1_markup.inline_keyboard[0][0].callback_data, from_user=intruder, answer=AsyncMock(), edit_message_text=AsyncMock())
    await draft_callback(SimpleNamespace(callback_query=q_int), ctx)
    assert q_int.answer.call_args.kwargs["show_alert"] is True

    # Test opponent duplicate player block: force u1's draft to place MS Dhoni (ODI), then force u2's current_card = MS Dhoni (IPL)!
    d1_id = m1_markup.inline_keyboard[0][0].callback_data.split(":")[1]
    d2_id = m2_markup.inline_keyboard[0][0].callback_data.split(":")[1]
    d1_obj = await dm_mgr.get_draft(d1_id)
    d2_obj = await dm_mgr.get_draft(d2_id)
    d1_obj.current_card = {"name": "MS Dhoni", "format": "odi"}
    d1_obj.pool_remaining = [c for c in d1_obj.pool_remaining if c["name"] != "MS Dhoni"]
    d2_obj.current_card = {"name": "MS Dhoni", "format": "ipl"}
    d2_obj.pool_remaining = [c for c in d2_obj.pool_remaining if c["name"] != "MS Dhoni"]
    await dm_mgr.save_draft(d1_obj)
    await dm_mgr.save_draft(d2_obj)

    # u1 locks MS Dhoni into No. 1
    q_u1_dhoni = SimpleNamespace(
        id="u1-dhoni", data=f"drft:{d1_id}:1", from_user=u1,
        answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    await draft_callback(SimpleNamespace(callback_query=q_u1_dhoni), ctx)
    m1_markup = q_u1_dhoni.edit_message_text.call_args.kwargs["reply_markup"]

    # Now u2 tries to lock MS Dhoni (IPL) into No. 1 -> BLOCKED & auto-skipped!
    q_u2_dhoni = SimpleNamespace(
        id="u2-dhoni", data=f"drft:{d2_id}:1", from_user=u2,
        answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    await draft_callback(SimpleNamespace(callback_query=q_u2_dhoni), ctx)
    assert "Opponent already got MS Dhoni" in q_u2_dhoni.answer.call_args.args[0]
    m2_markup = q_u2_dhoni.edit_message_text.call_args.kwargs["reply_markup"]
    # Slot 1 on u2's board MUST still be empty ("No. 1" button still present!)
    assert any(b.callback_data == f"drft:{d2_id}:1" for row in m2_markup.inline_keyboard for b in row)

    # Finish drafting both players in DM cleanly -> launches 1v1 Draft Duel PvP Toss back in group chat!
    for idx, (owner_obj, curr_mk) in enumerate([(u1, m1_markup), (u2, m2_markup)]):
        step = 0
        while curr_mk is not None:
            step += 1
            assert step < 30
            cb = curr_mk.inline_keyboard[0][0].callback_data
            q = SimpleNamespace(id=f"dd-{idx}-{step}", data=cb, from_user=owner_obj, answer=AsyncMock(), edit_message_text=AsyncMock())
            await draft_callback(SimpleNamespace(callback_query=q), ctx)
            curr_mk = q.edit_message_text.call_args.kwargs.get("reply_markup")

    # Verify NO player name is shared between d1 and d2's final 11-slot boards!
    final_d1 = await dm_mgr.get_draft(d1_id)
    final_d2 = await dm_mgr.get_draft(d2_id)
    names1 = {c["name"] for c in final_d1.slots.values() if c}
    names2 = {c["name"] for c in final_d2.slots.values() if c}
    assert names1.isdisjoint(names2)

    # Verify Draft Duel immediately compared points and posted the result into the origin GROUP chat!
    assert len(dm_sent_calls) == 3
    assert dm_sent_calls[2]["chat_id"] == chat.id
    res_msg = dm_sent_calls[2]["text"]
    assert "1v1 BLIND DRAFT DUEL RESULT" in res_msg
    assert "TOTAL SCORE:" in res_msg
    assert ("WINNER:" in res_msg) or ("MATCH TIED" in res_msg)
    assert "1v1 SUPER OVER CLASH" not in res_msg
