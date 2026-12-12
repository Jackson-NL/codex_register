import base64
import json
import time
from urllib.parse import parse_qs, urlparse

import pytest

from app.services.account_relogin_protocol import (
    ProtocolReloginClient,
    ReloginError,
    ReloginResult,
    _supports_warm_up,
    relogin_via_protocol,
)
from app.services import account_relogin_protocol as protocol


EMAIL = "person@example.com"
SECRET = "JBSWY3DPEHPK3PXP"


class Response:
    def __init__(self, payload=None, *, status=200, location="", text="", headers=None):
        self.status_code = status
        self.payload = payload
        self.headers = {"location": location} if location else {}
        self.headers.update(headers or {})
        self.text = text

    def json(self):
        if self.payload is None:
            raise ValueError("not JSON")
        return self.payload


@pytest.mark.asyncio
async def test_normal_login_html_with_cloudflare_js_detection_is_not_a_challenge():
    response = Response(
        text="<html><title>Welcome back - OpenAI</title><form>Log in</form>"
        '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script></html>',
        headers={"content-type": "text/html"},
    )
    session = ScriptedSession([("GET", "/log-in", response)])
    assert (
        await ProtocolReloginClient(session)._request(
            "GET", "https://auth.openai.com/log-in"
        )
        is response
    )


@pytest.mark.asyncio
async def test_cloudflare_mitigated_header_is_authoritative_even_on_http_200():
    response = Response(text="Please wait", headers={"cf-mitigated": "challenge"})
    session = ScriptedSession([("GET", "/log-in", response)])
    with pytest.raises(ReloginError) as error:
        await ProtocolReloginClient(session)._request(
            "GET", "https://auth.openai.com/log-in"
        )
    assert error.value.code == "challenge_required"


@pytest.mark.asyncio
async def test_transport_uses_the_live_verified_browser_profile(monkeypatch):
    captured = {}

    class Session:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            captured["closed"] = True

    async def run(self, email, password, totp_secret):
        return ReloginResult(email=email, access_token="at")

    monkeypatch.setattr(protocol, "AsyncSession", Session)
    monkeypatch.setattr(ProtocolReloginClient, "run", run)
    await relogin_via_protocol(email=EMAIL, password="pass")
    # 用 safari180 而不是 "safari"：后者的 UA 拼出 Version/26.0.1 + WebKit/605.1.15，
    # 版本自相矛盾（Safari 26 的 WebKit 不是 605.1.15），反而成了伪造痕迹。
    assert captured["impersonate"] == "safari180"
    assert captured["trust_env"] is False
    assert captured["closed"] is True


@pytest.mark.asyncio
async def test_xhr_posts_carry_cors_fetch_metadata_not_navigation():
    """XHR（JSON POST）必须带 cors/empty/same-origin，而不是 impersonate 注入的导航语义。

    curl_cffi 会给请求打上 Sec-Fetch-Mode: navigate / Sec-Fetch-Dest: document /
    Sec-Fetch-Site: none —— 那是「打开一个文档」的语义。用这组头去 POST 登录接口，
    等于自称在打开页面的同时提交密码，是最直白的脚本特征。实测抓包确认了这点，
    这里锁死修复，防止以后被改回导航语义。
    """
    captured: list[dict] = []

    def record(_url, kwargs):
        captured.append(kwargs.get("headers") or {})
        return Response({"page": {"type": "mfa_challenge"}})

    session = ScriptedSession(
        [
            ("POST", "/api/accounts/password/verify", record),
            ("POST", "/api/accounts/mfa/issue_challenge", record),
        ]
    )
    client = ProtocolReloginClient(session, warm_up=False)
    await client._post("/api/accounts/password/verify", {"password": "x"})
    await client._post("/api/accounts/mfa/issue_challenge", {"type": "totp", "id": "f"})

    assert len(captured) == 2
    for headers in captured:
        assert headers["Sec-Fetch-Mode"] == "cors"
        assert headers["Sec-Fetch-Dest"] == "empty"
        assert headers["Sec-Fetch-Site"] == "same-origin"
        assert headers["Accept"] == "application/json"

    # Referer 必须指向该请求在真实浏览顺序里的上一页，而不是永远 /log-in
    assert captured[0]["Referer"].endswith("/log-in/password")
    assert captured[1]["Referer"].endswith("/log-in/mfa")


