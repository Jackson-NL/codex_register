"""凭据格式转换：把本地账号转换成 12 种下游可直接导入的格式。

实现依据（2026-11-06 逆向 session.ameng2027.xyz 的「格式转换」，纯前端逻辑，
无服务端接口），并通过真实浏览器取得 12/12 种格式的权威输出作为基准
（基线见 `.runtime/_convert_golden.json`）。

设计要点（都与目标站保持一致）：
  1. 输出用「等价于 JSON.stringify」的结构，字段顺序不影响语义；
  2. 空字符串默认被丢弃（`_prune`），只有明确需要保留的格式才 preserve_empty；
  3. `__missing_refresh_token__` 占位符：axonhub 用它表达「没有 RT」；
  4. 有 RT 时不做 expires_at/expires_in 推算（交给下游自己刷新）；
  5. sub2api 输出是 {exported_at, proxies, accounts} 包裹结构；
     portable 输出是 {format, version, exported_at, accounts}；
     单条时返回裸对象，多条返回数组。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

MISSING_REFRESH_PLACEHOLDER = "__missing_refresh_token__"

# 目标站的 12 种输出格式（顺序与站点下拉一致）
OUTPUT_FORMATS: tuple[str, ...] = (
    "sub2api",
    "claude-code",
    "claude-session",
    "anthropic-api",
    "cpa",
    "cockpit",
    "9router",
    "codex",
    "axonhub",
    "codexmanager",
    "session",
    "portable",
)

FORMAT_LABELS: dict[str, str] = {
    "sub2api": "sub2api",
    "claude-code": "Claude Code",
    "claude-session": "Claude Session",
    "anthropic-api": "Anthropic API",
    "cpa": "CPA",
    "cockpit": "Cockpit",
    "9router": "9router",
    "codex": "Codex",
    "axonhub": "AxonHub",
    "codexmanager": "Codex-Manager",
    "session": "Session",
    "portable": "通用凭据",
}

# 这几种只对 anthropic 账号有意义；遇到 openai 账号时目标站会原样回退成 sub2api
ANTHROPIC_ONLY_FORMATS = frozenset({"claude-code", "claude-session", "anthropic-api"})


class ConvertError(ValueError):
    """未知输出格式或输入非法。"""


@dataclass(slots=True)
class CredentialAccount:
    """归一化后的内部账号结构（对齐目标站的内部 account 模型）。"""

    email: str = ""
    name: str = ""
    access_token: str = ""
    refresh_token: str = ""
    id_token: str = ""
    session_token: str = ""
    api_key: str = ""
    session_key: str = ""
    client_id: str = ""
    account_id: str = ""
    chatgpt_account_id: str = ""
    user_id: str = ""
    workspace_id: str = ""
    organization_id: str = ""
    plan_type: str = ""
    provider: str = "openai"           # openai / anthropic
    account_type: str = "oauth"        # oauth / apikey / session-key / setup-token
    expires_at: str = ""               # ISO8601
    access_token_expires_at: str = ""
    account_expires_at: str = ""
    note: str = ""
    disabled: bool = False
    source_format: str = ""
    extra: dict[str, Any] | None = None
    raw: dict[str, Any] | None = None


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #


def _iso(dt: datetime) -> str:
    """目标站的时间格式：带毫秒的 ISO8601（UTC，Z 结尾）。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


def _prune(value: Any, *, preserve_empty: bool = False) -> Any:
    """丢掉 None 与空字符串（可关），保持目标站 `te()` 的行为。"""
    if isinstance(value, list):
        out = [_prune(v, preserve_empty=preserve_empty) for v in value]
        return [v for v in out if v is not None]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            cleaned = _prune(v, preserve_empty=preserve_empty)
            if cleaned is None:
                continue
            out[k] = cleaned
        return out or None
    if value is None:
        return None
    if not preserve_empty and value == "":
        return None
    return value


