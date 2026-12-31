"""Quark Cloud Drive adapter built on the public web drive API.

Quark exposes no magnet/offline endpoint, so this adapter archives resources by
saving a Quark share link into the user's drive ("share 转存") instead of
submitting an offline magnet task. The adapter keeps the same surface as
``P115Direct`` so ``engine.py`` can treat both drives identically.
"""

from __future__ import annotations

import json
import posixpath
import random
import re
import time
import urllib.parse

import httpx

from .connectors import _classify_resolved_ip, _discover_system_http_proxy
from .core import normalize_cloud_path

BASE_URL = "https://drive-pc.quark.cn"
SHARE_RE = re.compile(r"pan\.quark\.cn/s/([A-Za-z0-9]+)")

MEDIA_EXTS = {
    ".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".iso", ".wmv", ".flv", ".webm", ".rmvb"
}

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) quark-cloud-drive/3.14.2 Chrome/131.0.0.0 Safari/537.36"
)


class QuarkAuthError(ValueError):
    """Raised when the Quark cookie is missing, expired, or rejected by the API."""


def _http_client(cookie: str = "") -> httpx.Client:
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://pan.quark.cn/",
    }
    if cookie:
        headers["Cookie"] = cookie
    proxy_url = ""
    if _classify_resolved_ip("drive-pc.quark.cn") == "fake_ip":
        proxy_url = _discover_system_http_proxy(allow_port_probe=True)
    # Use the stock TLS context: the X25519-only curve used for Cloudflare edges makes
    # Quark's servers abort the handshake (TLSV1_ALERT_INTERNAL_ERROR).
    return httpx.Client(
        verify=True,
        timeout=httpx.Timeout(15.0, connect=5.0),
        follow_redirects=True,
        trust_env=False,
        proxy=proxy_url or None,
        headers=headers,
    )


def share_id_from_url(url: str) -> tuple[str, str]:
    """Split a Quark share URL/text into (pwd_id, passcode)."""
    text = str(url or "").strip()
    m = SHARE_RE.search(text)
    if not m:
        raise ValueError("不是有效的夸克分享链接（形如 https://pan.quark.cn/s/xxxx）")
    pwd = ""
    pw = re.search(r"(?:提取码|密码|pwd|passcode)\s*[:：=]?\s*([A-Za-z0-9]{4})", text)
    if pw:
        pwd = pw.group(1)
    else:
        q = re.search(r"[?&]pwd=([A-Za-z0-9]{4})", text)
        if q:
            pwd = q.group(1)
    return m.group(1), pwd


