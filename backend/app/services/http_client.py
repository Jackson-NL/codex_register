"""网络层：curl_cffi impersonate="chrome"（TLS/JA3 指纹伪装）

替代裸 curl.exe / httpx，请求层指纹与浏览器 Chrome 一致，
用于 CF 临时邮箱 API / SMSBower API 等外部请求。
"""
import asyncio
import json
from typing import Any

from curl_cffi import requests as curl_requests

from ..config import settings

PROXY = settings.default_proxy
IMPERSONATE = "chrome"

# ── 哪些域名必须直连（不走翻墙代理）─────────────────────────────
# 2026-11-08 实测事故：容器化后 default_proxy 指向宿主机 mihomo，
# 所有请求（含 CF 临时邮箱）都走代理。切到日本节点后出现：
#   chatgpt.com            → HTTP 200 ✅
#   temp-api.708651.xyz    → HTTP 000 ❌
#      curl: (35) BoringSSL SSL_connect: Connection closed abruptly
# 而同一时刻宿主机直连 temp-api 是 HTTP 401（服务正常，只是没带 token）。
# 结论：临时邮箱是国内服务，走日本代理反而被握手掐断，必须直连。
# 判定放在请求层统一做，避免每个调用点各自处理。
DIRECT_HOST_KEYWORDS: tuple[str, ...] = (
    # CF 临时邮箱：国内服务，走翻墙代理会被 TLS 握手掐断
    "temp-api.708651.xyz",
    "708651.xyz",
    # 注意：不要把 sentinel.openai.com 加进来。
    # 2026-11-09 实测：它经代理返回 404（该路径只接受 POST，404 说明链路正常），
    # 直连同样 404，但直连会暴露本机公网 IP，且与 chatgpt/auth 的出口不一致
    # （同一会话里资产请求走日本、sentinel 却走本地，是明显的矛盾信号）。
    # 之前的 SentinelError 是节点瞬断导致的，与走不走代理无关。
)


def _should_bypass_proxy(url: str) -> bool:
    """该 URL 是否应强制直连。"""
    try:
        low = (url or "").lower()
    except Exception:  # noqa: BLE001
        return False
    return any(k.lower() in low for k in DIRECT_HOST_KEYWORDS)


def _get_kwargs(proxy: str = PROXY, timeout: float = 20.0, url: str = "") -> dict:
    kw: dict[str, Any] = {
        "impersonate": IMPERSONATE,
        "timeout": timeout,
        "headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
        },
    }
    if proxy and not _should_bypass_proxy(url):
        kw["proxies"] = {"http": proxy, "https": proxy}
    return kw


def get_sync(url: str, params: dict | None = None, proxy: str = PROXY, timeout: float = 20.0) -> str:
    """同步 GET（TLS 指纹 Chrome）"""
    resp = curl_requests.get(url, params=params, **_get_kwargs(proxy, timeout, url))
    resp.raise_for_status()
    return resp.text


def post_json_sync(url: str, body: dict, proxy: str = PROXY, timeout: float = 20.0, headers: dict | None = None) -> dict:
    """同步 POST JSON（TLS 指纹 Chrome）"""
    kw = _get_kwargs(proxy, timeout, url)
    kw["headers"]["Content-Type"] = "application/json"
    if headers:
        kw["headers"].update(headers)
    resp = curl_requests.post(url, data=json.dumps(body), **kw)
    resp.raise_for_status()
    return resp.json()


def get_json_sync(url: str, headers: dict | None = None, proxy: str = PROXY, timeout: float = 20.0) -> dict:
    kw = _get_kwargs(proxy, timeout, url)
    if headers:
        kw["headers"].update(headers)
    resp = curl_requests.get(url, **kw)
    resp.raise_for_status()
    return resp.json()


# ---------- 异步封装 ----------

async def get(url: str, params: dict | None = None, proxy: str = PROXY, timeout: float = 20.0) -> str:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: get_sync(url, params, proxy, timeout))


async def get_json(url: str, headers: dict | None = None, proxy: str = PROXY, timeout: float = 20.0) -> dict:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: get_json_sync(url, headers, proxy, timeout))


async def post_json(url: str, body: dict, proxy: str = PROXY, timeout: float = 20.0, headers: dict | None = None) -> dict:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: post_json_sync(url, body, proxy, timeout, headers))
