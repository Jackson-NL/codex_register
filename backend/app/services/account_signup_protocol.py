"""协议注册：不启动浏览器，纯 HTTP 完成 ChatGPT 账号注册。

全链路（每一步都在 2026-11-07 用真实 duck 邮箱实测通过）：

  1. GET  chatgpt.com/api/auth/csrf                                  → csrfToken
  2. POST chatgpt.com/api/auth/signin/openai?prompt=login&screen_hint=signup&login_hint=E
          body: csrfToken=...&callbackUrl=https://chatgpt.com/&json=true
          → {url: auth.openai.com/oauth/authorize?...}
  3. GET  <该 url>                                                   → 落在 /email-verification
  4. POST auth.openai.com/api/accounts/passwordless/send-otp   {}    → 200（发码）
  5. 从收件箱取 6 位码（所有 duck 别名的信都进同一个 inbox）
  6. POST auth.openai.com/api/accounts/email-otp/validate  {code}    → 200 page=about_you
  7. POST auth.openai.com/api/accounts/create_account
          {name, birthdate}                                          → 200
          返回 continue_url = chatgpt.com/api/auth/callback/openai?code=XXX
  8. GET  <callback url>                                             → 建立 chatgpt.com 登录态
  9. GET  chatgpt.com/api/auth/session                               → accessToken
 10. POST chatgpt.com/backend-api/accounts/mfa/enroll
          {factor_type:"totp"}  Bearer AT                            → {secret, factor}
                                                                      绑 2FA 拿到 TOTP secret

三条关键坑（都踩过）：
  A. **Referer 必须是 `https://auth.openai.com/`**（不是 /email-verification）。
     用错会得到 401 login_failed，即使验证码本身正确。
  B. **端点叫 `create_account`，字段叫 `birthdate`**（不是 about-you / birthday）。
  C. **必须跟随 create_account 返回的 callback**，那一步才换出登录态；
     不跟随则 /api/auth/session 返回空对象。

关于密码：当前注册流程走的是 passwordless（`email_verification_mode=passwordless_signup`），
create_account 不接受密码字段。服务端没有暴露「在注册时设密码」的端点，
需要在账号建立后另行设置。
"""

from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Awaitable, Callable
from urllib.parse import urlencode

from app.services.sentinel import (
    FLOW_AUTHORIZE_CONTINUE,
    FLOW_CREATE_ACCOUNT,
    SENTINEL_USER_AGENT,
    SentinelBrowserRuntime,
    SentinelChallengeRequired,
    SentinelV8Runtime,
    generate_datadog_trace_headers,
    get_sentinel_headers,
    is_challenge_response,
)

WEB = "https://chatgpt.com"
AUTH = "https://auth.openai.com"

# 这些端点在 2026-11-07 实测确认存在（404 = 不存在）
MFA_ENROLL_PATH = "/backend-api/accounts/mfa/enroll"

STAGES = (
    "csrf",              # 获取 CSRF
    "signin",            # 建立 signup 会话
    "send_otp",          # 发送验证码
    "wait_otp",          # 等待邮件
    "validate",          # 校验验证码
    "create_account",    # 创建账号
    "callback",          # 跟随回调建立登录态
    "session",           # 取 access token
    "mfa",               # 绑定 TOTP
)


class SignupError(RuntimeError):
    """注册失败。code 供上层分类。"""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


@dataclass(slots=True)
class SignupResult:
    email: str = ""
    access_token: str = field(default="", repr=False)
    refresh_token: str = field(default="", repr=False)
    id_token: str = field(default="", repr=False)
    account_id: str = ""
    user_id: str = ""
    name: str = ""
    birthdate: str = ""
    # TOTP 密钥（绑 2FA 成功后才有）
    totp_secret: str = field(default="", repr=False)
    totp_factor_id: str = ""
    totp_uri: str = ""
    # 密码：当前注册流程不设密码，留空
    password: str = field(default="", repr=False)
    callback_url: str = ""
    mfa_bound: bool = False