def _seconds_until(iso_text: str, now: datetime) -> int | None:
    """目标站 `ei()`：返回距离过期的秒数，已过期则 0。"""
    if not iso_text:
        return None
    try:
        target = datetime.fromisoformat(iso_text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return max(0, int((target - now).total_seconds()))


def _first(*values: Any) -> Any:
    for v in values:
        if v is None:
            continue
        if isinstance(v, str) and not v.strip():
            continue
        return v
    return None


def _has_rt(account: CredentialAccount) -> bool:
    return bool(account.refresh_token) and (
        account.refresh_token != MISSING_REFRESH_PLACEHOLDER
    )


# --------------------------------------------------------------------------- #
# 单条转换（对齐目标站 Vs()）
# --------------------------------------------------------------------------- #


def _to_sub2api(account: CredentialAccount, now: datetime) -> dict[str, Any]:
    # ⚠ 与目标站的一处**有意偏离**（不是 bug）：
    # 目标站在「有 RT」时会省略 expires_at/expires_in，认为交给下游刷新即可。
    # 但 sub2api 侧是用该字段判断凭据是否已过期、要不要立即触发刷新的；
    # 省略后它会认为「永不过期」，账号已死也不会自知。本地旧实现一直是无条件输出，
    # 且 accounts.py 的 health_of 也依赖这个时间。因此这里**始终输出**过期信息。
    expires_at = account.expires_at or None
    access_at = account.access_token_expires_at or None
    expires_in = _seconds_until(account.access_token_expires_at, now)

    if account.provider == "anthropic":
        is_apikey = account.account_type == "apikey"
        creds: dict[str, Any] = (
            {"api_key": account.api_key}
            if is_apikey
            else {
                "access_token": account.access_token,
                "refresh_token": account.refresh_token,
                "client_id": account.client_id,
                "token_type": account.token_type
                if hasattr(account, "token_type")
                else "Bearer",
                "expires_at": account.access_token_expires_at,
                "expires_in": expires_in,
                "org_uuid": account.organization_id,
                "account_uuid": account.account_id,
                "email_address": account.email,
            }
        )
        payload = {
            "name": _first(account.name, account.email, account.account_id, "Claude Account"),
            "notes": account.note,
            "platform": "anthropic",
            "type": account.account_type,
            "expires_at": account.account_expires_at or account.access_token_expires_at,
            "credentials": creds,
            "extra": {
                "org_uuid": account.organization_id,
                "account_uuid": account.account_id,
                "email_address": account.email,
                "source": account.source_format,
                "last_refresh": _iso(now),
            },
            "concurrency": 10,
            "priority": 1,
        }
        return _prune(payload) or {}

    if account.account_type == "apikey":
        payload = {
            "name": _first(account.name, account.email, "OpenAI API Key"),
            "platform": "openai",
            "type": "apikey",
            "credentials": {"api_key": account.api_key},
            "extra": {"source": account.source_format},
            "concurrency": 10,
            "priority": 1,
        }
        return _prune(payload) or {}

    payload = {
        "name": _first(account.name, account.email, account.account_id, "OpenAI Account"),
        "notes": account.note,
        "platform": "openai",
        "type": "oauth",
        "expires_at": expires_at,
        "auto_pause_on_expired": True if access_at else None,
        "credentials": {
            "access_token": account.access_token,
            "auth_mode": "oauth",
            "chatgpt_account_id": account.account_id,
            "chatgpt_user_id": account.user_id,
            "email": account.email,
            "expires_at": expires_at,
            "expires_in": expires_in,
            "id_token": account.id_token,
            "refresh_token": account.refresh_token,
            "client_id": account.client_id,
            "plan_type": account.plan_type,
        },
        "extra": {
            "email": account.email,
            "name": account.name,
            "source": account.source_format,
            "last_refresh": _iso(now),
        },
        "concurrency": 10,
        "priority": 1,
    }
    return _prune(payload) or {}


def _to_portable(account: CredentialAccount, now: datetime) -> dict[str, Any]:
    payload = {
        "format": "session-studio-credentials",
        "provider": account.provider,
        "type": account.account_type,
        "name": account.name,
        "email": account.email,
        "account_id": account.account_id,
        "organization_id": account.organization_id,
        "account_expires_at": account.account_expires_at,
        "credentials": {
            "access_token": account.access_token,
            "refresh_token": account.refresh_token,
            "client_id": account.client_id,
            "id_token": account.id_token,
            "api_key": account.api_key,
            "session_key": account.session_key,
            "session_token": account.session_token,
            "expires_at": account.access_token_expires_at,
        },
        "source": {
            "format": account.source_format,
        },
    }
    return _prune(payload) or {}


def _to_cpa(account: CredentialAccount, now: datetime) -> dict[str, Any]:
    has_rt = _has_rt(account)
    payload = {
        "type": "codex",
        "account_id": account.account_id,
        "chatgpt_account_id": account.account_id,
        "email": account.email,
        "name": account.name,
        "plan_type": account.plan_type,
        "chatgpt_plan_type": account.plan_type,
        "id_token": account.id_token,
        # 没有 id_token 时目标站会合成一个并打标记
        "id_token_synthetic": True if not account.id_token else None,
        "access_token": account.access_token,
        "refresh_token": account.refresh_token,   # 保留空串
        "client_id": account.client_id,
        "session_token": account.session_token,
        "last_refresh": _iso(now),
        "expired": None if has_rt else (account.expires_at or None),
        "disabled": account.disabled or None,
    }
    # 目标站 cpa 分支只用 preserve_empty 保住 refresh_token/id_token 两个空串，
    # session_token 与 account_note 为空时**不输出**。用两次 prune 精确复现：
    #   先普通 prune（丢掉所有空串），再把需要保留的空串补回去。
    pruned = _prune(payload)
    pruned = pruned if isinstance(pruned, dict) else {}
    if "refresh_token" not in pruned and account.refresh_token == "":
        pruned["refresh_token"] = ""
    if account.id_token == "":
        pruned.setdefault("id_token", "")
    return pruned


def _to_cockpit(account: CredentialAccount, now: datetime) -> dict[str, Any]:
    has_rt = _has_rt(account)
    payload = {
        "type": "codex",
        "id_token": account.id_token,
        "access_token": account.access_token,
        "refresh_token": account.refresh_token,
        "client_id": account.client_id,
        "account_id": account.account_id,
        "last_refresh": _iso(now),
        "email": account.email,
        "expired": None if has_rt else (account.expires_at or None),
        "account_note": account.note or None,
    }
    # 与 cpa 同理：目标站 cockpit 只用 preserve_empty 保住 refresh_token 与 id_token，
    # account_note 为空时不输出；这里用普通 prune + 补回两个空串精确复现。
    pruned = _prune(payload)
    pruned = pruned if isinstance(pruned, dict) else {}
    if account.refresh_token == "":
        pruned.setdefault("refresh_token", "")
    if account.id_token == "":
        pruned.setdefault("id_token", "")
    return pruned


def _to_9router(account: CredentialAccount, now: datetime) -> dict[str, Any]:
    has_rt = _has_rt(account)
    payload = {
        "accessToken": account.access_token,
        "refreshToken": account.refresh_token,
        "clientId": account.client_id,
        "expiresAt": None if has_rt else (account.expires_at or None),
        "testStatus": "active",
        "expiresIn": None
        if has_rt
        else _seconds_until(account.access_token_expires_at, now),
        "providerSpecificData": {
            "chatgptAccountId": account.account_id,
            "chatgptPlanType": account.plan_type,
            "chatgptUserId": account.user_id,
        },
        "id": account.account_id,
        "provider": "codex",
        "authType": "oauth",
        "name": account.name,
        "email": account.email,
        "priority": 9,
        # 目标站 9router 分支固定输出 isActive，即使为 false 也保留
        "isActive": True if not account.disabled else False,
        "createdAt": _iso(now),
        "updatedAt": _iso(now),
    }
    return _prune(payload) or {}


def _to_codex(account: CredentialAccount, now: datetime) -> dict[str, Any]:
    tokens = _prune(
        {
            "id_token": account.id_token,
            "access_token": account.access_token,
            "refresh_token": account.refresh_token,
            "account_id": account.account_id,
        },
        preserve_empty=True,
    )
    return {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": tokens or {},
        "last_refresh": _iso(now),
    }


def _to_axonhub(account: CredentialAccount, now: datetime) -> dict[str, Any]:
    has_rt = _has_rt(account)
    payload = {
        "auth_mode": "chatgpt",
        "last_refresh": _iso(now),
        "tokens": {
            "access_token": account.access_token,
            "refresh_token": account.refresh_token or MISSING_REFRESH_PLACEHOLDER,
            "id_token": account.id_token,
        },
        "axonhub_refresh_token_placeholder": True if not has_rt else None,
    }
    return _prune(payload) or {}


def _to_codexmanager(account: CredentialAccount, now: datetime) -> dict[str, Any]:
    tokens = _prune(
        {
            "access_token": account.access_token,
            "refresh_token": account.refresh_token,
            "id_token": account.id_token,
            "account_id": account.account_id,
            "chatgpt_account_id": account.chatgpt_account_id or account.account_id,
        },
        preserve_empty=True,
    )
    meta = _prune(
        {
            "label": _first(account.name, account.email, account.account_id, "OpenAI Account"),
            "workspace_id": account.workspace_id,
            "chatgpt_account_id": account.chatgpt_account_id or account.account_id,
            "note": account.note,
        }
    )
    return {"tokens": tokens or {}, "meta": meta or {}}


def _to_session(account: CredentialAccount, now: datetime) -> dict[str, Any]:
    has_rt = _has_rt(account)
    payload = {
        "user": {"id": account.user_id, "email": account.email},
        "expires": None if has_rt else (account.expires_at or None),
        "account": {
            "id": account.account_id,
            "planType": account.plan_type,
            "workspaceId": account.workspace_id,
        },
        "accessToken": account.access_token,
        "refreshToken": account.refresh_token,
        "clientId": account.client_id,
        "idToken": account.id_token,
        "sessionToken": account.session_token,
    }
    return _prune(payload) or {}


def _to_claude_code(account: CredentialAccount, now: datetime) -> dict[str, Any]:
    expires_ms: int | None = None
    if account.expires_at:
        try:
            expires_ms = int(
                datetime.fromisoformat(
                    account.expires_at.replace("Z", "+00:00")
                ).timestamp()
                * 1000
            )
        except ValueError:
            expires_ms = None
    return {
        "claudeAiOauth": {
            "accessToken": account.access_token,
            "refreshToken": account.refresh_token,
            "clientId": account.client_id,
            "expiresAt": expires_ms,
            "scopes": [],
        }
    }


def convert_one(
    account: CredentialAccount, output_format: str, now: datetime | None = None
) -> dict[str, Any]:
    """把单个账号转成指定格式。"""
    if output_format not in OUTPUT_FORMATS:
        raise ConvertError(f"未知输出格式：{output_format}")
    now = now or datetime.now(timezone.utc)

    # anthropic-only 格式遇到 openai 账号：目标站会回退成 sub2api，这里保持一致
    if output_format in ANTHROPIC_ONLY_FORMATS and account.provider != "anthropic":
        return _to_sub2api(account, now)

    if output_format == "sub2api":
        return _to_sub2api(account, now)
    if output_format == "portable":
        return _to_portable(account, now)
    if output_format == "cpa":
        return _to_cpa(account, now)
    if output_format == "cockpit":
        return _to_cockpit(account, now)
    if output_format == "9router":
        return _to_9router(account, now)
    if output_format == "codex":
        return _to_codex(account, now)
    if output_format == "axonhub":
        return _to_axonhub(account, now)
    if output_format == "codexmanager":
        return _to_codexmanager(account, now)
    if output_format == "session":
        return _to_session(account, now)
    if output_format == "claude-code":
        return _to_claude_code(account, now)
    if output_format == "claude-session":
        return {"sessionKey": account.session_key}
    if output_format == "anthropic-api":
        return {"ANTHROPIC_API_KEY": account.api_key}
    raise ConvertError(f"未知输出格式：{output_format}")


def convert_many(
    accounts: Iterable[CredentialAccount],
    output_format: str,
    now: datetime | None = None,
) -> Any:
    """批量转换，并按目标站规则包裹。

    - sub2api  → {exported_at, proxies, accounts}
    - portable → {format, version, exported_at, accounts}
    - 其它：单条返回裸对象，多条返回数组
    """
    if output_format not in OUTPUT_FORMATS:
        raise ConvertError(f"未知输出格式：{output_format}")
    now = now or datetime.now(timezone.utc)

    items = [convert_one(a, output_format, now) for a in accounts]
    if not items:
        return None
    if output_format == "sub2api":
        return {"exported_at": _iso(now), "proxies": [], "accounts": items}
    if output_format == "portable":
        return {
            "format": "session-studio-credentials",
            "version": 1,
            "exported_at": _iso(now),
            "accounts": items,
        }
    return items[0] if len(items) == 1 else items


def account_from_row(row: Any) -> CredentialAccount:
    """从数据库行（或 dict）构造 CredentialAccount。"""
    data = dict(row) if not isinstance(row, dict) else row
    email = str(data.get("email") or "").strip()
    return CredentialAccount(
        email=email,
        name=str(data.get("name") or email.split("@")[0] or ""),
        access_token=str(data.get("access_token") or ""),
        refresh_token=str(data.get("refresh_token") or ""),
        id_token=str(data.get("id_token") or ""),
        session_token=str(data.get("session_token") or ""),
        client_id=str(data.get("client_id") or ""),
        account_id=str(data.get("account_id") or data.get("chatgpt_account_id") or ""),
        chatgpt_account_id=str(data.get("chatgpt_account_id") or ""),
        user_id=str(data.get("user_id") or ""),
        plan_type=str(data.get("plan_type") or ""),
        provider=str(data.get("provider") or "openai").lower(),
        account_type=str(data.get("account_type") or "oauth").lower(),
        # 过期时间是 sub2api 判定「是否已过期 / 要不要立刻刷新」的依据，
        # 漏映射会让下游以为凭据永不过期，必须显式带上。
        expires_at=str(data.get("expires_at") or ""),
        access_token_expires_at=str(
            data.get("access_token_expires_at") or data.get("expires_at") or ""
        ),
        account_expires_at=str(data.get("account_expires_at") or ""),
        source_format=str(data.get("source_format") or "local-db"),
    )


def dumps(payload: Any, *, indent: int = 2) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=indent)


