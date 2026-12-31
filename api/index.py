"""Vercel serverless FastAPI entry point: Telegram webhook, health check, and Web App."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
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

logger = logging.getLogger(__name__)

_settings = Settings.from_env()
configure_logging(_settings)

_db_instance: PostgresDatabase | None = None
_loop_apps: dict[int, tuple[str, Any]] = {}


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


@app.get("/")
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
    return JSONResponse(
        content={
            "status": "ok",
            "service": "cricket-player-db-bot",
            "database": db_status,
            "webhook_endpoint": "/api/webhook",
            "webapp_endpoint": "/webapp",
        }
    )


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
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Cricket Cards Mini App</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      margin: 0; padding: 16px;
      background: var(--tg-theme-bg-color, #0f172a);
      color: var(--tg-theme-text-color, #f8fafc);
    }
    h1 { font-size: 1.25rem; margin: 0 0 8px; }
    .sub { font-size: 0.9rem; opacity: 0.75; margin-bottom: 16px; }
    .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr)); gap: 12px; }
    .card {
      background: var(--tg-theme-secondary-bg-color, #1e293b);
      border-radius: 12px; overflow: hidden; padding: 10px;
      box-shadow: 0 2px 8px rgba(0,0,0,0.2);
    }
    .card img { width: 100%; height: 150px; object-fit: cover; border-radius: 8px; background: #0b1120; }
    .name { font-weight: 700; margin-top: 8px; font-size: 0.95rem; }
    .meta { font-size: 0.8rem; opacity: 0.85; margin-top: 4px; }
    .badge {
      display: inline-block; padding: 2px 6px; border-radius: 6px;
      background: var(--tg-theme-button-color, #2563eb);
      color: var(--tg-theme-button-text-color, #fff);
      font-size: 0.72rem; font-weight: 600; margin-top: 6px;
    }
    .empty { opacity: 0.75; padding: 24px 0; text-align: center; }
  </style>
</head>
<body>
  <h1>My Cricket Cards</h1>
  <div id="status" class="sub">Loading your collection…</div>
  <div id="cards" class="grid"></div>
  <script>
    const tg = window.Telegram && window.Telegram.WebApp;
    if (tg) { tg.ready(); tg.expand(); }

    async function loadCollection() {
      const statusEl = document.getElementById("status");
      const cardsEl = document.getElementById("cards");
      const initData = tg ? tg.initData : "";
      if (!initData) {
        statusEl.textContent = "Open this page inside Telegram to view your owned cards.";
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
        statusEl.textContent = `${data.cards.length} owned card(s)`;
        if (!data.cards.length) {
          cardsEl.innerHTML = '<div class="empty">No cards yet. Chat in groups to catch drops!</div>';
          return;
        }
        cardsEl.innerHTML = data.cards.map(c => `
          <div class="card">
            ${c.image ? `<img src="${c.image}" alt="${c.name}" />` : ""}
            <div class="name">${c.name}</div>
            <span class="badge">${c.format_label}${c.count > 1 ? " ×" + c.count : ""}</span>
            <div class="meta">${c.role}</div>
          </div>
        `).join("");
      } catch (err) {
        statusEl.textContent = "Network error loading cards.";
      }
    }
    loadCollection();
  </script>
</body>
</html>
"""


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
    db = _get_db(cfg)
    collection_manager = CollectionManager(cards_file=cfg.user_cards_file, db=db)
    dataset_manager = DatasetManager(datasets_dir=cfg.datasets_dir, db=db)

    owned_cards = await collection_manager.get_user_cards(user_id)
    datasets = await dataset_manager.read_all_formats()

    enriched: list[dict[str, Any]] = []
    for card in owned_cards:
        fmt = str(card.get("format", "")).casefold()
        name = str(card.get("name", "")).strip()
        record = next(
            (p for p in datasets.get(fmt, []) if p.get("name", "").casefold() == name.casefold()),
            None,
        )
        role = analyze_player(record, thresholds=cfg.thresholds).role if record else "Player"
        image = str(record.get("image", "")) if record else ""
        enriched.append(
            {
                "name": html.escape(name),
                "format": fmt,
                "format_label": FORMAT_LABELS.get(fmt, fmt.upper()),
                "count": int(card.get("count", 1)),
                "role": html.escape(role),
                "image": html.escape(image),
            }
        )

    return JSONResponse(content={"user_id": user_id, "cards": enriched})