class QuarkDirect:
    """Quark adapter implementing prepare / submit / status / media_files / ls / user_info."""

    def __init__(self, config: dict, http: httpx.Client | None = None):
        self.config = dict(config or {})
        self.cookie = str(self.config.get("cookie") or "").strip()
        if not self.cookie:
            raise QuarkAuthError("尚未登录夸克网盘，请先扫码或粘贴 Cookie 绑定")
        self.http = http or _http_client(self.cookie)
        self._own_http = http is None
        self._fid_cache: dict[str, str] = {"/": "0"}

    def close(self):
        if self._own_http:
            self.http.close()

    def _params(self) -> dict:
        return {"pr": "ucpro", "fr": "pc", "uc_param_str": ""}

    def _call(self, method: str, path: str, action: str, **kwargs) -> dict:
        params = dict(self._params(), **(kwargs.pop("params", None) or {}))
        r = self.http.request(method, f"{BASE_URL}{path}", params=params, **kwargs)
        if r.status_code in (401, 403):
            raise QuarkAuthError("夸克登录态已失效，请重新扫码绑定")
        r.raise_for_status()
        try:
            obj = r.json()
        except json.JSONDecodeError:
            raise QuarkAuthError(f"{action}失败：夸克返回了非 JSON 响应，登录态可能已失效") from None
        if not isinstance(obj, dict):
            raise ValueError(f"{action}返回格式异常")
        code = obj.get("code")
        if code not in (0, "OK", None) and obj.get("status") in (401, 403):
            raise QuarkAuthError("夸克登录态已失效，请重新扫码绑定")
        if code not in (0, "OK", None):
            msg = str(obj.get("message") or action)
            if "登录" in msg or "token" in msg.lower():
                raise QuarkAuthError("夸克登录态已失效，请重新扫码绑定")
            raise ValueError(f"{action}失败：{msg}")
        return obj

    def user_info(self) -> dict:
        r = self.http.get(
            "https://pan.quark.cn/account/info", params={"fr": "pc", "platform": "pc"}
        )
        r.raise_for_status()
        try:
            obj = r.json()
        except json.JSONDecodeError:
            raise QuarkAuthError("读取夸克账号失败，登录态可能已失效") from None
        data = obj.get("data") or {}
        if not data.get("nickname"):
            raise QuarkAuthError("夸克登录已失效，请重新扫码")
        cap = {}
        try:
            cap = self._call("GET", "/1/clouddrive/capacity/growth/info", "读取夸克空间").get("data") or {}
        except Exception:
            cap = {}
        total = cap.get("cap", {}).get("total", 0) or 0
        used = cap.get("cap", {}).get("used", 0) or 0
        return {
            "ok": True,
            "account": str(data.get("nickname") or self.config.get("account") or "我的夸克"),
            "uid": str(data.get("puuid") or ""),
            "space_remain": _human_size(max(0, total - used)) if total else "",
        }

    def _list_fid(self, pdir_fid: str, limit: int = 100, max_pages: int = 20) -> list[dict]:
        rows: list[dict] = []
        page = 1
        while page <= max_pages:
            params = dict(
                self._params(),
                pdir_fid=str(pdir_fid),
                _page=str(page),
                _size=str(limit),
                _fetch_total="1",
                _sort="file_type:asc,updated_at:desc",
                fetch_all_file="1",
                fetch_risk_file_name="1",
            )
            obj = self._call("GET", "/1/clouddrive/file/sort", "读取夸克目录", params=params)
            batch = (obj.get("data") or {}).get("list") or []
            rows.extend(batch)
            total = int((obj.get("metadata") or {}).get("_total") or 0)
            if not batch or (total and len(rows) >= total):
                break
            page += 1
        return rows

    def _resolve_fid(self, path: str, create: bool = False) -> str:
        norm = normalize_cloud_path(path or "/", default="/")
        if norm in self._fid_cache:
            return self._fid_cache[norm]
        parts = [p for p in norm.split("/") if p]
        cur_path = ""
        fid = "0"
        for part in parts:
            cur_path = cur_path + "/" + part
            if cur_path in self._fid_cache:
                fid = self._fid_cache[cur_path]
                continue
            found = None
            for e in self._list_fid(fid):
                if bool(e.get("dir")) and str(e.get("file_name") or "") == part:
                    found = str(e.get("fid") or "")
                    break
            if not found:
                if not create:
                    raise ValueError(f"夸克中找不到目录 {cur_path}")
                obj = self._call(
                    "POST",
                    "/1/clouddrive/file",
                    "创建夸克目录",
                    json={"pdir_fid": fid, "file_name": part, "dir_path": "", "dir_init_lock": False},
                )
                found = str((obj.get("data") or {}).get("fid") or "")
                if not found:
                    for e in self._list_fid(fid):
                        if bool(e.get("dir")) and str(e.get("file_name") or "") == part:
                            found = str(e.get("fid") or "")
                            break
                if not found:
                    raise ValueError(f"无法在夸克创建目录 {cur_path}")
            fid = found
            self._fid_cache[cur_path] = fid
        return fid

    def ls(self, path: str = "/", only_dirs: bool = False) -> list[dict]:
        norm = normalize_cloud_path(path or "/", default="/")
        fid = self._resolve_fid(norm, create=False)
        out = []
        for e in self._list_fid(fid):
            name = str(e.get("file_name") or "")
            if not name:
                continue
            is_dir = bool(e.get("dir"))
            if only_dirs and not is_dir:
                continue
            full = (norm.rstrip("/") + "/" + name) if norm != "/" else ("/" + name)
            item = {"name": name, "path": full, "is_dir": is_dir, "size": int(e.get("size") or 0)}
            if is_dir:
                item["cid"] = str(e.get("fid") or "")
                self._fid_cache[full] = item["cid"]
            out.append(item)
        return out

    def ls_dirs(self, path: str = "/") -> list[dict]:
        return self.ls(path, only_dirs=True)

    def prepare(self, folder: str) -> str:
        return self._resolve_fid(normalize_cloud_path(folder, default="/"), create=True)

    def submit(self, share_url: str, folder: str) -> None:
        """Save a Quark share into ``folder``. Raises ValueError for non-share input."""
        pwd_id, passcode = share_id_from_url(share_url)
        to_fid = self._resolve_fid(normalize_cloud_path(folder, default="/"), create=True)
        tok = self._call(
            "POST",
            "/1/clouddrive/share/sharepage/token",
            "获取夸克分享令牌",
            json={"pwd_id": pwd_id, "passcode": passcode},
        )
        stoken = str((tok.get("data") or {}).get("stoken") or "")
        if not stoken:
            raise ValueError("夸克分享链接无效或需要提取码")
        detail = (self._call(
            "GET",
            "/1/clouddrive/share/sharepage/detail",
            "读取夸克分享内容",
            params=dict(
                self._params(),
                pwd_id=pwd_id,
                stoken=stoken,
                pdir_fid="0",
                force="0",
                _page="1",
                _size="50",
                _fetch_banner="0",
                _fetch_share="0",
                _fetch_total="1",
                _sort="file_type:asc,updated_at:desc",
                ver="2",
            ),
        ).get("data") or {})
        files = detail.get("list") or []
        if not files:
            raise ValueError("夸克分享内容为空或已失效")
        obj = self._call(
            "POST",
            "/1/clouddrive/share/sharepage/save",
            "转存夸克分享",
            params=dict(
                self._params(),
                app="clouddrive",
                __dt=str(int(random.uniform(1, 5) * 60 * 1000)),
                __t=str(time.time()),
            ),
            json={
                "fid_list": [f.get("fid") for f in files],
                "fid_token_list": [f.get("share_fid_token") for f in files],
                "to_pdir_fid": to_fid,
                "pwd_id": pwd_id,
                "stoken": stoken,
                "pdir_fid": "0",
                "scene": "link",
            },
        )
        task_id = str((obj.get("data") or {}).get("task_id") or "")
        if not task_id:
            raise ValueError("夸克转存任务创建失败，请检查分享是否失效或空间不足")
        self._wait_task(task_id)

    def _wait_task(self, task_id: str, timeout: float = 25.0) -> dict:
        deadline = time.time() + timeout
        retry = 0
        while time.time() < deadline:
            try:
                obj = self._call(
                    "GET",
                    "/1/clouddrive/task",
                    "查询夸克任务",
                    params=dict(
                        self._params(),
                        task_id=task_id,
                        retry_index=str(retry),
                        __dt=str(int(random.uniform(1, 5) * 60 * 1000)),
                        __t=str(time.time()),
                    ),
                )
            except QuarkAuthError:
                raise
            except Exception:
                time.sleep(0.5)
                retry += 1
                continue
            data = obj.get("data") or {}
            if int(data.get("status") or 0) == 2:
                if data.get("message"):
                    raise ValueError(f"夸克转存失败：{data['message']}")
                return data
            time.sleep(0.5)
            retry += 1
        return {}

    def status(self, share_key: str, folder: str = "") -> dict:
        """Report whether a share's files already landed in ``folder`` (转存 has no async progress)."""
        try:
            files = self.media_files(folder) if folder else []
        except QuarkAuthError:
            raise
        except Exception:
            files = []
        if files:
            return {"status": "finished", "progress": 100.0}
        return {"status": "downloading", "progress": 0.0}

    def media_files(self, folder: str) -> list[str]:
        found: list[str] = []

        def walk(path: str, depth: int):
            if depth > 5:
                return
            try:
                items = self.ls(path)
            except QuarkAuthError:
                raise
            except Exception:
                return
            for it in items:
                if it["is_dir"]:
                    walk(it["path"], depth + 1)
                else:
                    ext = posixpath.splitext(it["name"])[1].lower()
                    if ext in MEDIA_EXTS and int(it.get("size") or 0) > 0:
                        found.append(it["path"])

        walk(normalize_cloud_path(folder, default="/"), 0)
        return found


