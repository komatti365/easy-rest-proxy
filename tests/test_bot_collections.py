import importlib
import json
import os

from fastapi.testclient import TestClient


def _load_app(tmp_path):
    db_path = tmp_path / "test_bot_collections.db"
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    os.environ["PROXY_API_KEY"] = "test-master-key"
    os.environ["PROXY_READONLY_API_KEY"] = "test-readonly-key"

    import app.main as main_mod

    return importlib.reload(main_mod)


def test_bot_notifications_crud_and_query(tmp_path):
    main_mod = _load_app(tmp_path)
    headers = {"x-apikey": "test-master-key"}

    with TestClient(main_mod.app) as client:
        r1 = client.post(
            "/rest/bot_notifications",
            headers=headers,
            json={
                "eventType": "videoinfo",
                "message": "再生中: 曲1",
                "payload": json.dumps({"id": "sm1", "title": "曲1"}),
            },
        )
        assert r1.status_code == 201
        id1 = int(r1.json()["_id"])

        r2 = client.post(
            "/rest/bot_notifications",
            headers=headers,
            json={
                "eventType": "request_skip",
                "message": "スキップ: sm2",
                "payload": json.dumps({"videoId": "sm2"}),
            },
        )
        assert r2.status_code == 201
        id2 = int(r2.json()["_id"])

        r_get = client.get(
            "/rest/bot_notifications",
            headers=headers,
            params={
                "q": json.dumps({"_id": {"$gt": id1}}),
                "h": json.dumps({"$orderby": {"_id": 1}}),
            },
        )
        assert r_get.status_code == 200
        rows = r_get.json()
        assert len(rows) == 1
        assert int(rows[0]["_id"]) == id2
        assert rows[0]["eventType"] == "request_skip"

        r_del = client.delete(
            "/rest/bot_notifications/*",
            headers=headers,
            params={"q": json.dumps({"_id": {"$lte": id1}})},
        )
        assert r_del.status_code == 200
        assert r_del.json()["deleted"] == 1


def test_discord_guild_settings_and_meta(tmp_path):
    main_mod = _load_app(tmp_path)
    headers = {"x-apikey": "test-master-key"}

    with TestClient(main_mod.app) as client:
        meta = client.get("/rest/_meta", headers=headers)
        assert meta.status_code == 200
        cols = meta.json()["collections"]
        assert "bot_notifications" in cols
        assert "discord_guild_settings" in cols

        r_create = client.post(
            "/rest/discord_guild_settings",
            headers=headers,
            json={
                "guildId": "1477069876320276664",
                "extraRequestChannels": json.dumps(["111", "222"]),
                "logRoutes": json.dumps({"videoinfo": {"enabled": True, "channel_id": "333", "format": "embed"}}),
            },
        )
        assert r_create.status_code == 201
        doc_id = r_create.json()["_id"]

        r_dup = client.post(
            "/rest/discord_guild_settings",
            headers=headers,
            json={"guildId": "1477069876320276664"},
        )
        assert r_dup.status_code == 400

        r_patch = client.patch(
            f"/rest/discord_guild_settings/{doc_id}",
            headers=headers,
            json={"extraRequestChannels": json.dumps(["111", "222", "444"])},
        )
        assert r_patch.status_code == 200
        assert json.loads(r_patch.json()["extraRequestChannels"]) == ["111", "222", "444"]

        r_list = client.get(
            "/rest/discord_guild_settings",
            headers=headers,
            params={"q": json.dumps({"guildId": "1477069876320276664"})},
        )
        assert r_list.status_code == 200
        assert len(r_list.json()) == 1
