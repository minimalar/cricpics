"""Vercel serverless FastAPI entry point: Telegram webhook, health check, and Web App."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel
from telegram import Update

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from config import FORMAT_LABELS, Settings, configure_logging
from main import build_application
from services.auction_manager import (
    MAX_BID_AMOUNT,
    MAX_USER_CONTRACTS_PER_WEEK,
    MIN_BID_AMOUNT,
    AuctionManager,
)
from services.clubhouse_manager import (
    MAX_SUBSTITUTES,
    ClubhouseError,
    ClubhouseManager,
    SlotType,
)
from services.collection_manager import CollectionError, CollectionManager
from services.cricket_engine import detect_team_chemistry
from services.currency_manager import CurrencyManager
from services.database import DatabaseError, PostgresDatabase
from services.dataset_manager import DatasetManager
from services.market_manager import (
    DAILY_MARKET_SLOTS,
    MARKET_REROLL_COST,
    MarketManager,
    current_ist_date,
    seconds_until_ist_midnight,
)
from services.players_registry import MASTER_PLAYERS, load_master_players
from services.role_detection import analyze_player
from services.user_store import UserStateStore
from utils.validators import canonical_name_key

logger = logging.getLogger(__name__)

_settings = Settings.from_env()
configure_logging(_settings)

_db_instance: PostgresDatabase | None = None
_shared_user_store: UserStateStore | None = None
_loop_apps: dict[int, tuple[str, Any]] = {}


def set_shared_db(db: PostgresDatabase | None) -> None:
    """Allow `main.py` (Wispbyte/Render) to share its PostgresDatabase pool with FastAPI."""
    global _db_instance
    if db is not None:
        _db_instance = db


def set_shared_user_store(store: UserStateStore | None) -> None:
    """Allow `main.py` (Wispbyte/Render) to share its RAM `UserStateStore` with FastAPI."""
    global _shared_user_store
    _shared_user_store = store


def _get_db(cfg: Settings) -> PostgresDatabase | None:
    global _db_instance
    if not cfg.database_url:
        return None
    if _db_instance is None:
        _db_instance = PostgresDatabase(cfg.database_url)
    return _db_instance


async def _get_initialized_app(cfg: Settings, db: PostgresDatabase | None):
    """Reuse an initialized PTB Application per running event loop for low-latency webhooks."""
    loop_id = id(asyncio.get_running_loop())
    cached = _loop_apps.get(loop_id)
    if cached is not None:
        cached_token, cached_app = cached
        if cached_token == cfg.telegram_bot_token:
            return cached_app
        try:
            await cached_app.shutdown()
        except Exception:
            pass

    tg_app = build_application(
        cfg, serverless=True, db=db, user_store=_shared_user_store
    )
    await tg_app.initialize()
    if not MASTER_PLAYERS:
        try:
            dm = tg_app.bot_data.get("dataset_manager")
            if dm is not None:
                load_master_players(await dm.read_all_formats(), thresholds=cfg.thresholds)
        except Exception:
            pass
    _loop_apps[loop_id] = (cfg.telegram_bot_token, tg_app)
    return tg_app


def verify_telegram_webapp_init_data(init_data: str, bot_token: str) -> dict[str, Any]:
    """Validate Telegram Mini App `initData` HMAC-SHA256 signature and return parsed user."""
    if not init_data or not bot_token:
        raise ValueError("Missing Telegram WebApp initData or bot token.")

    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        raise ValueError("Missing signature hash in initData.")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    computed_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(computed_hash, received_hash):
        raise ValueError("Invalid Telegram WebApp initData signature.")

    user_raw = pairs.get("user")
    if not user_raw:
        raise ValueError("Missing user payload in initData.")
    user_obj = json.loads(user_raw)
    if not isinstance(user_obj, dict) or "id" not in user_obj:
        raise ValueError("Malformed user object in initData.")
    return user_obj


class WebAppAuthRequest(BaseModel):
    init_data: str


class WebAppMarketBuyRequest(BaseModel):
    init_data: str
    market_date: str
    slot_index: int


class WebAppAuctionBidRequest(BaseModel):
    init_data: str
    contract_id: str
    amount: int


class WebAppClubhouseAssignRequest(BaseModel):
    init_data: str
    slot_type: SlotType
    player_name: str
    format: str


class WebAppClubhouseCardRequest(BaseModel):
    init_data: str
    player_name: str
    format: str


class WebAppClubhouseNameRequest(BaseModel):
    init_data: str
    clubhouse_name: str


app = FastAPI(title="Cricket Player Database Bot API", version="1.0.0")


@app.get("/api/health")
async def health_check() -> JSONResponse:
    """Verify deployment health and PostgreSQL connectivity."""
    cfg = Settings.from_env()
    db = _get_db(cfg)
    db_status = "not_configured"
    if db is not None:
        try:
            ok = await asyncio.to_thread(db.ping)
            db_status = "connected" if ok else "unreachable"
        except DatabaseError as exc:
            logger.error("Health check database ping failed: %s", exc)
            return JSONResponse(
                status_code=503,
                content={"status": "degraded", "database": "error"},
            )
    if cfg.telegram_bot_token and cfg.effective_bot_mode == "webhook":
        async def _flush_due() -> None:
            try:
                from handlers.search import process_due_searches

                tg_app = await _get_initialized_app(cfg, db)
                await process_due_searches(tg_app)
            except Exception as exc:
                logger.debug("Health wakeup search flush skipped: %s", exc)

        asyncio.create_task(_flush_due())
    return JSONResponse(
        content={
            "status": "ok",
            "service": "cricket-player-db-bot",
            "storage": "postgresql" if db is not None else "json_fallback",
            "database": db_status,
            "webhook_endpoint": "/api/webhook",
            "webapp_endpoint": "/webapp",
        }
    )


@app.get("/api/cron/searches")
async def cron_process_searches() -> JSONResponse:
    """Flush any completed 1-hour `/search` jobs on demand (useful for external cron/ping)."""
    cfg = Settings.from_env()
    if not cfg.telegram_bot_token:
        raise HTTPException(status_code=500, detail="TELEGRAM_BOT_TOKEN not configured.")
    from handlers.search import process_due_searches

    db = _get_db(cfg)
    tg_app = await _get_initialized_app(cfg, db)
    delivered = await process_due_searches(tg_app)
    return JSONResponse(content={"ok": True, "delivered": delivered})


@app.post("/api/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> JSONResponse:
    """Receive incoming Telegram Bot API webhook updates."""
    cfg = Settings.from_env()
    if cfg.telegram_webhook_secret:
        if not x_telegram_bot_api_secret_token or not hmac.compare_digest(
            x_telegram_bot_api_secret_token, cfg.telegram_webhook_secret
        ):
            raise HTTPException(status_code=403, detail="Invalid webhook secret token.")

    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.") from exc

    db = _get_db(cfg)
    try:
        tg_app = await _get_initialized_app(cfg, db)
        update = Update.de_json(payload, tg_app.bot)
        if update is not None:
            await tg_app.process_update(update)
    except Exception as exc:
        logger.exception("Webhook update processing failed: %s", exc)
        return JSONResponse(status_code=500, content={"ok": False})

    return JSONResponse(content={"ok": True})


_WEBAPP_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no" />
  <title>Cricket Arena &amp; Card Vault</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root {
      --bg-base: #060b16;
      --bg-card: rgba(15, 24, 42, 0.86);
      --border-subtle: rgba(148, 163, 184, 0.16);
      --text-primary: #f8fafc;
      --text-muted: #94a3b8;
      --accent-green: #10b981;
      --accent-gold: #f59e0b;
      --fmt-odi: #38bdf8;
      --fmt-test: #fbbf24;
      --fmt-t20: #c084fc;
      --fmt-ipl: #fb923c;
    }
    * { box-sizing: border-box; }
    html, body { min-height: 100%; margin: 0; padding: 0; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
      color: var(--text-primary);
      background-color: var(--bg-base);
      background-image:
        radial-gradient(ellipse 80% 50% at 15% -10%, rgba(16, 185, 129, 0.22), transparent 60%),
        radial-gradient(ellipse 75% 45% at 88% -5%, rgba(245, 158, 11, 0.16), transparent 55%),
        radial-gradient(ellipse 90% 60% at 50% 110%, rgba(56, 189, 248, 0.12), transparent 65%),
        linear-gradient(rgba(148, 163, 184, 0.035) 1px, transparent 1px),
        linear-gradient(90deg, rgba(148, 163, 184, 0.035) 1px, transparent 1px);
      background-size: 100% 100%, 100% 100%, 100% 100%, 36px 36px, 36px 36px;
      background-attachment: fixed;
      -webkit-font-smoothing: antialiased;
    }
    .shell { max-width: 980px; margin: 0 auto; padding: 16px 14px 48px; }
    .hero {
      background: linear-gradient(135deg, rgba(17, 29, 51, 0.9), rgba(10, 18, 34, 0.94));
      border: 1px solid var(--border-subtle);
      border-radius: 18px;
      padding: 16px 18px;
      backdrop-filter: blur(14px);
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.35);
      margin-bottom: 12px;
    }
    .hero-top { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
    .brand { display: flex; align-items: center; gap: 10px; }
    .brand-icon {
      width: 40px; height: 40px; border-radius: 12px;
      display: grid; place-items: center;
      background: linear-gradient(135deg, rgba(16, 185, 129, 0.25), rgba(56, 189, 248, 0.25));
      border: 1px solid rgba(16, 185, 129, 0.35);
      font-size: 1.25rem;
    }
    h1 { font-size: 1.15rem; margin: 0; }
    .sub { font-size: 0.83rem; color: var(--text-muted); margin-top: 2px; }
    .balance-chip {
      padding: 7px 13px; border-radius: 999px;
      font-weight: 800; font-size: 0.86rem;
      background: linear-gradient(135deg, rgba(245, 158, 11, 0.22), rgba(251, 191, 36, 0.14));
      border: 1px solid rgba(251, 191, 36, 0.4);
      color: #fde68a;
    }
    .nav-bar {
      display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px;
      margin-bottom: 14px;
    }
    .nav-btn {
      padding: 10px 6px; border-radius: 13px;
      border: 1px solid var(--border-subtle);
      background: rgba(15, 23, 42, 0.82);
      color: var(--text-muted); font-size: 0.78rem; font-weight: 700;
      cursor: pointer; text-align: center; transition: all 0.16s ease;
    }
    .nav-btn.active {
      background: linear-gradient(135deg, #34d399, #38bdf8);
      color: #06101d; border-color: transparent;
    }
    .banner {
      background: var(--bg-card); border: 1px solid var(--border-subtle);
      border-radius: 15px; padding: 13px 15px; margin-bottom: 14px;
      display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
    }
    .btn {
      padding: 8px 13px; border-radius: 10px; border: 1px solid transparent;
      font-weight: 700; font-size: 0.8rem; cursor: pointer;
    }
    .btn-primary { background: linear-gradient(135deg, #10b981, #38bdf8); color: #05111c; }
    .btn-gold { background: linear-gradient(135deg, #f59e0b, #fbbf24); color: #1f1302; }
    .btn-ghost { background: rgba(255, 255, 255, 0.06); border-color: var(--border-subtle); color: #e2e8f0; }
    .btn-danger { background: rgba(239, 68, 68, 0.18); border-color: rgba(239, 68, 68, 0.4); color: #fca5a5; }
    .btn-xi {
      background: linear-gradient(135deg, rgba(16, 185, 129, 0.24), rgba(5, 150, 105, 0.3));
      border-color: rgba(16, 185, 129, 0.55); color: #6ee7b7;
    }
    .btn-xi.is-set { background: linear-gradient(135deg, #10b981, #059669); color: #041910; border-color: #34d399; }
    .btn-impact {
      background: linear-gradient(135deg, rgba(245, 158, 11, 0.24), rgba(217, 119, 6, 0.3));
      border-color: rgba(245, 158, 11, 0.58); color: #fcd34d;
    }
    .btn-impact.is-set { background: linear-gradient(135deg, #f59e0b, #fbbf24); color: #1f1302; border-color: #fde68a; }
    .btn-sub {
      background: linear-gradient(135deg, rgba(56, 189, 248, 0.24), rgba(99, 102, 241, 0.28));
      border-color: rgba(56, 189, 248, 0.55); color: #7dd3fc;
    }
    .btn-sub.is-set { background: linear-gradient(135deg, #38bdf8, #818cf8); color: #06101d; border-color: #bae6fd; }
    .panel-xi { border-left: 3px solid #10b981; }
    .panel-impact { border-left: 3px solid #f59e0b; }
    .panel-sub { border-left: 3px solid #38bdf8; }
    .btn:disabled { opacity: 0.5; cursor: not-allowed; }
    .toast {
      position: fixed; bottom: 16px; left: 50%; transform: translateX(-50%);
      background: rgba(15, 23, 42, 0.96); border: 1px solid rgba(56, 189, 248, 0.45);
      color: #f8fafc; padding: 10px 16px; border-radius: 12px;
      font-size: 0.84rem; font-weight: 600; z-index: 80; display: none;
      box-shadow: 0 12px 28px rgba(0, 0, 0, 0.5); max-width: 92vw; text-align: center;
    }
    .toast.show { display: block; }
    .controls { display: flex; flex-direction: column; gap: 10px; margin-bottom: 14px; }
    .search-input, .num-input {
      padding: 10px 13px; border-radius: 11px; border: 1px solid var(--border-subtle);
      background: rgba(15, 23, 42, 0.86); color: var(--text-primary);
      font-size: 0.9rem; outline: none; width: 100%;
    }
    .tabs { display: flex; gap: 8px; overflow-x: auto; padding-bottom: 2px; scrollbar-width: none; }
    .tabs::-webkit-scrollbar { display: none; }
    .tab-btn {
      flex: 0 0 auto; padding: 7px 14px; border-radius: 999px;
      border: 1px solid var(--border-subtle); background: rgba(15, 23, 42, 0.78);
      color: var(--text-muted); font-size: 0.78rem; font-weight: 700; cursor: pointer;
    }
    .tab-btn.active { color: #06101d; background: linear-gradient(135deg, #34d399, #38bdf8); border-color: transparent; }
    .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(162px, 1fr)); gap: 13px; }
    .auction-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(275px, 1fr)); gap: 13px; }
    .card, .auction-card, .panel-box {
      position: relative; background: var(--bg-card); border: 1px solid var(--border-subtle);
      border-radius: 16px; overflow: hidden; backdrop-filter: blur(10px);
      display: flex; flex-direction: column;
    }
    .card { cursor: pointer; transition: transform 0.16s ease; }
    .card::before { content: ""; height: 3px; width: 100%; display: block; background: var(--fmt-color, var(--accent-green)); }
    .card[data-format="odi"] { --fmt-color: var(--fmt-odi); }
    .card[data-format="test"] { --fmt-color: var(--fmt-test); }
    .card[data-format="t20"] { --fmt-color: var(--fmt-t20); }
    .card[data-format="ipl"] { --fmt-color: var(--fmt-ipl); }
    .portrait-wrap { position: relative; width: 100%; aspect-ratio: 4 / 4.2; background: #080d19; overflow: hidden; }
    .portrait-wrap img { width: 100%; height: 100%; object-fit: cover; display: block; }
    .portrait-fallback { width: 100%; height: 100%; display: grid; place-items: center; font-size: 1.9rem; font-weight: 800; color: rgba(248, 250, 252, 0.45); }
    .count-badge {
      position: absolute; top: 8px; right: 8px; z-index: 2; padding: 3px 8px;
      border-radius: 999px; font-size: 0.72rem; font-weight: 800;
      background: rgba(6, 11, 22, 0.84); border: 1px solid rgba(255, 255, 255, 0.2);
    }
    .fmt-chip {
      position: absolute; top: 8px; left: 8px; z-index: 2; padding: 3px 8px;
      border-radius: 8px; font-size: 0.68rem; font-weight: 800;
      background: var(--fmt-color, var(--accent-green)); color: #06101d;
    }
    .card-body { padding: 10px 11px 12px; display: flex; flex-direction: column; gap: 5px; flex: 1; }
    .card-name { font-weight: 800; font-size: 0.92rem; line-height: 1.25; }
    .card-role { font-size: 0.74rem; font-weight: 700; color: var(--fmt-color, #34d399); text-transform: uppercase; }
    .card-pos { font-size: 0.74rem; color: var(--text-muted); }
    .auction-card { padding: 14px; gap: 9px; }
    .auction-card.leading { border-color: rgba(16, 185, 129, 0.55); box-shadow: 0 0 0 1px rgba(16, 185, 129, 0.2); }
    .bid-row { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }
    .panel-box { padding: 14px; margin-bottom: 13px; gap: 8px; }
    .squad-list { display: flex; flex-direction: column; gap: 6px; }
    .squad-row {
      display: flex; align-items: center; justify-content: space-between; gap: 8px;
      padding: 7px 10px; border-radius: 10px; background: rgba(255, 255, 255, 0.04);
      border: 1px solid var(--border-subtle); font-size: 0.84rem;
    }
    .empty {
      grid-column: 1 / -1; text-align: center; padding: 32px 16px; border-radius: 16px;
      background: var(--bg-card); border: 1px dashed var(--border-subtle); color: var(--text-muted);
    }
    .modal-backdrop {
      position: fixed; inset: 0; background: rgba(2, 6, 16, 0.78); backdrop-filter: blur(8px);
      display: none; align-items: center; justify-content: center; padding: 16px; z-index: 60;
    }
    .modal-backdrop.open { display: flex; }
    .modal {
      width: 100%; max-width: 390px; border-radius: 20px; overflow: hidden;
      background: #0d1629; border: 1px solid rgba(255, 255, 255, 0.18); max-height: 90vh; overflow-y: auto;
    }
    .modal-img-wrap { position: relative; width: 100%; aspect-ratio: 4 / 3.8; background: #070d1a; }
    .modal-img-wrap img { width: 100%; height: 100%; object-fit: cover; display: block; }
    .modal-close {
      position: absolute; top: 10px; right: 10px; width: 34px; height: 34px;
      border-radius: 999px; border: 1px solid rgba(255, 255, 255, 0.25);
      background: rgba(6, 11, 22, 0.78); color: #fff; font-size: 1.1rem; cursor: pointer;
    }
    .modal-content { padding: 16px 18px 20px; }
    .modal-title { font-size: 1.2rem; font-weight: 800; margin: 0 0 6px; }
    .modal-section { margin-top: 11px; }
    .modal-label { font-size: 0.72rem; text-transform: uppercase; color: var(--text-muted); font-weight: 700; margin-bottom: 3px; }
    .modal-val { font-size: 0.9rem; font-weight: 600; }
  </style>
</head>
<body>
  <div class="shell">
    <div class="hero">
      <div class="hero-top">
        <div class="brand">
          <div class="brand-icon">🏏</div>
          <div>
            <h1 id="title">Cricket Card Vault</h1>
            <div id="status" class="sub">Connecting to Telegram…</div>
          </div>
        </div>
        <div class="balance-chip" id="balance-chip">💳 0 💮</div>
      </div>
    </div>

    <div class="nav-bar" id="nav-bar">
      <button class="nav-btn active" data-tab="vault">🃏 Vault</button>
      <button class="nav-btn" data-tab="market">🏟 Market</button>
      <button class="nav-btn" data-tab="auction">🔨 Auction</button>
      <button class="nav-btn" data-tab="clubhouse">🏏 Clubhouse</button>
    </div>

    <div id="view-vault">
      <div class="controls" id="controls" style="display:none;">
        <input id="search" class="search-input" type="search" placeholder="Search cricketer name or role…" />
        <div id="tabs" class="tabs"></div>
      </div>
      <div id="cards" class="grid"></div>
    </div>

    <div id="view-market" style="display:none;"></div>
    <div id="view-auction" style="display:none;"></div>
    <div id="view-clubhouse" style="display:none;"></div>
  </div>

  <div id="toast" class="toast"></div>

  <div id="modal-backdrop" class="modal-backdrop" role="dialog" aria-modal="true">
    <div class="modal" id="modal">
      <div class="modal-img-wrap" id="modal-img-wrap">
        <button class="modal-close" id="modal-close" aria-label="Close">✕</button>
      </div>
      <div class="modal-content" id="modal-content"></div>
    </div>
  </div>

  <script>
    const tg = window.Telegram && window.Telegram.WebApp;
    if (tg) {
      tg.ready();
      tg.expand();
      if (tg.setHeaderColor) tg.setHeaderColor("#060b16");
      if (tg.setBackgroundColor) tg.setBackgroundColor("#060b16");
    }

    const params = new URLSearchParams(window.location.search);
    let currentTab = ["vault", "market", "auction", "clubhouse"].includes(params.get("tab")) ? params.get("tab") : "vault";
    let allCards = [];
    let activeFormat = "all";
    let searchQuery = "";
    let currentBalance = 0;
    let auctionPollTimer = null;

    function showToast(msg) {
      const el = document.getElementById("toast");
      el.textContent = msg;
      el.classList.add("show");
      setTimeout(() => el.classList.remove("show"), 3200);
    }

    function setBalance(val) {
      currentBalance = Number(val || 0);
      document.getElementById("balance-chip").textContent = `💳 ${currentBalance.toLocaleString()} 💮`;
    }

    function getInitData() { return tg ? tg.initData : ""; }

    function esc(s) {
      return String(s ?? "").replace(/[&<>"']/g, m => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[m]));
    }

    function safeImageUrl(url) {
      return typeof url === "string" && (url.startsWith("https://") || url.startsWith("http://")) ? url : "";
    }

    function initials(name) {
      return (name || "?").split(/\\s+/).filter(Boolean).slice(0, 2).map(w => w[0].toUpperCase()).join("");
    }

    function fmtCountdown(sec) {
      const s = Math.max(0, Number(sec || 0));
      const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
      if (d > 0) return `${d}d ${h}h ${m}m`;
      return `${h}h ${m}m`;
    }

    const modalBackdrop = document.getElementById("modal-backdrop");
    document.getElementById("modal-close").onclick = () => modalBackdrop.classList.remove("open");
    modalBackdrop.onclick = (e) => { if (e.target === modalBackdrop) modalBackdrop.classList.remove("open"); };

    function openCardModal(card) {
      const imgWrap = document.getElementById("modal-img-wrap");
      const closeBtn = document.getElementById("modal-close");
      imgWrap.innerHTML = "";
      imgWrap.appendChild(closeBtn);
      const safeUrl = safeImageUrl(card.image);
      if (safeUrl) {
        const img = document.createElement("img");
        img.src = safeUrl; img.alt = card.name;
        img.onerror = () => { img.remove(); const fb = document.createElement("div"); fb.className = "portrait-fallback"; fb.textContent = initials(card.name); imgWrap.appendChild(fb); };
        imgWrap.appendChild(img);
      } else {
        const fb = document.createElement("div"); fb.className = "portrait-fallback"; fb.textContent = initials(card.name); imgWrap.appendChild(fb);
      }
      const content = document.getElementById("modal-content");
      content.innerHTML = "";
      const title = document.createElement("h2"); title.className = "modal-title"; title.textContent = card.name.toUpperCase(); content.appendChild(title);
      const addSec = (lblText, valText) => {
        const sec = document.createElement("div"); sec.className = "modal-section";
        const l = document.createElement("div"); l.className = "modal-label"; l.textContent = lblText;
        const v = document.createElement("div"); v.className = "modal-val"; v.textContent = valText;
        sec.appendChild(l); sec.appendChild(v); content.appendChild(sec);
      };
      addSec("Format", card.format_label + (card.count > 1 ? ` (Owned ×${card.count})` : ""));
      addSec("Role", card.role);
      addSec("Batting Positions", (card.suitable_batting_positions && card.suitable_batting_positions.length) ? card.suitable_batting_positions.map(p => `No. ${p}`).join(" | ") : "Lower order");
      if (card.suitable_bowling_styles && card.suitable_bowling_styles.length) addSec("Bowling", card.suitable_bowling_styles.join(", "));
      modalBackdrop.classList.add("open");
    }

    async function apiPost(path, payload) {
      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), 25000);
      try {
        const res = await fetch(path, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ init_data: getInitData(), ...payload }),
          signal: controller.signal,
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "Request failed");
        return data;
      } catch (err) {
        if (err && err.name === "AbortError") {
          throw new Error("Server timed out. Please tap Retry or reopen from DM.");
        }
        throw err;
      } finally {
        clearTimeout(timeoutId);
      }
    }

    function switchTab(tab) {
      currentTab = tab;
      document.querySelectorAll(".nav-btn").forEach(b => b.classList.toggle("active", b.dataset.tab === tab));
      ["vault", "market", "auction", "clubhouse"].forEach(t => {
        document.getElementById(`view-${t}`).style.display = (t === tab) ? "block" : "none";
      });
      if (auctionPollTimer) { clearInterval(auctionPollTimer); auctionPollTimer = null; }
      if (!getInitData()) {
        document.getElementById("title").textContent = "Cricket Arena";
        document.getElementById("status").textContent = "Open via Telegram Web App button (/start, /mycards, or /market in DM).";
      }
      if (tab === "vault") loadCollection();
      if (tab === "market") loadMarket();
      if (tab === "auction") {
        loadAuction();
        auctionPollTimer = setInterval(() => loadAuction(true), 12000);
      }
      if (tab === "clubhouse") loadClubhouse();
    }

    document.querySelectorAll(".nav-btn").forEach(b => { b.onclick = () => switchTab(b.dataset.tab); });

    function renderVaultTabs() {
      const tabsEl = document.getElementById("tabs");
      tabsEl.innerHTML = "";
      const counts = { all: allCards.length, odi: 0, test: 0, t20: 0, ipl: 0 };
      for (const c of allCards) if (counts[c.format] !== undefined) counts[c.format] += 1;
      for (const [key, label] of [["all", "ALL"], ["odi", "ODI"], ["test", "TEST"], ["t20", "T20"], ["ipl", "IPL"]]) {
        const btn = document.createElement("button");
        btn.className = "tab-btn" + (activeFormat === key ? " active" : "");
        btn.textContent = `${label} (${counts[key]})`;
        btn.onclick = () => { activeFormat = key; renderVaultTabs(); renderVaultCards(); };
        tabsEl.appendChild(btn);
      }
    }

    function renderVaultCards() {
      const cardsEl = document.getElementById("cards");
      cardsEl.innerHTML = "";
      const q = searchQuery.trim().toLowerCase();
      const filtered = allCards.filter(c => (activeFormat === "all" || c.format === activeFormat) && (!q || c.name.toLowerCase().includes(q) || c.role.toLowerCase().includes(q)));
      if (!filtered.length) {
        const empty = document.createElement("div"); empty.className = "empty";
        empty.textContent = allCards.length ? "No cards match this filter." : "Your vault is empty. Use /search or Sport Marketplace to collect cards!";
        cardsEl.appendChild(empty); return;
      }
      for (const c of filtered) {
        const cardEl = document.createElement("div"); cardEl.className = "card"; cardEl.dataset.format = c.format;
        cardEl.onclick = () => openCardModal(c);
        const wrap = document.createElement("div"); wrap.className = "portrait-wrap";
        const fmtChip = document.createElement("span"); fmtChip.className = "fmt-chip"; fmtChip.textContent = c.format_label; wrap.appendChild(fmtChip);
        if (c.count > 1) { const cnt = document.createElement("span"); cnt.className = "count-badge"; cnt.textContent = `×${c.count}`; wrap.appendChild(cnt); }
        const safeUrl = safeImageUrl(c.image);
        if (safeUrl) {
          const img = document.createElement("img"); img.src = safeUrl; img.alt = c.name; img.loading = "lazy";
          img.onerror = () => { img.remove(); const fb = document.createElement("div"); fb.className = "portrait-fallback"; fb.textContent = initials(c.name); wrap.appendChild(fb); };
          wrap.appendChild(img);
        } else {
          const fb = document.createElement("div"); fb.className = "portrait-fallback"; fb.textContent = initials(c.name); wrap.appendChild(fb);
        }
        const body = document.createElement("div"); body.className = "card-body";
        body.innerHTML = `<div class="card-name"></div><div class="card-role"></div><div class="card-pos"></div>`;
        body.querySelector(".card-name").textContent = c.name;
        body.querySelector(".card-role").textContent = c.role;
        body.querySelector(".card-pos").textContent = (c.suitable_batting_positions && c.suitable_batting_positions.length) ? ("Bat: " + c.suitable_batting_positions.map(p => `No.${p}`).join(" · ")) : (c.suitable_bowling_styles?.[0] || "Tap to inspect card");
        cardEl.appendChild(wrap); cardEl.appendChild(body); cardsEl.appendChild(cardEl);
      }
    }

    async function loadCollection() {
      const statusEl = document.getElementById("status");
      if (!getInitData()) {
        statusEl.textContent = "Open inside Telegram to access your Vault, Market, Auction & Clubhouse.";
        document.getElementById("cards").innerHTML = `<div class="empty">Telegram Mini App authentication required.</div>`;
        return;
      }
      try {
        const data = await apiPost("/api/webapp/collection", {});
        allCards = data.cards || [];
        setBalance(data.balance);
        document.getElementById("title").textContent = data.user_name ? `${data.user_name}'s Arena` : "Your Cricket Arena";
        statusEl.textContent = `${allCards.length} collected format cards`;
        document.getElementById("controls").style.display = "flex";
        document.getElementById("search").oninput = (e) => { searchQuery = e.target.value || ""; renderVaultCards(); };
        renderVaultTabs(); renderVaultCards();
      } catch (err) { statusEl.textContent = err.message; }
    }

    async function loadMarket() {
      const root = document.getElementById("view-market");
      if (!getInitData()) { root.innerHTML = `<div class="empty">Open inside Telegram to access the Web Sport Marketplace.</div>`; return; }
      try {
        document.getElementById("status").textContent = "Loading Sport Marketplace…";
        const data = await apiPost("/api/webapp/market", {});
        setBalance(data.balance);
        document.getElementById("title").textContent = "Sport Marketplace";
        document.getElementById("status").textContent = `Resets in ${fmtCountdown(data.resets_in_seconds)} (00:00 AM IST)`;
        root.innerHTML = "";
        const banner = document.createElement("div"); banner.className = "banner";
        banner.innerHTML = `<div><b>🏟 Daily Sport Marketplace</b><div class="sub">Resets at 00:00 AM IST (in ${fmtCountdown(data.resets_in_seconds)}) • 800–1,500 💮</div></div>`;
        const rerollBtn = document.createElement("button");
        rerollBtn.className = "btn btn-gold";
        rerollBtn.textContent = `🎲 Reroll Unbought (${Number(data.reroll_cost || 1000).toLocaleString()} 💮)`;
        rerollBtn.onclick = async () => {
          rerollBtn.disabled = true;
          try { await apiPost("/api/webapp/market/reroll", {}); showToast("🎲 Unbought marketplace cards refreshed!"); loadMarket(); }
          catch (err) { showToast("❌ " + err.message); rerollBtn.disabled = false; }
        };
        banner.appendChild(rerollBtn);
        root.appendChild(banner);

        const grid = document.createElement("div"); grid.className = "grid";
        for (const slot of (data.slots || [])) {
          const card = document.createElement("div"); card.className = "card"; card.dataset.format = slot.format;
          const wrap = document.createElement("div"); wrap.className = "portrait-wrap";
          const fc = document.createElement("span"); fc.className = "fmt-chip"; fc.textContent = slot.format_label; wrap.appendChild(fc);
          const safeUrl = safeImageUrl(slot.image);
          if (safeUrl) { const img = document.createElement("img"); img.src = safeUrl; img.alt = slot.name; wrap.appendChild(img); }
          else { const fb = document.createElement("div"); fb.className = "portrait-fallback"; fb.textContent = initials(slot.name); wrap.appendChild(fb); }
          const body = document.createElement("div"); body.className = "card-body";
          body.innerHTML = `<div class="card-name"></div><div class="card-role"></div>`;
          body.querySelector(".card-name").textContent = slot.name;
          body.querySelector(".card-role").textContent = slot.role;
          const buyBtn = document.createElement("button");
          buyBtn.className = slot.purchased ? "btn btn-ghost" : "btn btn-primary";
          buyBtn.style.marginTop = "6px";
          buyBtn.disabled = Boolean(slot.purchased);
          buyBtn.textContent = slot.purchased ? "✅ Purchased" : `🛒 Buy • ${slot.price.toLocaleString()} 💮`;
          buyBtn.onclick = async (e) => {
            e.stopPropagation();
            if (buyBtn.disabled) return;
            buyBtn.disabled = true;
            buyBtn.textContent = "⏳ Buying…";
            try {
              const res = await apiPost("/api/webapp/market/buy", { market_date: data.date, slot_index: slot.slot_index });
              setBalance(res.balance);
              slot.purchased = true;
              buyBtn.className = "btn btn-ghost";
              buyBtn.textContent = "✅ Purchased";
              showToast(`🎉 Signed ${res.card_name} (${res.format_label})!`);
            } catch (err) {
              showToast("❌ " + err.message);
              buyBtn.disabled = false;
              buyBtn.textContent = `🛒 Buy • ${slot.price.toLocaleString()} 💮`;
            }
          };
          body.appendChild(buyBtn);
          card.appendChild(wrap); card.appendChild(body);
          grid.appendChild(card);
        }
        if (!(data.slots || []).length) grid.innerHTML = `<div class="empty">No players in the database yet.</div>`;
        root.appendChild(grid);
      } catch (err) { root.innerHTML = `<div class="empty">${err.message}</div>`; }
    }

    async function loadAuction(silent = false) {
      const root = document.getElementById("view-auction");
      if (!getInitData()) { root.innerHTML = `<div class="empty">Open inside Telegram to bid in the Live Auction Room.</div>`; return; }
      try {
        if (!silent) document.getElementById("status").textContent = "Loading Live Auction Room…";
        const data = await apiPost("/api/webapp/auction", {});
        setBalance(data.balance);
        document.getElementById("title").textContent = "Live Auction Room";
        document.getElementById("status").textContent = `Sun–Sat Weekly • Ends in ${fmtCountdown(data.ends_in_seconds)}`;
        const bidCount = (data.user_bid_contract_ids || []).length;
        root.innerHTML = "";
        const banner = document.createElement("div"); banner.className = "banner";
        banner.innerHTML = `<div><b>🔨 Live Auction Room (Sun–Sat Weekly)</b><div class="sub">10 Contracts • Ends in ${fmtCountdown(data.ends_in_seconds)} • Bids used: <b>${bidCount}/${data.max_contracts_per_user}</b> • Range 1,000–10,000 💮</div></div>`;
        const syncBtn = document.createElement("button"); syncBtn.className = "btn btn-ghost"; syncBtn.textContent = "🔄 Live Sync";
        syncBtn.onclick = () => loadAuction(); banner.appendChild(syncBtn);
        root.appendChild(banner);

        const grid = document.createElement("div"); grid.className = "auction-grid";
        for (const c of (data.contracts || [])) {
          const box = document.createElement("div"); box.className = "auction-card" + (c.is_winning ? " leading" : "");
          const leaderLabel = c.highest_bidder_id ? (c.is_winning ? "👑 YOU ARE LEADING" : `🔥 Leader: ${c.highest_bidder_name || ("User " + c.highest_bidder_id)}`) : "⚪ No bids yet";
          const currentTxt = c.current_bid > 0 ? `${c.current_bid.toLocaleString()} 💮 (${c.bid_count} bids)` : `Base: ${c.base_price.toLocaleString()} 💮`;
          box.innerHTML = `
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
              <b>#${Number(c.slot_number)} ${esc(c.title)}</b>
              <span style="font-size:0.74rem;color:#38bdf8;">4 Cards</span>
            </div>
            <div class="sub">${esc(leaderLabel)}</div>
            <div style="font-size:0.95rem;font-weight:800;color:#fde68a;">Current: ${esc(currentTxt)}</div>
          `;
          if (c.status === "active") {
            const bidRow = document.createElement("div"); bidRow.className = "bid-row";
            const minAmt = c.min_next_bid;
            const input = document.createElement("input");
            input.type = "number"; input.className = "num-input"; input.style.flex = "1"; input.style.minWidth = "110px";
            input.min = minAmt; input.max = c.max_bid; input.value = minAmt;
            const bidBtn = document.createElement("button");
            bidBtn.className = "btn btn-primary";
            bidBtn.disabled = c.is_winning || c.current_bid >= c.max_bid;
            bidBtn.textContent = c.is_winning ? "Leading" : "🔨 Bid";
            bidBtn.onclick = async () => {
              const amt = Number(input.value || minAmt);
              bidBtn.disabled = true;
              try {
                const res = await apiPost("/api/webapp/auction/bid", { contract_id: c.contract_id, amount: amt });
                setBalance(res.balance);
                showToast(`🔨 Bid ${amt.toLocaleString()} 💮 placed on ${c.title}!`);
                loadAuction();
              } catch (err) { showToast("❌ " + err.message); bidBtn.disabled = false; }
            };
            bidRow.appendChild(input); bidRow.appendChild(bidBtn);
            box.appendChild(bidRow);
          } else {
            const closed = document.createElement("div"); closed.className = "sub"; closed.textContent = `Status: ${c.status.toUpperCase()}`; box.appendChild(closed);
          }
          grid.appendChild(box);
        }
        root.appendChild(grid);
      } catch (err) { if (!silent) root.innerHTML = `<div class="empty">${err.message}</div>`; }
    }

    let clubState = null;

    function renderClubhouse() {
      const root = document.getElementById("view-clubhouse");
      if (!clubState) return;
      const squad = clubState.squad;
      const cards = clubState.cards || [];
      const profile = clubState.profile || {};
      const chemPerks = clubState.chemistry_perks || [];
      const leagueErrs = clubState.league_errors || [];
      const clubName = profile.clubhouse_name || "";
      document.getElementById("title").textContent = clubName ? `Clubhouse • ${clubName}` : "Cricket Clubhouse";
      document.getElementById("status").textContent = `XI ${squad.starting_xi.length}/11 • Impact ${squad.impact_player ? 1 : 0}/1 • Subs ${squad.substitutes.length}/4`;
      root.innerHTML = "";

      const profBox = document.createElement("div"); profBox.className = "panel-box";
      if (clubName) {
        profBox.innerHTML = `<b>🔒 Clubhouse Name:</b> <span style="color:#fde68a;font-weight:700;">${esc(clubName)}</span> <span class="sub">(Locked permanently)</span>`;
      } else {
        profBox.innerHTML = `<b>🏟️ Set Your Permanent Clubhouse Name</b> <div class="sub">Unique even without spaces — cannot be changed once saved!</div>`;
        const nameRow = document.createElement("div"); nameRow.className = "bid-row"; nameRow.style.marginTop = "8px";
        const nameInp = document.createElement("input");
        nameInp.type = "text"; nameInp.className = "num-input"; nameInp.style.flex = "1"; nameInp.style.textAlign = "left";
        nameInp.maxLength = 24; nameInp.placeholder = "3-24 letters/numbers/spaces (permanent)";
        const saveClubBtn = document.createElement("button"); saveClubBtn.className = "btn btn-primary"; saveClubBtn.textContent = "Lock Name";
        saveClubBtn.onclick = async () => {
          if (saveClubBtn.disabled) return;
          saveClubBtn.disabled = true;
          saveClubBtn.textContent = "Saving…";
          try {
            const r = await apiPost("/api/webapp/clubhouse/profile", { clubhouse_name: nameInp.value });
            clubState.profile = r.profile;
            showToast("✅ Clubhouse name locked!");
            renderClubhouse();
          } catch (err) {
            showToast("❌ " + err.message);
            saveClubBtn.disabled = false;
            saveClubBtn.textContent = "Lock Name";
          }
        };
        nameRow.appendChild(nameInp); nameRow.appendChild(saveClubBtn);
        profBox.appendChild(nameRow);
      }
      const readyDiv = document.createElement("div"); readyDiv.className = "sub"; readyDiv.style.marginTop = "8px";
      readyDiv.textContent = leagueErrs.length ? ("League Status: " + leagueErrs[0]) : "✅ Ready for 8-Team League Championship!";
      profBox.appendChild(readyDiv);
      if (chemPerks.length) {
        const chemDiv = document.createElement("div"); chemDiv.className = "sub"; chemDiv.style.marginTop = "6px"; chemDiv.style.color = "#86efac";
        chemDiv.textContent = "Chemistry: " + chemPerks.join(" • ");
        profBox.appendChild(chemDiv);
      }
      root.appendChild(profBox);

      const applyMutationState = (res) => {
        clubState.squad = res.squad;
        if (res.chemistry_perks !== undefined) clubState.chemistry_perks = res.chemistry_perks;
        if (res.league_errors !== undefined) clubState.league_errors = res.league_errors;
        renderClubhouse();
      };

      const banner = document.createElement("div"); banner.className = "banner";
      banner.innerHTML = `<div><b>🏏 Cricket Clubhouse Squad (16 Cards)</b><div class="sub">XI (${squad.starting_xi.length}/11) • Impact (${squad.impact_player ? 1 : 0}/1) • Subs (${squad.substitutes.length}/4)</div></div>`;
      const clrBtn = document.createElement("button"); clrBtn.className = "btn btn-danger"; clrBtn.textContent = "🗑 Clear";
      clrBtn.onclick = async () => {
        if (clrBtn.disabled) return;
        clrBtn.disabled = true; clrBtn.textContent = "Clearing…";
        try {
          const res = await apiPost("/api/webapp/clubhouse/clear", {});
          showToast("🧹 Squad cleared");
          applyMutationState(res);
        } catch (err) { showToast("❌ " + err.message); clrBtn.disabled = false; clrBtn.textContent = "🗑 Clear"; }
      };
      banner.appendChild(clrBtn);
      root.appendChild(banner);

      const addSectionBox = (heading, items, clsName) => {
        const box = document.createElement("div"); box.className = `panel-box ${clsName}`;
        box.innerHTML = `<b>${heading}</b>`;
        const list = document.createElement("div"); list.className = "squad-list";
        if (!items.length) list.innerHTML = `<div class="sub">None assigned yet.</div>`;
        for (const item of items) {
          const row = document.createElement("div"); row.className = "squad-row";
          const label = document.createElement("span"); label.textContent = `${item.name} (${item.format.toUpperCase()})`;
          const rm = document.createElement("button"); rm.className = "btn btn-danger"; rm.textContent = "✕";
          rm.onclick = async () => {
            if (rm.disabled) return;
            rm.disabled = true; rm.textContent = "…";
            try {
              const res = await apiPost("/api/webapp/clubhouse/remove", { player_name: item.name, format: item.format });
              applyMutationState(res);
            } catch (err) { showToast("❌ " + err.message); rm.disabled = false; rm.textContent = "✕"; }
          };
          row.appendChild(label); row.appendChild(rm); list.appendChild(row);
        }
        box.appendChild(list); root.appendChild(box);
      };
      addSectionBox(`Starting XI (${squad.starting_xi.length}/11)`, squad.starting_xi, "panel-xi");
      addSectionBox(`⚡ Impact Player (${squad.impact_player ? 1 : 0}/1)`, squad.impact_player ? [squad.impact_player] : [], "panel-impact");
      addSectionBox(`🪑 Substitutes (${squad.substitutes.length}/4)`, squad.substitutes, "panel-sub");

      const keyOf = (item) => `${String(item.name || "").trim().toLowerCase()}|${String(item.format || "").toLowerCase()}`;
      const nameOf = (item) => String(item.name || "").trim().toLowerCase();
      const xiSet = new Set((squad.starting_xi || []).map(keyOf));
      const subSet = new Set((squad.substitutes || []).map(keyOf));
      const impKey = squad.impact_player ? keyOf(squad.impact_player) : "";
      const assignedFmtByName = {};
      for (const it of [...(squad.starting_xi || []), ...(squad.substitutes || []), ...(squad.impact_player ? [squad.impact_player] : [])]) {
        assignedFmtByName[nameOf(it)] = String(it.format || "").toLowerCase();
      }

      const poolBox = document.createElement("div"); poolBox.className = "panel-box";
      poolBox.innerHTML = `<b>Assign Owned Cards to Cricket Squad</b> <span class="sub">(1 format per player)</span>`;
      if (!cards.length) poolBox.innerHTML += `<div class="sub">Collect cards first to assign your Clubhouse squad!</div>`;
      for (const c of cards) {
        const row = document.createElement("div"); row.className = "squad-row";
        const cKey = keyOf(c);
        const lockedFmt = assignedFmtByName[nameOf(c)];
        const samePlayerOtherFmt = Boolean(lockedFmt && lockedFmt !== String(c.format || "").toLowerCase());
        const lbl = document.createElement("span");
        lbl.textContent = `${c.name} (${c.format_label}) — ${c.role}` + (samePlayerOtherFmt ? ` [🔒 ${lockedFmt.toUpperCase()} set]` : "");
        const btns = document.createElement("div"); btns.style.display = "flex"; btns.style.gap = "5px"; btns.style.flexWrap = "wrap";
        const slotDefs = [
          ["xi", xiSet.has(cKey) ? "✓ XI" : "+ XI", "btn-xi", xiSet.has(cKey)],
          ["impact", impKey === cKey ? "✓ Imp" : "+ Imp", "btn-impact", impKey === cKey],
          ["sub", subSet.has(cKey) ? "✓ Sub" : "+ Sub", "btn-sub", subSet.has(cKey)],
        ];
        for (const [st, lblTxt, btnCls, isSet] of slotDefs) {
          const b = document.createElement("button");
          b.className = `btn ${btnCls}${isSet ? " is-set" : ""}`;
          b.textContent = lblTxt;
          b.disabled = samePlayerOtherFmt;
          b.onclick = async () => {
            if (b.disabled) return;
            b.disabled = true; b.textContent = "…";
            try {
              const res = await apiPost("/api/webapp/clubhouse/assign", { slot_type: st, player_name: c.name, format: c.format });
              showToast(`Added ${c.name} (${c.format_label})`);
              applyMutationState(res);
            } catch (err) {
              showToast("❌ " + err.message);
              b.disabled = false; b.textContent = lblTxt;
            }
          };
          btns.appendChild(b);
        }
        row.appendChild(lbl); row.appendChild(btns); poolBox.appendChild(row);
      }
      root.appendChild(poolBox);
    }

    async function loadClubhouse() {
      const root = document.getElementById("view-clubhouse");
      if (!getInitData()) { root.innerHTML = `<div class="empty">Open inside Telegram to manage your Cricket Clubhouse XI.</div>`; return; }
      try {
        document.getElementById("status").textContent = "Loading Clubhouse Squad…";
        clubState = await apiPost("/api/webapp/clubhouse", {});
        renderClubhouse();
      } catch (err) { root.innerHTML = `<div class="empty">${err.message}</div>`; }
    }

    try {
      switchTab(currentTab);
    } catch (bootErr) {
      const statusEl = document.getElementById("status");
      if (statusEl) statusEl.textContent = "Failed initializing Web App: " + (bootErr?.message || bootErr);
    }
  </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
@app.get("/webapp", response_class=HTMLResponse)
async def webapp_page() -> HTMLResponse:
    """Serve the Telegram Mini App frontend."""
    return HTMLResponse(content=_WEBAPP_HTML)


def _verify_webapp_user(init_data: str, cfg: Settings) -> tuple[int, str, str | None]:
    try:
        user_obj = verify_telegram_webapp_init_data(init_data, cfg.telegram_bot_token)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    user_id = int(user_obj["id"])
    username = str(user_obj.get("username") or "").strip() or None
    user_name = str(user_obj.get("first_name") or username or "").strip()
    return user_id, user_name, username


def _require_webapp_db(cfg: Settings) -> PostgresDatabase | None:
    db = _get_db(cfg)
    if db is None and (os.getenv("VERCEL") or os.getenv("RENDER")):
        raise HTTPException(
            status_code=500,
            detail="DATABASE_URL is not configured in hosting Environment Variables.",
        )
    return db


def _enrich_owned_cards(
    owned_cards: list[dict[str, Any]],
    datasets: dict[str, list[dict[str, Any]]],
    cfg: Settings,
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for card in owned_cards:
        fmt = str(card.get("format", "")).casefold()
        name = str(card.get("name", "")).strip()
        target_key = canonical_name_key(name)
        record = next(
            (
                p
                for p in datasets.get(fmt, [])
                if canonical_name_key(str(p.get("name", ""))) == target_key
            ),
            None,
        )
        if record:
            analysis = analyze_player(record, thresholds=cfg.thresholds)
            role = analysis.role
            suitable_bat = analysis.suitable_batting_positions
            primary_bat = analysis.primary_batting_position
            suitable_bowl = analysis.suitable_bowling_styles
            image = str(record.get("image", ""))
        else:
            role = "Player"
            suitable_bat = []
            primary_bat = None
            suitable_bowl = []
            image = ""

        enriched.append(
            {
                "name": name,
                "format": fmt,
                "format_label": FORMAT_LABELS.get(fmt, fmt.upper()),
                "count": int(card.get("count", 1)),
                "role": role,
                "suitable_batting_positions": suitable_bat,
                "primary_batting_position": primary_bat,
                "suitable_bowling_styles": suitable_bowl,
                "image": image,
            }
        )
    return enriched


def _serialize_market_response(
    market: Any, balance: int, purchased: set[int]
) -> dict[str, Any]:
    return {
        "date": market.market_date.isoformat(),
        "resets_in_seconds": seconds_until_ist_midnight(),
        "balance": balance,
        "reroll_cost": MARKET_REROLL_COST,
        "slots": [
            {
                "slot_index": slot.slot_index,
                "name": slot.player_name,
                "format": slot.format,
                "format_label": FORMAT_LABELS.get(slot.format, slot.format.upper()),
                "role": slot.role_label,
                "price": slot.price,
                "purchased": slot.slot_index in purchased,
                "image": str(slot.player_record.get("image", "")),
            }
            for slot in market.slots[:DAILY_MARKET_SLOTS]
        ],
    }


_DATASETS_CACHE: dict[str, tuple[float, dict[str, list[dict[str, Any]]]]] = {}
_DATASETS_CACHE_TTL_SECONDS = 15.0


async def _get_datasets_cached(
    dataset_manager: DatasetManager, cfg: Settings, db: PostgresDatabase | None
) -> dict[str, list[dict[str, Any]]]:
    """Short-TTL in-memory cache of player catalog per store (plus warms MASTER_PLAYERS)."""
    cache_key = f"{'pg:' + str(id(db)) if db is not None else 'fs:' + str(cfg.datasets_dir)}"
    now = time.monotonic()
    hit = _DATASETS_CACHE.get(cache_key)
    if hit is not None and (now - hit[0]) < _DATASETS_CACHE_TTL_SECONDS:
        return hit[1]
    datasets = await dataset_manager.read_all_formats()
    load_master_players(datasets, thresholds=cfg.thresholds)
    _DATASETS_CACHE[cache_key] = (now, datasets)
    return datasets


@app.post("/api/webapp/collection")
async def webapp_collection(body: WebAppAuthRequest) -> JSONResponse:
    """Return the authenticated Telegram user's owned cards & balance (no numeric ratings)."""
    cfg = Settings.from_env()
    user_id, user_name, _ = _verify_webapp_user(body.init_data, cfg)
    db = _require_webapp_db(cfg)

    collection_manager = CollectionManager(
        cards_file=cfg.user_cards_file, db=db, user_store=_shared_user_store
    )
    dataset_manager = DatasetManager(datasets_dir=cfg.datasets_dir, db=db)
    currency_manager = CurrencyManager(
        balances_file=cfg.user_balances_file, db=db, user_store=_shared_user_store
    )

    owned_cards, datasets, balance = await asyncio.gather(
        collection_manager.get_user_cards(user_id),
        _get_datasets_cached(dataset_manager, cfg, db),
        currency_manager.get_balance(user_id),
    )

    return JSONResponse(
        content={
            "user_id": user_id,
            "user_name": user_name,
            "balance": balance,
            "cards": _enrich_owned_cards(owned_cards, datasets, cfg),
        }
    )