@pytest.mark.asyncio
async def test_warm_up_challenge_aborts_before_login_flow():
    """CF 挑战未通过时必须在登录前中止，不能带着被挑战的会话继续打密码。

    实测背景（2026-11-05，同一指纹同一代理间隔 3s 连打 8 次 log-in）：
        403 challenge ×6，200 ×2
    CF 挑战按频率触发。若硬撑把 13 个请求打完，很可能在中途（密码已通过、
    MFA 处）被挑战——这种「半途中断的登录序列」比压根没登录更容易导致账号被删。
    所以预热失败必须直接 challenge_required，且**一个登录请求都不发**。
    """
    session = ScriptedSession(
        [
            ("GET", "/", Response(status=200)),
            ("GET", "/log-in", Response(status=403, headers={"cf-mitigated": "challenge"})),
        ]
    )
    client = ProtocolReloginClient(session, warm_up=True)
    with pytest.raises(ReloginError) as error:
        await client.run(EMAIL, "pass", SECRET)
    assert error.value.code == "challenge_required"
    # 关键断言：只发生了预热 GET，没有任何登录相关请求（密码/MFA/token 都没打）
    paths = [urlparse(url).path for _m, url, _k in session.calls]
    assert all(p in {"/", "/log-in"} for p in paths), paths
    assert not any(
        "/api/" in p for p in paths
    ), f"挑战未通过却发了登录接口请求: {paths}"


@pytest.mark.asyncio
async def test_warm_up_is_skipped_for_scripted_sessions():
    """预热只在真实 curl_cffi 会话上做：假 session 多打一个 GET 会误报 network_error。"""
    session = ScriptedSession([("GET", "/api/auth/csrf", Response({"csrfToken": "c"})),])
    client = ProtocolReloginClient(session)
    assert client.warm_up is False
    assert _supports_warm_up(session) is False

    class RealLike:
        impersonate = "safari180"
        cookies: dict = {}

    assert _supports_warm_up(RealLike()) is True


@pytest.mark.asyncio
async def test_mfa_uses_returned_auth_session_and_factor_type_id_contract():
    def issue(_url, kwargs):
        assert kwargs["json"] == {
            "type": "totp",
            "id": "factor-live-shape",
            "force_fresh_challenge": False,
        }
        return Response({"page": {"type": "mfa_challenge"}})

    def verify(_url, kwargs):
        data = kwargs["json"]
        assert data["type"] == "totp" and data["id"] == "factor-live-shape"
        assert len(data["code"]) == 6 and data["code"].isdigit()
        assert "challenge_id" not in data
        return Response({"continue_url": "https://auth.openai.com/consent"})

    session = ScriptedSession(
        [
            ("POST", "/api/accounts/mfa/issue_challenge", issue),
            ("POST", "/api/accounts/mfa/verify", verify),
        ]
    )
    client = ProtocolReloginClient(session)
    client.totp_secret = SECRET
    response = await client._totp(
        {
            "page": {"type": "mfa_challenge"},
            "oai-client-auth-session": {
                "mfa_challenge_factors": [
                    {"id": "factor-live-shape", "factor_type": "totp"}
                ]
            },
        }
    )
    assert response.json()["continue_url"] == "https://auth.openai.com/consent"
    assert not session.steps


class ScriptedSession:
    def __init__(self, steps):
        self.steps = list(steps)
        self.calls = []
        self.cookies = {}

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        expected_method, path, response = self.steps.pop(0)
        assert (method, urlparse(url).path) == (expected_method, path)
        assert kwargs["allow_redirects"] is False
        if callable(response):
            response = response(url, kwargs)
        return response


def callback(url, _kwargs):
    state = parse_qs(urlparse(url).query)["state"][0]
    return Response(
        status=302,
        location=f"http://localhost:1455/auth/callback?code=code-1&state={state}",
    )


