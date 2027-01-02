"""Category routing tests: infer 电影/剧集/动漫, map to the user's own folders."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from cinebridge.app import create_app
from cinebridge.core import Store
from cinebridge.engine import Engine
from cinebridge.library import (
    DEFAULT_CATEGORIES,
    category_path,
    infer_category,
    parse_categories,
)


@pytest.mark.parametrize(
    "genres,title,name,expected",
    [
        # Douban genres are authoritative.
        ("动画 / 奇幻 / 冒险", "进击的巨人", "", "anime"),
        ("剧情 / 科幻", "沙丘2", "Dune.Part.Two.2024.2160p.UHD.BluRay.REMUX", "movie"),
        ("剧情", "漫长的季节", "S01E01", "tv"),
        ("纪录片", "地球脉动", "Season.02", "tv"),
        # Release structure decides when genres are absent.
        ("", "权力的游戏", "Game.of.Thrones.S01.1080p", "tv"),
        ("", "海贼王 第1080集", "", "anime"),
        ("", "猫和老鼠", "Tom.and.Jerry.1940.E01", "anime"),
        ("", "Oppenheimer.2023.2160p.WEB-DL", "", "movie"),
        ("", "某部电影", "全12集", "tv"),
    ],
)
def test_infer_category(genres, title, name, expected):
    assert infer_category(genres, title, name) == expected


def test_infer_category_defaults_to_movie():
    assert infer_category("", "", "") == "movie"


def test_category_path_uses_mapping():
    mapping = {"movie": "电影", "tv": "国产剧", "anime": "动漫"}
    assert category_path("/media", mapping, "movie") == "/media/电影"
    assert category_path("/media", mapping, "tv") == "/media/国产剧"
    assert category_path("/media/", mapping, "anime") == "/media/动漫"


def test_category_path_falls_back_to_root_when_unmapped():
    # A partial mapping inherits the defaults for the missing keys.
    assert category_path("/media", {"movie": "电影"}, "tv") == "/media/剧集"
    assert category_path("/media", {}, "tv") == "/media/剧集"
    # An explicitly blanked entry disables routing for that type.
    assert category_path("/media", {"tv": ""}, "tv") == "/media"
    assert category_path("/media", {}, "movie") == "/media/电影"


def test_category_path_supports_nested_folder():
    assert category_path("/media", {"movie": "电影/华语"}, "movie") == "/media/电影/华语"


def test_parse_categories_rejects_escaping_paths():
    assert parse_categories({"movie": "电影"}) == {"movie": "电影"}
    assert parse_categories({"movie": " 电影 "}) == {"movie": "电影"}
    for bad in ({"movie": "../etc"}, {"movie": "/abs"}, {"movie": "a\\b"}):
        with pytest.raises(ValueError):
            parse_categories(bad)
    assert parse_categories(None) == {}
    assert parse_categories({"unknown": "x"}) == {}


def test_engine_routes_by_category(tmp_path):
    store = Store(tmp_path)
    store.save_connection(
        {
            "id": "q1",
            "name": "夸克",
            "kind": "quark",
            "config": {
                "cookie": "a=1",
                "root": "/media",
                "auto_category": "1",
                "categories": {"movie": "电影", "tv": "国产剧", "anime": "动漫"},
            },
        }
    )
    engine = Engine(store, default_gateway="")
    conn = store.connection("q1", private=True)
    assert engine.save_root_for(conn, {"title": "沙丘2", "name": "Dune.2160p"}) == "/media/电影"
    assert engine.save_root_for(conn, {"title": "漫长的季节", "name": "S01E01"}) == "/media/国产剧"
    assert engine.save_root_for(conn, {"title": "鬼灭之刃", "name": "第01集"}) == "/media/动漫"


def test_engine_manual_folder_overrides_category(tmp_path):
    store = Store(tmp_path)
    store.save_connection(
        {
            "id": "q1",
            "name": "夸克",
            "kind": "quark",
            "config": {"cookie": "a=1", "root": "/media", "auto_category": "1"},
        }
    )
    engine = Engine(store, default_gateway="")
    conn = store.connection("q1", private=True)
    assert engine.save_root_for(conn, {"title": "沙丘2"}, folder_hint="/media/教育") == "/media/教育"


def test_engine_category_can_be_disabled(tmp_path):
    store = Store(tmp_path)
    store.save_connection(
        {
            "id": "q1",
            "name": "夸克",
            "kind": "quark",
            "config": {"cookie": "a=1", "root": "/media", "auto_category": "0"},
        }
    )
    engine = Engine(store, default_gateway="")
    conn = store.connection("q1", private=True)
    assert engine.save_root_for(conn, {"title": "沙丘2"}) == "/media"


def test_api_categories_roundtrip(tmp_path):
    app = create_app(tmp_path, worker=False)
    client = TestClient(app)
    store = Store(tmp_path)
    store.save_connection(
        {"id": "q1", "name": "夸克", "kind": "quark", "config": {"cookie": "a=1", "root": "/media"}}
    )
    r = client.post(
        "/api/library/categories",
        json={
            "root": "/media",
            "categories": {"movie": "电影", "tv": "美剧", "anime": "动漫"},
            "auto_category": True,
        },
    )
    assert r.status_code == 200, r.text
    got = client.get("/api/library/categories").json()
    assert got["categories"]["tv"] == "美剧"
    assert got["root"] == "/media"
    assert got["auto_category"] is True


def test_api_categories_requires_drive(tmp_path):
    client = TestClient(create_app(tmp_path, worker=False))
    r = client.post("/api/library/categories", json={"root": "/media", "categories": {}})
    assert r.status_code == 400
    assert "网盘" in r.text


def test_api_categories_defaults_without_drive(tmp_path):
    client = TestClient(create_app(tmp_path, worker=False))
    got = client.get("/api/library/categories").json()
    assert got["drive"] is None
    assert got["categories"] == DEFAULT_CATEGORIES


def test_manual_folder_via_tasks_api(tmp_path):
    """The '存到…' picker passes an explicit folder and must win over auto routing."""
    client = TestClient(create_app(tmp_path, worker=False))
    store = Store(tmp_path)
    store.save_connection(
        {
            "id": "q1",
            "name": "夸克",
            "kind": "quark",
            "config": {
                "cookie": "a=1",
                "root": "/media",
                "auto_category": "1",
                "categories": {"movie": "电影"},
            },
        }
    )
    batch = store.cache_resources(
        [
            {
                "title": "复仇者联盟4",
                "name": "Avengers.Endgame.2019.2160p",
                "share_url": "https://pan.quark.cn/s/marvel01",
            }
        ],
        "src-1",
    )
    r = client.post(
        "/api/tasks", json={"resource_id": batch[0]["id"], "folder": "/media/漫威宇宙"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["folder"].startswith("/media/漫威宇宙/")


def test_auto_route_unchanged_by_manual_override(tmp_path):
    """A manual save must not alter the configured auto routing for other titles."""
    client = TestClient(create_app(tmp_path, worker=False))
    store = Store(tmp_path)
    store.save_connection(
        {
            "id": "q1",
            "name": "夸克",
            "kind": "quark",
            "config": {
                "cookie": "a=1",
                "root": "/media",
                "auto_category": "1",
                "categories": {"movie": "电影"},
            },
        }
    )
    batch = store.cache_resources(
        [
            {"title": "沙丘2", "name": "Dune.2024.2160p", "share_url": "https://pan.quark.cn/s/dune02"},
            {"title": "复联", "name": "Avengers.2012.2160p", "share_url": "https://pan.quark.cn/s/marvel02"},
        ],
        "src-1",
    )
    r = client.post("/api/tasks", json={"resource_id": batch[1]["id"], "folder": "/media/漫威宇宙"})
    assert r.status_code == 200
    r2 = client.post("/api/tasks", json={"resource_id": batch[0]["id"]})
    assert r2.status_code == 200
    assert r2.json()["folder"].startswith("/media/电影/")
    # Stored config is untouched.
    cfg = store.connection("q1", private=True)["config"]
    assert cfg["root"] == "/media"
    assert cfg["categories"] == {"movie": "电影"}


def test_index_html_busts_static_cache(tmp_path):
    """Assets are cached for a day, so / must pin ?v= to a bundle fingerprint.

    A fixed version string left browsers running an old app.js after an upgrade.
    """
    import re

    client = TestClient(create_app(tmp_path, worker=False))
    r = client.get("/")
    assert r.status_code == 200
    stamps = re.findall(r"/static/(?:app\.js|style\.css)\?v=([0-9a-f]+)", r.text)
    assert stamps, "index.html must carry a fingerprint query"
    assert len(set(stamps)) == 1
    assert "?v=2.1.0" not in r.text
