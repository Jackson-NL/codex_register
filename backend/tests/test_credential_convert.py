"""credential_convert 的单元测试。

断言依据：2026-11-06 从 session.ameng2027.xyz 实测抓到的 12 种格式权威输出
（`.runtime/_convert_golden.json`）；结构已在真实账号上 12/12 对齐。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.services.credential_convert import (
    MISSING_REFRESH_PLACEHOLDER,
    OUTPUT_FORMATS,
    CredentialAccount,
    ConvertError,
    account_from_row,
    convert_many,
    convert_one,
)

NOW = datetime(2026, 11, 6, 10, 0, 0, tzinfo=timezone.utc)


def make_account(**overrides) -> CredentialAccount:
    base = dict(
        email="user@icloud.com",
        name="user",
        access_token="AT-VALUE",
        refresh_token="",
        id_token="",
        client_id="app_test_client_id",
        account_id="acct-1",
        chatgpt_account_id="acct-1",
        user_id="user-1",
        plan_type="plus",
        provider="openai",
        account_type="oauth",
        expires_at="2026-11-16T10:28:30.000Z",
        access_token_expires_at="2026-11-16T10:28:30.000Z",
        source_format="local-db",
    )
    base.update(overrides)
    return CredentialAccount(**base)


def test_all_twelve_formats_supported():
    """12 种格式必须全部能转换，不抛异常。"""
    assert len(OUTPUT_FORMATS) == 12
    account = make_account()
    for fmt in OUTPUT_FORMATS:
        result = convert_one(account, fmt, NOW)
        assert isinstance(result, dict), f"{fmt} 未返回 dict"


def test_unknown_format_raises():
    with pytest.raises(ConvertError):
        convert_one(make_account(), "not-a-format", NOW)


def test_sub2api_wraps_with_exported_at_and_proxies():
    """目标站 sub2api 输出固定包裹 {exported_at, proxies, accounts}。"""
    doc = convert_many([make_account()], "sub2api", NOW)
    assert set(doc) == {"exported_at", "proxies", "accounts"}
    assert doc["proxies"] == []
    assert len(doc["accounts"]) == 1
    assert doc["accounts"][0]["platform"] == "openai"
    assert doc["accounts"][0]["type"] == "oauth"


def test_portable_wraps_with_format_and_version():
    doc = convert_many([make_account()], "portable", NOW)
    assert doc["format"] == "session-studio-credentials"
    assert doc["version"] == 1
    assert len(doc["accounts"]) == 1


def test_single_account_returns_bare_object_others_array():
    """非包裹格式：单条返回裸对象，多条返回数组。"""
    one = convert_many([make_account()], "codex", NOW)
    assert isinstance(one, dict)
    two = convert_many([make_account(), make_account(email="b@icloud.com")], "codex", NOW)
    assert isinstance(two, list) and len(two) == 2


def test_claude_formats_fall_back_to_sub2api_for_openai():
    """claude-* 对 openai 账号会回退成 sub2api 结构（目标站实测行为）。"""
    account = make_account(provider="openai")
    for fmt in ("claude-code", "claude-session", "anthropic-api"):
        result = convert_one(account, fmt, NOW)
        assert "platform" in result and result["platform"] == "openai", fmt
        assert result["type"] == "oauth", fmt


def test_claude_code_shape_for_anthropic_account():
    account = make_account(provider="anthropic", account_type="oauth")
    result = convert_one(account, "claude-code", NOW)
    oauth = result["claudeAiOauth"]
    assert oauth["accessToken"] == "AT-VALUE"
    # expiresAt 是毫秒时间戳，不是 ISO 字符串
    assert isinstance(oauth["expiresAt"], int)
    assert oauth["expiresAt"] > 1_700_000_000_000


def test_claude_session_and_anthropic_api_shapes():
    account = make_account(
        provider="anthropic", session_key="sk-ant-sid01-xxx", api_key="sk-ant-api03-yyy"
    )
    assert convert_one(account, "claude-session", NOW) == {
        "sessionKey": "sk-ant-sid01-xxx"
    }
    assert convert_one(account, "anthropic-api", NOW) == {
        "ANTHROPIC_API_KEY": "sk-ant-api03-yyy"
    }


def test_axonhub_uses_placeholder_when_no_refresh_token():
    """没有 RT 时 axonhub 必须填占位符并打标记。"""
    result = convert_one(make_account(), "axonhub", NOW)
    assert result["tokens"]["refresh_token"] == MISSING_REFRESH_PLACEHOLDER
    assert result["axonhub_refresh_token_placeholder"] is True


def test_axonhub_omits_placeholder_flag_when_has_refresh_token():
    result = convert_one(make_account(refresh_token="RT-VALUE"), "axonhub", NOW)
    assert result["tokens"]["refresh_token"] == "RT-VALUE"
    assert "axonhub_refresh_token_placeholder" not in result


def test_codex_keeps_null_openai_api_key():
    result = convert_one(make_account(), "codex", NOW)
    assert result["auth_mode"] == "chatgpt"
    # 目标站固定输出 OPENAI_API_KEY: null
    assert "OPENAI_API_KEY" in result and result["OPENAI_API_KEY"] is None
    assert result["tokens"]["access_token"] == "AT-VALUE"


def test_cpa_preserves_empty_refresh_and_id_token():
    """cpa 用 preserve_empty：refresh_token/id_token 为空也要保留。"""
    result = convert_one(make_account(), "cpa", NOW)
    assert result["refresh_token"] == ""
    assert result["id_token"] == ""
    assert result["type"] == "codex"
    assert result["chatgpt_account_id"] == "acct-1"


def test_cockpit_keeps_id_token_but_drops_empty_note():
    result = convert_one(make_account(note=""), "cockpit", NOW)
    assert result["id_token"] == ""
    assert result["refresh_token"] == ""
    assert "account_note" not in result


def test_9router_always_emits_is_active():
    result = convert_one(make_account(), "9router", NOW)
    assert "isActive" in result
    assert result["provider"] == "codex"
    assert result["authType"] == "oauth"
    assert result["providerSpecificData"]["chatgptPlanType"] == "plus"


def test_codexmanager_has_tokens_and_meta():
    result = convert_one(make_account(), "codexmanager", NOW)
    assert set(result) == {"tokens", "meta"}
    assert result["tokens"]["access_token"] == "AT-VALUE"
    assert result["meta"]["label"] == "user"


def test_session_nests_user_and_account():
    result = convert_one(make_account(), "session", NOW)
    assert result["user"] == {"id": "user-1", "email": "user@icloud.com"}
    assert result["account"]["id"] == "acct-1"
    assert result["account"]["planType"] == "plus"


def test_with_refresh_token_still_outputs_expiry():
    """有 RT 也照常输出过期时间。

    这是与目标站的**有意偏离**：目标站在有 RT 时省略 expires_at/expires_in，
    但 sub2api 正是靠该字段判断凭据是否过期、要不要立即刷新；
    省略会让它以为凭据永不过期，账号已死也不自知。
    """
    account = make_account(refresh_token="RT-VALUE")
    result = convert_one(account, "sub2api", NOW)
    creds = result["credentials"]
    assert creds["expires_at"] == "2026-11-16T10:28:30.000Z"
    assert "expires_in" in creds


def test_without_refresh_token_derives_expiry():
    """无 RT 时才写入 expires_at 与 expires_in（秒）。"""
    result = convert_one(make_account(), "sub2api", NOW)
    creds = result["credentials"]
    assert creds["expires_at"] == "2026-11-16T10:28:30.000Z"
    # 2026-11-06 10:00 → 2026-11-16 10:28:30 约 864510 秒
    assert 860000 < creds["expires_in"] < 870000


def test_account_from_row_maps_fields():
    account = account_from_row(
        {
            "email": "x@icloud.com",
            "access_token": "A",
            "refresh_token": "R",
            "account_id": "acc",
            "plan_type": "pro",
        }
    )
    assert account.email == "x@icloud.com"
    assert account.name == "x"
    assert account.access_token == "A"
    assert account.account_id == "acc"
    assert account.provider == "openai"


def test_convert_many_empty_returns_none():
    assert convert_many([], "sub2api", NOW) is None