@app.post("/api/webapp/market")
async def webapp_market(body: WebAppAuthRequest) -> JSONResponse:
    """Return today's IST 5-card Sport Marketplace for Web UI."""
    cfg = Settings.from_env()
    user_id, _, _ = _verify_webapp_user(body.init_data, cfg)
    db = _require_webapp_db(cfg)

    dataset_manager = DatasetManager(datasets_dir=cfg.datasets_dir, db=db)
    market_manager = MarketManager(market_file=cfg.market_file, db=db)
    currency_manager = CurrencyManager(
        balances_file=cfg.user_balances_file, db=db, user_store=_shared_user_store
    )

    datasets, balance, purchased = await asyncio.gather(
        _get_datasets_cached(dataset_manager, cfg, db),
        currency_manager.get_balance(user_id),
        market_manager.get_user_purchased_slots(user_id, today := current_ist_date()),
    )
    market = await market_manager.get_daily_market(
        datasets, target_date=today, thresholds=cfg.thresholds, user_id=user_id
    )
    return JSONResponse(content=_serialize_market_response(market, balance, purchased))


@app.post("/api/webapp/market/buy")
async def webapp_market_buy(body: WebAppMarketBuyRequest) -> JSONResponse:
    """Purchase a single slot card from today's Web Sport Marketplace."""
    cfg = Settings.from_env()
    user_id, _, username = _verify_webapp_user(body.init_data, cfg)
    db = _require_webapp_db(cfg)

    today = current_ist_date()
    if body.market_date != today.isoformat():
        raise HTTPException(
            status_code=400,
            detail="Today's marketplace refreshed at 00:00 AM IST! Reloading new cards.",
        )

    dataset_manager = DatasetManager(datasets_dir=cfg.datasets_dir, db=db)
    market_manager = MarketManager(market_file=cfg.market_file, db=db)
    currency_manager = CurrencyManager(
        balances_file=cfg.user_balances_file, db=db, user_store=_shared_user_store
    )
    collection_manager = CollectionManager(
        cards_file=cfg.user_cards_file, db=db, user_store=_shared_user_store
    )

    datasets, purchased = await asyncio.gather(
        _get_datasets_cached(dataset_manager, cfg, db),
        market_manager.get_user_purchased_slots(user_id, today),
    )
    market = await market_manager.get_daily_market(
        datasets, target_date=today, thresholds=cfg.thresholds, user_id=user_id
    )
    slot = next((s for s in market.slots if s.slot_index == body.slot_index), None)
    if slot is None:
        raise HTTPException(status_code=404, detail="Marketplace slot not found.")

    if body.slot_index in purchased:
        raise HTTPException(status_code=400, detail="You already bought this card today.")

    spend = await currency_manager.try_spend(user_id, slot.price, username=username)
    if not spend.success:
        raise HTTPException(
            status_code=400,
            detail=f"Not enough Counters! Need {slot.price:,} 💮 (you have {spend.balance:,} 💮).",
        )

    recorded = await market_manager.record_purchase(user_id, today, slot)
    if not recorded:
        await currency_manager.add_cash(user_id, slot.price, username=username)
        raise HTTPException(status_code=400, detail="Already purchased today.")

    try:
        await collection_manager.grant_card(
            user_id, slot.player_name, slot.format, username=username, source="market"
        )
    except CollectionError as exc:
        raise HTTPException(status_code=500, detail="Failed saving card.") from exc

    return JSONResponse(
        content={
            "ok": True,
            "balance": spend.balance,
            "slot_index": slot.slot_index,
            "card_name": slot.player_name,
            "format_label": FORMAT_LABELS.get(slot.format, slot.format.upper()),
        }
    )


