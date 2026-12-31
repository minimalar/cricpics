"""Idempotent script to migrate existing local JSON records into PostgreSQL."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from config import SUPPORTED_FORMATS, Settings
from services.admin_manager import AdminManager
from services.collection_manager import CollectionManager
from services.database import PostgresDatabase
from services.dataset_manager import DatasetManager, DuplicatePlayerError


async def migrate() -> None:
    cfg = Settings.from_env()
    if not cfg.database_url:
        raise RuntimeError("DATABASE_URL is not configured in .env")

    db = PostgresDatabase(cfg.database_url)
    db.ensure_schema()

    json_datasets = DatasetManager(datasets_dir=cfg.datasets_dir, db=None)
    pg_datasets = DatasetManager(datasets_dir=cfg.datasets_dir, db=db)

    migrated_players = 0
    skipped_players = 0
    for fmt in SUPPORTED_FORMATS:
        for player in await json_datasets.read_players(fmt):
            try:
                await pg_datasets.add_player(fmt, player)
                migrated_players += 1
            except DuplicatePlayerError:
                skipped_players += 1

    json_admins = AdminManager(owner_id=cfg.owner_id, admins_file=cfg.admins_file, db=None)
    pg_admins = AdminManager(owner_id=cfg.owner_id, admins_file=cfg.admins_file, db=db)
    migrated_admins = 0
    for entry in await json_admins.list_admins():
        res = await pg_admins.promote(
            int(entry["user_id"]),
            username=entry.get("username"),
            full_name=entry.get("name"),
            promoted_by=entry.get("promoted_by"),
        )
        if res.status == "promoted":
            migrated_admins += 1

    json_cards = CollectionManager(cards_file=cfg.user_cards_file, db=None)
    pg_cards = CollectionManager(cards_file=cfg.user_cards_file, db=db)
    # Migrate user cards only if user_cards table is currently empty to stay idempotent
    migrated_cards = 0
    if cfg.user_cards_file.exists():
        import json

        raw = json.loads(cfg.user_cards_file.read_text(encoding="utf-8") or "{}")
        for uid_str, uinfo in raw.get("users", {}).items():
            uid = int(uid_str)
            existing_pg = await pg_cards.get_user_cards(uid)
            if existing_pg:
                continue
            for card in uinfo.get("cards", []):
                count = max(1, int(card.get("count", 1)))
                for _ in range(count):
                    await pg_cards.grant_card(
                        uid,
                        card["name"],
                        card["format"],
                        username=uinfo.get("username"),
                        source=str(card.get("source", "migrated")),
                    )
                migrated_cards += 1

    db.close()
    print(
        f"Migration complete: players_added={migrated_players}, players_skipped={skipped_players}, "
        f"admins_added={migrated_admins}, card_entries_added={migrated_cards}"
    )


if __name__ == "__main__":
    asyncio.run(migrate())