# --------------------------------------------------------------------------- #
# 输入解析：把任意来源的凭据归一化成 CredentialAccount
# （对齐目标站 Js() 的格式探测 + Bi() 的递归收集）
# --------------------------------------------------------------------------- #

_STOP_KEYS = frozenset(
    {
        "accessToken", "access_token", "apiKey", "api_key",
        "sessionKey", "session_key", "sessionToken", "session_token",
    }
)


def _text(*values: Any) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _pick(mapping: Any, *keys: str) -> str:
    if not isinstance(mapping, dict):
        return ""
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def detect_input_format(data: Any) -> str:
    """探测单条记录属于哪种已知格式（对齐目标站 Js()）。"""
    if not isinstance(data, dict):
        return "unknown"
    if data.get("format") == "session-studio-credentials":
        return "portable"
    if isinstance(data.get("claudeAiOauth"), dict):
        return "claude-code"
    # Claude 的两种裸凭据：顶层直接给 key，没有嵌套结构。
    if data.get("sessionKey"):
        return "claude-session"
    if data.get("ANTHROPIC_API_KEY") or data.get("anthropic_api_key"):
        return "anthropic-api"
    platform = str(data.get("platform") or "").lower()
    if platform in ("openai", "anthropic") and data.get("type") and isinstance(
        data.get("credentials"), dict
    ):
        return "sub2api"
    if isinstance(data.get("meta"), dict) and isinstance(data.get("tokens"), dict):
        return "codexmanager"
    if data.get("auth_mode") and isinstance(data.get("tokens"), dict):
        if "OPENAI_API_KEY" in data:
            return "codex"
        if data.get("axonhub_note") or data.get("axonhub_refresh_token_placeholder"):
            return "axonhub"
        return "codex"
    if data.get("type") == "codex" and data.get("access_token"):
        return "cockpit" if "account_note" in data else "cpa"
    if data.get("accessToken") and isinstance(data.get("providerSpecificData"), dict):
        return "9router"
    if (
        data.get("accessToken")
        or data.get("sessionToken")
        or isinstance(data.get("user"), dict)
    ):
        return "session"
    if data.get("access_token"):
        return "cpa"
    return "unknown"


