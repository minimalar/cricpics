"""Register the Telegram webhook URL and bot command menu after deploying to Vercel."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from telegram import Bot, MenuButtonWebApp, WebAppInfo

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from config import Settings
from main import BOT_COMMANDS


async def register_webhook(webhook_url: str) -> None:
    cfg = Settings.from_env()
    if not cfg.telegram_bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set in .env")

    webapp_url = cfg.webapp_url
    if not webapp_url and "/api/webhook" in webhook_url:
        webapp_url = webhook_url.split("/api/webhook", 1)[0].rstrip("/") + "/webapp"

    async with Bot(token=cfg.telegram_bot_token) as bot:
        await bot.set_webhook(
            url=webhook_url,
            secret_token=cfg.telegram_webhook_secret or None,
            drop_pending_updates=False,
        )
        await bot.set_my_commands(list(BOT_COMMANDS))
        if webapp_url:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(
                    text="Card Vault", web_app=WebAppInfo(url=webapp_url)
                )
            )
        info = await bot.get_webhook_info()
        print(
            f"Webhook set: url={info.url}, pending_updates={info.pending_update_count}, "
            f"webapp_menu={webapp_url or 'disabled'}"
        )


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python scripts/set_webhook.py https://<your-app>.vercel.app/api/webhook")
        sys.exit(1)
    asyncio.run(register_webhook(sys.argv[1].strip()))
