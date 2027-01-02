# Cricket Player Database & Flex Card Telegram Bot

A modular Python Telegram bot for managing a multi-format cricket player database (`ODI`, `TEST`, `T20`, `IPL`), hosting player images on GitHub, automatically identifying player roles and suitable batting/bowling options from configurable rating thresholds, and rendering clean role-based player flex cards.

## Project Structure

```text
cricbot/
├── main.py
├── config.py
├── requirements.txt
├── requirements-dev.txt
├── .env
├── .env.example
├── datasets/
│   ├── odi_players.json
│   ├── test_players.json
│   ├── t20_players.json
│   └── ipl_players.json
├── api/
│   └── index.py            # FastAPI Web App + Telegram webhook
├── scripts/
│   ├── migrate_json_to_postgres.py
│   └── set_webhook.py
├── render.yaml             # Render Web Service blueprint
├── vercel.json
├── handlers/
│   ├── start.py
│   ├── flex.py
│   ├── collection.py
│   ├── spawn.py
│   ├── inspect.py
│   ├── addplayer.py
│   ├── editplayer.py
│   ├── admin.py
│   └── players.py
├── services/
│   ├── admin_manager.py
│   ├── collection_manager.py
│   ├── spawn_manager.py
│   ├── github_upload.py
│   ├── player_search.py
│   ├── role_detection.py
│   └── dataset_manager.py
├── utils/
│   ├── validators.py
│   └── formatting.py
└── tests/
```

## Setup

1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Configure `.env`:
   - `TELEGRAM_BOT_TOKEN`: Bot token from `@BotFather`
   - `OWNER_ID`: Numeric Telegram user ID of the bot owner (can promote/demote admins and add players)
   - `DATABASE_URL`: PostgreSQL connection URI (e.g., Aiven `postgres://...?sslmode=require`)
   - `GITHUB_TOKEN`: Personal access token with repository `Contents: Read and write` permission for `minimalar/cricpics`
   - Optional: `TELEGRAM_WEBHOOK_SECRET`, `WEBAPP_URL`, and threshold variables (`BATTING_SUITABILITY_THRESHOLD`, etc.)
3. Run locally (polling):
   ```bash
   python main.py
   ```

## Deploying Both Bot & Web App on Render (Recommended)

Render runs **both the Telegram Bot and the Card Vault Web App together in one Web Service** using `render.yaml` (`python main.py`), with automatic webhook registration and auto-wakeup on incoming Telegram messages even on Render's free tier:

