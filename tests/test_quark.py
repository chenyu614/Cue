"""Quark Cloud Drive adapter tests: share-转存入库, folder walk, auth expiry, engine routing."""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from cinebridge.app import create_app
from cinebridge.core import Store, normalize_cloud_path
from cinebridge.engine import DRIVE_KINDS, SHARE_DRIVE_KINDS, Engine
from cinebridge.quark import (
    QuarkAuthError,
    QuarkDirect,
    QuarkShareSource,
    share_id_from_url,
)

SHARE_URL = "https://pan.quark.cn/s/ebfb4324bc7f"


def _base_state():
    """A tiny in-memory Quark drive: / -> Cue影音 -> movie.mkv"""
    return {
        "0": [
            {"fid": "dir1", "file_name": "Cue影音", "dir": True, "size": 0},
            {"fid": "f0", "file_name": "readme.txt", "dir": False, "size": 10},
        ],
        "dir1": [{"fid": "f1", "file_name": "movie.mkv", "dir": False, "size": 4096}],
    }


def _handler(state, calls, save_mode="ok"):
    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        calls.append((req.method, path))
        if path == "/1/clouddrive/file/sort":
            fid = req.url.params.get("pdir_fid") or "0"
            rows = state.get(fid, [])
            return httpx.Response(
                200, json={"code": 0, "data": {"list": rows}, "metadata": {"_total": len(rows)}}
            )
        if path == "/account/info":
            return httpx.Response(200, json={"success": True, "data": {"nickname": "夸克用户"}})
        if path == "/1/clouddrive/share/sharepage/token":
            return httpx.Response(200, json={"code": 0, "data": {"stoken": "STOKEN"}})
        if path == "/1/clouddrive/share/sharepage/detail":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "list": [
                            {"fid": "s1", "file_name": "Dune.mkv", "share_fid_token": "T1", "dir": False}
                        ]
                    },
                },
            )
        if path == "/1/clouddrive/share/sharepage/save":
            if save_mode == "fail":
                return httpx.Response(200, json={"code": 41004, "message": "空间不足"})
            return httpx.Response(200, json={"code": 0, "data": {"task_id": "task-1"}})
        if path == "/1/clouddrive/task":
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"status": 2}})
        if path == "/1/clouddrive/file":
            return httpx.Response(200, json={"code": 0, "data": {"fid": "dir1"}})
        return httpx.Response(404, json={"code": 404, "message": "not found"})

    return handler


def _client(state, calls, save_mode="ok"):
    return httpx.Client(
        transport=httpx.MockTransport(_handler(state, calls, save_mode)),
        base_url="https://drive-pc.quark.cn",
    )


def test_share_id_parsing():
    assert share_id_from_url(SHARE_URL) == ("ebfb4324bc7f", "")
    assert share_id_from_url(SHARE_URL + "?pwd=ab12") == ("ebfb4324bc7f", "ab12")
    assert share_id_from_url("提取码: cd34 https://pan.quark.cn/s/abc") == ("abc", "cd34")
    with pytest.raises(ValueError):
        share_id_from_url("magnet:?xt=urn:btih:abc")
    with pytest.raises(ValueError):
        share_id_from_url("https://115.com/s/abc")


def test_quark_direct_ls_and_media_files():
    state, calls = _base_state(), []
    with _client(state, calls) as http:
        adapter = QuarkDirect({"cookie": "a=1", "root": "/Cue影音"}, http=http)
        items = adapter.ls("/Cue影音")
        assert [i["name"] for i in items] == ["movie.mkv"]
        assert adapter.media_files("/Cue影音") == ["/Cue影音/movie.mkv"]
        assert adapter.ls("/Cue影音", only_dirs=True) == []


def test_quark_direct_user_info():
    state, calls = _base_state(), []
    with _client(state, calls) as http:
        adapter = QuarkDirect({"cookie": "a=1"}, http=http)
        info = adapter.user_info()
        assert info["account"] == "夸克用户"


def test_quark_submit_saves_share_into_folder():
    state, calls = _base_state(), []
    with _client(state, calls) as http:
        adapter = QuarkDirect({"cookie": "a=1"}, http=http)
        adapter.submit(SHARE_URL, "/Cue影音")  # must not raise
        paths = [p for _, p in calls]
        assert "/1/clouddrive/share/sharepage/token" in paths
        assert "/1/clouddrive/share/sharepage/save" in paths
        assert "/1/clouddrive/task" in paths