def _human_size(n: int) -> str:
    step = 1024.0
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < step:
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= step
    return f"{n:.1f}PB"


def _extract_share_entries(obj) -> list[dict]:
    """Pull share entries out of the several result shapes aggregators return.

    Handles Pansou's ``data.merged_by_type.quark``, a flat ``data.results``/``list``,
    and a bare top-level ``results``/``items`` array.
    """
    if not isinstance(obj, dict):
        return []
    data = obj.get("data") if isinstance(obj.get("data"), (dict, list)) else None
    if isinstance(data, dict):
        merged = data.get("merged_by_type")
        if isinstance(merged, dict) and isinstance(merged.get("quark"), list):
            return [e for e in merged["quark"] if isinstance(e, dict)]
        for key in ("results", "list", "items", "records"):
            if isinstance(data.get(key), list):
                return [e for e in data[key] if isinstance(e, dict)]
    if isinstance(data, list):
        return [e for e in data if isinstance(e, dict)]
    for key in ("results", "items", "list"):
        if isinstance(obj.get(key), list):
            return [e for e in obj[key] if isinstance(e, dict)]
    return []


class QuarkShareSource:
    """Search source that returns Quark share links (转存 targets) for a title."""

    def __init__(self, config: dict, http: httpx.Client | None = None):
        self.config = dict(config or {})
        self.url = str(self.config.get("url") or "").strip()
        if not self.url:
            raise ValueError("夸克分享搜索源缺少服务地址")
        # Accept either the instance root or the full search path.
        parts = urllib.parse.urlsplit(self.url)
        if parts.path in ("", "/"):
            self.url = self.url.rstrip("/") + "/api/search"
        self.http = http or _http_client()

    def search(self, query: str) -> list[dict]:
        headers = {
            "User-Agent": BROWSER_UA,
            "Accept": "application/json",
        }
        if self.config.get("token"):
            headers["Authorization"] = "Bearer " + str(self.config["token"])
        try:
            if self.config.get("method", "get").lower() == "post":
                r = self.http.post(
                    self.url,
                    json={"kw": query, "res": "quark", "cloud_types": ["quark"]},
                    headers=dict(headers, **{"Content-Type": "application/json"}),
                )
            else:
                r = self.http.get(
                    self.url,
                    params={"kw": query, "res": "quark", "cloud_types": "quark"},
                    headers=headers,
                )
            r.raise_for_status()
            obj = r.json()
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            if code in (403, 429):
                raise ValueError(
                    "夸克分享搜索源拒绝了请求（可能触发限流或反爬），请换用自建 Pansou 实例或稍后重试"
                ) from None
            if code in (404, 405):
                raise ValueError(
                    "夸克分享搜索源路径不对，应填写形如 https://你的实例/api/search 的完整地址"
                ) from None
            if code in (502, 503, 504):
                raise ValueError(
                    "夸克分享搜索源上游超时（网关 5xx），说明它自己连不上聚合搜索源，"
                    "请先到那个服务确认能搜出结果，再回 Cue 使用"
                ) from None
            raise ValueError(f"夸克分享搜索源返回 {code}，请检查地址或访问令牌") from None
        except httpx.HTTPError:
            raise ValueError("夸克分享搜索源无法访问，请检查服务地址与网络") from None
        except json.JSONDecodeError:
            raise ValueError("夸克分享搜索源返回了非 JSON 响应") from None
        entries = _extract_share_entries(obj)
        out = []
        for e in entries[:50]:
            url = str(e.get("url") or e.get("share_url") or e.get("link") or "")
            if not SHARE_RE.search(url):
                continue
            note = str(e.get("note") or e.get("title") or e.get("name") or query)
            out.append(
                {
                    "title": note[:200],
                    "name": note[:500],
                    "year": None,
                    "resolution": 0,
                    "size": 0,
                    "share_url": url,
                    "format": "quark_share",
                }
            )
        return out