@app.post("/api/webapp/market/reroll")
async def webapp_market_reroll(body: WebAppAuthRequest) -> JSONResponse:
    """Spend 1,000 Counters to change unbought cards in today's Web Market."""
    cfg = Settings.from_env()
    user_id, _, username = _verify_webapp_user(body.init_data, cfg)
    db = _require_webapp_db(cfg)

    today = current_ist_date()
    dataset_manager = DatasetManager(datasets_dir=cfg.datasets_dir, db=db)
    market_manager = MarketManager(market_file=cfg.market_file, db=db)
    currency_manager = CurrencyManager(
        balances_file=cfg.user_balances_file, db=db, user_store=_shared_user_store
    )

    datasets, purchased = await asyncio.gather(
        _get_datasets_cached(dataset_manager, cfg, db),
        market_manager.get_user_purchased_slots(user_id, today),
    )
    current_market = await market_manager.get_daily_market(
        datasets, target_date=today, thresholds=cfg.thresholds, user_id=user_id
    )
    if not current_market.slots:
        raise HTTPException(status_code=400, detail="No marketplace cards available.")
    if len(purchased) >= len(current_market.slots):
        raise HTTPException(
            status_code=400, detail="You already purchased all cards today!"
        )

    spend = await currency_manager.try_spend(
        user_id, MARKET_REROLL_COST, username=username
    )
    if not spend.success:
        raise HTTPException(
            status_code=400,
            detail=f"Need {MARKET_REROLL_COST:,} 💮 to reroll unbought cards (you have {spend.balance:,} 💮).",
        )

    try:
        rerolled = await market_manager.reroll_unbought_slots(
            user_id,
            datasets,
            target_date=today,
            purchased_slots=purchased,
            thresholds=cfg.thresholds,
        )
    except Exception as exc:
        await currency_manager.add_cash(user_id, MARKET_REROLL_COST, username=username)
        raise HTTPException(status_code=500, detail="Reroll failed; refunded.") from exc

    return JSONResponse(
        content=_serialize_market_response(rerolled, spend.balance, purchased)
    )


