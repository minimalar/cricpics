"""Tests for Vercel FastAPI webhook, health endpoint, and Telegram WebApp initData auth."""

from __future__ import annotations

import hashlib
import hmac
import json
from urllib.parse import urlencode

from unittest.mock import AsyncMock

import httpx
import pytest
from telegram import User
from telegram.ext import ExtBot

from api.index import app, verify_telegram_webapp_init_data


def _make_init_data(user_obj: dict, bot_token: str) -> str:
    fields = {
        "auth_date": "1735600000",
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps(user_obj, separators=(",", ":")),
    }
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    sig = hmac.new(secret, data_check.encode("utf-8"), hashlib.sha256).hexdigest()
    fields["hash"] = sig
    return urlencode(fields)


def test_verify_telegram_webapp_init_data() -> None:
    token = "999999:TEST_TOKEN"
    init_data = _make_init_data({"id": 7074080974, "first_name": "Owner"}, token)
    user = verify_telegram_webapp_init_data(init_data, token)
    assert user["id"] == 7074080974

    with pytest.raises(ValueError):
        verify_telegram_webapp_init_data(init_data + "tamper", token)


@pytest.mark.asyncio
async def test_webhook_secret_enforcement_and_webapp_html(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "super-secret-hook")
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setattr(
        ExtBot,
        "get_me",
        AsyncMock(return_value=User(id=123456, first_name="TestBot", is_bot=True, username="testbot")),
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_health = await client.get("/api/health")
        assert r_health.status_code == 200
        assert r_health.json()["status"] == "ok"

        r_root = await client.get("/")
        assert r_root.status_code == 200
        assert "telegram-web-app.js" in r_root.text

        r_webapp = await client.get("/webapp")
        assert r_webapp.status_code == 200
        assert "telegram-web-app.js" in r_webapp.text

        # Missing/wrong webhook secret must return 403
        r_bad = await client.post("/api/webhook", json={"update_id": 1})
        assert r_bad.status_code == 403

        # Valid secret processes empty/no-message update cleanly
        r_ok = await client.post(
            "/api/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "super-secret-hook"},
            json={"update_id": 1},
        )
        assert r_ok.status_code == 200
        assert r_ok.json() == {"ok": True}


@pytest.mark.asyncio
async def test_webapp_collection_endpoint_and_vercel_url_autodetect(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from config import Settings
    from services.collection_manager import CollectionManager
    from services.dataset_manager import DatasetManager

    monkeypatch.setenv("WEBAPP_URL", "")
    monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "cricpics-bot.vercel.app")
    cfg = Settings.from_env(tmp_path / "missing.env")
    assert cfg.webapp_url == "https://cricpics-bot.vercel.app/webapp"

    token = "123456:TESTTOKEN"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", token)
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("DATASETS_DIR", str(tmp_path))
    monkeypatch.setenv("USER_CARDS_FILE", str(tmp_path / "user_cards.json"))

    dm = DatasetManager(datasets_dir=tmp_path)
    dm.ensure_datasets_exist()
    await dm.add_player(
        "odi",
        {
            "name": "Virat Kohli",
            "image": "https://raw.githubusercontent.com/minimalar/cricpics/main/players/vk.png",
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
        },
    )
    cm = CollectionManager(cards_file=tmp_path / "user_cards.json")
    cm.ensure_initialized()
    await cm.grant_card(7074080974, "Virat Kohli", "odi", username="owner")

    init_data = _make_init_data({"id": 7074080974, "first_name": "Owner"}, token)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.post("/api/webapp/collection", json={"init_data": init_data})
        assert res.status_code == 200
        body = res.json()
        assert body["user_name"] == "Owner"
        assert len(body["cards"]) == 1
        card = body["cards"][0]
        assert card["name"] == "Virat Kohli"
        assert card["role"] == "Batter"
        assert card["suitable_batting_positions"] == [2, 3, 4]
        assert card["primary_batting_position"] == 3
        assert "fielding" not in card
        assert "100" not in json.dumps(card)


def test_wispbyte_server_port_config_resolution(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from config import Settings

    monkeypatch.setenv("WEB_PORT", "")
    monkeypatch.setenv("SERVER_PORT", "25580")
    monkeypatch.setenv("PORT", "8080")
    cfg = Settings.from_env(tmp_path / "missing.env")
    assert cfg.web_port == 25580

    monkeypatch.setenv("WEB_PORT", "9090")
    cfg_override = Settings.from_env(tmp_path / "missing.env")
    assert cfg_override.web_port == 9090

    monkeypatch.setenv("WEB_PORT", "")
    monkeypatch.setenv("SERVER_PORT", "")
    monkeypatch.setenv("PORT", "")
    cfg_none = Settings.from_env(tmp_path / "missing.env")
    assert cfg_none.web_port is None
    assert cfg_none.effective_bot_mode == "polling"


def test_render_auto_config_and_effective_bot_mode(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from config import Settings

    monkeypatch.setenv("WEBAPP_URL", "")
    monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "")
    monkeypatch.setenv("VERCEL_URL", "")
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://cricbot-live.onrender.com/")
    monkeypatch.setenv("BOT_MODE", "auto")
    monkeypatch.setenv("PORT", "10000")

    cfg = Settings.from_env(tmp_path / "missing.env")
    assert cfg.render_external_url == "https://cricbot-live.onrender.com"
    assert cfg.webapp_url == "https://cricbot-live.onrender.com/webapp"
    assert cfg.web_port == 10000
    assert cfg.effective_bot_mode == "webhook"

    monkeypatch.setenv("BOT_MODE", "polling")
    cfg_poll = Settings.from_env(tmp_path / "missing.env")
    assert cfg_poll.effective_bot_mode == "polling"