def web_steps(*, mfa=False, token="web-at"):
    steps = [
        ("GET", "/api/auth/csrf", Response({"csrfToken": "csrf"})),
        (
            "POST",
            "/api/auth/signin/openai",
            Response({"url": "https://auth.openai.com/log-in"}),
        ),
        ("GET", "/log-in", Response(text="login")),
        (
            "POST",
            "/api/accounts/authorize/continue",
            Response({"page": {"type": "password_login"}}),
        ),
    ]
    if mfa:
        steps += [
            (
                "POST",
                "/api/accounts/password/verify",
                Response(
                    {
                        "page": {"type": "mfa_challenge"},
                        "oai-client-auth-session": {
                            "mfa_factors": [{"id": "factor-1", "factor_type": "totp"}]
                        },
                    }
                ),
            ),
            (
                "POST",
                "/api/accounts/mfa/issue_challenge",
                Response({"oai-client-auth-session": {}}),
            ),
            (
                "POST",
                "/api/accounts/mfa/verify",
                Response(
                    {
                        "continue_url": "https://chatgpt.com/api/auth/callback/openai?code=web-code"
                    }
                ),
            ),
        ]
    else:
        steps += [
            (
                "POST",
                "/api/accounts/password/verify",
                Response(
                    {
                        "continue_url": "https://chatgpt.com/api/auth/callback/openai?code=web-code"
                    }
                ),
            )
        ]
    steps += [
        (
            "GET",
            "/api/auth/callback/openai",
            Response(status=302, location="https://chatgpt.com/"),
        ),
        (
            "GET",
            "/api/auth/session",
            Response({"user": {"email": EMAIL}, "accessToken": token}),
        ),
    ]
    return steps


@pytest.mark.asyncio
async def test_web_password_totp_and_pkce_prefer_refresh_token():
    session = ScriptedSession(
        web_steps(mfa=True)
        + [
            ("GET", "/oauth/authorize", callback),
            (
                "POST",
                "/oauth/token",
                Response(
                    {
                        "access_token": "oauth-at",
                        "refresh_token": "oauth-rt",
                        "id_token": "id",
                        "expires_in": 3600,
                    }
                ),
            ),
        ]
    )
    stages = []
    result = await ProtocolReloginClient(session, on_stage=stages.append).run(
        EMAIL, "pass", SECRET
    )
    assert result.access_token == "oauth-at"
    assert result.refresh_token == "oauth-rt"
    assert result.web_access_token == "web-at"
    assert result.token_source == "codex"
    assert "totp" in stages
    verify_call = next(c for c in session.calls if c[1].endswith("/mfa/verify"))
    assert len(verify_call[2]["json"]["code"]) == 6
    token_call = session.calls[-1]
    assert token_call[2]["data"]["code_verifier"]
    assert all(urlparse(c[1]).hostname != "localhost" for c in session.calls)
    assert session.steps == []


@pytest.mark.asyncio
async def test_web_access_token_is_success_when_oauth_needs_challenge():
    session = ScriptedSession(
        web_steps()
        + [
            (
                "GET",
                "/oauth/authorize",
                Response(status=403, text="cf-chl challenge-platform"),
            ),
        ]
    )
    result = await ProtocolReloginClient(session).run(EMAIL, "pass", SECRET)
    assert result.access_token == "web-at"
    assert not result.refresh_token
    assert result.token_source == "web"
    assert "RT" in result.warning


@pytest.mark.asyncio
async def test_live_shape_web_totp_success_is_retained_when_codex_requires_phone():
    session = ScriptedSession(
        web_steps(mfa=True)
        + [
            ("GET", "/oauth/authorize", Response(status=302, location="/add-phone")),
            (
                "GET",
                "/add-phone",
                Response(
                    text="<title>Add phone number - OpenAI</title>"
                    '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>'
                ),
            ),
        ]
    )
    stages = []
    result = await ProtocolReloginClient(session, on_stage=stages.append).run(
        EMAIL, "pass", SECRET
    )
    assert result.access_token == result.web_access_token == "web-at"
    assert result.refresh_token == "" and result.token_source == "web"
    assert "手机号" in result.warning
    assert stages.count("totp") == 1
    assert not session.steps