def _extract_code(text: str) -> str | None:
    """从邮件正文提取 6 位验证码。

    只认 OpenAI 的固定句式，避免误抓 CSS 颜色值（000000 / 262626 之类）。
    """
    plain = re.sub(r"<style.*?</style>", " ", text, flags=re.S | re.I)
    plain = re.sub(r"<head.*?</head>", " ", plain, flags=re.S | re.I)
    plain = re.sub(r"<script.*?</script>", " ", plain, flags=re.S | re.I)
    plain = re.sub(r"<[^>]+>", " ", plain)
    plain = re.sub(r"&[a-z#0-9]+;", " ", plain)
    plain = re.sub(r"\s+", " ", plain)
    m = re.search(r"verification code[^0-9]{0,80}(\d{6})", plain, re.I)
    return m.group(1) if m else None


def default_birthdate(age: int = 30) -> str:
    """生成一个满足「已成年」的生日字符串（YYYY-MM-DD）。"""
    today = date.today()
    return (today - timedelta(days=365 * age + age // 4)).isoformat()


class ProtocolSignup:
    """协议注册客户端。

    session_factory / mail_fetcher 可注入，便于测试。
    """

    def __init__(
        self,
        session,
        *,
        on_stage: Callable[[str, str], None] | None = None,
        request_timeout_s: float = 45.0,
        device_id: str = "",
        user_agent: str = "",
        sentinel_runtime: SentinelBrowserRuntime | None = None,
        sentinel_v8: SentinelV8Runtime | None = None,
    ):
        self.session = session
        self.on_stage = on_stage or (lambda *_: None)
        self.request_timeout_s = request_timeout_s
        # oai-did：服务端用它把 signin / sentinel / create_account 绑定成同一设备
        self._device_id = device_id
        # Sentinel 的 config 里要写真实 UA，必须与 curl_cffi 的 impersonate 自洽
        self._user_agent = user_agent or SENTINEL_USER_AGENT
        # 纯 Python 过不了 Turnstile 时用它出令牌；None 表示只走纯协议
        self._sentinel_runtime = sentinel_runtime
        # 首选：Node vm 沙箱跑 SDK（不需要浏览器，快且稳）
        self._sentinel_v8 = sentinel_v8

    # ------------------------------------------------------------------ #
    def _stage(self, name: str, detail: str = "") -> None:
        self.on_stage(name, detail)

    def _auth_headers(self, *, referer: str, flow: str = "") -> dict:
        """auth.openai.com 写操作的完整头（对齐 SunnyRegister）。

        除常规 Origin/Referer 外，真实浏览器还会带：
          oai-device-id —— 设备标识，缺失时服务端难以把请求关联到 signin 建立的会话
          datadog 追踪头 —— RUM 埋点，缺了不影响鉴权但会显得非浏览器
        flow 非空时会追加 openai-sentinel-token。
        """
        h = {
            "accept": "application/json",
            "content-type": "application/json",
            "origin": AUTH,
            "referer": referer,
            "oai-device-id": self._device_id,
            **generate_datadog_trace_headers(),
        }
        return h

    async def _sentinel_headers(self, flow: str) -> dict:
        """拿 Sentinel 头；要求浏览器挑战时抛 SentinelChallengeRequired。"""
        self._stage("sentinel", f"获取 Sentinel 证明（flow={flow}）")
        return await get_sentinel_headers(
            self.session,
            device_id=self._device_id,
            flow=flow,
            user_agent=self._user_agent,
            browser_runtime=self._sentinel_runtime,
            v8_runtime=self._sentinel_v8,
        )

    async def _post_with_sentinel(
        self,
        url: str,
        *,
        flow: str,
        json_body=None,
        referer: str = "",
        step: str = "",
    ):
        """带 Sentinel 证明的 POST；被挑战时刷新一次证明再试。"""
        last = None
        for attempt in range(2):
            headers = self._auth_headers(referer=referer or AUTH + "/")
            try:
                headers.update(await self._sentinel_headers(flow))
            except SentinelChallengeRequired:
                # 纯协议过不去，直接把边界抛给上层
                raise
            last = await self._post(url, json_body=json_body, headers=headers)
            body = str(last.text)
            if last.status_code == 200:
                return last
            if attempt == 0 and is_challenge_response(last.status_code, body):
                self._stage("sentinel", f"{step or url} 被挑战，刷新证明重试")
                await asyncio.sleep(1.5)
                continue
            return last
        return last

    async def _get(self, url: str, **kw):
        allow = kw.pop("allow_redirects", False)
        headers = kw.pop("headers", None) or {}
        # 代理偶发 SSL_ERROR_SYSCALL（BoringSSL 连接被突然关闭），
        # 对幂等 GET 退避重试两次即可，不值得让整轮注册失败。
        last = None
        for attempt in range(3):
            try:
                return await self.session.get(
                    url, timeout=self.request_timeout_s,
                    allow_redirects=allow, headers=headers, **kw,
                )
            except Exception as exc:  # noqa: BLE001
                last = exc
                if attempt >= 2:
                    raise
                self._stage("retry", f"GET {url[:60]} 失败，重试 {attempt + 1}/2（{type(exc).__name__}）")
                await asyncio.sleep(1.2 * (attempt + 1))
        if last is not None:
            raise last
        raise SignupError("get_failed", url)

    async def _post(self, url: str, *, json_body=None, data=None, headers=None, allow_redirects=False):
        kw = dict(timeout=self.request_timeout_s, allow_redirects=allow_redirects, headers=headers or {})
        if json_body is not None:
            kw["json"] = json_body
        if data is not None:
            kw["data"] = data
        return await self.session.post(url, **kw)

    # ------------------------------------------------------------------ #
    async def run(
        self,
        *,
        email: str,
        name: str = "Alex Chen",
        birthdate: str = "",
        fetch_code: Callable[[], Awaitable[str]] | None = None,
        bind_mfa: bool = True,
        otp_timeout_s: float = 180.0,
        otp_poll_interval_s: float = 2.0,
    ) -> SignupResult:
        """跑完整注册。

        fetch_code 是异步可调用对象，返回 6 位验证码字符串；
        不传则只能跑「到发码为止」（用于探测或半自动场景）。
        """
        result = SignupResult(email=email.strip().lower(), name=name,
                              birthdate=birthdate or default_birthdate())

        # 1. CSRF（会被短时限流，需退避重试）
        self._stage("csrf", "获取 CSRF")
        csrf = ""
        last_err = ""
        for attempt in range(4):
            r = await self._get(WEB + "/api/auth/csrf")
            try:
                csrf = r.json().get("csrfToken") or ""
            except Exception:  # noqa: BLE001
                csrf = ""
            if csrf:
                break
            last_err = f"status={r.status_code} body={str(r.text)[:80]}"
            # 429 / 空响应都退避
            await asyncio.sleep(2.0 * (attempt + 1))
        if not csrf:
            raise SignupError("csrf_failed", f"拿不到 csrfToken（{last_err}）")

        # 2. signin（screen_hint=signup 是注册分支；prompt=login 与浏览器一致）
        # 对齐 SunnyRegister 的完整 query：ext-oai-did / auth_session_logging_id /
        # ext-passkey-client-capabilities / locale 四项浏览器必带，缺任一项都可能让
        # 服务端把流程判成非浏览器来源。
        self._stage("signin", "建立注册会话")
        device_id = self._device_id or str(uuid.uuid4())
        q = urlencode({
            "prompt": "login",
            "ext-oai-did": device_id,
            "auth_session_logging_id": str(uuid.uuid4()),
            "ext-passkey-client-capabilities": "0111",
            "screen_hint": "signup",
            "login_hint": result.email,
            "locale": "ja-JP",
        })
        rp = await self._post(
            WEB + "/api/auth/signin/openai?" + q,
            data={"csrfToken": csrf, "callbackUrl": WEB + "/", "json": "true"},
            headers={
                "Origin": WEB,
                "Referer": WEB + "/",
                "Content-Type": "application/x-www-form-urlencoded",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        try:
            start_url = rp.json().get("url") or ""
        except Exception:  # noqa: BLE001
            start_url = ""
        if not start_url:
            raise SignupError("signin_failed", "signin 没返回 authorize url")

        # 3. 跟随 authorize
        nav = await self._get(start_url, allow_redirects=True)
        landing = str(nav.url)
        if "email-verification" not in landing and "create-account" not in landing:
            raise SignupError(
                "not_signup_flow",
                f"落点不是注册页（{landing[:80]}），该邮箱可能已注册",
            )
        # 服务端落点可能是 /create-account 或 /email-verification，referer 要跟它走
        self._device_id = device_id

        # 3.5 提交邮箱（authorize/continue）—— 这一步受 Sentinel 保护
        self._stage("authorize_email", "提交注册邮箱")
        ac = await self._post_with_sentinel(
            AUTH + "/api/accounts/authorize/continue",
            flow=FLOW_AUTHORIZE_CONTINUE,
            json_body={
                "username": {"value": result.email, "kind": "email"},
                "screen_hint": "signup",
            },
            referer=landing,
            step="authorize/continue",
        )
        if ac.status_code != 200:
            body = str(ac.text)
            # 会话失效可重建一次（对齐 SunnyRegister 的 invalid_state 重试）
            if ac.status_code in (400, 409) and (
                "invalid_state" in body.lower() or "no longer valid" in body.lower()
            ):
                self._stage("authorize_email", "会话失效，重建后重试")
                r = await self._get(WEB + "/api/auth/csrf")
                csrf2 = r.json().get("csrfToken") or csrf
                q2 = urlencode({
                    "prompt": "login",
                    "ext-oai-did": device_id,
                    "auth_session_logging_id": str(uuid.uuid4()),
                    "ext-passkey-client-capabilities": "0111",
                    "screen_hint": "signup",
                    "login_hint": result.email,
                    "locale": "ja-JP",
                })
                rp2 = await self._post(
                    WEB + "/api/auth/signin/openai?" + q2,
                    data={"csrfToken": csrf2, "callbackUrl": WEB + "/", "json": "true"},
                    headers={
                        "Origin": WEB, "Referer": WEB + "/",
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty",
                        "Sec-Fetch-Site": "same-origin",
                    },
                )
                nav2 = await self._get(rp2.json().get("url", ""), allow_redirects=True)
                landing = str(nav2.url)
                ac = await self._post_with_sentinel(
                    AUTH + "/api/accounts/authorize/continue",
                    flow=FLOW_AUTHORIZE_CONTINUE,
                    json_body={
                        "username": {"value": result.email, "kind": "email"},
                        "screen_hint": "signup",
                    },
                    referer=landing,
                    step="authorize/continue(retry)",
                )
        if ac.status_code != 200:
            raise SignupError(
                "authorize_failed",
                f"authorize/continue {ac.status_code}: {str(ac.text)[:200]}",
            )
        try:
            aj = ac.json()
            if isinstance(aj, dict):
                page = (aj.get("page") or {})
                mode = (page.get("payload") or {}).get("email_verification_mode")
                if mode:
                    self._stage("authorize_email", f"mode={mode}")
                cu = str(aj.get("continue_url") or "")
                if cu:
                    landing = cu
        except Exception:  # noqa: BLE001
            pass

        # 4. 发码
        # 对齐 SunnyRegister：发码走 GET /api/accounts/email-otp/send，
        # 且 referer 用真实的 email-verification URL（不是站点根）。
        self._stage("send_otp", "发送验证码")
        verify_url = landing if "email-verification" in landing else AUTH + "/email-verification"
        sent = await self._get(
            AUTH + "/api/accounts/email-otp/send",
            headers={
                "accept": "application/json, text/plain, */*",
                "referer": verify_url,
                "oai-device-id": device_id,
                **generate_datadog_trace_headers(),
            },
        )
        if sent.status_code != 200:
            # 兜底：老端点 passwordless/send-otp（POST）
            self._stage("send_otp", f"email-otp/send {sent.status_code}，回退 passwordless/send-otp")
            sent = await self._post(
                AUTH + "/api/accounts/passwordless/send-otp",
                json_body={},
                headers=self._auth_headers(referer=AUTH + "/"),
            )
        if sent.status_code != 200:
            raise SignupError("send_otp_failed", f"send-otp {sent.status_code}: {str(sent.text)[:120]}")
        # 服务端可能回新的 continue_url
        try:
            sj = sent.json()
            if isinstance(sj, dict) and sj.get("continue_url"):
                verify_url = str(sj["continue_url"])
        except Exception:  # noqa: BLE001
            pass

        if fetch_code is None:
            # 半自动：停在发码，由上层决定怎么拿码
            self._stage("wait_otp", "已发码，等待外部提供验证码")
            return result

        # 5. 等码
        self._stage("wait_otp", "等待邮件")
        code = await fetch_code()
        if not code:
            raise SignupError("otp_timeout", "没拿到验证码")

        # 6. 校验
        self._stage("validate", "校验验证码")
        rv = await self._post(
            AUTH + "/api/accounts/email-otp/validate",
            json_body={"code": code},
            headers=self._auth_headers(referer=verify_url),
        )
        if rv.status_code != 200:
            raise SignupError("validate_failed", f"validate {rv.status_code}: {str(rv.text)[:150]}")
        try:
            page = (rv.json().get("page") or {}).get("type")
        except Exception:  # noqa: BLE001
            page = None
        if page and page not in ("about_you",):
            # external_url 等表示该账号已存在并直接放行
            self._stage("validate", f"page={page}")

        # 6.5 推进授权状态（SunnyRegister 在同一位置做了这步，失败不阻塞）
        try:
            await self._get(
                AUTH + "/api/accounts/client_auth_session_dump",
                headers={"accept": "application/json", "referer": verify_url},
            )
        except Exception:  # noqa: BLE001
            pass

        # 7. 建号（带 Sentinel + 注册被拒时的有界退避重试）
        self._stage("create_account", "创建账号")
        rc = None
        for attempt in range(3):
            rc = await self._post_with_sentinel(
                AUTH + "/api/accounts/create_account",
                flow=FLOW_CREATE_ACCOUNT,
                json_body={"name": result.name, "birthdate": result.birthdate},
                referer=AUTH + "/about-you",
                step="create_account",
            )
            if rc is not None and rc.status_code == 200:
                break
            body = str(rc.text) if rc is not None else ""
            if "registration_disallowed" not in body or attempt >= 2:
                break
            delay = (8, 20)[attempt]
            self._stage("create_account", f"被临时拒绝，{delay}s 后重试 ({attempt+1}/3)")
            await asyncio.sleep(delay)
        if rc is None or rc.status_code != 200:
            raise SignupError(
                "create_failed",
                f"create_account {getattr(rc, 'status_code', '?')}: {str(getattr(rc, 'text', ''))[:200]}",
            )
        try:
            jc = rc.json()
        except Exception:  # noqa: BLE001
            jc = {}
        callback = str(jc.get("continue_url") or "")
        result.callback_url = callback

        # 8. 跟随 callback（这一步才换出登录态）
        if callback:
            self._stage("callback", "跟随回调")
            await self._get(callback, allow_redirects=True)

        # 9. 取 session
        self._stage("session", "获取 access token")
        sess = await self._get(WEB + "/api/auth/session")
        try:
            js = sess.json()
        except Exception:  # noqa: BLE001
            js = {}
        result.access_token = js.get("accessToken") or js.get("access_token") or ""
        result.refresh_token = js.get("refreshToken") or js.get("refresh_token") or ""
        result.id_token = js.get("idToken") or js.get("id_token") or ""
        account = js.get("account") if isinstance(js.get("account"), dict) else {}
        user = js.get("user") if isinstance(js.get("user"), dict) else {}
        result.account_id = str(account.get("id") or "")
        result.user_id = str(user.get("id") or "")
        if not result.access_token:
            raise SignupError("no_access_token", "拉不到 accessToken（可能 callback 未生效）")

        # 10. 绑 2FA
        if bind_mfa:
            self._stage("mfa", "绑定 TOTP")
            mh = {
                "Authorization": f"Bearer {result.access_token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Origin": WEB,
                "Referer": WEB + "/",
            }
            rm = await self._post(WEB + MFA_ENROLL_PATH,
                                  json_body={"factor_type": "totp"}, headers=mh)
            if rm.status_code == 200:
                try:
                    jm = rm.json()
                except Exception:  # noqa: BLE001
                    jm = {}
                result.totp_secret = str(jm.get("secret") or "")
                factor = jm.get("factor") if isinstance(jm.get("factor"), dict) else {}
                result.totp_factor_id = str(factor.get("id") or "")
                result.mfa_bound = bool(result.totp_secret)
                if result.mfa_bound:
                    import pyotp

                    result.totp_uri = pyotp.TOTP(result.totp_secret).provisioning_uri(
                        name=result.email, issuer_name="OpenAI"
                    )
            else:
                self._stage("mfa", f"enroll {rm.status_code}（2FA 未绑定）")

        self._stage("done", f"完成 AT={len(result.access_token)} TOTP={'有' if result.mfa_bound else '无'}")
        return result


async def signup_via_protocol(
    *,
    email: str,
    name: str = "Alex Chen",
    birthdate: str = "",
    fetch_code: Callable[[], Awaitable[str]] | None = None,
    bind_mfa: bool = True,
    proxy: str = "",
    on_stage: Callable[[str, str], None] | None = None,
    session_factory=None,
    use_browser_sentinel: bool = False,
    sentinel_runtime: SentinelBrowserRuntime | None = None,
    sentinel_v8: SentinelV8Runtime | None = None,
) -> SignupResult:
    """便捷入口：自建 curl_cffi session 并跑注册。

    指纹参数与协议重登保持一致（http_version="v1" 是过 Cloudflare 的关键）。

    Sentinel 三级策略（与 SunnyRegister 对齐，优先纯协议）：
      1. 纯 Python proof
      2. SentinelV8Runtime —— Node vm 沙箱跑 SDK（默认，不需要浏览器）
      3. SentinelBrowserRuntime —— 真浏览器兜底（use_browser_sentinel=True 时启用）

    注册请求本身始终走 curl_cffi，只有令牌生成会用到 Node / 浏览器。
    """
    from curl_cffi.requests import AsyncSession

    factory = session_factory or (lambda: AsyncSession(
        impersonate="safari180",
        # 必须锁 HTTP/1.1：不锁会协商到 HTTP/3，QUIC 指纹与 Safari TLS 自称不符，
        # Cloudflare 直接判定为脚本。实测 v1 的 200 通过率 20/20。
        http_version="v1",
        proxy=proxy or None,
        trust_env=False,
    ))

    v8 = sentinel_v8
    owns_v8 = False
    if v8 is None:
        v8 = SentinelV8Runtime()
        owns_v8 = True

    browser = sentinel_runtime
    owns_browser = False
    if browser is None and use_browser_sentinel:
        browser = SentinelBrowserRuntime(proxy=proxy)
        owns_browser = True

    async with factory() as session:
        try:
            return await ProtocolSignup(
                session,
                on_stage=on_stage,
                sentinel_runtime=browser,
                sentinel_v8=v8,
            ).run(
                email=email,
                name=name,
                birthdate=birthdate,
                fetch_code=fetch_code,
                bind_mfa=bind_mfa,
            )
        finally:
            if owns_browser and browser is not None:
                await browser.close()
            if owns_v8 and v8 is not None:
                await v8.close()
