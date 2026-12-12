#!/usr/bin/env python3
"""无头浏览器走 chatgpt.com 网页登录流，逐步 dump 页面状态。

目的：搞清 /email-verification 这一步页面提供了哪些选项（是否可改走 2FA/跳过），
以及 add-phone 是否有 skip。只 dump 文本与可点击元素，不打印任何凭据。

用法：python scripts/diag_web_login_browser.py <account_id 或邮箱>
"""
from __future__ import annotations

import asyncio
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

import pyotp  # noqa: E402
from app.config import settings  # noqa: E402
from app.services.browser_stack import build_launch_options  # noqa: E402
from app.services.registrator import CODE_INPUT_SELECTORS, OAUTH_LOGIN_EMAIL_SELECTORS, PASSWORD_INPUT_SELECTORS, find_and_fill, wait_spa_ready  # noqa: E402

EMAIL_SELECTORS = OAUTH_LOGIN_EMAIL_SELECTORS

ACCOUNT = sys.argv[1] if len(sys.argv) > 1 else "bright-halves-bust@duck.com"
OUT = ROOT / "output" / "web-login-diag" / time.strftime("%Y%m%d-%H%M%S")
OUT.mkdir(parents=True, exist_ok=True)


async def dump(page, stage: str) -> None:
    url = str(page.url)
    body = ""
    try:
        body = await page.locator("body").inner_text(timeout=4000)
    except Exception as e:  # noqa: BLE001
        body = f"<inner_text fail: {e}>"
    # 可点击元素清单（按钮/链接），判断该页提供哪些出口
    clickable: list[str] = []
    try:
        for sel in ("button", "a[href]", "[role=button]"):
            loc = page.locator(sel)
            count = await loc.count()
            for i in range(min(count, 25)):
                try:
                    el = loc.nth(i)
                    if not await el.is_visible():
                        continue
                    label = (await el.inner_text(timeout=800) or "").strip().replace("\n", " ")[:60]
                    if label:
                        clickable.append(f"{sel}: {label}")
                except Exception:  # noqa: BLE001
                    continue
        clickable = list(dict.fromkeys(clickable))
    except Exception:  # noqa: BLE001
        pass
    shot = OUT / f"{stage}.png"
    try:
        await page.screenshot(path=str(shot), full_page=True)
    except Exception as e:  # noqa: BLE001
        shot = f"screenshot fail: {e}"
    print(f"\n===== [{stage}] url={url}")
    print(body[:900].replace("\n", " | "))
    if clickable:
        print("clickable: " + " || ".join(clickable[:14]))
    print(f"screenshot: {shot}")


async def wait_stable(page, ms=5000):
    await page.wait_for_timeout(ms)
    await wait_spa_ready(page, pause_ms=500)


async def wait_cf_clear(page, timeout_s=30):
    """等 Cloudflare 'Performing security verification' 过场页自行通过。"""
    deadline = page.wait_for_timeout if False else None  # noqa: F841
    import time as _time
    end = _time.monotonic() + timeout_s
    while _time.monotonic() < end:
        try:
            content = await page.content()
            if "Performing security verification" not in content and "Just a moment" not in content:
                return True
        except Exception:  # noqa: BLE001
            pass
        await page.wait_for_timeout(2000)
    return False