@pytest.mark.asyncio
async def test_missing_access_token_blames_web_blocker_before_oauth_phone():
    """没拿到 AT 时，主因必须是网页路径的失败，而不是 OAuth 的「要手机号」。

    复现线上现象：账号重登既没有 AT，界面却只提示「需要手机号验证」——因为旧
    实现 `raise oauth_error or web_error` 让 OAuth 的错误永远压过网页路径。
    """
    password = "do-not-repeat-this-password"
    session = ScriptedSession(
        [
            # 网页路径在初始化就被 Cloudflare 拦掉 → 这一步根本没出 AT。
            ("GET", "/api/auth/csrf", Response(status=403)),
            # OAuth 路径单独走到补手机号页 → 设计内停止，但它不是 AT 缺失的原因。
            ("GET", "/oauth/authorize", Response(status=302, location="/add-phone")),
            (
                "GET",
                "/add-phone",
                Response(
                    text="<title>Add phone number - OpenAI</title>"
                    f"<p>{password}</p>"
                ),
            ),
        ]
    )
    with pytest.raises(ReloginError) as raised:
        await ProtocolReloginClient(session).run(EMAIL, password)
    error = raised.value
    assert error.code == "challenge_required"
    # 同时把 OAuth 侧的阻塞点并列出来，避免用户以为只有手机号一个问题。
    assert "另一路径" in error.message and "手机号" in error.message
    # 文案仍只来自 ERRORS 白名单：不泄漏上游原文、页面标题或密码。
    assert password not in error.message
    assert "Add phone number" not in error.message


@pytest.mark.asyncio
async def test_web_at_survives_phone_block_when_session_is_authed():
    """补手机号出现在网页路径中途时，仍要保住本可拿到的网页 AT。

    add-phone 属授权流程的软阻塞：邮箱+密码已登录成功，NextAuth 会话可能已经
    认证。旧实现在网页路径遇到 add-phone 当场放弃，从不读 /api/auth/session，
    于是把 AT 白白丢掉并误报成"必须要手机号"。
    """
    session = ScriptedSession(
        [
            ("GET", "/api/auth/csrf", Response({"csrfToken": "csrf"})),
            (
                "POST",
                "/api/auth/signin/openai",
                Response({"url": "https://auth.openai.com/log-in"}),
            ),
            ("GET", "/log-in", Response(text="login")),
            (
                "POST",
                "/api/accounts/authorize/continue",
                Response({"page": {"type": "password_login"}}),
            ),
            (
                "POST",
                "/api/accounts/password/verify",
                Response({"continue_url": "https://auth.openai.com/add-phone"}),
            ),
            ("GET", "/add-phone", Response(text="<title>Add phone number</title>")),
            # 会话已认证 → AT 与手机号无关。
            (
                "GET",
                "/api/auth/session",
                Response({"user": {"email": EMAIL}, "accessToken": "web-at"}),
            ),
            # OAuth 侧仍要求补手机号 → 只影响 RT。
            ("GET", "/oauth/authorize", Response(status=302, location="/add-phone")),
            ("GET", "/add-phone", Response(text="<title>Add phone number</title>")),
        ]
    )
    result = await ProtocolReloginClient(session).run(EMAIL, "pass")
    assert result.access_token == result.web_access_token == "web-at"
    assert result.token_source == "web" and not result.refresh_token
    assert "手机号" in result.warning
    assert not session.steps


@pytest.mark.asyncio
async def test_phone_block_without_authed_session_still_fails_as_phone():
    """会话没建起来时不许假成功：探测后仍按真实阻塞点失败。"""
    session = ScriptedSession(
        [
            ("GET", "/api/auth/csrf", Response({"csrfToken": "csrf"})),
            (
                "POST",
                "/api/auth/signin/openai",
                Response({"url": "https://auth.openai.com/log-in"}),
            ),
            ("GET", "/log-in", Response(text="login")),
            (
                "POST",
                "/api/accounts/authorize/continue",
                Response({"page": {"type": "password_login"}}),
            ),
            (
                "POST",
                "/api/accounts/password/verify",
                Response({"continue_url": "https://auth.openai.com/add-phone"}),
            ),
            ("GET", "/add-phone", Response(text="<title>Add phone number</title>")),
            ("GET", "/api/auth/session", Response({"user": None})),
            ("GET", "/oauth/authorize", Response(status=302, location="/add-phone")),
            ("GET", "/add-phone", Response(text="<title>Add phone number</title>")),
        ]
    )
    with pytest.raises(ReloginError) as raised:
        await ProtocolReloginClient(session).run(EMAIL, "do-not-echo")
    assert raised.value.code == "phone_required"
    assert raised.value.context == ""  # 两路同因，不重复堆同一条文案
    assert "Add phone number" not in raised.value.message
    assert "do-not-echo" not in raised.value.message
    assert not session.steps


