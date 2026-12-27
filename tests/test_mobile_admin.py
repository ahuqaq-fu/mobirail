import asyncio
from contextlib import closing
import os
import sqlite3
import tempfile
import uuid
from unittest.mock import patch


async def exercise(folder):
    from app.main import create_app
    app = create_app(folder, force_fallback_vault=True)
    m = app.state.mobile
    m.devices = {"admin": 2, "phone": 1, "reader": 0}
    old, new = str(uuid.uuid4()), str(uuid.uuid4())

    async def send(action, device="admin", **params):
        op = "manage" if action in ("home","models","skill","discover") else "manage_write"
        result = await m.command(device, dict(op=op, action=action, id=str(uuid.uuid4()), **params))
        assert old not in str(result) and new not in str(result)
        return result

    async def target():
        item = next(a for a in (await send("home"))["admin"]["agents"] if a["name"]=="test")
        return dict(agent=item["id"], version=item["version"])

    for device in ("reader","phone","unknown"):
        assert "error" in await send("home", device)
        assert "error" in await send("create", device)
    cfg = dict(name="test",kind="official_api",url="https://example.invalid/v1",
               model="test",timeout=60,caps=["text"])
    req = dict(op="manage_write", action="create", id=str(uuid.uuid4()), secret=old, **cfg)
    reply = await m.command("admin", req)
    assert "admin" in reply, reply
    assert reply == await m.command("admin", req)
    home = (await send("home"))["admin"]
    assert [a["hasKey"] for a in home["agents"] if a["name"]=="test"] == [True]
    t = await target()
    ref = app.state.db.get_agent(t["agent"])["key_ref"]
    assert app.state.security.get_secret(ref) == old
    assert "error" in await send("models", **t, url="https://other.invalid")
    assert "error" in await send("edit", **t, **dict(cfg,url="https://other.invalid"))
    assert "admin" in await send("rotate", **t, secret=new)
    assert app.state.security.get_secret(ref) == new
    assert "admin" in await send("clear", **await target())
    assert not app.state.security.get_secret(ref)
    assert not app.state.db.get_agent(t["agent"])["key_ref"]
    for action in ("toggle","toggle","remove"):
        result = await send(action, **await target())
        assert "admin" in result, result
    prefs = dict(revision=home["revision"],theme="minimal",view="developer",coordinator="builtin_dsh")
    result = await send("preferences", **prefs)
    assert "admin" in result, result
    assert "error" in await send("preferences", **prefs)
    assert (await send("home"))["admin"]["settings"]["theme"] == "minimal"
    assert "admin" in await send("pin",secret="test-only")
    assert (await send("home"))["admin"]["settings"]["pin"]
    assert "error" in await send("import",item="arbitrary")
    discovered = dict(official_clis=[], dedicated_tools=[], downloaded_models=[], local_models=[
        dict(display_name="lab",adapter_type="official_api",already_registered=False,
             endpoint_config=dict(base_url="http://127.0.0.1:11434/v1",model_name="local"))])
    with patch("app.routers.agents.discover_local", return_value=discovered):
        found = (await send("discover"))["admin"]["found"]
        assert "admin" in await send("import",item=found[0]["id"])
        assert "error" in await send("import",item=found[0]["id"])
    if home["skills"]:
        assert "admin" in await send("skill",skill=home["skills"][0]["id"])
    assert "error" in await send("skill",skill="../outside")
    m.devices["admin"] = 1
    assert "error" in await m.command("admin",req)
    with closing(sqlite3.connect(m.path)) as db:
        rows = str(db.execute("SELECT * FROM requests").fetchall())
        assert old not in rows and new not in rows
    print("admin permissions, replay, vault, CRUD, preferences passed")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, LAO_DATA_DIR=tmp):
        asyncio.run(exercise(tmp))