1. In [render.com](https://render.com), click **New → Blueprint** (or **New → Web Service**) and select **`minimalar/cricpics`** (`main`).
   - Build Command: `pip install -r requirements.txt`
   - Start Command: `python main.py`
   - Health Check Path: `/api/health`
2. Set your secret Environment Variables in Render:
   - `TELEGRAM_BOT_TOKEN`
   - `OWNER_ID` (`7074080974`)
   - `DATABASE_URL` (your Aiven `postgres://...?sslmode=require` URI)
   - `GITHUB_TOKEN`
   - *(Auto-configured via `render.yaml` or defaults: `BOT_MODE=webhook`, `GITHUB_OWNER=minimalar`, `GITHUB_REPO=cricpics`, `GITHUB_BRANCH=main`, `GITHUB_IMAGE_DIR=players`, `TELEGRAM_WEBHOOK_SECRET`)*
3. Deploy — Render automatically injects `RENDER_EXTERNAL_URL` and `PORT`, so on startup the app:
   - Binds `0.0.0.0:$PORT` serving `/` & `/webapp` (Card Vault Mini App) and `/api/health`
   - Registers `https://<your-service>.onrender.com/api/webhook` automatically
   - Sets the bot's **Card Vault** Web App menu button to `https://<your-service>.onrender.com/webapp`

## Deploying on Wispbyte (Polling + Built-in Web App)

1. Connect/clone `minimalar/cricpics` (or upload all files except `.env` / `__pycache__`).
2. In Wispbyte **Startup** tab:
   - Set **Startup File** to `main.py`
   - Ensure `requirements.txt` installation is enabled (Wispbyte installs dependencies automatically on boot).
3. Upload your `.env` in **Files** (or add the variables in **Startup / Environment**):
   - `TELEGRAM_BOT_TOKEN`
   - `OWNER_ID` (`7074080974`)
   - `DATABASE_URL` (your Aiven `postgres://...?sslmode=require` URI)
   - `GITHUB_TOKEN`, `GITHUB_OWNER`, `GITHUB_REPO`, `GITHUB_BRANCH`, `GITHUB_IMAGE_DIR`
   - Optional: `WEBAPP_URL=https://<your-wispbyte-domain>/webapp` (when `SERVER_PORT` or `PORT` is allocated by Wispbyte, `main.py` automatically serves `/webapp` and `/api/health` on `0.0.0.0:$SERVER_PORT` alongside Telegram polling).
4. Start the server — no webhook setup is required!

## Hybrid Deployment (Web on Vercel + Bot on Wispbyte)

Because both Vercel and Wispbyte connect to the same **Aiven PostgreSQL** database (`players`, `bot_admins`, `user_cards`, and spawn tables):
1. Deploy `minimalar/cricpics` on **Vercel** for the Web App (`/`, `/webapp`, `/api/health`, `/api/webapp/collection`) with `TELEGRAM_BOT_TOKEN` and `DATABASE_URL` in Vercel Environment Variables.
2. Run `main.py` on **Wispbyte** for the Telegram bot (polling) with all env vars + `WEBAPP_URL=https://<your-vercel-app>.vercel.app/webapp`.
3. Cards won in Telegram groups on Wispbyte immediately appear in the Vercel Card Vault Web App.

## Deploying on Vercel (Webhook + Telegram Web App)

1. Push the repository to GitHub (`.env` stays excluded by `.gitignore`).
2. Import the repository in Vercel and add these Environment Variables in Vercel Project Settings:
   - `TELEGRAM_BOT_TOKEN`
   - `OWNER_ID`
   - `DATABASE_URL`
   - `GITHUB_TOKEN`, `GITHUB_OWNER`, `GITHUB_REPO`, `GITHUB_BRANCH`, `GITHUB_IMAGE_DIR`
   - `TELEGRAM_WEBHOOK_SECRET` (recommended random secret string)
   - `WEBAPP_URL` (optional, e.g., `https://<your-app>.vercel.app/webapp`)
3. Deploy, then register your Telegram webhook once:
   ```bash
   python scripts/set_webhook.py https://<your-app>.vercel.app/api/webhook
   ```
4. Open `https://<your-app>.vercel.app/webapp` as your Telegram Mini App URL in `@BotFather` (`/setmenubutton` or `WEBAPP_URL`).

## Commands

- `/start` — Welcome message and public command guide
- `/flex <player name>` — View a player's flex card (only for cards you own)
- `/mycards [format]` — View all cards in your collection
- `/search <wicketkeeper|bowler|batter|all rounder>` — Start a 1-hour search (works in DM too; delivers card/choice/3-Ball duel to your DM + chance of 20–50 💮 bonus Counters)
- `/market` (`/marketplace`) — Open the Web Sport Marketplace (5 cards/day rotating 00:00 AM IST, priced 800–1,500 💮; reroll unbought cards for 1,000 💮) & weekly Live Auction Room
- `/bal` / `/balance` — View your Counters (💮) cash balance
- `/clubhouse` — Manage your Cricket squad (Starting XI up to 11 + 1 Impact Player + up to 3 Substitutes)
- `/contracted` — Unpack won auction contracts into 4 random player cards
- `/win <cricketer name>` — Claim an active group card drop (chance of 20–50 💮 bonus Counters)
- `/cben` — Admin-only control panel listing all bot, admin, and owner commands (admin/owner `/` menu stays hidden from regular users)
- `/players [format]` — Owner & promoted-admin command to browse registered players across formats
- `/addplayer` — Owner & promoted-admin registration by sending a player photo with a structured caption
- `/editplayer` — Owner & promoted-admin command to update a player's image and/or specific stats
- `/removeplayer <player> [format|ALL]` — Owner & promoted-admin command to remove a player record
- `/inspect <player name>` — Owner & promoted-admin lookup showing stored numeric ratings and image URL
- `/testspawn [gc] [options|win]` — Owner & admin command to trigger a test drop in a group
- `/givecard <player> [format|ALL]` — Owner-only command to grant cards
- `/addcash <user_id|@username|reply> <amount>` — Owner-only command to add Counters (💮) cash
- `/addcontract <user_id|@username|reply> [title]` — Owner-only command to give a sealed contract pack to a player
- `/promote <user_id>` (or reply to message) — Owner-only command to grant admin access
- `/demote <user_id|@username>` (or reply to message) — Owner-only command to revoke admin access
- `/admins` — List the bot owner and promoted administrators

## Running Tests

```bash
pip install -r requirements-dev.txt
pytest -v
```