@pytest.mark.asyncio
async def test_authed_session_without_token_is_not_a_fake_success():
    """会话已认证但没有可用 AT：报 token_missing，不因软阻塞而假成功。"""
    session = ScriptedSession(
        [
            ("GET", "/api/auth/csrf", Response({"csrfToken": "csrf"})),
            (
                "POST",
                "/api/auth/signin/openai",
                Response({"url": "https://auth.openai.com/log-in"}),
            ),
            ("GET", "/log-in", Response(text="login")),
            (
                "POST",
                "/api/accounts/authorize/continue",
                Response({"page": {"type": "password_login"}}),
            ),
            (
                "POST",
                "/api/accounts/password/verify",
                Response({"continue_url": "https://auth.openai.com/add-phone"}),
            ),
            ("GET", "/add-phone", Response(text="<title>Add phone number</title>")),
            ("GET", "/api/auth/session", Response({"user": {"email": EMAIL}})),
            ("GET", "/oauth/authorize", Response(status=302, location="/add-phone")),
            ("GET", "/add-phone", Response(text="<title>Add phone number</title>")),
        ]
    )
    with pytest.raises(ReloginError) as raised:
        await ProtocolReloginClient(session).run(EMAIL, "pass")
    assert raised.value.code == "token_missing"
    assert not session.steps


@pytest.mark.asyncio
async def test_web_challenge_is_hard_stop_without_session_probe():
    """人机验证是硬阻塞：不多花一次会话请求，也不把它说成手机号问题。"""
    session = ScriptedSession(
        web_steps()[:4]
        + [
            (
                "POST",
                "/api/accounts/password/verify",
                Response(
                    {"page": {"type": "captcha"}},
                    headers={"cf-mitigated": "challenge"},
                ),
            ),
            ("GET", "/oauth/authorize", Response(status=302, location="/add-phone")),
            ("GET", "/add-phone", Response(text="<title>Add phone number</title>")),
        ]
    )
    with pytest.raises(ReloginError) as raised:
        await ProtocolReloginClient(session).run(EMAIL, "pass")
    error = raised.value
    assert error.code == "challenge_required"
    assert error.context  # 手机号作为次要原因并列显示，不当标题
    assert not [path for _m, path, _k in session.calls if path.endswith("/session")]


@pytest.mark.asyncio
async def test_oauth_can_succeed_when_web_session_unavailable():
    session = ScriptedSession(
        [
            ("GET", "/api/auth/csrf", Response(status=403)),
            ("GET", "/oauth/authorize", callback),
            (
                "POST",
                "/oauth/token",
                Response({"access_token": "oauth-at", "expires_in": 3600}),
            ),
        ]
    )
    result = await ProtocolReloginClient(session).run(EMAIL, "pass")
    assert result.access_token == "oauth-at"
    assert result.token_source == "codex"
    assert not result.web_access_token


@pytest.mark.asyncio
async def test_pkce_state_mismatch_is_not_exchanged():
    session = ScriptedSession(
        [
            ("GET", "/api/auth/csrf", Response(status=403)),
            (
                "GET",
                "/oauth/authorize",
                Response(
                    status=302,
                    location="http://localhost:1455/auth/callback?code=x&state=wrong",
                ),
            ),
        ]
    )
    with pytest.raises(ReloginError) as error:
        await ProtocolReloginClient(session).run(EMAIL, "pass")
    assert error.value.code == "state_mismatch"
    assert len(session.calls) == 2


@pytest.mark.asyncio
async def test_redirect_to_untrusted_host_never_receives_credentials():
    session = ScriptedSession(
        [
            ("GET", "/api/auth/csrf", Response(status=403)),
            (
                "GET",
                "/oauth/authorize",
                Response(status=302, location="https://evil.example/log-in/password"),
            ),
        ]
    )
    with pytest.raises(ReloginError) as error:
        await ProtocolReloginClient(session).run(EMAIL, "secret-pass")
    assert error.value.code == "unsafe_redirect"
    assert not session.steps


@pytest.mark.asyncio
async def test_web_identity_mismatch_never_returns_another_accounts_token():
    steps = web_steps()
    steps[-1] = (
        "GET",
        "/api/auth/session",
        Response({"user": {"email": "other@example.com"}, "accessToken": "other-at"}),
    )
    with pytest.raises(ReloginError) as error:
        await ProtocolReloginClient(ScriptedSession(steps)).run(EMAIL, "pass")
    assert error.value.code == "identity_mismatch"


