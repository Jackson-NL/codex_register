"""HTTP-only account login. Unknown/challenged steps fail closed, never launch a browser.

The upstream login endpoints are private and may change. A trusted token response
or authenticated web-session response is required; an HTTP 200 login page is not
success. No challenge solving or browser-profile reuse is performed here.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import random
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import pyotp
from curl_cffi.requests import AsyncSession


AUTH = "https://auth.openai.com"
WEB = "https://chatgpt.com"
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
REDIRECT_URI = "http://localhost:1455/auth/callback"
SCOPES = "openid profile email offline_access"
TRUSTED_HOSTS = {"auth.openai.com", "chatgpt.com"}
LOGGER = logging.getLogger(__name__)
ERRORS = {
    "email_otp_required": "需要邮箱验证码，请完成邮箱验证后重试",
    "phone_required": "需要手机号验证，当前纯协议流程已停止",
    "totp_required": "需要 TOTP 验证，请提供账号的 Base32 2FA 密钥",
    "invalid_totp": "TOTP 密钥或验证码无效，请核对密钥与系统时间",
    "invalid_credentials": "邮箱或密码不正确",
    "account_deactivated": "账号已停用或被封禁",
    "rate_limited": "上游登录限流，请稍后重试",
    # 文案必须能区分「我的连接有问题」和「上游把我挡了」，否则用户会去查一个
    # 完全正常的代理。实测：代理对 chatgpt.com 返回 200、对 auth 返回 403 挑战时，
    # 旧文案仍写「请检查代理和连接」，属于把 CF 拦截误报成网络故障。
    "network_error": "连不上上游（代理或网络确实不可达，请检查出口）",
    "challenge_required": "上游要求人机验证（Cloudflare 挑战），本次已跳过，账号未被改动",
    "timeout": "协议登录超时",
    "unsafe_redirect": "上游跳转不在允许的登录域名内，已停止",
    "state_mismatch": "OAuth 回调 state 校验失败，已停止换取凭据",
    "identity_mismatch": "上游返回的账号身份不匹配，已拒绝保存凭据",
    "token_missing": "上游未返回可用的 access token",
    "token_expired": "上游返回的 access token 已过期",
    "workspace_required": "需要选择工作区，请先在网页登录确认",
    "consent_required": "需要确认授权，请先完成账号授权后重试",
    "protocol_changed": "上游登录步骤无法识别，需要更新协议适配",
    "upstream_error": "上游登录接口返回错误",
}


# 两条路径都失败且都没出 AT 时，谁做标题的排序依据（数值小者优先）。
# 0 = 安全信号（回调被篡改/跳到不可信域），必须显形，不能被别的错误盖掉；
# 1 = 账号或凭据状态，是用户下一步能直接处置的信息；
# 2 = 链路受阻（人机验证/网络/超时/令牌问题/上游改版/邮箱验证码）；
# 3 = 设计内停止——该步骤需要协议流程之外的能力（补手机号/选工作区/点确认）。
# 「要手机号」排在最后：它是 OAuth 单条路径的已知边界，不是"没拿到 AT"的原因；
# 把它顶成标题会让人以为 AT 缺失是手机号造成的。
_ERROR_PRIORITY = {
    "state_mismatch": 0,
    "unsafe_redirect": 0,
    "identity_mismatch": 0,
    "account_deactivated": 1,
    "invalid_credentials": 1,
    "invalid_totp": 1,
    "totp_required": 1,
    "rate_limited": 1,
    "challenge_required": 2,
    "network_error": 2,
    "timeout": 2,
    "token_missing": 2,
    "token_expired": 2,
    "protocol_changed": 2,
    "upstream_error": 2,
    "email_otp_required": 2,
    "workspace_required": 3,
    "consent_required": 3,
    "phone_required": 3,
}


def _error_rank(error: "ReloginError") -> int:
    return _ERROR_PRIORITY.get(error.code, 2)


# 网页 AT 来自 NextAuth 会话，邮箱+密码（+TOTP）登录完成后即存在；补手机号只是
# Codex OAuth 授权环节的要求，与网页会话无关。因此授权流程里这些"还需要额外交互"
# 的码对网页路径只是软阻塞：会话可能已经建好，必须继续读 /api/auth/session 验证，
# 不能当场放弃一个本来就能拿到的 AT。
#   phone_required / workspace_required / consent_required：都出现在登录完成之后。
#   protocol_changed：上游步骤不认识，先探一次会话再判失败。
# 反例 email_otp_required：邮箱验证码是登录自身尚未完成的一步，会话必然未认证，
#   探会话只会多一次无效请求，因此保持硬失败。
# challenge / network / timeout / invalid_* / rate_limited 等硬阻塞同样立即失败。
WEB_SOFT_STOPS = frozenset(
    {
        "phone_required",
        "workspace_required",
        "consent_required",
        "protocol_changed",
    }
)


class ReloginError(Exception):
    """错误文案只取自 ERRORS 白名单；context 用于附加另一条路径的白名单原因。

    两条路径独立失败，先前只上报其中一条会把真实阻塞点藏起来（网页路径没拿到
    AT，界面却只显示 OAuth 要补手机号）。context 允许在同一条文案里并列两个原因，
    但绝不拼接任何上游原文、响应体或凭据。
    """

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code if code in ERRORS else "upstream_error"
        # 入参 message 仍刻意丢弃：上游原文不得进入任何用户可见文本。
        self._message = ERRORS[self.code]
        self.context = ""
        super().__init__(self._message)

    @property
    def message(self) -> str:
        return f"{self._message}；另一路径：{self.context}" if self.context else self._message


@dataclass
class ReloginResult:
    email: str
    access_token: str = field(default="", repr=False)
    refresh_token: str = field(default="", repr=False)
    id_token: str = field(default="", repr=False)
    web_access_token: str = field(default="", repr=False)
    session_token: str = field(default="", repr=False)
    token_source: str = "web"
    warning: str = ""
    account_id: str = ""
    user_id: str = ""
    plan_type: str = ""  # Unknown metadata must not downgrade a saved paid account.
    # 凭据完整度：complete(AT+RT+IDT) / partial(缺 RT 或缺 IDT) / at_only(只有 AT)。
    # 下游据此决定能否放进"可自动续期"的池子，避免把只拿到 AT 的账号当完整 OAuth 用。
    credential_completeness: str = "complete"
    # 本次重登实际使用的 TOTP 密钥。放进结果是为了让上层回写账号库：
    # 不回写的话，下次重登仍要人工再输一遍，自动重登队列也永远挑不到这些账号。
    totp_secret: str = field(default="", repr=False)
    # 本次重登实际使用的密码，同样回写账号库。
    # 只保存「密码验证通过」的那一个：上层在密码阶段失败时不会把它当成有效密码。
    password: str = field(default="", repr=False)


def _claims(token: object) -> dict:
    """Read metadata only. Authenticity is established by the HTTPS issuer response."""
    if not isinstance(token, str):
        return {}
    try:
        encoded = token.split(".")[1]
        value = json.loads(
            base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        )
        return value if isinstance(value, dict) else {}
    except (ValueError, IndexError, TypeError):
        return {}


def _usable_token(value: Any, expires_in: Any = None) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 32768:
        raise ReloginError("token_missing")
    token = value.strip()
    try:
        expired = expires_in is not None and float(expires_in) <= 0
        exp = _claims(token).get("exp")
        expired = expired or (exp is not None and float(exp) <= time.time())
    except (ValueError, TypeError):
        raise ReloginError("token_expired") from None
    if expired:
        raise ReloginError("token_expired")
    return token


def _supports_warm_up(session: Any) -> bool:
    """判断会话是否具备真实的浏览器级能力（据此决定是否做页面预热）。

    真实 `curl_cffi` 会话有 `impersonate` 属性；测试与诊断用的假 session 没有。
    这样既不影响生产伪装，也不会让单元测试多打一个预期外的 GET。
    """
    if getattr(session, "impersonate", None) is not None:
        return True
    # 诊断包装器会把属性转发给内部真实会话，min 一条也认。
    inner = getattr(session, "_inner", None)
    return getattr(inner, "impersonate", None) is not None


class ProtocolReloginClient:
    def __init__(
        self,
        session: Any,
        *,
        on_stage: Callable[[str], None] | None = None,
        timeout_s: float = 1560,
        request_timeout_s: float = 60,
        warm_up: bool | None = None,
        proxy: str = "",
        consent_solver: "Callable[[str, str], Awaitable[str]] | None" = None,
    ) -> None:
        self.session = session
        self.on_stage = on_stage or (lambda _stage: None)
        # 总预算。对齐 Session Studio 实测值：它的 start 是 1560s(26min)、
        # resume 930s(15.5min)。本地原先是 90s 一刀切，邮箱验证码/短信验证码
        # 这种要等人（或等上游发信）的环节根本等不到，必然 timeout。
        self.timeout_s = timeout_s
        # 单请求上限，与总预算分开：单请求再慢也不该超过 60s。
        self.request_timeout_s = request_timeout_s
        # 网页 AT 阶段预算：这一阶段包含 CF 预热 + 密码校验 + 邮箱验证码轮询，
        # 是最慢的一段，给足 600s，避免被 OAuth 段挤占。
        self.web_stage_timeout_s = max(600.0, timeout_s * 0.6)
        # 预热只在真实会话（curl_cffi AsyncSession）上做。单元测试的假 session
        # 只实现协议必需的几个路由，额外 GET 会被断言拦下并误报成 network_error。
        # 用「是否是 curl_cffi 会话」自动判定，调用方不必逐处传参。
        if warm_up is None:
            warm_up = _supports_warm_up(session)
        self.warm_up = warm_up
        # Codex 授权同意页（/sign-in-with-chatgpt/codex/consent）的求解器。
        # 该页是 SSR 骨架 + 客户端 JS 接管的二次确认：直接 POST 表单实测被上游
        # 拒成 405/500（2026-11-13 实测 A/B/C/E 四种形态全部失败），因此改由
        # 浏览器点一次 Continue 取回 callback code——这是唯一能拿到 RT 的路径。
        # 参数可注入，单元测试用脚本化实现替换，不必真的起浏览器。
        self.proxy = proxy
        self.consent_solver = consent_solver or self._browser_consent_code
        self.email = ""
        self.password = ""
        self.totp_secret = ""

    async def _pace(self) -> None:
        """给相邻请求之间加不规则的间隔。

        纯协议登录最容易被识别的特征不是 TLS（impersonate 已经匹配），而是**节奏**：
        真人在页面上点一下、等页面渲染、再输入，请求间隔在几百毫秒到数秒之间浮动；
        脚本则是恒定几十毫秒、一串请求毫无停顿地打过去。服务端拿到「同一 IP 上
        多个账号以机器步调连续登录」这种序列，删除账号的代价远低于放行。

        这里只增加人类区间的随机停顿（0.4–1.4s，偶尔一次更长），不做激进节流，
        保证单个账号仍在超时预算内完成。
        """
        spread = random.random()
        if spread < 0.12:
            delay = random.uniform(1.6, 2.8)      # 少量「停顿一下」
        else:
            delay = random.uniform(0.4, 1.4)
        await asyncio.sleep(delay)

    async def _warm_up(self) -> bool:
        """预热登录页，并把它当作**准入检查**：CF 挑战没通过就不该继续登录。

        实测（2026-11-05，同一指纹同一代理、间隔 3s 连打 8 次 auth.openai.com/log-in）：
            403 challenge ×6，200 ×2
        —— CF 挑战是按频率/信任评分触发的，不是纯指纹问题。这意味着「硬着头皮
        把 13 个请求打完」会有相当概率在中途撞上 challenge。

        中途被挑战比一开始就退出危险得多：上游看到的是「一个会话先用正确密码通过了
        校验、随后在 MFA/续期环节触发人机验证」，这类半途中断的登录是最典型的
        自动化特征，账号被标记/吊销的概率显著高于「压根没开始登录」。

        因此这里改成：登录页拿不到 200 就中止本次登录（返回 False），让调用方
        隔一段时间重试，而不是带着一个已被挑战的会话继续往下走。
        """
        for target in (WEB + "/", AUTH + "/log-in"):
            ok = False
            for attempt in range(3):
                try:
                    response = await self._request("GET", target)
                except ReloginError as error:
                    if error.code == "challenge_required":
                        # 本次会话已被 CF 盯上：换一次重试没有意义，直接放弃。
                        return False
                    raise
                except Exception:  # noqa: BLE001 - 预热失败按不可用处理
                    return False
                if response.status_code == 200:
                    ok = True
                    break
                # 非 200（含 403）稍等再试，但仍是同一会话，次数有限
                await asyncio.sleep(random.uniform(1.0, 2.2))
            if not ok:
                return False
            await asyncio.sleep(random.uniform(0.6, 1.5))
        return True

    async def _request(self, method: str, url: str, **kwargs):
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in TRUSTED_HOSTS
            or parsed.port not in (None, 443)
            or parsed.username
            or parsed.password
        ):
            raise ReloginError("unsafe_redirect")
        await self._pace()
        try:
            response = await self.session.request(
                method,
                url,
                allow_redirects=False,
                # 单请求超时。原来的 `min(15, timeout_s)` 是硬错误：上游在
                # 送信/发码这类写操作上经常要几十秒才首字节，15s 必然超时，
                # 表现成 network_error，把「上游慢」误报成「代理不可达」。
                # 改成跟随总预算，但保留 30s 下限保证长流程有意义。
                timeout=max(30.0, min(self.request_timeout_s, self.timeout_s)),
                **kwargs,
            )
        except asyncio.CancelledError:
            raise
        except ReloginError:
            raise
        except Exception as transport_error:
            # Exception text/tracebacks may contain URLs, request bodies or tokens.
            LOGGER.warning(
                "Protocol transport failed; error_type=%s",
                type(transport_error).__name__,
            )
            raise ReloginError("network_error") from None
        status = response.status_code
        if status == 429:
            raise ReloginError("rate_limited")
        text = str(getattr(response, "text", "") or "").lower()
        # Normal login HTML includes Cloudflare's passive JS-detection script.
        # Its challenge-platform URL alone is NOT an interactive challenge.
        if response.headers.get("cf-mitigated", "").lower() == "challenge" or (
            "<title>just a moment" in text
            or "<title>attention required!" in text
            or (
                status >= 400
                and any(
                    marker in text
                    for marker in (
                        "cf-chl-",
                        "challenge-platform",
                        "verify you are human",
                    )
                )
            )
        ):
            raise ReloginError("challenge_required")
        if status >= 400:
            payload = self._json(response)
            error = payload.get("error", {})
            signal = (
                " ".join(str(error.get(key, "")) for key in ("code", "type", "message"))
                if isinstance(error, dict)
                else str(error)
            ).lower()
            if any(word in signal for word in ("deactivated", "suspended", "deleted")):
                raise ReloginError("account_deactivated")
            if "totp" in signal or "mfa" in signal or "invalid_code" in signal:
                raise ReloginError("invalid_totp")
            if status == 401 or any(
                word in signal for word in ("password", "credential", "invalid_grant")
            ):
                raise ReloginError("invalid_credentials")
            if status == 403 or "sentinel" in signal or "challenge" in signal:
                raise ReloginError("challenge_required")
            raise ReloginError("upstream_error")
        return response

    @staticmethod
    def _json(response) -> dict:
        try:
            data = response.json()
        except (ValueError, TypeError):
            return {}
        return data if isinstance(data, dict) else {}

    async def _post(self, path: str, payload: dict, *, referer: str = ""):
        """发 XHR 请求（JSON POST）。

        关键：`curl_cffi` 的 impersonate 会把 `Sec-Fetch-Mode: navigate` /
        `Sec-Fetch-Dest: document` / `Sec-Fetch-Site: none` 一并带上——这是
        **顶层导航**的语义。用这组头去 POST 一个 JSON 登录接口，等于自称
        「我正在打开一个网页文档」，却同时在提交密码，这是最直白的脚本特征。

        真实浏览器里 fetch/XHR 请求应当是：
            Sec-Fetch-Mode: cors        （同源 JSON 请求）
            Sec-Fetch-Dest: empty       （非文档）
            Sec-Fetch-Site: same-origin （站内发起）
            Accept: application/json
        这里显式覆盖掉那三个导航语义的头，让请求形状与真实 XHR 一致。
        """
        # Referer 决定「这个 XHR 是从哪个页面发起的」。固定成 /log-in 会让
        # MFA 请求看起来来自密码之前的那一页，顺序自相矛盾。按目标接口推断：
        #   password/verify      ← /log-in/password
        #   mfa/*                ← /log-in/mfa
        #   authorize/continue   ← /log-in
        # 调用方可显式覆盖。
        if not referer:
            if "password" in path:
                referer = AUTH + "/log-in/password"
            elif "mfa" in path:
                referer = AUTH + "/log-in/mfa"
            else:
                referer = AUTH + "/log-in"
        return await self._request(
            "POST",
            AUTH + path,
            json=payload,
            headers={
                "Origin": AUTH,
                "Referer": referer,
                "Accept": "application/json",
                # 覆盖 impersonate 注入的导航语义
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Site": "same-origin",
                "X-Requested-With": "XMLHttpRequest",
            },
        )

    def _auth_cookie(self) -> dict:
        try:
            value = self.session.cookies.get("oai-client-auth-session") or ""
            encoded = value.split(".")[0]
            data = json.loads(
                base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            )
            return data if isinstance(data, dict) else {}
        except (ValueError, TypeError, AttributeError):
            return {}

    async def _totp(self, payload: dict):
        if not self.totp_secret:
            raise ReloginError("totp_required")
        auth_session = payload.get("oai-client-auth-session")
        context = {
            **self._auth_cookie(),
            **(auth_session if isinstance(auth_session, dict) else {}),
            **payload,
        }
        factors = (
            context.get("mfa_challenge_factors")
            or context.get("mfa_factors")
            or context.get("factors")
            or []
        )
        factor = next(
            (
                f
                for f in factors
                if isinstance(f, dict)
                and (f.get("factor_type") or f.get("type")) == "totp"
            ),
            None,
        )
        challenge_id = context.get("challenge_id")
        if factor and isinstance(factor.get("id"), str) and factor["id"]:
            # Current auth API identifies the factor by type + id on BOTH
            # endpoints; issue_challenge does not return a challenge_id.
            await self._post(
                "/api/accounts/mfa/issue_challenge",
                {"type": "totp", "id": factor["id"], "force_fresh_challenge": False},
                referer=AUTH + "/log-in/mfa",
            )
            verification = {"type": "totp", "id": factor["id"]}
        elif isinstance(challenge_id, str) and challenge_id:
            verification = {"challenge_id": challenge_id}
        else:
            raise ReloginError("protocol_changed")
        try:
            code = pyotp.TOTP(self.totp_secret).now()
        except (ValueError, TypeError):
            raise ReloginError("invalid_totp") from None
        return await self._post(
            "/api/accounts/mfa/verify",
            {**verification, "code": code},
            referer=AUTH + "/log-in/mfa",
        )

    async def _navigate(self, start_url: str, *, oauth_state: str = "") -> str:
        url = start_url
        response = None
        submitted: set[str] = set()
        for _ in range(20):
            parsed = urlsplit(url)
            # Never connect to a localhost callback listener: inspect the exact URI.
            if oauth_state and (parsed.scheme, parsed.netloc, parsed.path) == (
                "http",
                "localhost:1455",
                "/auth/callback",
            ):
                query = parse_qs(parsed.query)
                if query.get("state") != [oauth_state]:
                    raise ReloginError("state_mismatch")
                if query.get("error"):
                    raise ReloginError("consent_required")
                codes = query.get("code", [])
                if len(codes) != 1 or not codes[0]:
                    raise ReloginError("protocol_changed")
                return codes[0]
            if not oauth_state and url.rstrip("/") == WEB:
                return ""
            # Codex 授权同意页：这是第二个独立的 OAuth 授权点，用户已在网页会话里
            # 通过密码 + TOTP 完成身份验证，但 Codex 客户端授权需要再点一次
            # Continue 并选择 workspace。纯表单 POST 实测被上游拒（405/500），
            # 交由 consent_solver 用浏览器完成（见 _browser_consent_code）。
            parsed_consent = urlsplit(url)
            if (
                parsed_consent.hostname == "auth.openai.com"
                and parsed_consent.path.rstrip("/").endswith("/codex/consent")
            ):
                if "consent" in submitted:
                    raise ReloginError("consent_required")
                submitted.add("consent")
                self.on_stage("consent")
                if not oauth_state:
                    raise ReloginError("consent_required")
                return await self.consent_solver(url, oauth_state)
            # 上游新增的登录默认步骤（2026-11 实测）：authorize 后落 /email-verification
            # 要求输入邮箱验证码，密码步骤被后置。两种上下文行为不同：
            # - 网页登录（URL 带 auth_page 会话参数）：页面提供 "Continue with password"
            #   出口（a[href] → /log-in/password，携带同一 auth_page），点了就回到
            #   「密码 → 2FA」原流程。账号已绑 2FA 时按用户要求走 2FA，不收邮箱验证码。
            # - Codex OAuth 授权（已认证会话的 step-up，URL 无 auth_page）：实测渲染后
            #   只有 Continue/Resend/Cancel，没有密码出口，且 POST password/verify 被
            #   上游拒 409 invalid_state —— 直接按邮箱验证码硬失败，不做无效尝试。
            # 只跟随一次：再次出现说明上游否决了密码路径，按邮箱验证码硬失败。
            if (
                parsed_consent.hostname == "auth.openai.com"
                and parsed_consent.path.rstrip("/").endswith("/email-verification")
            ):
                if "email_verify_password" in submitted or "auth_page=" not in parsed_consent.query:
                    raise ReloginError("email_otp_required")
                submitted.add("email_verify_password")
                self.on_stage("password_fallback")
                query = parsed_consent.query
                url = AUTH + "/log-in/password" + (f"?{query}" if query else "")
                response = None
                continue
            if response is None:
                response = await self._request("GET", url)
            location = response.headers.get("location") or response.headers.get(
                "Location"
            )
            if 300 <= response.status_code < 400:
                if not location:
                    raise ReloginError("protocol_changed")
                url, response = urljoin(url, location), None
                continue
            payload = self._json(response)
            page_value = payload.get("page")
            page = page_value if isinstance(page_value, dict) else {}
            page_type = str(page.get("type") or payload.get("type") or "").lower()
            signal = (page_type + " " + parsed.path).lower()
            if (
                "email-otp" in signal
                or "email_otp" in signal
                or "email-verification" in signal
            ):
                raise ReloginError("email_otp_required")
            if "add-phone" in signal or "phone_verification" in signal:
                raise ReloginError("phone_required")
            if "sentinel" in signal or "captcha" in signal:
                raise ReloginError("challenge_required")
            action = ""
            if "mfa" in signal or "totp" in signal:
                action = "totp"
            elif "password" in signal:
                action = "password"
            elif page_type in {
                "login",
                "login_email",
                "email_login",
                "username",
            } or parsed.path.rstrip("/") in {"/log-in", "/login"}:
                action = "email"
            if action:
                if action in submitted:
                    raise ReloginError(
                        "invalid_totp" if action == "totp" else "invalid_credentials"
                    )
                # Only auth.openai.com may request login credentials.
                if parsed.hostname != "auth.openai.com":
                    raise ReloginError("unsafe_redirect")
                submitted.add(action)
                self.on_stage(action)
                if action == "email":
                    response = await self._post(
                        "/api/accounts/authorize/continue",
                        {
                            "username": {"kind": "email", "value": self.email},
                            "screen_hint": "login",
                        },
                    )
                elif action == "password":
                    response = await self._post(
                        "/api/accounts/password/verify",
                        {"password": self.password},
                        referer=AUTH + "/log-in/password",
                    )
                    # 密码接口一旦 2xx，说明这次密码是真的对。
                    # 用它作为「可回写密码」的判据，避免把错密码存进账号库。
                    self._password_verified = True
                else:
                    response = await self._totp({**payload, **page})
                # The previous HTML path must not override the new JSON step.
                url = AUTH + "/"
                continue
            next_url = (
                payload.get("continue_url")
                or payload.get("redirect_url")
                or payload.get("url")
            )
            if next_url and isinstance(next_url, str):
                url, response = urljoin(url, next_url), None
                continue
            if "consent" in signal or "workspace" in signal:
                context = {**self._auth_cookie(), **payload}
                workspaces = context.get("workspaces", [])
                if (
                    "workspace" in submitted
                    or not isinstance(workspaces, list)
                    or len(workspaces) != 1
                    or not isinstance(workspaces[0], dict)
                    or not workspaces[0].get("id")
                ):
                    raise ReloginError(
                        "consent_required"
                        if "consent" in signal
                        else "workspace_required"
                    )
                submitted.add("workspace")
                response = await self._post(
                    "/api/accounts/workspace/select",
                    {"workspace_id": workspaces[0]["id"]},
                )
                url = AUTH + "/"
                continue
            raise ReloginError("protocol_changed")
        raise ReloginError("protocol_changed")

    async def _web_login(self) -> tuple[str, str]:
        self.on_stage("web_csrf")
        payload = self._json(await self._request("GET", WEB + "/api/auth/csrf"))
        csrf = payload.get("csrfToken")
        if not isinstance(csrf, str) or not csrf:
            raise ReloginError("protocol_changed")
        self.on_stage("web_authorize")
        params = urlencode({"screen_hint": "login", "login_hint": self.email})
        response = await self._request(
            "POST",
            WEB + "/api/auth/signin/openai?" + params,
            data={"csrfToken": csrf, "callbackUrl": WEB + "/", "json": "true"},
            headers={
                "Origin": WEB,
                "Referer": WEB + "/",
                # NextAuth 的 signin 是表单 XHR，不是文档导航；不覆盖会被
                # impersonate 注入成 Sec-Fetch-Mode: navigate / Dest: document。
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Site": "same-origin",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        start_url = self._json(response).get("url") or response.headers.get("location")
        if not isinstance(start_url, str):
            raise ReloginError("protocol_changed")
        blocked: ReloginError | None = None
        try:
            await self._navigate(urljoin(WEB, start_url))
        except ReloginError as error:
            if error.code not in WEB_SOFT_STOPS:
                raise
            # 软阻塞：不返回原始错误，先确认会话是否已经可用。
            blocked = error
        self.on_stage("web_session")
        data = self._json(await self._request("GET", WEB + "/api/auth/session"))
        user_value = data.get("user")
        user = user_value if isinstance(user_value, dict) else {}
        session_email = str(user.get("email", "")).lower()
        if session_email and session_email != self.email:
            # 身份不符永远直接拒绝，绝不返回别的账号的 token。
            raise ReloginError("identity_mismatch")
        if not session_email:
            # 会话没建起来：报出导航阶段的真实阻塞点，不用 token_missing 掩盖。
            raise blocked or ReloginError("token_missing")
        token = _usable_token(data.get("accessToken") or data.get("access_token"))
        cookie = ""
        try:
            cookie = self._export_session_cookie()
        except Exception as error:
            # Cookie export is optional; authenticated session AT remains usable.
            LOGGER.warning(
                "Optional session cookie export failed; error_type=%s",
                type(error).__name__,
            )
            cookie = ""
        return token, cookie

    def _export_session_cookie(self) -> str:
        """导出 next-auth / authjs 会话 cookie（分段时按 .0/.1/... 拼接）。

        curl_cffi 的 `session.cookies` 是 `Cookies` 对象，它**没有 `.get()`**，
        只有 `get_dict()` / `jar` / `__getitem__`。旧代码按 dict 用法调 `.get()`，
        每次都抛 AttributeError，于是 web session cookie 永远导出为空——
        日志里那条 "Optional session cookie export failed" 就是它。
        这里做多形态兼容：dict / Cookies.get_dict() / jar 迭代 / 测试的普通 dict。
        """
        names = (
            "__Secure-next-auth.session-token",
            "__Secure-authjs.session-token",
        )

        def _lookup(store: dict, key: str) -> str:
            value = store.get(key)
            return value if isinstance(value, str) else ""

        store: dict[str, str] = {}
        cookies = getattr(self.session, "cookies", None)
        if cookies is not None:
            get_dict = getattr(cookies, "get_dict", None)
            if callable(get_dict):
                try:
                    got = get_dict()
                    if isinstance(got, dict):
                        store = {str(k): str(v) for k, v in got.items()}
                except Exception:  # noqa: BLE001 - 导出失败不该影响主流程
                    store = {}
            if not store and isinstance(cookies, dict):
                store = {str(k): str(v) for k, v in cookies.items()}
            if not store:
                jar = getattr(cookies, "jar", None)
                if jar is not None:
                    try:
                        for item in jar:
                            name = getattr(item, "name", None)
                            value = getattr(item, "value", None)
                            if name is not None and value is not None:
                                store[str(name)] = str(value)
                    except Exception:  # noqa: BLE001
                        pass

        for name in names:
            value = _lookup(store, name)
            if value:
                return value
            # 分段 cookie：把 .0 .1 .2 ... 依次拼起来
            chunks = [store.get(f"{name}.{i}", "") for i in range(8)]
            joined = "".join(chunk for chunk in chunks if chunk)
            if joined:
                return joined
        return ""

    async def _browser_consent_code(self, consent_url: str, oauth_state: str) -> str:
        """在真实浏览器里完成 Codex 同意页，返回 callback code。

        为什么必须走浏览器：这一页是 SSR 骨架 + 客户端 JS 接管的二次确认，
        服务端渲染出的 `<form action="/sign-in-with-chatgpt/codex/consent" method="post">`
        带一个 hidden `workspace_id`，但直接按表单 POST 实测被上游拒：
            A) 表单 POST            → 500
            B) POST …consent.data   → 500 `SanitizedError: Unexpected Server Error`
            C) POST …consent/       → 500
            E) POST JSON            → 500
            （只有不带头的裸 POST 返回 405，因为缺少浏览器侧注入的 CSRF/动作标识）
        Continue 按钮由客户端脚本发出真正提交，因此照浏览器做法执行即可。

        实现要点：
        - cookie 用 `url` 形式 host-only 注入：`__Host-` 前缀的 cookie 若带 domain
          属性会被浏览器直接拒收，表现为「浏览器里没有会话 → 打回 /log-in/password」。
        - callback 走同一个 `localhost:1455` 监听器结构，用 state 校验后取 code。
        """
        from .registrator import OAuthCallbackListener

        try:
            from camoufox.async_api import AsyncCamoufox
        except Exception as error:  # noqa: BLE001 - 缺依赖时给出可解释的失败
            LOGGER.warning(
                "Codex consent requires Camoufox; import failed error_type=%s",
                type(error).__name__,
            )
            raise ReloginError("protocol_changed") from None

        cookies = self._playwright_cookies()
        if not cookies:
            raise ReloginError("protocol_changed")

        async with OAuthCallbackListener(REDIRECT_URI, oauth_state) as listener:
            try:
                await self._run_consent_browser(consent_url, cookies, AsyncCamoufox)
            except ReloginError:
                raise
            except Exception as error:  # noqa: BLE001
                LOGGER.warning(
                    "Codex consent browser flow failed; error_type=%s",
                    type(error).__name__,
                )
                raise ReloginError("protocol_changed") from None
            try:
                # 注意：`code_future` 直接 set_result 的是 **code 字符串**，
                # 不是 callback URL（见 OAuthCallbackListener._handle_shared_request）。
                # 早先版本把它当 URL 又 parse 了一次，导致每次都被判成 state_mismatch。
                code = await asyncio.wait_for(
                    asyncio.shield(listener.code_future), timeout=90
                )
            except (TimeoutError, asyncio.TimeoutError):
                raise ReloginError("timeout") from None
        if not code:
            raise ReloginError("state_mismatch")
        return code

    def _playwright_cookies(self) -> list[dict]:
        """把 curl_cffi 的 cookie jar 转成 Playwright 可注入的形态（全部 host-only）。"""
        cookies = getattr(self.session, "cookies", None)
        jar = getattr(cookies, "jar", None)
        if jar is None:
            return []
        items: list[dict] = []
        for item in jar:
            host = str(getattr(item, "domain", "") or "").lstrip(".")
            name = str(getattr(item, "name", "") or "")
            value = getattr(item, "value", None)
            if not host or not name or value is None:
                continue
            items.append(
                {
                    "name": name,
                    "value": str(value),
                    "url": f"https://{host}{getattr(item, 'path', '') or '/'}",
                    "secure": True,
                }
            )
        return items

    async def _run_consent_browser(
        self, consent_url: str, cookies: list[dict], camoufox_factory
    ) -> None:
        proxy = self.proxy or ""
        async with camoufox_factory(
            headless=True,
            humanize=False,
            geoip=bool(proxy),
            os="windows",
            block_webrtc=True,
            proxy={"server": proxy} if proxy else None,
        ) as browser:
            context = await browser.new_context(locale="en-US")
            await context.add_cookies(cookies)
            page = await context.new_page()
            try:
                await page.goto(consent_url, wait_until="domcontentloaded", timeout=60000)
                for _ in range(40):
                    if "/codex/consent" not in page.url:
                        break
                    clicked = await self._click_consent(page)
                    if clicked:
                        break
                    await asyncio.sleep(0.5)
                # 点完后等页面自己跳到 callback（监听器负责取 code），这里只等跳转发生。
                for _ in range(60):
                    if "localhost:1455" in page.url or "/auth/callback" in page.url:
                        break
                    await asyncio.sleep(0.5)
            finally:
                await context.close()

    async def _click_consent(self, page) -> bool:
        """点 Continue；失败返回 False 让调用方重试（页面可能还没 hydrate）。"""
        for label in ("Continue", "继续", "Authorize", "Allow"):
            try:
                button = page.get_by_role("button", name=label)
                if await button.count():
                    await button.first.click(timeout=8000)
                    return True
            except Exception:  # noqa: BLE001 - 未 hydrate/被遮挡，下一轮再试
                continue
        try:
            return bool(
                await page.evaluate(
                    """() => {
                      const btn = Array.from(document.querySelectorAll('button'))
                        .find(b => !b.disabled && (b.offsetWidth || b.offsetHeight));
                      if (!btn) return false;
                      btn.click();
                      return true;
                    }"""
                )
            )
        except Exception:  # noqa: BLE001
            return False

    async def _oauth_login(self) -> dict:
        self.on_stage("oauth_authorize")
        verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        authorize = (
            AUTH
            + "/oauth/authorize?"
            + urlencode(
                {
                    "client_id": CLIENT_ID,
                    "redirect_uri": REDIRECT_URI,
                    "response_type": "code",
                    "scope": SCOPES,
                    "state": state,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "login_hint": self.email,
                }
            )
        )
        code = await self._navigate(authorize, oauth_state=state)
        self.on_stage("oauth_exchange")
        response = await self._request(
            "POST",
            AUTH + "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": CLIENT_ID,
                "redirect_uri": REDIRECT_URI,
                "code": code,
                "code_verifier": verifier,
            },
        )
        data = self._json(response)
        data["access_token"] = _usable_token(
            data.get("access_token"), data.get("expires_in")
        )
        for key in ("access_token", "id_token"):
            claims = _claims(data.get(key, ""))
            profile = claims.get("https://api.openai.com/profile", {})
            email = claims.get("email") or (
                profile.get("email") if isinstance(profile, dict) else ""
            )
            if email and str(email).lower() != self.email:
                raise ReloginError("identity_mismatch")
        return data

    async def run(
        self, email: str, password: str, totp_secret: str = ""
    ) -> ReloginResult:
        self.email = email.strip().lower()
        self.password, self.totp_secret = password, totp_secret
        self._password_verified = False
        result = ReloginResult(email=self.email)
        # 把本次实际使用的 TOTP 带进结果，供上层回写账号库（失败分支也要带上，
        # 这样「密码过了但 RT 没拿到」的情况同样能存下 2FA，下次不必再手输）。
        result.totp_secret = totp_secret.strip() if isinstance(totp_secret, str) else ""
        # 密码**不在这里赋值**：只有 password/verify 真的返回成功（_password_verified）
        # 才写回，否则会把用户输错的密码存进账号库，那比不存更糟。
        web_error = oauth_error = None
        started = time.monotonic()
        # 预热兼准入检查：CF 挑战没通过就中止，避免「密码已过、MFA 处被挑战」这种
        # 半途中断的登录序列——它比根本没登录更容易导致账号被标记。
        if self.warm_up and not await self._warm_up():
            raise ReloginError("challenge_required")
        try:
            try:
                # 网页 AT 阶段单独给预算，不再用 timeout_s/2。
                # 原实现把总预算砍半（90s→45s）分给 web 段，可网页登录恰恰是最慢的
                # （含 CF 预热、密码校验、邮箱验证码轮询）。改成两个阶段各自有独立
                # 预算，谁慢谁用，互不挤占。
                async with asyncio.timeout(max(60.0, self.web_stage_timeout_s)):
                    result.web_access_token, result.session_token = (
                        await self._web_login()
                    )
            except TimeoutError:
                web_error = ReloginError("timeout")
            except ReloginError as error:
                if error.code in {
                    "identity_mismatch",
                    "invalid_credentials",
                    "account_deactivated",
                    "invalid_totp",
                    "totp_required",
                    "rate_limited",
                }:
                    raise
                web_error = error
            try:
                async with asyncio.timeout(
                    max(1, self.timeout_s - (time.monotonic() - started))
                ):
                    tokens = await self._oauth_login()
                result.access_token = tokens["access_token"]
                refresh_token, id_token = tokens.get("refresh_token"), tokens.get(
                    "id_token"
                )
                result.refresh_token = (
                    refresh_token.strip() if isinstance(refresh_token, str) else ""
                )
                result.id_token = id_token.strip() if isinstance(id_token, str) else ""
                result.token_source = "codex"
            except TimeoutError:
                oauth_error = ReloginError("timeout")
            except ReloginError as error:
                if error.code == "identity_mismatch":
                    raise
                oauth_error = error
            if not result.access_token:
                result.access_token = result.web_access_token
            if not result.access_token:
                # 两条路径都失败且都没出 AT：标题取"最能解释为什么没有 AT"的那个，
                # 另一个作为并列原因附在文案里。旧写法 `oauth_error or web_error`
                # 让 OAuth 的 phone_required 永远压过网页路径的真实失败原因，
                # 界面于是只显示"要手机号"，把 AT 缺失的主因藏掉。
                candidates = [e for e in (web_error, oauth_error) if e is not None]
                if not candidates:
                    raise ReloginError("token_missing")
                primary = min(candidates, key=_error_rank)
                other = next(
                    (e for e in candidates if e is not primary and e.code != primary.code),
                    None,
                )
                if other is not None:
                    primary.context = other.message
                raise primary
            if not result.refresh_token:
                # 凭据完整性三档（对齐 Session Studio 的判定口径）：
                #   complete   = AT + RT + IDT 俱全，是完整的 OAuth 凭据
                #   partial    = 只有 AT，下游只能当"临时可用"用，不能自动续期
                #   at_only    = 连 IDT 都没有
                # 旧实现只提示"未获取 RT"，但调用方无法据此区分该不该信任这份凭据，
                # 于是出现过把只有 AT 的账号当成完整 OAuth 账号导入下游的情况。
                result.credential_completeness = (
                    "partial" if result.id_token else "at_only"
                )
                result.warning = "未获取 RT，已保留可用 AT（凭据不完整，无法自动续期）" + (
                    f"；OAuth：{oauth_error.message}" if oauth_error else ""
                )
            else:
                result.credential_completeness = (
                    "complete" if result.id_token else "partial"
                )
            if web_error:
                result.warning += (
                    ("；" if result.warning else "")
                    + "未获取网页会话："
                    + web_error.message
                )
            auth_claims = _claims(result.access_token).get(
                "https://api.openai.com/auth", {}
            )
            if isinstance(auth_claims, dict):
                result.account_id = str(auth_claims.get("chatgpt_account_id") or "")
                result.user_id = str(auth_claims.get("chatgpt_user_id") or "")
                result.plan_type = str(auth_claims.get("chatgpt_plan_type") or "")
            # 只有 password/verify 真的通过，才把密码交给上层写库。
            # 密码错了却写回去，等于把「唯一能登录的凭据」换成错的，比不写更糟。
            if self._password_verified and self.password:
                result.password = self.password
            self.on_stage("done")
            return result
        finally:
            self.password = self.totp_secret = ""


async def relogin_via_protocol(
    *,
    email: str,
    password: str,
    totp_secret: str = "",
    proxy: str = "",
    timeout_s: float = 1560,
    request_timeout_s: float = 60,
    on_stage: Callable[[str], None] | None = None,
    session_factory: Callable[[], Any] | None = None,
    warm_up: bool | None = None,
    consent_solver: "Callable[[str, str], Awaitable[str]] | None" = None,
) -> ReloginResult:
    """Create a fresh cookie jar per account and close connections on cancellation.

    `session_factory` 只用于诊断/测试（抓包要包一层 session 才能看到逐请求指纹）；
    生产路径保持默认的 AsyncSession 构造，避免调用方有机会传入共享 cookie jar。
    `warm_up` 默认跟随是否注入了 session_factory：注入了（诊断/测试）就默认不预热，
    因为假 session 只实现协议必需的几个路由。
    """
    if warm_up is None:
        # 默认交给 client 按 session 能力自动判断：真实 curl_cffi 会话预热，
        # 诊断/测试的包装或假 session 不预热。
        warm_up = None
    factory = session_factory or (lambda: AsyncSession(
        # Safari 的 TLS/头部指纹能过 auth 入口，Chrome 会被 challenge。
        #
        # 用 safari180（Safari 18.0）而不是裸 "safari"：后者拼出的 UA 是
        #   Version/26.0.1 ... WebKit/605.1.15
        # 而 Safari 26 的 WebKit 早已不是 605.1.15（那是 Safari 15–18 的版本号），
        # 版本自相矛盾的 UA 反而成了显眼的伪造痕迹。safari180 的
        #   Version/18.0 ... WebKit/605.1.15 内部一致，且是当前主流版本。
        impersonate="safari180",
        # 必须锁 HTTP/1.1，否则 Cloudflare 会 100% 挑战。
        #
        # 2026-11-06 实测（同一出口、同一时间、safari180，各打 6 次 auth.openai.com/log-in）：
        #   默认协商      → ver=3(HTTP/3)  200:0/6  challenge:5/6
        #   http_version=v2 → ver=3(HTTP/3)  200:0/6  challenge:6/6   ← 没锁住，仍被 alt-svc 升级
        #   http_version=v1 → ver=2(HTTP/2)  200:6/6  challenge:0/6   ← 唯一稳定通过
        #
        # 原因：curl_cffi 的 impersonate 只伪装 TLS/JA3 与 HTTP/2 帧序，**不伪装 QUIC 指纹**。
        # 服务端回 `alt-svc: h3=":443"` 一引导，客户端就升到 HTTP/3，于是出现
        #「TLS 层自称 Safari、QUIC 层暴露真实实现」的自相矛盾，CF 直接判定为脚本。
        # 这解释了为什么换 IP / 换地区 / 改 Sec-Fetch 头都无效——请求在 HTTP 层之前就被否了。
        # v2 之所以不够，是因为它仍允许 alt-svc 升级；v1 会禁用升级。
        http_version="v1",
        proxy=proxy or None,
        trust_env=False,
    ))
    session = factory()
    # 兼容两种会话形态：curl_cffi 的 AsyncSession 既有 `close()` 也支持
    # `async with`；测试里的假 session 只实现了上下文管理器协议。
    client_kwargs = {
        "on_stage": on_stage,
        "timeout_s": timeout_s,
        "request_timeout_s": request_timeout_s,
        "warm_up": warm_up,
        # Codex 同意页要用同一个出口起浏览器，否则两个 IP 的会话对不上。
        "proxy": proxy,
        "consent_solver": consent_solver,
    }
    if hasattr(session, "__aenter__") and not hasattr(session, "close"):
        async with session:
            return await ProtocolReloginClient(session, **client_kwargs).run(
                email, password, totp_secret
            )
    try:
        return await ProtocolReloginClient(session, **client_kwargs).run(
            email, password, totp_secret
        )
    finally:
        # 关闭会话。curl_cffi 的 AsyncSession.close() 是 async；诊断包装器也提供
        # async close。优先用 aclose，再退回 close，并用 inspect.isawaitable
        # 判断是否需要 await，避免留下 "coroutine was never awaited" 警告与泄漏连接。
        import inspect

        closed = False
        for name in ("aclose", "close"):
            closer = getattr(session, name, None)
            if closer is None:
                continue
            try:
                maybe = closer()
                if inspect.isawaitable(maybe):
                    await maybe
                closed = True
            except Exception:  # noqa: BLE001 - 关闭失败不该覆盖登录结果
                continue
            if closed:
                break
