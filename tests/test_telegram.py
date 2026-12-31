"""Telegram search-source tests: reply parsing, config validation, encryption, endpoints."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from cinebridge.app import create_app
from cinebridge.core import Store
from cinebridge.telegram_search import (
    TelegramSearch,
    TelegramSearchError,
    extract_share_links,
    parse_search_reply,
    resolve_proxy,
)

SHARE_A = "https://pan.quark.cn/s/ebfb4324bc7f"
SHARE_B = "https://pan.quark.cn/s/b1e24b0b7d5c"


def test_extract_share_links_dedupes_by_share_id():
    text = f"{SHARE_A} and {SHARE_A}?pwd=ab12 and {SHARE_B}"
    assert extract_share_links(text) == [SHARE_A, SHARE_B]


def test_extract_share_links_ignores_other_clouds():
    text = "https://pan.baidu.com/s/abc https://115.com/s/xyz"
    assert extract_share_links(text) == []


def test_parse_reply_title_on_previous_line():
    text = f"📺 流浪地球2 (2023)\n🎬 4K 蓝光原盘\n🔗 {SHARE_A}"
    hits = parse_search_reply(text, "流浪地球")
    assert len(hits) == 1
    assert hits[0]["share_url"] == SHARE_A
    assert "流浪地球2" in hits[0]["title"]
    assert hits[0]["format"] == "quark_share"


def test_parse_reply_multiple_entries():
    text = f"📺 流浪地球2\n🔗 {SHARE_A}\n\n📺 流浪地球1\n🔗 {SHARE_B}"
    hits = parse_search_reply(text)
    assert [h["share_url"] for h in hits] == [SHARE_A, SHARE_B]
    assert "流浪地球2" in hits[0]["title"]
    assert "流浪地球1" in hits[1]["title"]


def test_parse_reply_numbered_prefix_is_stripped():
    hits = parse_search_reply(f"1. 沙丘2\n{SHARE_A}")
    assert hits[0]["title"] == "沙丘2"


def test_parse_reply_falls_back_to_query_without_title():
    hits = parse_search_reply(SHARE_A, query="沙丘")
    assert hits[0]["title"] == "沙丘"


def test_parse_reply_ignores_text_without_links():
    assert parse_search_reply("没有链接的回复") == []


def test_telegram_source_requires_login_config():
    with pytest.raises(TelegramSearchError, match="未登录"):
        TelegramSearch({"chat": "@demo"})
    with pytest.raises(TelegramSearchError, match="未登录"):
        TelegramSearch({"api_id": "1", "api_hash": "x", "session": "", "chat": "@demo"})


def test_resolve_proxy_prefers_explicit():
    assert resolve_proxy({"proxy": "http://10.0.0.2:7890"}) == "http://10.0.0.2:7890"


def test_proxy_tuple_parsing():
    from cinebridge.telegram_search import _proxy_tuple

    assert _proxy_tuple("http://10.0.0.2:7890") == ("http", "10.0.0.2", 7890, True, None, None)
    assert _proxy_tuple("") is None
    assert _proxy_tuple("not-a-url") is None


def test_secret_setting_roundtrip(tmp_path):
    store = Store(tmp_path)
    store.set_secret_setting("tg_session", "SECRET_SESSION_STRING")
    assert store.get_secret_setting("tg_session") == "SECRET_SESSION_STRING"
    # Stored value must not contain the plaintext.
    raw = store.get_setting("tg_session")
    assert "SECRET_SESSION_STRING" not in raw
    assert raw.startswith("fernet:")


def test_telegram_source_saved_with_injected_credentials(tmp_path):
    store = Store(tmp_path)
    store.set_secret_setting("tg_api_id", "12345")
    store.set_secret_setting("tg_api_hash", "abcdef0123456789")
    store.set_secret_setting("tg_session", "SESSION")
    saved = store.save_connection(
        {
            "id": "tg1",
            "name": "TG 搜索",
            "kind": "telegram",
            "config": {
                "api_id": "12345",
                "api_hash": "abcdef0123456789",
                "session": "SESSION",
                "chat": "@quarksearch",
            },
        }
    )
    assert saved["kind"] == "telegram"
    private = store.connection(saved["id"], private=True)
    assert private["config"]["chat"] == "@quarksearch"
    # Public view must not leak the session / hash.
    public = store.connection(saved["id"], private=False)
    assert "session" not in public["config"]
    assert "api_hash" not in public["config"]


def test_telegram_source_rejected_without_chat(tmp_path):
    store = Store(tmp_path)
    store.set_secret_setting("tg_session", "SESSION")
    with pytest.raises(ValueError, match="群组"):
        store.save_connection(
            {
                "id": "tg2",
                "name": "TG",
                "kind": "telegram",
                "config": {"api_id": "1", "api_hash": "h", "session": "S", "chat": ""},
            }
        )


def test_api_telegram_status_unlogged(tmp_path):
    client = TestClient(create_app(tmp_path, worker=False))
    body = client.get("/api/telegram/status").json()
    assert body["logged_in"] is False
    assert body["has_source"] is False


def test_api_telegram_connection_requires_login(tmp_path):
    client = TestClient(create_app(tmp_path, worker=False))
    r = client.post(
        "/api/connections",
        json={"name": "TG", "kind": "telegram", "config": {"chat": "@x"}},
    )
    assert r.status_code >= 400
    assert "登录" in r.text


def test_api_telegram_connection_after_login(tmp_path):
    app = create_app(tmp_path, worker=False)
    store = app.state.store if hasattr(app.state, "store") else None
    client = TestClient(app)
    # Simulate a completed login by writing the encrypted session through the store.
    if store is None:
        from cinebridge.core import Store as S

        store = S(tmp_path)
    store.set_secret_setting("tg_api_id", "12345")
    store.set_secret_setting("tg_api_hash", "abcdef0123456789")
    store.set_secret_setting("tg_session", "SESSION")
    r = client.post(
        "/api/connections",
        json={"name": "TG 搜索", "kind": "telegram", "config": {"chat": "@quarksearch"}},
    )
    assert r.status_code == 200, r.text
    assert r.json()["kind"] == "telegram"
    status = client.get("/api/telegram/status").json()
    assert status["logged_in"] is True
    assert status["has_source"] is True