@pytest.mark.asyncio
async def test_expired_web_token_is_not_success():
    payload = (
        base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) - 60}).encode())
        .decode()
        .rstrip("=")
    )
    session = ScriptedSession(
        web_steps(token=f"header.{payload}.sig")
        + [
            ("GET", "/oauth/authorize", Response(status=403)),
        ]
    )
    with pytest.raises(ReloginError):
        await ProtocolReloginClient(session).run(EMAIL, "pass")


def test_credentials_do_not_appear_in_result_repr():
    result = ReloginResult(
        email=EMAIL,
        access_token="private-at",
        refresh_token="private-rt",
        session_token="private-cookie",
    )
    assert "private-" not in repr(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,code,expected",
    [
        (401, "invalid_password", "invalid_credentials"),
        (403, "account_deactivated", "account_deactivated"),
        (429, "rate_limit", "rate_limited"),
    ],
)
async def test_definitive_login_failure_is_not_retried_in_oauth(status, code, expected):
    steps = web_steps()[:4] + [
        (
            "POST",
            "/api/accounts/password/verify",
            Response({"error": {"code": code}}, status=status),
        )
    ]
    session = ScriptedSession(steps)
    client = ProtocolReloginClient(session)
    with pytest.raises(ReloginError) as error:
        await client.run(EMAIL, "do-not-repeat-this-password")
    assert error.value.code == expected
    assert not session.steps
    assert client.password == client.totp_secret == ""


@pytest.mark.asyncio
async def test_email_otp_is_reported_without_requesting_a_mailbox():
    steps = web_steps()[:4] + [
        (
            "POST",
            "/api/accounts/password/verify",
            Response({"page": {"type": "email_otp"}}),
        ),
        (
            "GET",
            "/oauth/authorize",
            Response(status=302, location="https://auth.openai.com/email-otp"),
        ),
        ("GET", "/email-otp", Response(text="email verification")),
    ]
    with pytest.raises(ReloginError) as error:
        await ProtocolReloginClient(ScriptedSession(steps)).run(EMAIL, "pass")
    assert error.value.code == "email_otp_required"


@pytest.mark.asyncio
@pytest.mark.parametrize("id_token", [None, {}, 123])
async def test_optional_malformed_id_token_does_not_discard_valid_access_token(
    id_token,
):
    session = ScriptedSession(
        [
            ("GET", "/api/auth/csrf", Response(status=403)),
            ("GET", "/oauth/authorize", callback),
            (
                "POST",
                "/oauth/token",
                Response({"access_token": "oauth-at", "id_token": id_token}),
            ),
        ]
    )
    result = await ProtocolReloginClient(session).run(EMAIL, "pass")
    assert result.access_token == "oauth-at"
    assert result.id_token == ""


@pytest.mark.asyncio
async def test_codex_consent_page_is_solved_by_solver_instead_of_giving_up():
    """Codex 同意页必须走求解器，而不是当成"需要人工同意"直接放弃。

    这是 2026-11-13 上报的「只拿 AT 不拿 RT」缺陷的回归测试：修复前
    `_navigate` 在 consent 页抛 consent_required，OAuth 段整体失败，
    结果只剩网页 AT（credential_completeness=at_only）。
    """
    solved = []

    async def solver(url, state):
        solved.append((url, state))
        return "codex-code"

    session = ScriptedSession(
        web_steps(mfa=True)
        + [
            (
                "GET",
                "/oauth/authorize",
                Response(
                    status=302,
                    location="https://auth.openai.com/sign-in-with-chatgpt/codex/consent",
                ),
            ),
            (
                "POST",
                "/oauth/token",
                Response(
                    {
                        "access_token": "oauth-at",
                        "refresh_token": "oauth-rt",
                        "id_token": "id-tok",
                        "expires_in": 3600,
                    }
                ),
            ),
        ]
    )
    result = await ProtocolReloginClient(session, consent_solver=solver).run(
        EMAIL, "pass", SECRET
    )
    assert len(solved) == 1
    assert solved[0][0].endswith("/sign-in-with-chatgpt/codex/consent")
    verify_call = session.calls[-1]
    assert verify_call[1].endswith("/oauth/token")
    assert verify_call[2]["data"]["code"] == "codex-code"
    assert result.refresh_token == "oauth-rt"
    assert result.token_source == "codex"
    assert result.credential_completeness == "complete"


