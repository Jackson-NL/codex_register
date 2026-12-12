#!/usr/bin/env python3
"""定向探针：OAuth authorize 落到 email-verification 时，页面到底提供什么出口。

实验序列（同一会话，一次登录）：
  A. 网页登录（复用 ProtocolReloginClient._web_login，拿到已认证会话）
  B. GET /oauth/authorize 跟随 302 到 email-verification，dump 页面 a[href]/按钮
  C. 实验1：重新 GET /oauth/authorize —— 状态机是否复判
  D. 实验2：按页面提供的出口走（若有 Continue with password 链接则跟随）
  E. 实验3：GET /log-in/password 后直接 POST password/verify（对照 diag 的 409）

只打印脱敏内容：query 值一律打码，不打印任何 token/密码。
"""
from __future__ import annotations

import asyncio
import re
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

from app.config import settings  # noqa: E402
from app.services import account_relogin_protocol as proto  # noqa: E402
from app.services.account_relogin_protocol import ProtocolReloginClient  # noqa: E402

ACCOUNT = sys.argv[1] if len(sys.argv) > 1 else "2257"


def mask_url(url: str) -> str:
    p = urlsplit(url)
    keys = "&".join(f"{k}=…" for k in proto.parse_qs(p.query)) if p.query else ""
    return f"{p.hostname}{p.path}" + (f"?{keys}" if keys else "")


def dump_links(html: str, label: str) -> None:
    anchors = re.findall(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html, re.S)
    buttons = re.findall(r"<button[^>]*>(.*?)</button>", html, re.S)
    print(f"--- {label} ---")
    for href, text in anchors[:12]:
        text = re.sub(r"<[^>]+>", "", text).strip()[:40]
        print(f"  a[href={mask_url(href) if href.startswith('http') or href.startswith('/') else href}] text={text!r}")
    for text in buttons[:12]:
        text = re.sub(r"<[^>]+>", "", text).strip()[:40]
        if text:
            print(f"  button text={text!r}")
    # 关键文案探测
    for marker in ("Continue with password", "Check your inbox", "verification code", "Resend"):
        if marker.lower() in html.lower():
            print(f"  MARKER: {marker}")


async def main() -> int:
    con = sqlite3.connect(BACKEND / "data" / "openai_register.db")
    con.row_factory = sqlite3.Row
    acc = con.execute(
        "SELECT id, email, password, totp_secret, proxy FROM accounts WHERE id=? OR email=?",
        (int(ACCOUNT) if ACCOUNT.isdigit() else -1, ACCOUNT),
    ).fetchone()
    con.close()
    if not acc:
        print("account not found")
        return 1

    proxy = (acc["proxy"] or settings.default_proxy or "").strip()
    email, password, totp = acc["email"], acc["password"], acc["totp_secret"]
    print(f"== 账号 {email} (id={acc['id']})")

    def stage(value: str) -> None:
        print(f"  [stage] {value}")

    session = proto.AsyncSession(
        impersonate="safari180",
        http_version="v1",
        proxy=proxy or None,
        trust_env=False,
    )
    client = ProtocolReloginClient(session, on_stage=stage, warm_up=False, proxy=proxy)
    client.email, client.password, client.totp_secret = email.strip().lower(), password, totp

    try:
        # A. 网页登录（复用协议实现，拿到已认证会话）
        web_at, _cookie = await client._web_login()
        print(f"A. 网页登录成功 web_at={'有' if web_at else '无'}")

        # B. OAuth authorize → 跟到 email-verification，dump 页面
        import base64 as _b64
        import hashlib as _hashlib
        import secrets as _secrets
        from urllib.parse import urlencode as _urlencode

        verifier, state = _secrets.token_urlsafe(48), _secrets.token_urlsafe(32)
        challenge = _b64.urlsafe_b64encode(_hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        authorize = proto.AUTH + "/oauth/authorize?" + _urlencode({
            "client_id": proto.CLIENT_ID,
            "redirect_uri": proto.REDIRECT_URI,
            "response_type": "code",
            "scope": proto.SCOPES,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "login_hint": email,
        })
        response = await client._request("GET", authorize)
        hops = 0
        while 300 <= response.status_code < 400 and hops < 8:
            loc = response.headers.get("location", "")
            print(f"B. 302 -> {mask_url(loc)}")
            response = await client._request("GET", proto.urljoin(authorize, loc))
            hops += 1
        print(f"B. 落点 status={response.status_code} url={mask_url(str(response.url) if hasattr(response, 'url') else 'n/a')}")
        html = str(response.text or "")
        dump_links(html, "B. email-verification 页面元素")
        ev_url = None
        # 从 redirect 链记录 email-verification 的最终 URL（含 query）供后续实验用
        try:
            # response.url 在 curl_cffi 里可能没有；从 _navigate 无法拿到，改从 hops 记录
            pass
        except Exception:  # noqa: BLE001
            pass

        # C. 实验1：重新 GET authorize，看状态机复判
        response2 = await client._request("GET", authorize)
        hops = 0
        chain = []
        while 300 <= response2.status_code < 400 and hops < 8:
            loc = response2.headers.get("location", "")
            chain.append(mask_url(loc))
            response2 = await client._request("GET", proto.urljoin(authorize, loc))
            hops += 1
        print(f"C. 重新 authorize 落点 status={response2.status_code} chain={chain}")
        if response2.status_code == 200:
            dump_links(str(response2.text or ""), "C. 重新 authorize 落点页面元素")

        # D. 实验2：GET /log-in/password（带 authorize 域根 query —— 若页面曾给过 auth_page）
        response3 = await client._request("GET", proto.AUTH + "/log-in/password")
        print(f"D. GET /log-in/password -> {response3.status_code}")
        try:
            data = response3.json()
            page = data.get("page") or {}
            print(f"   page.type={page.get('type') if isinstance(page, dict) else data.get('type')}")
        except Exception:  # noqa: BLE001
            print("   (HTML shell)")

        # E. 实验3：POST password/verify（对照 409 invalid_state）
        try:
            response4 = await client._post(
                "/api/accounts/password/verify",
                {"password": password},
                referer=proto.AUTH + "/log-in/password",
            )
            print(f"E. POST password/verify -> {response4.status_code}")
            try:
                data = response4.json()
                page = data.get("page") or {}
                print(f"   page.type={page.get('type') if isinstance(page, dict) else data.get('type')}")
            except Exception:  # noqa: BLE001
                print("   (non-json)")
        except proto.ReloginError as error:
            print(f"E. POST password/verify -> ReloginError code={error.code}")
        return 0
    finally:
        client.password = client.totp_secret = ""
        try:
            await session.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