def test_quark_submit_rejects_magnet():
    state, calls = _base_state(), []
    with _client(state, calls) as http:
        adapter = QuarkDirect({"cookie": "a=1"}, http=http)
        with pytest.raises(ValueError, match="夸克分享链接"):
            adapter.submit("magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", "/Cue影音")


def test_quark_submit_surfaces_api_error():
    state, calls = _base_state(), []
    with _client(state, calls, save_mode="fail") as http:
        adapter = QuarkDirect({"cookie": "a=1"}, http=http)
        with pytest.raises(ValueError, match="空间不足"):
            adapter.submit(SHARE_URL, "/Cue影音")


def test_quark_missing_cookie_raises_auth_error():
    with pytest.raises(QuarkAuthError):
        QuarkDirect({"cookie": ""})


def test_quark_client_uses_default_tls_context():
    """Regression: the X25519-only context used for Cloudflare made Quark abort the
    handshake (TLSV1_ALERT_INTERNAL_ERROR -> ConnectError in the UI)."""
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "cinebridge" / "quark.py"
    text = src.read_text(encoding="utf-8")
    assert "_TLS_CTX" not in text, "quark.py must not reuse the X25519-only TLS context"
    assert "verify=True" in text


def test_quark_expired_session_raises_auth_error():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": 401, "message": "未登录"})

    with httpx.Client(transport=httpx.MockTransport(handler), base_url="https://drive-pc.quark.cn") as http:
        adapter = QuarkDirect({"cookie": "a=1"}, http=http)
        with pytest.raises(QuarkAuthError):
            adapter.ls("/")


def test_quark_share_source_returns_share_links():
    payload = {
        "code": 0,
        "data": {
            "merged_by_type": {
                "quark": [
                    {"url": SHARE_URL, "note": "流浪地球2"},
                    {"url": "https://pan.quark.cn/s/deadbeef", "note": "流浪地球"},
                    {"url": "not-a-share", "note": "坏数据"},
                ]
            }
        },
    }

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        src = QuarkShareSource({"url": "https://example.invalid/api/search"}, http=http)
        hits = src.search("流浪地球")
        assert [h["share_url"] for h in hits] == [SHARE_URL, "https://pan.quark.cn/s/deadbeef"]
        assert all(h["format"] == "quark_share" for h in hits)


def test_quark_share_source_appends_search_path():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["path"] = req.url.path
        seen["ua"] = req.headers.get("user-agent", "")
        return httpx.Response(200, json={"code": 0, "data": {"merged_by_type": {"quark": []}}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        src = QuarkShareSource({"url": "https://pansou.example"}, http=http)
        assert src.search("x") == []
        assert seen["path"] == "/api/search"
        assert "Mozilla" in seen["ua"]


def test_quark_share_source_maps_http_errors():
    def make(status):
        return httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(status, text="nope")))

    with make(404) as http:
        with pytest.raises(ValueError, match="路径不对"):
            QuarkShareSource({"url": "https://p.example/api/search"}, http=http).search("x")
    with make(403) as http:
        with pytest.raises(ValueError, match="限流"):
            QuarkShareSource({"url": "https://p.example/api/search"}, http=http).search("x")
    with make(504) as http:
        with pytest.raises(ValueError, match="上游超时"):
            QuarkShareSource({"url": "https://p.example/api/search"}, http=http).search("x")


def test_quark_share_source_uses_get_with_kw_param():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["method"] = req.method
        seen["kw"] = req.url.params.get("kw")
        # A flat shape (not Pansou's merged_by_type) must still parse.
        body = {
            "code": 0,
            "data": {"results": [{"title": "流浪地球2", "share_url": SHARE_URL}]},
        }
        return httpx.Response(200, json=body)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        src = QuarkShareSource({"url": "http://10.0.0.10:8899/api/search"}, http=http)
        hits = src.search("流浪地球")
        assert seen["method"] == "GET"
        assert seen["kw"] == "流浪地球"
        assert hits[0]["share_url"] == SHARE_URL
        assert hits[0]["title"] == "流浪地球2"