@pytest.mark.asyncio
async def test_codex_consent_solver_failure_keeps_web_at_as_partial():
    """求解器失败时仍然保留网页 AT，并标记凭据不完整（不静默成功）。"""

    async def solver(url, state):
        raise ReloginError("timeout")

    session = ScriptedSession(
        web_steps(mfa=True)
        + [
            (
                "GET",
                "/oauth/authorize",
                Response(
                    status=302,
                    location="https://auth.openai.com/sign-in-with-chatgpt/codex/consent",
                ),
            ),
        ]
    )
    result = await ProtocolReloginClient(session, consent_solver=solver).run(
        EMAIL, "pass", SECRET
    )
    assert result.refresh_token == ""
    assert result.access_token == "web-at"
    assert result.token_source == "web"
    assert result.credential_completeness == "at_only"
    assert "未获取 RT" in result.warning


@pytest.mark.asyncio
async def test_codex_consent_without_oauth_state_is_not_pursued():
    """网页登录路径上没有 oauth_state，同意页仍按 consent_required 处理（不误触发浏览器）。"""
    called = []

    async def solver(url, state):
        called.append(state)
        return "unused"

    session = ScriptedSession(
        web_steps(mfa=True)
        + [
            (
                "GET",
                "/log-in",
                Response(
                    {"page": {"type": "consent"}},
                ),
            ),
            ("GET", "/api/auth/session", Response({"user": {"email": EMAIL}, "accessToken": "web-at"})),
        ]
    )
    result = await ProtocolReloginClient(session, consent_solver=solver).run(
        EMAIL, "pass", SECRET
    )
    assert called == []
    assert result.access_token == "web-at"


def test_playwright_cookies_are_host_only_url_entries():
    """__Host- 前缀 cookie 必须转成 host-only 的 url 形式，否则浏览器拒收。"""
    import http.cookiejar

    jar = http.cookiejar.CookieJar()
    for name, domain, path in (
        ("__Host-next-auth.csrf-token", "auth.openai.com", "/"),
        ("oai-did", ".openai.com", "/"),
    ):
        jar.set_cookie(
            http.cookiejar.Cookie(
                version=0,
                name=name,
                value="v",
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=True,
                domain_initial_dot=domain.startswith("."),
                path=path,
                path_specified=True,
                secure=True,
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={},
                rfc2109=False,
            )
        )

    class JarSession:
        cookies = type("C", (), {"jar": jar})()

    client = ProtocolReloginClient(JarSession())
    cookies = client._playwright_cookies()
    assert len(cookies) == 2
    for entry in cookies:
        assert "url" in entry and "domain" not in entry
        assert entry["url"].startswith("https://")
        assert entry["url"].endswith("/")
    assert any("auth.openai.com" in c["url"] for c in cookies)
    assert any("openai.com" in c["url"] and "auth." not in c["url"] for c in cookies)


# ============================================================
# email-verification 默认步骤 → "Continue with password" 出口
# 2026-11 上游把邮箱验证码做成网页登录的默认步骤（密码后置），页面保留
# "Continue with password" 链接改走「密码 → 2FA」。协议在 _navigate 遇到
# /email-verification 时必须跟随该出口而不是硬失败 email_otp_required。
# ============================================================

