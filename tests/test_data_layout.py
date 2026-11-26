"""Runtime data in one directory (data_layout.py): every default path is under
it, and the old layout in the checkout's root moves there once, at start."""

import os

import pytest

from core import config as config_mod, data_layout, db as db_mod


def test_every_default_location_is_under_the_data_dir(monkeypatch):
    for env in ("JAVIS_VAPID_KEY_FILE", "DRA_WORKSPACE_DIR", "JAVIS_PREVIEW_DIR",
                "JAVIS_DESKTOP_PROFILE_DIR", "JAVIS_HANDOVER_DIR"):
        monkeypatch.delenv(env, raising=False)    # conftest points these at temp dirs
    fields = type(config_mod.config).__dataclass_fields__
    names = ("workspace_root", "javis_vapid_key_file", "javis_handover_dir", "upload_file_path",
             "project_files_path", "project_bundle_path", "logdir", "file_path", "preview_dir",
             "desktop_profile_dir")
    defaults = [f.default_factory() if callable(f.default_factory) else f.default
                for f in (fields[n] for n in names)]
    with open(db_mod.__file__, encoding="utf-8") as f:
        assert 'DB_PATH = _data_path("conversations.db")' in f.read()   # conftest patches the value
    for name, p in zip(names, defaults):
        assert os.path.abspath(p).startswith(data_layout.DATA_DIR + os.sep), name
    assert data_layout.path("x") == os.path.join(data_layout.DATA_DIR, "x")


@pytest.fixture
def old(tmp_path, monkeypatch):
    monkeypatch.setattr(data_layout, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(data_layout, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(data_layout, "_port_in_use", lambda: False)
    for env in ("JAVIS_VAPID_KEY_FILE", "DRA_WORKSPACE_DIR", "JAVIS_PREVIEW_DIR",
                "JAVIS_DESKTOP_PROFILE_DIR", "JAVIS_HANDOVER_DIR"):
        monkeypatch.delenv(env, raising=False)
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "conversations.db").write_text("db")
    (root / "conversations.db-wal").write_text("wal")
    (root / "javis_vapid.pem").write_text("key")
    (root / "workspaces" / "c1").mkdir(parents=True)
    (root / "workspaces" / "c1" / "a.txt").write_text("a")
    (root / "uploaded_files").mkdir()
    (root / "QA_DATA").mkdir()
    (root / "IMAGE").mkdir()
    (root / "javis.log").write_text("log")
    return root


def test_the_old_layout_moves_in_under_its_new_names(old):
    lines = data_layout.migrate(str(old))
    data = old.parent / "data"
    assert (data / "conversations.db").read_text() == "db"
    assert (data / "conversations.db-wal").read_text() == "wal"   # the WAL goes with it
    assert (data / "javis_vapid.pem").read_text() == "key"
    assert (data / "workspaces" / "c1" / "a.txt").read_text() == "a"
    assert (data / "uploads").is_dir() and (data / "turn_logs").is_dir()
    assert (old.parent / "logs" / "javis.log").read_text() == "log"
    assert sorted(os.listdir(old)) == []          # IMAGE was empty: removed
    assert len(lines) == 7 and all(line.startswith("Moved ") for line in lines)
    assert data_layout.migrate(str(old)) == []    # once


def test_nothing_moves_while_a_backend_answers_on_the_port(old, monkeypatch):
    monkeypatch.setattr(data_layout, "_port_in_use", lambda: True)
    [line] = data_layout.migrate(str(old))
    assert "running" in line
    assert (old / "conversations.db").exists() and not (old.parent / "data").exists()


def test_nothing_is_merged_or_overwritten(old):
    data = old.parent / "data"
    data.mkdir()
    (data / "conversations.db").write_text("new")
    lines = data_layout.migrate(str(old))
    assert (data / "conversations.db").read_text() == "new"
    assert (old / "conversations.db").read_text() == "db"
    assert any(line.startswith("Not moved:") and "conversations.db" in line for line in lines)


def test_an_item_placed_elsewhere_by_its_variable_is_left_alone(old, monkeypatch):
    monkeypatch.setenv("DRA_WORKSPACE_DIR", "/somewhere/else")
    data_layout.migrate(str(old))
    assert (old / "workspaces").is_dir() and not (old.parent / "data" / "workspaces").exists()


def test_a_non_empty_obsolete_dir_stays(old):
    (old / "IMAGE" / "keep.png").write_bytes(b"x")
    data_layout.migrate(str(old))
    assert (old / "IMAGE" / "keep.png").exists()
