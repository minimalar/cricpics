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
