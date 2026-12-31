"""Telegram bot intake tests: title sanitising, owner gate, reply formatting, endpoints."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from cinebridge.app import create_app
from cinebridge.core import Store
from cinebridge.telegram_bot import (
    BotIntake,
    is_allowed_sender,
    parse_owner_ids,
    reply_summary,
    sanitize_title,
)
from cinebridge.telegram_search import TelegramSearchError

SHARE = "https://pan.quark.cn/s/ebfb4324bc7f"


def test_sanitize_title_strips_command():
    assert sanitize_title("  流浪地球2  ") == "流浪地球2"
    assert sanitize_title("/s 流浪地球") == "流浪地球"
    assert sanitize_title("/S   沙丘   2") == "沙丘 2"
    assert sanitize_title("/search 奥本海默") == "奥本海默"


def test_sanitize_title_truncates():
    assert len(sanitize_title("长" * 500)) == 120


def test_parse_owner_ids_variants():
    assert parse_owner_ids("123") == {"123"}
    assert parse_owner_ids("123, 456") == {"123", "456"}
    assert parse_owner_ids([123, 456]) == {"123", "456"}
    assert parse_owner_ids("") == set()
    assert parse_owner_ids(None) == set()


def test_owner_gate_rejects_when_unconfigured():
    # An empty allow-list must reject everyone, not accept everyone.
    assert is_allowed_sender(123, set()) is False
    assert is_allowed_sender(123, {"123"}) is True
    assert is_allowed_sender(999, {"123"}) is False


def test_reply_summary_lists_links():
    hits = [
        {"title": "流浪地球2 (2023)", "share_url": SHARE},
        {"title": "流浪地球1", "share_url": "https://pan.quark.cn/s/bbb"},
    ]
    text = reply_summary(hits)
    assert "找到 2 条" in text
    assert SHARE in text
    assert "1. 流浪地球2" in text


def test_reply_summary_empty():
    assert "没有" in reply_summary([])


def test_bot_intake_requires_token_and_group():
    base = {"api_id": "1", "api_hash": "h", "session": "s"}
    with pytest.raises(TelegramSearchError, match="资源群"):
        BotIntake(dict(base, bot_token="123:abc"))
    with pytest.raises(TelegramSearchError, match="bot token"):
        BotIntake(dict(base, chat="@group"))


def test_bot_intake_accepts_full_config():
    intake = BotIntake(
        {
            "api_id": "1",
            "api_hash": "h",
            "session": "s",
            "chat": "@quarkgroup",
            "bot_token": "123456789:AAxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
            "owner_ids": "42",
        }
    )
    assert intake.owners == {"42"}
    assert intake.group == "@quarkgroup"


def test_bot_poll_answers_owner_and_ignores_stranger(monkeypatch):
    """A stranger's message must be ignored; the owner's title must trigger a search."""
    import asyncio

    intake = BotIntake(
        {
            "api_id": "1",
            "api_hash": "h",
            "session": "s",
            "chat": "@quarkgroup",
            "bot_token": "123456789:AAxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
            "owner_ids": "42",
        }
    )
    searched, sent = [], []

    monkeypatch.setattr(
        intake.search, "search", lambda q: searched.append(q) or [{"title": "T", "share_url": SHARE}]
    )

    class FakeHttp:
        async def get(self, url, params=None, timeout=None):
            class R:
                status_code = 200

                def raise_for_status(self):
                    pass

                def json(self):
                    return {
                        "result": [
                            {"update_id": 1, "message": {"text": "流浪地球", "from": {"id": 999},
                                                        "chat": {"id": 999}}},
                            {"update_id": 2, "message": {"text": "/s 沙丘2", "from": {"id": 42},
                                                        "chat": {"id": 42}}},
                        ]
                    }

            return R()

        async def post(self, url, json=None, timeout=None):
            sent.append(json)
            return None

    handled = asyncio.run(intake._poll_once(FakeHttp()))
    assert handled == 1
    assert searched == ["沙丘2"]
    assert any("未授权" in (m or {}).get("text", "") for m in sent)
    assert any(SHARE in (m or {}).get("text", "") for m in sent)


def test_api_bot_config_rejects_bad_token(tmp_path):
    client = TestClient(create_app(tmp_path, worker=False))
    r = client.post("/api/telegram/bot", json={"bot_token": "not-a-token", "owner_ids": "42"})
    assert r.status_code == 400 or r.status_code == 422


def test_api_bot_config_requires_owner(tmp_path):
    client = TestClient(create_app(tmp_path, worker=False))
    r = client.post(
        "/api/telegram/bot",
        json={"bot_token": "123456789:AAxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx", "owner_ids": ""},
    )
    assert r.status_code >= 400


def test_api_bot_config_saved_without_network(tmp_path, monkeypatch):
    app = create_app(tmp_path, worker=False)
    client = TestClient(app)
    store = Store(tmp_path)

    class FakeResp:
        status_code = 200

        def json(self):
            return {"ok": True, "result": {"username": "my_cue_bot"}}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url):
            return FakeResp()

    monkeypatch.setattr("cinebridge.app.httpx.Client", FakeClient)
    r = client.post(
        "/api/telegram/bot",
        json={"bot_token": "123456789:AAxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx", "owner_ids": "42"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["bot_username"] == "my_cue_bot"
    assert store.get_secret_setting("tg_bot_token").startswith("123456789:")
    status = client.get("/api/telegram/status").json()
    assert status["bot_configured"] is True
    assert status["owner_ids"] == ["42"]