async def main() -> int:
    con = sqlite3.connect(BACKEND / "data" / "openai_register.db")
    con.row_factory = sqlite3.Row
    if ACCOUNT.isdigit():
        acc = con.execute("SELECT * FROM accounts WHERE id=?", (int(ACCOUNT),)).fetchone()
    else:
        acc = con.execute("SELECT * FROM accounts WHERE email=?", (ACCOUNT,)).fetchone()
    con.close()
    if not acc:
        print("account not found")
        return 1

    proxy = (acc["proxy"] or settings.default_proxy).strip()
    # 显式固定 os：build_launch_options 在 env 无 os 时对 os 与 webgl_config 各自
    # 独立 random.choice，可能抽到「windows + Apple M1」非法组合直接崩（独立 bug）。
    launch_options = build_launch_options(proxy, str(acc["profile_path"] or ""), headless=True, env={"os": "windows"})
    camoufox = __import__("camoufox.async_api", fromlist=["AsyncCamoufox"]).AsyncCamoufox
    async with camoufox(**launch_options) as browser:
        context = browser if launch_options.get("persistent_context") else await browser.new_context(locale="en-US")
        page = context.pages[0] if context.pages else await context.new_page()

        # 1. chatgpt.com 首页 → 点 Log in（复刻真实网页登录入口）
        await page.goto("https://chatgpt.com/", wait_until="domcontentloaded", timeout=60000)
        await wait_stable(page, 3000)
        await dump(page, "chatgpt_home")

        clicked = False
        for label in ("Log in", "Log in", "Sign in", "登录"):
            try:
                btn = page.get_by_role("link", name=label)
                if not await btn.count():
                    btn = page.get_by_role("button", name=label)
                if await btn.count():
                    await btn.first.click(timeout=8000)
                    clicked = True
                    print(f"clicked login: {label}")
                    break
            except Exception:  # noqa: BLE001
                continue
        if not clicked:
            # 兜底：直接走 NextAuth 入口
            print("no login button found, goto /api/auth/signin/openai?screen_hint=login")
            await page.goto("https://chatgpt.com/api/auth/signin/openai?screen_hint=login", wait_until="domcontentloaded", timeout=60000)
        await wait_stable(page, 4000)
        await dump(page, "after_login_click")

        # 2. 站内弹窗（Log in or sign up）：填邮箱 → Continue
        filled = await find_and_fill(page, EMAIL_SELECTORS, str(acc["email"]))
        print(f"modal email filled={filled}")
        if filled:
            try:
                cont = page.get_by_role("button", name="Continue")
                if not await cont.count():
                    cont = page.get_by_role("button", name="继续")
                await cont.last.click(timeout=8000)
                print("clicked Continue")
            except Exception as e:  # noqa: BLE001
                print(f"continue click fail: {type(e).__name__}")
                await page.keyboard.press("Enter")
        await wait_cf_clear(page)
        await wait_stable(page, 6000)
        await dump(page, "after_modal_continue")

        # 3. 逐步走 auth.openai.com 的流程，每步 dump
        for step in range(8):
            url = str(page.url)
            if "chatgpt.com/" in url and "/api/auth" not in url and "auth.openai.com" not in url:
                print("back on chatgpt.com main site (logged in?)")
                break
            # email-verification 页：dump 选项 → 点「Continue with password」改走密码路径
            if "email-verification" in url:
                await dump(page, f"step{step}_email_verification")
                try:
                    pwd_link = page.get_by_role("link", name="Continue with password")
                    if await pwd_link.count():
                        await pwd_link.first.click(timeout=8000)
                        print("clicked 'Continue with password'")
                        await wait_cf_clear(page)
                        await wait_stable(page, 6000)
                        await dump(page, f"step{step}_after_continue_with_password")
                        continue
                    print("no 'Continue with password' link found")
                except Exception as e:  # noqa: BLE001
                    print(f"continue-with-password click fail: {type(e).__name__}")
                break
            # password 步
            filled = await find_and_fill(page, PASSWORD_INPUT_SELECTORS, str(acc["password"]))
            if filled:
                print("password filled")
                await page.keyboard.press("Enter")
                await wait_stable(page, 5000)
                await dump(page, f"step{step}_after_password")
                continue
            # TOTP 步
            code_filled = False
            for sel in CODE_INPUT_SELECTORS:
                try:
                    loc = page.locator(sel).first
                    if await loc.count() and await loc.is_visible():
                        code = pyotp.TOTP(str(acc["totp_secret"])).now()
                        code_filled = await find_and_fill(page, [sel], code)
                        if code_filled:
                            print("totp filled")
                            await page.keyboard.press("Enter")
                            await wait_stable(page, 5000)
                            await dump(page, f"step{step}_after_totp")
                        break
                except Exception:  # noqa: BLE001
                    continue
            if code_filled:
                continue
            # add-phone / consent / workspace 等中间页：只 dump，不填
            if "add-phone" in url or "consent" in url or "workspace" in url or "onboarding" in url:
                await dump(page, f"step{step}_intermediate")
                # add-phone 探测 skip 出口
                if "add-phone" in url:
                    for label in ("skip", "Skip", "Not now", "later", "稍后", "跳过"):
                        try:
                            sk = page.get_by_text(label, exact=False)
                            if await sk.count():
                                print(f"SKIP OPTION FOUND: {label}")
                        except Exception:  # noqa: BLE001
                            continue
                break
            await dump(page, f"step{step}_unknown")
            break

        # 4. 可选：--oauth 继续走 Codex authorize（PKCE + localhost callback）
        if "--oauth" not in sys.argv:
            return 0
        print("\n===== OAuth (Codex authorize) 阶段 =====")
        # 捕获 auth.openai.com 的 API 请求序列（只记方法+路径，不看 body）
        api_calls: list[str] = []

        def _on_request(request):
            try:
                url = request.url
                if "auth.openai.com/api/" in url:
                    from urllib.parse import urlsplit as _split
                    p = _split(url)
                    api_calls.append(f"{request.method} {p.path}")
            except Exception:  # noqa: BLE001
                pass

        page.on("request", _on_request)
        import base64 as _b64
        import hashlib as _hashlib
        import secrets as _secrets
        from urllib.parse import urlencode as _urlencode
        verifier, state = _secrets.token_urlsafe(48), _secrets.token_urlsafe(32)
        challenge = _b64.urlsafe_b64encode(_hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        auth_url = "https://auth.openai.com/oauth/authorize?" + _urlencode({
            "client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
            "redirect_uri": "http://localhost:1455/auth/callback",
            "response_type": "code",
            "scope": "openid profile email offline_access",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "login_hint": str(acc["email"]),
        })
        await page.goto(auth_url, wait_until="domcontentloaded", timeout=60000)
        await wait_cf_clear(page)
        await wait_stable(page, 4000)
        for step in range(10, 26):
            url = str(page.url)
            if "localhost:1455" in url:
                print(f"CALLBACK REACHED: {url.split('code=')[0]}code=[hidden]")
                print("OAUTH SUCCESS (code obtained)")
                # 用 PKCE verifier 换取 token，验证能否拿到 RT
                from urllib.parse import parse_qs as _pqs, urlparse as _up
                q = _pqs(_up(url).query)
                codes = q.get("code", [])
                if codes and "error" not in q:
                    from curl_cffi.requests import AsyncSession as _AS
                    async with _AS(impersonate="safari", proxy=proxy or None, trust_env=False) as ts:
                        tok = await ts.request(
                            "POST",
                            "https://auth.openai.com/oauth/token",
                            headers={"Accept": "application/json"},
                            json={
                                "grant_type": "authorization_code",
                                "client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
                                "redirect_uri": "http://localhost:1455/auth/callback",
                                "code": codes[0],
                                "code_verifier": verifier,
                            },
                            timeout=30,
                        )
                    print(f"token exchange -> HTTP {tok.status_code}")
                    try:
                        data = tok.json()
                        print(f"  access_token: {'有' if data.get('access_token') else '无'}")
                        print(f"  refresh_token: {'有' if data.get('refresh_token') else '无'}  ← RT")
                        print(f"  id_token: {'有' if data.get('id_token') else '无'}")
                    except Exception:  # noqa: BLE001
                        print("  (non-json response)")
                print("api_calls:")
                for c in api_calls:
                    print(f"  {c}")
                return 0
            # email-verification 页（OAuth 上下文）：dump 渲染后的出口，点击 Continue with password
            if "email-verification" in url:
                await dump(page, f"oauth_step{step}_email_verification")
                try:
                    pwd_link = page.get_by_role("link", name="Continue with password")
                    if await pwd_link.count():
                        print("oauth: clicking 'Continue with password'")
                        await pwd_link.first.click(timeout=8000)
                        await wait_cf_clear(page)
                        await wait_stable(page, 5000)
                        continue
                    print("oauth: no 'Continue with password' link rendered")
                except Exception as e:  # noqa: BLE001
                    print(f"oauth: continue-with-password click fail: {type(e).__name__}")
                break
            # 密码页（OAuth 段可能要求重新验证密码）
            pw_filled = await find_and_fill(page, PASSWORD_INPUT_SELECTORS, str(acc["password"]))
            if pw_filled:
                print("oauth: password filled")
                await page.keyboard.press("Enter")
                await wait_cf_clear(page)
                await wait_stable(page, 5000)
                continue
            # TOTP 页
            totp_done = False
            for sel in CODE_INPUT_SELECTORS:
                try:
                    loc = page.locator(sel).first
                    if await loc.count() and await loc.is_visible():
                        code = pyotp.TOTP(str(acc["totp_secret"])).now()
                        if await find_and_fill(page, [sel], code):
                            print("oauth: totp filled")
                            await page.keyboard.press("Enter")
                            await wait_cf_clear(page)
                            await wait_stable(page, 5000)
                            totp_done = True
                        break
                except Exception:  # noqa: BLE001
                    continue
            if totp_done:
                continue
            await dump(page, f"oauth_step{step}")
            if "add-phone" in url:
                for label in ("skip", "Skip", "Not now", "later", "稍后", "跳过", "I'll do this later", "Remind me later", "Do this later"):
                    try:
                        sk = page.get_by_text(label, exact=False)
                        if await sk.count():
                            print(f"SKIP OPTION FOUND: {label}")
                    except Exception:  # noqa: BLE001
                        continue
                # 手机输入框探测（有没有只有填号的路径）
                phone_visible = False
                for sel in ("input[type=tel]", "input[name=phone]", "input[id=phone]"):
                    try:
                        loc = page.locator(sel).first
                        if await loc.count() and await loc.is_visible():
                            phone_visible = True
                            break
                    except Exception:  # noqa: BLE001
                        continue
                print(f"phone_input_visible={phone_visible}")
                break
            if "consent" in url:
                try:
                    cont = page.get_by_role("button", name="Continue")
                    if await cont.count():
                        await cont.first.click(timeout=8000)
                        print("clicked consent Continue")
                        await wait_cf_clear(page)
                        await wait_stable(page, 5000)
                        continue
                except Exception as e:  # noqa: BLE001
                    print(f"consent continue fail: {type(e).__name__}")
                break
            await page.wait_for_timeout(3000)
        print("api_calls:")
        for c in api_calls:
            print(f"  {c}")
        return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
