"""Vercel serverless FastAPI entry point: Telegram webhook, health check, and Web App."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import sys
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
from services.collection_manager import CollectionManager
from services.database import DatabaseError, PostgresDatabase
from services.dataset_manager import DatasetManager
from services.role_detection import analyze_player
from utils.validators import canonical_name_key

logger = logging.getLogger(__name__)

_settings = Settings.from_env()
configure_logging(_settings)

_db_instance: PostgresDatabase | None = None
_loop_apps: dict[int, tuple[str, Any]] = {}


def set_shared_db(db: PostgresDatabase | None) -> None:
    """Allow `main.py` (Wispbyte/polling+web) to share its PostgresDatabase pool with FastAPI."""
    global _db_instance
    if db is not None:
        _db_instance = db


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

    tg_app = build_application(cfg, serverless=True, db=db)
    await tg_app.initialize()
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
  <title>Cricket Card Vault</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root {
      --bg-base: #060b16;
      --bg-card: rgba(15, 24, 42, 0.84);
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
    .shell {
      max-width: 960px;
      margin: 0 auto;
      padding: 18px 14px 44px;
    }
    .hero {
      background: linear-gradient(135deg, rgba(17, 29, 51, 0.88), rgba(10, 18, 34, 0.92));
      border: 1px solid var(--border-subtle);
      border-radius: 18px;
      padding: 16px 18px;
      backdrop-filter: blur(14px);
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.35);
      margin-bottom: 14px;
    }
    .hero-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
    }
    .brand-icon {
      width: 38px; height: 38px;
      border-radius: 12px;
      display: grid; place-items: center;
      background: linear-gradient(135deg, rgba(16, 185, 129, 0.25), rgba(56, 189, 248, 0.25));
      border: 1px solid rgba(16, 185, 129, 0.35);
      font-size: 1.2rem;
    }
    h1 { font-size: 1.18rem; margin: 0; letter-spacing: 0.01em; }
    .sub { font-size: 0.84rem; color: var(--text-muted); margin-top: 2px; }
    .stats-row {
      display: flex;
      gap: 8px;
      margin-top: 12px;
      flex-wrap: wrap;
    }
    .stat-pill {
      padding: 5px 11px;
      border-radius: 999px;
      font-size: 0.78rem;
      font-weight: 600;
      background: rgba(255, 255, 255, 0.05);
      border: 1px solid var(--border-subtle);
      color: #e2e8f0;
    }
    .controls {
      display: flex;
      flex-direction: column;
      gap: 10px;
      margin-bottom: 16px;
    }
    .search-input {
      width: 100%;
      padding: 11px 14px;
      border-radius: 12px;
      border: 1px solid var(--border-subtle);
      background: rgba(15, 23, 42, 0.85);
      color: var(--text-primary);
      font-size: 0.92rem;
      outline: none;
    }
    .search-input:focus {
      border-color: rgba(16, 185, 129, 0.65);
      box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.14);
    }
    .tabs {
      display: flex;
      gap: 8px;
      overflow-x: auto;
      padding-bottom: 2px;
      scrollbar-width: none;
    }
    .tabs::-webkit-scrollbar { display: none; }
    .tab-btn {
      flex: 0 0 auto;
      padding: 7px 14px;
      border-radius: 999px;
      border: 1px solid var(--border-subtle);
      background: rgba(15, 23, 42, 0.78);
      color: var(--text-muted);
      font-size: 0.8rem;
      font-weight: 700;
      cursor: pointer;
      transition: all 0.16s ease;
    }
    .tab-btn.active {
      color: #06101d;
      background: linear-gradient(135deg, #34d399, #38bdf8);
      border-color: transparent;
    }
    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(158px, 1fr));
      gap: 13px;
    }
    .card {
      position: relative;
      background: var(--bg-card);
      border: 1px solid var(--border-subtle);
      border-radius: 16px;
      overflow: hidden;
      cursor: pointer;
      transition: transform 0.18s ease, border-color 0.18s ease, box-shadow 0.18s ease;
      backdrop-filter: blur(10px);
      display: flex;
      flex-direction: column;
    }
    .card:hover, .card:active {
      transform: translateY(-2px);
      border-color: rgba(255, 255, 255, 0.28);
      box-shadow: 0 12px 26px rgba(0, 0, 0, 0.45);
    }
    .card::before {
      content: "";
      height: 3px;
      width: 100%;
      display: block;
      background: var(--fmt-color, var(--accent-green));
    }
    .card[data-format="odi"] { --fmt-color: var(--fmt-odi); }
    .card[data-format="test"] { --fmt-color: var(--fmt-test); }
    .card[data-format="t20"] { --fmt-color: var(--fmt-t20); }
    .card[data-format="ipl"] { --fmt-color: var(--fmt-ipl); }

    .portrait-wrap {
      position: relative;
      width: 100%;
      aspect-ratio: 4 / 4.4;
      background: radial-gradient(circle at 50% 35%, rgba(51, 65, 85, 0.55), rgba(8, 13, 25, 0.96));
      overflow: hidden;
    }
    .portrait-wrap img {
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }
    .portrait-wrap::after {
      content: "";
      position: absolute;
      inset: 0;
      background: linear-gradient(to top, rgba(10, 17, 32, 0.92) 0%, rgba(10, 17, 32, 0.15) 42%, transparent 100%);
      pointer-events: none;
    }
    .portrait-fallback {
      width: 100%; height: 100%;
      display: grid; place-items: center;
      font-size: 2rem; font-weight: 800; color: rgba(248, 250, 252, 0.45);
    }
    .count-badge {
      position: absolute;
      top: 8px; right: 8px;
      z-index: 2;
      padding: 3px 8px;
      border-radius: 999px;
      font-size: 0.72rem;
      font-weight: 800;
      background: rgba(6, 11, 22, 0.82);
      border: 1px solid rgba(255, 255, 255, 0.22);
      color: #f8fafc;
    }
    .fmt-chip {
      position: absolute;
      top: 8px; left: 8px;
      z-index: 2;
      padding: 3px 8px;
      border-radius: 8px;
      font-size: 0.68rem;
      font-weight: 800;
      letter-spacing: 0.04em;
      background: var(--fmt-color, var(--accent-green));
      color: #06101d;
    }
    .card-body {
      padding: 10px 11px 12px;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .card-name {
      font-weight: 800;
      font-size: 0.94rem;
      line-height: 1.25;
      color: #f8fafc;
    }
    .card-role {
      font-size: 0.75rem;
      font-weight: 600;
      color: var(--fmt-color, #34d399);
      text-transform: uppercase;
      letter-spacing: 0.03em;
    }
    .card-pos {
      font-size: 0.74rem;
      color: var(--text-muted);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .empty {
      grid-column: 1 / -1;
      text-align: center;
      padding: 36px 18px;
      border-radius: 16px;
      background: var(--bg-card);
      border: 1px dashed var(--border-subtle);
      color: var(--text-muted);
      line-height: 1.5;
    }
    .modal-backdrop {
      position: fixed;
      inset: 0;
      background: rgba(2, 6, 16, 0.78);
      backdrop-filter: blur(8px);
      display: none;
      align-items: center;
      justify-content: center;
      padding: 16px;
      z-index: 50;
    }
    .modal-backdrop.open { display: flex; }
    .modal {
      width: 100%;
      max-width: 390px;
      border-radius: 20px;
      overflow: hidden;
      background: #0d1629;
      border: 1px solid rgba(255, 255, 255, 0.18);
      box-shadow: 0 24px 55px rgba(0, 0, 0, 0.65);
      max-height: 90vh;
      overflow-y: auto;
    }
    .modal-img-wrap {
      position: relative;
      width: 100%;
      aspect-ratio: 4 / 3.8;
      background: #070d1a;
    }
    .modal-img-wrap img { width: 100%; height: 100%; object-fit: cover; display: block; }
    .modal-close {
      position: absolute;
      top: 10px; right: 10px;
      width: 34px; height: 34px;
      border-radius: 999px;
      border: 1px solid rgba(255, 255, 255, 0.25);
      background: rgba(6, 11, 22, 0.78);
      color: #fff;
      font-size: 1.1rem;
      cursor: pointer;
    }
    .modal-content { padding: 16px 18px 20px; }
    .modal-title { font-size: 1.25rem; font-weight: 800; margin: 0 0 6px; }
    .modal-section { margin-top: 12px; }
    .modal-label {
      font-size: 0.72rem;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--text-muted);
      font-weight: 700;
      margin-bottom: 4px;
    }
    .modal-val { font-size: 0.92rem; color: #f1f5f9; font-weight: 600; line-height: 1.4; }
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
      </div>
      <div id="stats-row" class="stats-row" style="display:none;"></div>
    </div>

    <div class="controls" id="controls" style="display:none;">
      <input id="search" class="search-input" type="search" placeholder="Search cricketer name or role…" />
      <div id="tabs" class="tabs"></div>
    </div>

    <div id="cards" class="grid"></div>
  </div>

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

    let allCards = [];
    let activeFormat = "all";
    let searchQuery = "";

    const modalBackdrop = document.getElementById("modal-backdrop");
    document.getElementById("modal-close").onclick = () => modalBackdrop.classList.remove("open");
    modalBackdrop.onclick = (e) => {
      if (e.target === modalBackdrop) modalBackdrop.classList.remove("open");
    };

    function safeImageUrl(url) {
      return typeof url === "string" && (url.startsWith("https://") || url.startsWith("http://")) ? url : "";
    }

    function initials(name) {
      return (name || "?").split(/\\s+/).filter(Boolean).slice(0, 2).map(w => w[0].toUpperCase()).join("");
    }

    function openCardModal(card) {
      const imgWrap = document.getElementById("modal-img-wrap");
      const closeBtn = document.getElementById("modal-close");
      imgWrap.innerHTML = "";
      imgWrap.appendChild(closeBtn);

      const safeUrl = safeImageUrl(card.image);
      if (safeUrl) {
        const img = document.createElement("img");
        img.src = safeUrl;
        img.alt = card.name;
        img.onerror = () => {
          img.remove();
          const fb = document.createElement("div");
          fb.className = "portrait-fallback";
          fb.textContent = initials(card.name);
          imgWrap.appendChild(fb);
        };
        imgWrap.appendChild(img);
      } else {
        const fb = document.createElement("div");
        fb.className = "portrait-fallback";
        fb.textContent = initials(card.name);
        imgWrap.appendChild(fb);
      }

      const content = document.getElementById("modal-content");
      content.innerHTML = "";

      const title = document.createElement("h2");
      title.className = "modal-title";
      title.textContent = card.name.toUpperCase();
      content.appendChild(title);

      const addSection = (label, value) => {
        const sec = document.createElement("div");
        sec.className = "modal-section";
        const lbl = document.createElement("div");
        lbl.className = "modal-label";
        lbl.textContent = label;
        const val = document.createElement("div");
        val.className = "modal-val";
        val.textContent = value;
        sec.appendChild(lbl);
        sec.appendChild(val);
        content.appendChild(sec);
      };

      addSection("Format", card.format_label + (card.count > 1 ? ` (Owned ×${card.count})` : ""));
      addSection("Role", card.role);

      if (card.suitable_batting_positions && card.suitable_batting_positions.length) {
        const posList = card.suitable_batting_positions.map(p => `No. ${p}`).join(" | ");
        const primaryNote = card.primary_batting_position ? ` (Primary: No. ${card.primary_batting_position})` : "";
        addSection("Batting Positions", posList + primaryNote);
      } else {
        addSection("Batting Positions", "Lower order");
      }

      if (card.suitable_bowling_styles && card.suitable_bowling_styles.length) {
        addSection("Bowling", card.suitable_bowling_styles.join(", "));
      }

      modalBackdrop.classList.add("open");
    }

    function renderTabs() {
      const tabsEl = document.getElementById("tabs");
      tabsEl.innerHTML = "";
      const counts = { all: allCards.length, odi: 0, test: 0, t20: 0, ipl: 0 };
      for (const c of allCards) {
        if (counts[c.format] !== undefined) counts[c.format] += 1;
      }
      const items = [
        ["all", "ALL"],
        ["odi", "ODI"],
        ["test", "TEST"],
        ["t20", "T20"],
        ["ipl", "IPL"],
      ];
      for (const [key, label] of items) {
        const btn = document.createElement("button");
        btn.className = "tab-btn" + (activeFormat === key ? " active" : "");
        btn.textContent = `${label} (${counts[key]})`;
        btn.onclick = () => {
          activeFormat = key;
          renderTabs();
          renderCards();
        };
        tabsEl.appendChild(btn);
      }
    }

    function renderCards() {
      const cardsEl = document.getElementById("cards");
      cardsEl.innerHTML = "";
      const q = searchQuery.trim().toLowerCase();
      const filtered = allCards.filter(c => {
        if (activeFormat !== "all" && c.format !== activeFormat) return false;
        if (q && !c.name.toLowerCase().includes(q) && !c.role.toLowerCase().includes(q)) return false;
        return true;
      });

      if (!filtered.length) {
        const empty = document.createElement("div");
        empty.className = "empty";
        empty.textContent = allCards.length
          ? "No cards match this filter."
          : "Your vault is empty. Use /search or chat in groups for 100-message drops to claim cards!";
        cardsEl.appendChild(empty);
        return;
      }

      for (const c of filtered) {
        const cardEl = document.createElement("div");
        cardEl.className = "card";
        cardEl.dataset.format = c.format;
        cardEl.onclick = () => openCardModal(c);

        const wrap = document.createElement("div");
        wrap.className = "portrait-wrap";

        const fmtChip = document.createElement("span");
        fmtChip.className = "fmt-chip";
        fmtChip.textContent = c.format_label;
        wrap.appendChild(fmtChip);

        if (c.count > 1) {
          const cnt = document.createElement("span");
          cnt.className = "count-badge";
          cnt.textContent = `×${c.count}`;
          wrap.appendChild(cnt);
        }

        const safeUrl = safeImageUrl(c.image);
        if (safeUrl) {
          const img = document.createElement("img");
          img.src = safeUrl;
          img.alt = c.name;
          img.loading = "lazy";
          img.onerror = () => {
            img.remove();
            const fb = document.createElement("div");
            fb.className = "portrait-fallback";
            fb.textContent = initials(c.name);
            wrap.appendChild(fb);
          };
          wrap.appendChild(img);
        } else {
          const fb = document.createElement("div");
          fb.className = "portrait-fallback";
          fb.textContent = initials(c.name);
          wrap.appendChild(fb);
        }

        const body = document.createElement("div");
        body.className = "card-body";

        const nameEl = document.createElement("div");
        nameEl.className = "card-name";
        nameEl.textContent = c.name;

        const roleEl = document.createElement("div");
        roleEl.className = "card-role";
        roleEl.textContent = c.role;

        const posEl = document.createElement("div");
        posEl.className = "card-pos";
        if (c.suitable_batting_positions && c.suitable_batting_positions.length) {
          posEl.textContent = "Bat: " + c.suitable_batting_positions.map(p => `No.${p}`).join(" · ");
        } else if (c.suitable_bowling_styles && c.suitable_bowling_styles.length) {
          posEl.textContent = c.suitable_bowling_styles[0];
        } else {
          posEl.textContent = "Tap to inspect card";
        }

        body.appendChild(nameEl);
        body.appendChild(roleEl);
        body.appendChild(posEl);
        cardEl.appendChild(wrap);
        cardEl.appendChild(body);
        cardsEl.appendChild(cardEl);
      }
    }

    async function loadCollection() {
      const statusEl = document.getElementById("status");
      const cardsEl = document.getElementById("cards");
      const initData = tg ? tg.initData : "";
      if (!initData) {
        statusEl.textContent = "Open this Mini App inside Telegram via /mycards or the bot menu button.";
        const empty = document.createElement("div");
        empty.className = "empty";
        empty.textContent = "Telegram authentication is required so each user sees their own private card vault.";
        cardsEl.appendChild(empty);
        return;
      }

      try {
        const res = await fetch("/api/webapp/collection", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ init_data: initData }),
        });
        const data = await res.json();
        if (!res.ok) {
          statusEl.textContent = data.detail || "Authentication failed.";
          return;
        }
        allCards = data.cards || [];
        const userLabel = data.user_name ? `${data.user_name}'s Vault` : "Your Card Vault";
        document.getElementById("title").textContent = userLabel;
        statusEl.textContent = "Tap any card to open its full Flex Card";

        const uniquePlayers = new Set(allCards.map(c => c.name.toLowerCase())).size;
        const totalCopies = allCards.reduce((sum, c) => sum + (c.count || 1), 0);
        const statsRow = document.getElementById("stats-row");
        statsRow.style.display = "flex";
        statsRow.innerHTML = "";
        for (const text of [
          `${uniquePlayers} Cricketer${uniquePlayers === 1 ? "" : "s"}`,
          `${allCards.length} Format Card${allCards.length === 1 ? "" : "s"}`,
          `${totalCopies} Total Owned`,
        ]) {
          const pill = document.createElement("span");
          pill.className = "stat-pill";
          pill.textContent = text;
          statsRow.appendChild(pill);
        }

        document.getElementById("controls").style.display = "flex";
        document.getElementById("search").addEventListener("input", (e) => {
          searchQuery = e.target.value || "";
          renderCards();
        });

        renderTabs();
        renderCards();
      } catch (err) {
        statusEl.textContent = "Network error loading cards.";
      }
    }
    loadCollection();
  </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
@app.get("/webapp", response_class=HTMLResponse)
async def webapp_page() -> HTMLResponse:
    """Serve the Telegram Mini App frontend."""
    return HTMLResponse(content=_WEBAPP_HTML)


@app.post("/api/webapp/collection")
async def webapp_collection(body: WebAppAuthRequest) -> JSONResponse:
    """Return the authenticated Telegram user's owned cards (without internal ratings)."""
    cfg = Settings.from_env()
    try:
        user_obj = verify_telegram_webapp_init_data(body.init_data, cfg.telegram_bot_token)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    user_id = int(user_obj["id"])
    user_name = str(user_obj.get("first_name") or user_obj.get("username") or "").strip()
    db = _get_db(cfg)
    if db is None and (os.getenv("VERCEL") or os.getenv("RENDER")):
        raise HTTPException(
            status_code=500,
            detail="DATABASE_URL is not configured in hosting Environment Variables.",
        )
    collection_manager = CollectionManager(cards_file=cfg.user_cards_file, db=db)
    dataset_manager = DatasetManager(datasets_dir=cfg.datasets_dir, db=db)

    owned_cards = await collection_manager.get_user_cards(user_id)
    datasets = await dataset_manager.read_all_formats()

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

    return JSONResponse(
        content={"user_id": user_id, "user_name": user_name, "cards": enriched}
    )