@pytest.mark.asyncio
async def test_email_verification_landing_falls_back_to_password_path():
    """authorize 落到 /email-verification：跟随 Continue with password 继续密码+TOTP。"""
    session = ScriptedSession(
        [
            ("GET", "/api/auth/csrf", Response({"csrfToken": "csrf"})),
            (
                "POST",
                "/api/auth/signin/openai",
                Response({"url": "https://auth.openai.com/oauth/authorize"}),
            ),
            # authorize 重定向到上游新增的 email-verification 页
            (
                "GET",
                "/oauth/authorize",
                Response(status=302, location="/email-verification?auth_page=tok-1"),
            ),
            # 等价于点击 "Continue with password"：GET /log-in/password（保留会话参数）
            ("GET", "/log-in/password", Response(text="password page")),
            (
                "POST",
                "/api/accounts/password/verify",
                Response(
                    {
                        "page": {"type": "mfa_challenge"},
                        "oai-client-auth-session": {
                            "mfa_factors": [{"id": "factor-1", "factor_type": "totp"}]
                        },
                    }
                ),
            ),
            (
                "POST",
                "/api/accounts/mfa/issue_challenge",
                Response({"oai-client-auth-session": {}}),
            ),
            (
                "POST",
                "/api/accounts/mfa/verify",
                Response(
                    {
                        "continue_url": "https://chatgpt.com/api/auth/callback/openai?code=web-code"
                    }
                ),
            ),
            (
                "GET",
                "/api/auth/callback/openai",
                Response(status=302, location="https://chatgpt.com/"),
            ),
            (
                "GET",
                "/api/auth/session",
                Response({"user": {"email": EMAIL}, "accessToken": "web-at"}),
            ),
            # OAuth 段在同一会话上直接拿到 code
            ("GET", "/oauth/authorize", callback),
            (
                "POST",
                "/oauth/token",
                Response(
                    {
                        "access_token": "oauth-at",
                        "refresh_token": "oauth-rt",
                        "id_token": "id",
                        "expires_in": 3600,
                    }
                ),
            ),
        ]
    )
    stages = []
    result = await ProtocolReloginClient(session, on_stage=stages.append).run(
        EMAIL, "pass", SECRET
    )
    assert result.web_access_token == "web-at"
    assert result.refresh_token == "oauth-rt"
    assert result.token_source == "codex"
    assert "password_fallback" in stages
    # 跟随出口时保留了 authorize 会话的 auth_page 参数
    fallback_call = next(c for c in session.calls if urlparse(c[1]).path == "/log-in/password")
    assert "auth_page=tok-1" in fallback_call[1]
    assert session.steps == []


@pytest.mark.asyncio
async def test_email_verification_without_auth_page_fails_fast():
    """OAuth 授权上下文（无 auth_page）的 email-verification：没有密码出口，快速失败。

    实测（2026-11-21，浏览器渲染确认）：Codex 授权 step-up 的 email-verification
    页面只有 Continue/Resend/Cancel，POST password/verify 被上游拒 409 invalid_state。
    协议不得再做无效的密码尝试（省请求、错误码如实报 email_otp_required）。
    """
    session = ScriptedSession(
        [
            ("GET", "/api/auth/csrf", Response({"csrfToken": "csrf"})),
            (
                "POST",
                "/api/auth/signin/openai",
                Response({"url": "https://auth.openai.com/log-in"}),
            ),
            # 网页路径：authorize 落 email-verification（无 auth_page）→ 立即失败
            ("GET", "/log-in", Response(status=302, location="/email-verification")),
            # OAuth 路径：authorize → email-otp/send → email-verification（无 auth_page）
            (
                "GET",
                "/oauth/authorize",
                Response(status=302, location="/api/accounts/email-otp/send"),
            ),
            (
                "GET",
                "/api/accounts/email-otp/send",
                Response(status=302, location="/email-verification"),
            ),
        ]
    )
    with pytest.raises(ReloginError) as error:
        await ProtocolReloginClient(session).run(EMAIL, "pass", SECRET)
    assert error.value.code == "email_otp_required"
    # 不做无效的密码尝试：全程没有 /log-in/password 和 password/verify 调用
    assert not any(urlparse(c[1]).path == "/log-in/password" for c in session.calls)
    assert not any(
        urlparse(c[1]).path == "/api/accounts/password/verify" for c in session.calls
    )
    assert session.steps == []


@pytest.mark.asyncio
async def test_email_verification_followed_only_once_fails_closed():
    """网页上下文（带 auth_page）跟随出口后再次落到 email-verification：密码路径被否决，硬失败。"""
    session = ScriptedSession(
        [
            ("GET", "/api/auth/csrf", Response({"csrfToken": "csrf"})),
            (
                "POST",
                "/api/auth/signin/openai",
                Response({"url": "https://auth.openai.com/log-in"}),
            ),
            (
                "GET",
                "/log-in",
                Response(status=302, location="/email-verification?auth_page=tok"),
            ),
            (
                "GET",
                "/log-in/password",
                Response(status=302, location="/email-verification?auth_page=tok"),
            ),
            # 第二次进入（同上下文已跟随过一次）→ 硬失败
            # OAuth 路径（无 auth_page）直接快速失败
            (
                "GET",
                "/oauth/authorize",
                Response(status=302, location="/email-verification"),
            ),
        ]
    )
    with pytest.raises(ReloginError) as error:
        await ProtocolReloginClient(session).run(EMAIL, "pass", SECRET)
    assert error.value.code == "email_otp_required"
