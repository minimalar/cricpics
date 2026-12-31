"""Tests for persistent owner and promoted-admin management."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from services.admin_manager import AdminManager


@pytest.mark.asyncio
async def test_owner_and_promote_demote_lifecycle(tmp_path: Path) -> None:
    admins_file = tmp_path / "admins.json"
    manager = AdminManager(owner_id=7074080974, admins_file=admins_file)
    manager.ensure_initialized()

    assert admins_file.exists()
    assert json.loads(admins_file.read_text(encoding="utf-8")) == {"admins": []}

    assert manager.is_owner(7074080974)
    assert not manager.is_owner(111)
    assert await manager.is_admin(7074080974)
    assert not await manager.is_admin(111)

    # Cannot promote owner again
    res_owner = await manager.promote(7074080974)
    assert res_owner.status == "already_owner"

    # Promote a new user
    res_add = await manager.promote(
        111, username="cricket_mod", full_name="Cricket Mod", promoted_by=7074080974
    )
    assert res_add.status == "promoted"
    assert await manager.is_admin(111)
    assert not manager.is_owner(111)

    # Promoting same user again returns already_admin
    res_dup = await manager.promote(111, username="cricket_mod")
    assert res_dup.status == "already_admin"

    # Lookup by username works case-insensitively
    found = await manager.get_admin_by_username("@CRICKET_MOD")
    assert found is not None
    assert found["user_id"] == 111

    # Persisted across fresh AdminManager instances
    reloaded = AdminManager(owner_id=7074080974, admins_file=admins_file)
    assert await reloaded.is_admin(111)
    assert len(await reloaded.list_admins()) == 1

    # Cannot demote owner
    res_owner_demote = await manager.demote(7074080974)
    assert res_owner_demote.status == "cannot_demote_owner"

    # Demote promoted admin
    res_demote = await manager.demote(111)
    assert res_demote.status == "demoted"
    assert not await manager.is_admin(111)

    # Demoting non-admin returns not_admin
    res_missing = await manager.demote(111)
    assert res_missing.status == "not_admin"