@app.post("/api/webapp/auction")
async def webapp_auction(body: WebAppAuthRequest) -> JSONResponse:
    """Return this week's 10 Live Auction Room contracts and user's bid state."""
    cfg = Settings.from_env()
    user_id, _, _ = _verify_webapp_user(body.init_data, cfg)
    db = _require_webapp_db(cfg)

    auction_manager = AuctionManager(auctions_file=cfg.auctions_file, db=db)
    currency_manager = CurrencyManager(
        balances_file=cfg.user_balances_file, db=db, user_store=_shared_user_store
    )
    auction_manager.ensure_initialized()

    await auction_manager.settle_ended_auctions()
    (week_key, starts_at, ends_at, contracts), balance = await asyncio.gather(
        auction_manager.get_weekly_contracts(),
        currency_manager.get_balance(user_id),
    )
    user_cids = await auction_manager.get_user_bid_contracts(user_id, week_key)
    from services.search_manager import datetime, timezone

    ends_in = max(
        0,
        int((ends_at.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()),
    )

    return JSONResponse(
        content={
            "week_key": week_key.isoformat(),
            "starts_at": starts_at.isoformat(),
            "ends_at": ends_at.isoformat(),
            "ends_in_seconds": ends_in,
            "balance": balance,
            "min_bid": MIN_BID_AMOUNT,
            "max_bid": MAX_BID_AMOUNT,
            "max_contracts_per_user": MAX_USER_CONTRACTS_PER_WEEK,
            "user_bid_contract_ids": sorted(user_cids),
            "contracts": [c.to_public_dict(viewer_id=user_id) for c in contracts],
        }
    )


@app.post("/api/webapp/auction/bid")
async def webapp_auction_bid(body: WebAppAuctionBidRequest) -> JSONResponse:
    """Place a live multiplayer bid in the Web Auction Room (1k–10k 💮, max 4 contracts)."""
    cfg = Settings.from_env()
    user_id, user_name, username = _verify_webapp_user(body.init_data, cfg)
    db = _require_webapp_db(cfg)

    auction_manager = AuctionManager(auctions_file=cfg.auctions_file, db=db)
    currency_manager = CurrencyManager(
        balances_file=cfg.user_balances_file, db=db, user_store=_shared_user_store
    )

    outcome = await auction_manager.place_bid(
        body.contract_id,
        user_id,
        body.amount,
        bidder_name=username or user_name or f"User {user_id}",
        currency_manager=currency_manager,
    )
    if not outcome.success or outcome.contract is None:
        raise HTTPException(status_code=400, detail=outcome.error or "Bid rejected.")

    return JSONResponse(
        content={
            "ok": True,
            "balance": outcome.new_balance,
            "contract": outcome.contract.to_public_dict(viewer_id=user_id),
            "user_bid_contracts_count": outcome.user_bid_contracts_count,
        }
    )


async def _clubhouse_state_payload(
    user_id: int,
    *,
    clubhouse_manager: ClubhouseManager,
    dataset_manager: DatasetManager,
    cfg: Settings,
    db: PostgresDatabase | None,
    squad: Any | None = None,
    profile: Any | None = None,
) -> dict[str, Any]:
    datasets = await _get_datasets_cached(dataset_manager, cfg, db)
    val = await clubhouse_manager.validate_league_squad(
        user_id,
        dataset_manager=dataset_manager,
        datasets=datasets,
        profile=profile,
        squad=squad,
    )
    chem = detect_team_chemistry(val["xi_records"])
    return {
        "ok": True,
        "squad": val["squad"].to_dict(),
        "profile": val["profile"].to_dict() if val["profile"] else None,
        "chemistry_perks": chem["perks"],
        "league_ready": val["valid"],
        "league_errors": val["errors"],
    }


@app.post("/api/webapp/clubhouse")
async def webapp_clubhouse(body: WebAppAuthRequest) -> JSONResponse:
    """Return user's Cricket Clubhouse squad, profile, chemistry perks, and owned cards."""
    cfg = Settings.from_env()
    user_id, _, _ = _verify_webapp_user(body.init_data, cfg)
    db = _require_webapp_db(cfg)

    clubhouse_manager = ClubhouseManager(
        clubhouse_file=cfg.user_clubhouse_file,
        profiles_file=cfg.user_profiles_file,
        db=db,
        user_store=_shared_user_store,
    )
    collection_manager = CollectionManager(
        cards_file=cfg.user_cards_file, db=db, user_store=_shared_user_store
    )
    dataset_manager = DatasetManager(datasets_dir=cfg.datasets_dir, db=db)

    profile, squad, owned_cards, datasets = await asyncio.gather(
        clubhouse_manager.get_profile(user_id),
        clubhouse_manager.get_squad(user_id),
        collection_manager.get_user_cards(user_id),
        _get_datasets_cached(dataset_manager, cfg, db),
    )
    state = await _clubhouse_state_payload(
        user_id,
        clubhouse_manager=clubhouse_manager,
        dataset_manager=dataset_manager,
        cfg=cfg,
        db=db,
        squad=squad,
        profile=profile,
    )
    state["cards"] = _enrich_owned_cards(owned_cards, datasets, cfg)
    return JSONResponse(content=state)


@app.post("/api/webapp/clubhouse/profile")
async def webapp_clubhouse_profile(body: WebAppClubhouseNameRequest) -> JSONResponse:
    """Set permanent, space-insensitive unique Clubhouse Name once from Web App."""
    cfg = Settings.from_env()
    user_id, user_name, username = _verify_webapp_user(body.init_data, cfg)
    db = _require_webapp_db(cfg)

    clubhouse_manager = ClubhouseManager(
        clubhouse_file=cfg.user_clubhouse_file,
        profiles_file=cfg.user_profiles_file,
        db=db,
        user_store=_shared_user_store,
    )
    try:
        profile = await clubhouse_manager.set_clubhouse_name(
            user_id, body.clubhouse_name, username=username or user_name
        )
    except ClubhouseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(content={"ok": True, "profile": profile.to_dict()})


@app.post("/api/webapp/clubhouse/assign")
async def webapp_clubhouse_assign(body: WebAppClubhouseAssignRequest) -> JSONResponse:
    """Assign an owned card into Cricket Starting XI (11), Impact Player (1), or Substitutes (4)."""
    cfg = Settings.from_env()
    user_id, _, _ = _verify_webapp_user(body.init_data, cfg)
    db = _require_webapp_db(cfg)

    clubhouse_manager = ClubhouseManager(
        clubhouse_file=cfg.user_clubhouse_file,
        profiles_file=cfg.user_profiles_file,
        db=db,
        user_store=_shared_user_store,
    )
    collection_manager = CollectionManager(
        cards_file=cfg.user_cards_file, db=db, user_store=_shared_user_store
    )
    dataset_manager = DatasetManager(datasets_dir=cfg.datasets_dir, db=db)
    owned_cards = await collection_manager.get_user_cards(user_id)

    try:
        squad = await clubhouse_manager.assign_card(
            user_id,
            slot_type=body.slot_type,
            player_name=body.player_name,
            fmt=body.format,
            owned_cards=owned_cards,
        )
    except ClubhouseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    state = await _clubhouse_state_payload(
        user_id,
        clubhouse_manager=clubhouse_manager,
        dataset_manager=dataset_manager,
        cfg=cfg,
        db=db,
        squad=squad,
    )
    return JSONResponse(content=state)


@app.post("/api/webapp/clubhouse/remove")
async def webapp_clubhouse_remove(body: WebAppClubhouseCardRequest) -> JSONResponse:
    """Remove a card from the user's Cricket Clubhouse squad."""
    cfg = Settings.from_env()
    user_id, _, _ = _verify_webapp_user(body.init_data, cfg)
    db = _require_webapp_db(cfg)

    clubhouse_manager = ClubhouseManager(
        clubhouse_file=cfg.user_clubhouse_file,
        profiles_file=cfg.user_profiles_file,
        db=db,
        user_store=_shared_user_store,
    )
    dataset_manager = DatasetManager(datasets_dir=cfg.datasets_dir, db=db)
    squad = await clubhouse_manager.remove_card(
        user_id, player_name=body.player_name, fmt=body.format
    )
    state = await _clubhouse_state_payload(
        user_id,
        clubhouse_manager=clubhouse_manager,
        dataset_manager=dataset_manager,
        cfg=cfg,
        db=db,
        squad=squad,
    )
    return JSONResponse(content=state)


@app.post("/api/webapp/clubhouse/clear")
async def webapp_clubhouse_clear(body: WebAppAuthRequest) -> JSONResponse:
    """Clear the user's Cricket Clubhouse squad."""
    cfg = Settings.from_env()
    user_id, _, _ = _verify_webapp_user(body.init_data, cfg)
    db = _require_webapp_db(cfg)

    clubhouse_manager = ClubhouseManager(
        clubhouse_file=cfg.user_clubhouse_file,
        profiles_file=cfg.user_profiles_file,
        db=db,
        user_store=_shared_user_store,
    )
    dataset_manager = DatasetManager(datasets_dir=cfg.datasets_dir, db=db)
    squad = await clubhouse_manager.clear_squad(user_id)
    state = await _clubhouse_state_payload(
        user_id,
        clubhouse_manager=clubhouse_manager,
        dataset_manager=dataset_manager,
        cfg=cfg,
        db=db,
        squad=squad,
    )
    return JSONResponse(content=state)