def test_quark_share_source_post_mode():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["method"] = req.method
        return httpx.Response(200, json={"data": {"merged_by_type": {"quark": []}}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        src = QuarkShareSource({"url": "https://p.example/api/search", "method": "post"}, http=http)
        assert src.search("x") == []
        assert seen["method"] == "POST"


def test_drive_kinds_prefers_quark():
    assert DRIVE_KINDS[0] == "quark"
    assert "p115" in DRIVE_KINDS
    assert SHARE_DRIVE_KINDS == ("quark",)


def test_engine_enqueue_routes_share_url_for_quark(tmp_path):
    store = Store(tmp_path)
    engine = Engine(store, default_gateway="")
    cid = store.save_connection(
        {"id": "q1", "name": "夸克", "kind": "quark", "config": {"cookie": "a=1", "root": "/Cue影音"}}
    )["id"]
    batched = store.cache_resources(
        [{"title": "流浪地球2", "name": "流浪地球2.2023.2160p", "share_url": SHARE_URL}], "src-1"
    )
    rid = batched[0]["id"]
    task = engine.enqueue_resource(rid, cid)
    assert task["magnet"] == SHARE_URL


def test_engine_enqueue_magnet_without_share_source_explains(tmp_path):
    store = Store(tmp_path)
    engine = Engine(store, default_gateway="")
    cid = store.save_connection(
        {"id": "q1", "name": "夸克", "kind": "quark", "config": {"cookie": "a=1", "root": "/Cue影音"}}
    )["id"]
    batched = store.cache_resources(
        [
            {
                "title": "沙丘2",
                "name": "Dune.2024.2160p",
                "magnet": "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
            }
        ],
        "src-1",
    )
    rid = batched[0]["id"]
    with pytest.raises(ValueError, match="分享链接"):
        engine.enqueue_resource(rid, cid)


def test_api_quark_cookie_binding(tmp_path, monkeypatch):
    app = create_app(tmp_path, worker=False)
    client = TestClient(app)

    def fake_user_info(self):
        return {"ok": True, "account": "夸克用户", "uid": "u1", "space_remain": "1.0TB"}

    monkeypatch.setattr(QuarkDirect, "user_info", fake_user_info)
    r = client.post("/api/quark/cookie", json={"cookie": "__puus=abc; __pus=def", "root": "/Cue影音"})
    assert r.status_code == 200, r.text
    assert r.json()["account"] == "夸克用户"
    state = client.get("/api/cue/state").json()
    assert state["has_115"] is True
    assert state["drive"]["kind"] == "quark"
    assert state["mode"] == "115"


def test_api_quark_cookie_rejects_garbage(tmp_path):
    client = TestClient(create_app(tmp_path, worker=False))
    r = client.post("/api/quark/cookie", json={"cookie": "no-equals-sign-here"})
    assert r.status_code == 400 or r.status_code == 422


def test_api_quark_cookie_network_error_is_not_500(tmp_path, monkeypatch):
    """A transport failure must surface as a readable 400, never a bare 500."""
    import httpx as _httpx

    from cinebridge import app as app_mod

    class _Boom:
        def __init__(self, cfg):
            pass

        def user_info(self):
            raise _httpx.ConnectTimeout("timed out")

        def close(self):
            pass

    monkeypatch.setattr(app_mod, "QuarkDirect", _Boom)
    client = TestClient(app_mod.create_app(tmp_path, worker=False), raise_server_exceptions=False)
    r = client.post("/api/quark/cookie", json={"cookie": "__puus=abc; __pus=def"})
    assert r.status_code == 400
    assert "超时" in r.text


def test_api_quark_cookie_auth_error_mentions_cookie(tmp_path, monkeypatch):
    from cinebridge import app as app_mod
    from cinebridge.quark import QuarkAuthError

    class _Denied:
        def __init__(self, cfg):
            pass

        def user_info(self):
            raise QuarkAuthError("expired")

        def close(self):
            pass

    monkeypatch.setattr(app_mod, "QuarkDirect", _Denied)
    client = TestClient(app_mod.create_app(tmp_path, worker=False), raise_server_exceptions=False)
    r = client.post("/api/quark/cookie", json={"cookie": "__puus=abc; __pus=def"})
    assert r.status_code == 400
    assert "Cookie" in r.text


def test_api_quark_unbind(tmp_path, monkeypatch):
    client = TestClient(create_app(tmp_path, worker=False))
    monkeypatch.setattr(
        QuarkDirect, "user_info", lambda self: {"ok": True, "account": "u", "uid": "", "space_remain": ""}
    )
    client.post("/api/quark/cookie", json={"cookie": "a=1; b=2"})
    r = client.delete("/api/cue/drive")
    assert r.status_code == 200
    assert r.json()["has_115"] is False
    assert r.json()["mode"] == "magnet"


def test_normalize_cloud_path_used_for_quark_root():
    assert normalize_cloud_path("/Cue影音/", default="/") == "/Cue影音"
