"""The API key over HTTP: off unless DRA_API_KEYS is set, no account's data
when it is on, and never in the web app.

Until 2026-11-25 setup.sh copied the backend's API key into frontend/.env, Vite
built it into the public JS, and `_owns` let that key read, rename, run and
delete every account's conversations: anyone who could open the login page had
it all (docs/architecture/security.md).
"""

import importlib
import pathlib
import re

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from core import auth, db as db_mod

ROOT = pathlib.Path(__file__).resolve().parents[1]
KEY = {"DeepResearchAgent": "test-script-key"}


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "t.db"))
    await db_mod.init_db()
    app = importlib.import_module("server").app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def _account():
    uid = (await db_mod.create_user("alice", "x"))["id"]
    cid = (await db_mod.create_conversation(title="私密", user_id=uid))["id"]
    return cid, {"Authorization": f"Bearer {auth.create_access_token(uid, 'alice')}"}


@pytest.mark.asyncio
async def test_off_by_default(client, monkeypatch):
    monkeypatch.setattr(auth.config, "API_KEYS", [])
    cid, jwt = await _account()
    for headers in ({}, KEY, {"DeepResearchAgent": ""}):
        assert (await client.get("/conversations", headers=headers)).status_code == 401
        assert (await client.get(f"/conversations/{cid}", headers=headers)).status_code == 401
    assert (await client.get(f"/conversations/{cid}", headers=jwt)).status_code == 200


@pytest.mark.asyncio
async def test_on_it_reaches_no_accounts_data(client, monkeypatch):
    monkeypatch.setattr(auth.config, "API_KEYS", ["test-script-key"])
    cid, jwt = await _account()
    assert (await client.get("/conversations", headers=KEY)).json() == {"conversations": []}
    assert (await client.get("/conversations/search?q=私密", headers=KEY)).json() == {"results": []}
    for method, path, body in (
        ("GET", f"/conversations/{cid}", None),
        ("PATCH", f"/conversations/{cid}", {"title": "x"}),
        ("DELETE", f"/conversations/{cid}", None),
        ("GET", f"/runs/{cid}", None),
        ("POST", f"/runs/{cid}/cancel", None),
        ("POST", f"/conversations/{cid}/steer", {"text": "x"}),
        ("GET", f"/conversations/{cid}/shares", None),
        ("POST", "/DeepResearchAgent", {"user_question": "x", "conversation_id": cid, "history": []}),
    ):
        r = await client.request(method, path, headers=KEY, json=body)
        assert r.status_code == 404, (method, path, r.status_code, r.text[:200])
    for path in ("/projects", "/scheduled-tasks", "/shares"):
        assert [v for v in (await client.get(path, headers=KEY)).json().values() if isinstance(v, list)] == [[]]
    for path in ("/admin/usage", "/admin/invites"):
        assert (await client.get(path, headers=KEY)).status_code == 403
    conv = (await client.get(f"/conversations/{cid}", headers=jwt)).json()["conversation"]
    assert conv["title"] == "私密"


def test_nothing_puts_a_key_into_the_web_app():
    front = [p for p in (ROOT / "frontend" / "src").rglob("*.ts*") if ".test." not in p.name]
    assert len(front) > 100
    for p in front:
        text = p.read_text(encoding="utf-8")
        assert not re.search(r"import\.meta\.env\.(?!DEV|PROD|MODE|BASE_URL|SSR)", text), p
        assert not re.search(r"""['"]DeepResearchAgent['"]""", text), p   # the API key's header
    for name in ("setup.sh", "start.sh", "deploy.sh"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "VITE_" not in text and "frontend/.env" not in text, name
    # A frontend/.env left by the old setup.sh: its VITE_* must not be exposed.
    vite = (ROOT / "frontend" / "vite.config.ts").read_text(encoding="utf-8")
    assert "envPrefix: 'JAVIS_PUBLIC_'" in vite
    assert "process.env.JAVIS_FRONTEND_HOST || '127.0.0.1'" in vite
    assert "--host" not in (ROOT / "start.sh").read_text(encoding="utf-8")