def _has_credential(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    if data.get("access_token") or data.get("accessToken"):
        return True
    if data.get("api_key") or data.get("apiKey"):
        return True
    if data.get("session_key") or data.get("sessionKey"):
        return True
    # claude-session / anthropic-api 的顶层键是大写或驼峰变体，
    # 早期只查了 access_token/api_key，导致这两种输入被判「无凭据」。
    if data.get("ANTHROPIC_API_KEY") or data.get("anthropic_api_key"):
        return True
    creds = data.get("credentials")
    if isinstance(creds, dict) and (
        creds.get("access_token") or creds.get("api_key") or creds.get("session_key")
    ):
        return True
    tokens = data.get("tokens")
    if isinstance(tokens, dict) and tokens.get("access_token"):
        return True
    oauth = data.get("claudeAiOauth")
    return isinstance(oauth, dict) and bool(oauth.get("accessToken"))


def collect_credential_records(data: Any) -> list[Any]:
    """递归找出所有带凭据的记录（对齐目标站 Bi()）。"""
    found: list[Any] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for child in node:
                walk(child)
            return
        if not isinstance(node, dict):
            return
        if _has_credential(node):
            found.append(node)
            return
        for key, value in node.items():
            if key in _STOP_KEYS:
                continue
            walk(value)

    walk(data)
    return found


def account_from_any(data: Any) -> CredentialAccount:
    """把任意已知格式的单条记录归一化成 CredentialAccount。"""
    if not isinstance(data, dict):
        raise ConvertError("记录不是 JSON 对象")

    fmt = detect_input_format(data)
    acc = CredentialAccount(source_format=fmt or "unknown")

    if fmt == "sub2api":
        creds = data.get("credentials") if isinstance(data.get("credentials"), dict) else {}
        extra = data.get("extra") if isinstance(data.get("extra"), dict) else {}
        acc.provider = str(data.get("platform") or "openai").lower()
        acc.account_type = str(data.get("type") or "oauth").lower()
        acc.email = _text(creds.get("email"), extra.get("email"))
        acc.name = _text(data.get("name"), extra.get("name"))
        acc.access_token = _pick(creds, "access_token")
        acc.refresh_token = _pick(creds, "refresh_token")
        acc.id_token = _pick(creds, "id_token")
        acc.api_key = _pick(creds, "api_key")
        acc.client_id = _pick(creds, "client_id")
        acc.account_id = _pick(creds, "chatgpt_account_id", "account_id")
        acc.chatgpt_account_id = acc.account_id
        acc.user_id = _pick(creds, "chatgpt_user_id", "user_id")
        acc.plan_type = _pick(creds, "plan_type")
        acc.expires_at = _pick(creds, "expires_at")
        acc.access_token_expires_at = acc.expires_at
        return acc

    if fmt == "portable":
        creds = data.get("credentials") if isinstance(data.get("credentials"), dict) else {}
        acc.provider = str(data.get("provider") or "openai").lower()
        acc.account_type = str(data.get("type") or "oauth").lower()
        acc.email = _text(data.get("email"))
        acc.name = _text(data.get("name"))
        acc.access_token = _pick(creds, "access_token")
        acc.refresh_token = _pick(creds, "refresh_token")
        acc.id_token = _pick(creds, "id_token")
        acc.api_key = _pick(creds, "api_key")
        acc.session_key = _pick(creds, "session_key")
        acc.session_token = _pick(creds, "session_token")
        acc.client_id = _pick(creds, "client_id")
        acc.account_id = _text(data.get("account_id"))
        acc.organization_id = _text(data.get("organization_id"))
        acc.expires_at = _pick(creds, "expires_at")
        acc.access_token_expires_at = acc.expires_at
        acc.account_expires_at = _text(data.get("account_expires_at"))
        return acc

    if fmt == "claude-code":
        oauth = data.get("claudeAiOauth") if isinstance(data.get("claudeAiOauth"), dict) else {}
        acc.provider = "anthropic"
        acc.account_type = "oauth"
        acc.access_token = _pick(oauth, "accessToken")
        acc.refresh_token = _pick(oauth, "refreshToken")
        acc.client_id = _pick(oauth, "clientId")
        expires = oauth.get("expiresAt")
        if isinstance(expires, (int, float)) and expires > 0:
            acc.expires_at = _iso(
                datetime.fromtimestamp(expires / 1000, tz=timezone.utc)
            )
            acc.access_token_expires_at = acc.expires_at
        return acc

    if fmt == "claude-session":
        acc.provider = "anthropic"
        acc.account_type = "session-key"
        acc.session_key = _text(data.get("sessionKey"), data.get("session_key"))
        return acc

    if fmt == "anthropic-api":
        acc.provider = "anthropic"
        acc.account_type = "apikey"
        acc.api_key = _text(
            data.get("ANTHROPIC_API_KEY"), data.get("anthropic_api_key"),
            data.get("api_key"), data.get("apiKey"),
        )
        return acc

    if fmt in ("cpa", "cockpit"):
        acc.provider = "openai"
        acc.account_type = "oauth"
        acc.email = _text(data.get("email"))
        acc.name = _text(data.get("name"))
        acc.access_token = _pick(data, "access_token")
        acc.refresh_token = _pick(data, "refresh_token")
        acc.id_token = _pick(data, "id_token")
        acc.client_id = _pick(data, "client_id")
        acc.account_id = _pick(data, "chatgpt_account_id", "account_id")
        acc.chatgpt_account_id = acc.account_id
        acc.plan_type = _pick(data, "chatgpt_plan_type", "plan_type")
        acc.expires_at = _pick(data, "expired")
        acc.access_token_expires_at = acc.expires_at
        acc.note = _pick(data, "account_note", "note")
        return acc

    if fmt == "codexmanager":
        tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
        meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
        acc.provider = "openai"
        acc.account_type = "oauth"
        acc.access_token = _pick(tokens, "access_token")
        acc.refresh_token = _pick(tokens, "refresh_token")
        acc.id_token = _pick(tokens, "id_token")
        acc.account_id = _pick(tokens, "chatgpt_account_id", "account_id")
        acc.chatgpt_account_id = acc.account_id
        acc.name = _pick(meta, "label")
        acc.workspace_id = _pick(meta, "workspace_id")
        return acc

    if fmt in ("codex", "axonhub"):
        tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
        acc.provider = "openai"
        acc.account_type = "oauth"
        acc.access_token = _pick(tokens, "access_token")
        acc.refresh_token = _pick(tokens, "refresh_token")
        if acc.refresh_token == MISSING_REFRESH_PLACEHOLDER:
            acc.refresh_token = ""
        acc.id_token = _pick(tokens, "id_token")
        acc.account_id = _pick(tokens, "account_id")
        acc.chatgpt_account_id = acc.account_id
        return acc

    if fmt == "9router":
        provider_data = (
            data.get("providerSpecificData")
            if isinstance(data.get("providerSpecificData"), dict)
            else {}
        )
        acc.provider = "openai"
        acc.account_type = "oauth"
        acc.access_token = _pick(data, "accessToken")
        acc.refresh_token = _pick(data, "refreshToken")
        acc.client_id = _pick(data, "clientId")
        acc.email = _pick(data, "email")
        acc.name = _pick(data, "name")
        acc.account_id = _pick(data, "id")
        acc.chatgpt_account_id = acc.account_id
        acc.expires_at = _pick(data, "expiresAt")
        acc.access_token_expires_at = acc.expires_at
        acc.plan_type = _pick(provider_data, "chatgptPlanType")
        acc.user_id = _pick(provider_data, "chatgptUserId")
        return acc

    if fmt == "session":
        user = data.get("user") if isinstance(data.get("user"), dict) else {}
        account = data.get("account") if isinstance(data.get("account"), dict) else {}
        acc.provider = "openai"
        acc.account_type = "oauth"
        acc.email = _pick(user, "email")
        acc.user_id = _pick(user, "id")
        acc.account_id = _pick(account, "id")
        acc.chatgpt_account_id = acc.account_id
        acc.plan_type = _pick(account, "planType")
        acc.workspace_id = _pick(account, "workspaceId")
        acc.access_token = _pick(data, "accessToken")
        acc.refresh_token = _pick(data, "refreshToken")
        acc.id_token = _pick(data, "idToken")
        acc.session_token = _pick(data, "sessionToken")
        acc.client_id = _pick(data, "clientId")
        acc.expires_at = _pick(data, "expires")
        acc.access_token_expires_at = acc.expires_at
        return acc

    raise ConvertError("无法识别的凭据格式")


def parse_input(content: str) -> list[CredentialAccount]:
    """把用户粘贴/上传的内容解析成账号列表。

    支持 JSON / JSONL / NDJSON，以及 `sk-ant-*` 裸凭据。
    与目标站一致：递归找所有带凭据的记录，不要求固定包裹结构。
    """
    text = (content or "").strip()
    if not text:
        raise ConvertError("内容为空")
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()

    parsed: Any = None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        rows = []
        for line in text.splitlines():
            line = line.strip().rstrip(",")
            if not line or line in ("[", "]"):
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        if rows:
            parsed = rows

    if parsed is None:
        import re as _re

        if _re.match(r"^sk-ant-sid\d*-", text):
            return [
                CredentialAccount(
                    provider="anthropic",
                    account_type="session-key",
                    session_key=text,
                    source_format="raw",
                )
            ]
        if text.startswith("sk-ant-api"):
            return [
                CredentialAccount(
                    provider="anthropic",
                    account_type="apikey",
                    api_key=text,
                    source_format="raw",
                )
            ]
        if text.startswith("sk-ant-oat"):
            return [
                CredentialAccount(
                    provider="anthropic",
                    account_type="setup-token",
                    access_token=text,
                    source_format="raw",
                )
            ]
        raise ConvertError("无法解析：既不是合法 JSON/JSONL，也不是 sk-ant-* 凭据")

    records = collect_credential_records(parsed)
    if not records:
        raise ConvertError("没有在内容里找到带凭据的账号记录")

    accounts: list[CredentialAccount] = []
    for record in records:
        try:
            accounts.append(account_from_any(record))
        except ConvertError:
            continue
    if not accounts:
        raise ConvertError("识别到记录但格式不受支持")
    return accounts
