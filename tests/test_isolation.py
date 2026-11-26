"""The suite never touches the developer's runtime files (tests/conftest.py)."""

import os
import pathlib
import sqlite3

import pytest

from core import config as config_mod, data_layout, db as db_mod

ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
async def test_a_test_without_its_own_db_fails_loudly():
    with pytest.raises(sqlite3.OperationalError):
        await db_mod.list_conversations("u")
    assert not os.path.exists(db_mod.DB_PATH)


def test_relative_runtime_paths_land_outside_the_checkout():
    assert ROOT not in pathlib.Path(os.path.realpath("conversations.db")).parents
    c = config_mod.config
    for p in (data_layout.DATA_DIR, data_layout.LOG_DIR, c.workspace_root, c.upload_file_path, c.preview_dir):
        assert ROOT not in pathlib.Path(os.path.realpath(p)).parents, p
