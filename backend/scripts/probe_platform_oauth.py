#!/usr/bin/env python3
"""探针：用 OpenAI Platform Web 客户端（gptGrok2api 同款参数）走协议登录，验证：

1. 这个 client 的 authorize 是否触发 email-otp step-up（Codex CLI client 会被挡）
2. 能否拿到 callback code 并交换出 RT（offline_access）

流程完全对齐 internal/oauth/openai_login.go 的 Start() 参数集 + 本项目的协议登录步骤。
成功时把新凭据回写账号库（与 gptGrok2api 的 AddAccounts(source_type=oauth_login) 同语义）。
只打印状态与长度，不打印 token/密码。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import random
import secrets
import sqlite3
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

import pyotp  # noqa: E402
from curl_cffi.requests import AsyncSession  # noqa: E402

from app.config import settings  # noqa: E402

AUTH = "https://auth.openai.com"
# gptGrok2api internal/oauth/openai_login.go 的官方 Platform Web 客户端参数
CLIENT_ID = "app_2SKx67EdpoN0G6j64fRvigXD"
AUDIENCE = "https://api.openai.com/v1"
REDIRECT = "https://platform.openai.com/auth/callback"
AUTH0_CLIENT = "eyJuYW1lIjoiYXV0aDAtc3BhLWpzIiwidmVyc2lvbiI6IjEuMjEuMCJ9"
LOGIN_TOKEN_URL = AUTH + "/api/accounts/oauth/token"

ACCOUNT = sys.argv[1] if len(sys.argv) > 1 else "t16680316826_ua1hgv8rfu1@2925.com"


def mask_url(url: str) -> str:
    p = urlsplit(url)
    keys = "&".join(f"{k}=…" for k in parse_qs(p.query)) if p.query else ""
    return f"{p.hostname}{p.path}" + (f"?{keys}" if keys else "")


class Flow:
    def __init__(self, session, email: str, password: str, totp: str):
        self.session = session
        self.email = email
        self.password = password
        self.totp = totp
        self.submitted: set[str] = set()
        self.calls = 0

    async def pace(self):
        await asyncio.sleep(random.uniform(0.4, 1.2))

    async def request(self, method: str, url: str, **kwargs):
        p = urlsplit(url)
        if p.scheme != "https" or p.hostname != "auth.openai.com":
            raise RuntimeError(f"non-auth host blocked: {p.hostname}")
        self.calls += 1
        await self.pace()
        started = time.monotonic()
        response = await self.session.request(method, url, allow_redirects=False, timeout=45, **kwargs)
        cost = (time.monotonic() - started) * 1000
        note = ""
        if 300 <= response.status_code < 400:
            loc = response.headers.get("location", "")
            note = f" -> {mask_url(loc)}" if loc else " -> (no location)"
            target = urlsplit(loc) if loc else None
            if target and target.hostname == "platform.openai.com":
                note += "  ★ PLATFORM CALLBACK"
        elif response.status_code >= 400:
            try:
                err = response.json().get("error", {})
                if isinstance(err, dict):
                    note += f" err={ {k: str(v)[:50] for k, v in err.items() if k in ('code', 'type')} }"
            except Exception:  # noqa: BLE001
                pass
        else:
            try:
                data = response.json()
                page = data.get("page") or {}
                ptype = page.get("type") if isinstance(page, dict) else data.get("type")
                if ptype:
                    note = f" page.type={ptype}"
            except Exception:  # noqa: BLE001
                pass
        print(f"  #{self.calls:02d} {method:6s} {p.hostname}{p.path[:70]} -> {response.status_code} ({cost:.0f}ms){note}")
        return response

    async def post_json(self, path: str, payload: dict, referer: str):
        return await self.request(
            "POST", AUTH + path,
            json=payload,
            headers={
                "Origin": AUTH, "Referer": referer, "Accept": "application/json",
                "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty", "Sec-Fetch-Site": "same-origin",
                "X-Requested-With": "XMLHttpRequest",
            },
        )

    @staticmethod
    def j(response) -> dict:
        try:
            data = response.json()
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    async def navigate(self, start_url: str) -> str:
        """返回 callback code；被 step-up 挡住时抛 RuntimeError(带原因)。"""
        url, response = start_url, None
        for _ in range(24):
            p = urlsplit(url)
            if p.hostname == "platform.openai.com" and p.path.startswith("/auth/callback"):
                query = parse_qs(p.query)
                if query.get("error"):
                    raise RuntimeError(f"callback error: {query.get('error')}")
                codes = query.get("code", [])
                if len(codes) != 1:
                    raise RuntimeError("callback has no code")
                return codes[0]
            if response is None:
                response = await self.request("GET", url)
            if 300 <= response.status_code < 400:
                location = response.headers.get("location", "")
                if not location:
                    raise RuntimeError("3xx without location")
                url, response = urljoin(url, location), None
                continue
            if response.status_code >= 400:
                raise RuntimeError(f"HTTP {response.status_code} at {p.path}")
            payload = self.j(response)
            page = payload.get("page") or {}
            page_type = str(page.get("type") or payload.get("type") or "").lower()
            signal = (page_type + " " + p.path).lower()
            if "email-verification" in signal or "email_otp" in signal:
                # 尝试与网页登录相同的密码出口（观察 Platform 上下文是否提供）
                if "auth_page=" in p.query and "email_verify_password" not in self.submitted:
                    self.submitted.add("email_verify_password")
                    print("  [email-verification] 带 auth_page —— 尝试改走密码路径")
                    url = AUTH + "/log-in/password?" + p.query
                    response = None
                    continue
                raise RuntimeError("email-otp step-up（无密码出口）")
            if "add-phone" in signal or "phone_verification" in signal:
                raise RuntimeError("add-phone step-up")
            if "sentinel" in signal or "captcha" in signal:
                raise RuntimeError("challenge")
            action = ""
            if "mfa" in signal or "totp" in signal:
                action = "totp"
            elif "password" in signal:
                action = "password"
            elif page_type in {"login", "login_email", "email_login", "username"} or p.path.rstrip("/") in {"/log-in", "/login", "/api/accounts/authorize"}:
                action = "email"
            if action:
                if action in self.submitted:
                    raise RuntimeError(f"repeated step: {action}")
                self.submitted.add(action)
                if action == "email":
                    response = await self.post_json(
                        "/api/accounts/authorize/continue",
                        {"username": {"kind": "email", "value": self.email}, "screen_hint": "login"},
                        AUTH + "/log-in",
                    )
                elif action == "password":
                    response = await self.post_json(
                        "/api/accounts/password/verify", {"password": self.password}, AUTH + "/log-in/password"
                    )
                else:
                    response = await self._totp(payload, page)
                url = AUTH + "/"
                continue
            next_url = payload.get("continue_url") or payload.get("redirect_url") or payload.get("url")
            if next_url and isinstance(next_url, str):
                url, response = urljoin(url, next_url), None
                continue
            if "consent" in signal or "workspace" in signal:
                context = {**payload, **page}
                workspaces = context.get("workspaces", [])
                if isinstance(workspaces, list) and len(workspaces) == 1 and isinstance(workspaces[0], dict) and workspaces[0].get("id"):
                    response = await self.post_json(
                        "/api/accounts/workspace/select", {"workspace_id": workspaces[0]["id"]}, AUTH + "/log-in"
                    )
                    url = AUTH + "/"
                    continue
                raise RuntimeError(f"consent/workspace step: {signal!r}")
            raise RuntimeError(f"unrecognized step at {p.path} page.type={page_type!r}")
        raise RuntimeError("navigate loop exhausted")

    async def _totp(self, payload: dict, page: dict):
        context = {**payload, **page}
        factors = context.get("mfa_challenge_factors") or context.get("mfa_factors") or context.get("factors") or []
        factor = next((f for f in factors if isinstance(f, dict) and (f.get("factor_type") or f.get("type")) == "totp"), None)
        if factor and isinstance(factor.get("id"), str) and factor["id"]:
            await self.post_json(
                "/api/accounts/mfa/issue_challenge",
                {"type": "totp", "id": factor["id"], "force_fresh_challenge": False},
                AUTH + "/log-in/mfa",
            )
            verification = {"type": "totp", "id": factor["id"]}
        else:
            raise RuntimeError("totp: no factor id")
        code = pyotp.TOTP(self.totp).now()
        return await self.post_json("/api/accounts/mfa/verify", {**verification, "code": code}, AUTH + "/log-in/mfa")


async def main() -> int:
    con = sqlite3.connect(BACKEND / "data" / "openai_register.db")
    con.row_factory = sqlite3.Row
    acc = con.execute(
        "SELECT id, email, password, totp_secret, refresh_token, proxy FROM accounts WHERE email=? OR id=?",
        (ACCOUNT, int(ACCOUNT) if ACCOUNT.isdigit() else -1),
    ).fetchone()
    con.close()
    if not acc:
        print("account not found")
        return 1
    proxy = (acc["proxy"] or settings.default_proxy or "").strip()
    print(f"== 账号 {acc['email']} (id={acc['id']}) 库内 rt_len={len(acc['refresh_token'] or '')}")

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(24) + "." + secrets.token_urlsafe(16)
    nonce = secrets.token_urlsafe(24)
    device_id = str(uuid.uuid4())
    params = urlencode({
        "issuer": AUTH, "client_id": CLIENT_ID, "audience": AUDIENCE, "redirect_uri": REDIRECT,
        "device_id": device_id, "screen_hint": "login_or_signup", "max_age": "0",
        "scope": "openid profile email offline_access", "response_type": "code",
        "response_mode": "query", "state": state, "nonce": nonce,
        "code_challenge": challenge, "code_challenge_method": "S256",
        "auth0Client": AUTH0_CLIENT, "login_hint": acc["email"],
    })
    authorize_url = AUTH + "/api/accounts/authorize?" + params

    async with AsyncSession(impersonate="safari180", http_version="v1", proxy=proxy or None, trust_env=False) as session:
        flow = Flow(session, acc["email"], acc["password"], acc["totp_secret"])
        # 预热 auth 登录页（chatgpt.com 不在探针白名单内，跳过）
        await flow.request("GET", AUTH + "/log-in")
        try:
            code = await flow.navigate(authorize_url)
        except RuntimeError as error:
            print(f"\n== 被挡: {error} (共 {flow.calls} 个请求)")
            return 2

        print(f"\n== 拿到 callback code，交换 token（{flow.calls} 个请求）")
        async with session.request(
            "POST", LOGIN_TOKEN_URL,
            json={"client_id": CLIENT_ID, "code_verifier": verifier, "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT},
            headers={
                "Accept": "application/json", "Content-Type": "application/json",
                "Origin": "https://platform.openai.com", "Referer": "https://platform.openai.com/",
                "Auth0-Client": AUTH0_CLIENT,
            },
            timeout=45,
        ) as response:
            status = response.status_code
            try:
                data = response.json()
            except Exception:  # noqa: BLE001
                data = {}
        print(f"   token exchange -> HTTP {status}")
        access = str(data.get("access_token") or "")
        refresh = str(data.get("refresh_token") or "")
        id_token = str(data.get("id_token") or "")
        print(f"   access_token: {'有' if access else '无'}  refresh_token: {'有' if refresh else '无'}  id_token: {'有' if id_token else '无'}")
        if status != 200 or not refresh:
            err = data.get("error_description") or data.get("error") or ""
            print(f"   error: {str(err)[:150]}")
            return 2

        # 回写账号库（与 gptGrok2api AddAccounts(source_type=oauth_login) 同语义）
        con = sqlite3.connect(BACKEND / "data" / "openai_register.db")
        con.execute(
            "UPDATE accounts SET access_token=?, refresh_token=?, id_token=?, oauth_refresh_status='success', oauth_refresh_error='', oauth_refreshed_at=datetime('now') WHERE email=?",
            (access, refresh, id_token, acc["email"]),
        )
        con.commit()
        con.close()
        print(f"   新凭据已回写（at_len={len(access)} rt_len={len(refresh)} idt_len={len(id_token)}）")
        print("== 结论：Platform 客户端授权不触发 step-up，RT 获取成功")
        return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
