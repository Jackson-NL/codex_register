"""从 Sub2API 拉取错误账号，识别凭据后投递协议重登。

支持的账号凭据格式（用户在 Sub2API 里常见的几种写法）：

  1. `邮箱||密码||2FA`
        anjayrathodf31+mkjtw48h@gmail.com||6NfnWAOY6tJ4VF||GJY4VC3ZJD5FCSBHWKLO4JFT6AQFFAC3

  2. `邮箱----密码----2FA`（部分面板导出用四个短横线）
  3. `邮箱|密码|2FA`（单竖线）
  4. 只有 `邮箱||密码`（无 2FA）

判定"错误账号"复用 `sub2api.is_sub2api_error_account()`（status/error_text 命中
SUB2API_ERROR_RE），不另造一套口径。

用法（服务层）：
    svc = Sub2APIErrorAccountPuller()
    preview = await svc.preview(group_ids=[1])       # 只拉不投
    result = await svc.pull_and_queue(group_ids=[1])  # 拉 + 投递重登

API 见 `backend/app/api/account_relogin.py` 的两个新路由。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from .account_relogin import _normalize_totp_secret
from .sub2api import (
    Sub2APIError,
    is_sub2api_error_account,
    normalize_sub2api_accounts,
    sub2api_client_from_settings,
)

# 分隔符优先级：先试更长的，避免 `||` 被 `|` 抢走
_SEPARATORS = ("||", "----", "|", "\t", ",", ";")

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Base32 TOTP：16-64 位 A-Z2-7，允许带空格/连字符/等号
_TOTP_RE = re.compile(r"^[A-Za-z2-7][A-Za-z2-7\s\-=]{7,}$")


@dataclass(slots=True)
class ParsedCredential:
    """一条从 Sub2API 解析出来的可用凭据。"""

    email: str
    password: str = ""
    totp_secret: str = ""
    remote_id: str = ""
    raw_line: str = ""
    issues: list[str] = field(default_factory=list)

    @property
    def usable(self) -> bool:
        """能投递重登的最低要求：邮箱 + 密码。"""
        return bool(self.email and self.password)

    def to_job_item(self) -> dict[str, str]:
        item = {"email": self.email, "password": self.password}
        if self.totp_secret:
            item["totp_secret"] = self.totp_secret
        return item


@dataclass(slots=True)
class PullResult:
    """一次拉取的结果汇总。"""

    scanned: int = 0
    error_accounts: int = 0
    parsed: list[ParsedCredential] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    job: dict | None = None

    def public(self) -> dict:
        return {
            "scanned": self.scanned,
            "error_accounts": self.error_accounts,
            "usable": len([p for p in self.parsed if p.usable]),
            "parsed": [
                {
                    "email": p.email,
                    "has_password": bool(p.password),
                    "has_totp": bool(p.totp_secret),
                    "remote_id": p.remote_id,
                    "issues": p.issues,
                }
                for p in self.parsed
            ],
            "skipped": self.skipped,
            "job": self.job,
        }


def _split_credential(text: str) -> list[str] | None:
    """按优先级尝试各种分隔符，返回切分结果。"""
    for sep in _SEPARATORS:
        if sep in text:
            return [part.strip() for part in text.split(sep)]
    return None


def parse_credential_line(raw: str) -> ParsedCredential | None:
    """解析 `邮箱||密码||2FA` 这类单行凭据。

    无法识别出邮箱时返回 None（调用方记入 skipped）。
    """
    line = str(raw or "").strip().strip('"').strip("'")
    if not line:
        return None

    parts = _split_credential(line)
    if parts is None:
        # 没有分隔符：如果整行就是个邮箱，也算一条（缺密码，后续 usable=False）
        if _EMAIL_RE.match(line):
            return ParsedCredential(email=line.lower(), raw_line=line,
                                    issues=["缺少密码"])
        return None

    issues: list[str] = []
    email = ""
    password = ""
    totp = ""

    for idx, part in enumerate(parts):
        if not part:
            continue
        if not email and _EMAIL_RE.match(part):
            email = part.lower()
            continue
        if not totp and _TOTP_RE.match(part) and len(part.replace(" ", "").replace("-", "")) >= 16:
            normalized = _normalize_totp_secret(part)
            if normalized:
                totp = normalized
                continue
        if not password:
            password = part
            continue
        issues.append(f"多余片段被忽略: {part[:24]}")

    if not email:
        return None
    if not password:
        issues.append("缺少密码")
    if not totp:
        issues.append("无 2FA（重登可能要求验证码）")

    return ParsedCredential(
        email=email,
        password=password,
        totp_secret=totp,
        raw_line=line,
        issues=issues,
    )


def extract_credential_from_remote(item: dict[str, Any]) -> ParsedCredential | None:
    """从一条 Sub2API 归一化账号里提取凭据。

    Sub2API 不同版本把邮箱/密码/2FA 放在不同位置：
      - 顶层 `email` / `name`（name 常被写成邮箱）
      - `credentials.email` / `credentials.login_password` / `credentials.totp_secret`
      - `credentials` 里塞一整行 `邮箱||密码||2FA`（有的面板就这么存）
    """
    raw = item.get("raw") if isinstance(item.get("raw"), dict) else {}
    creds = raw.get("credentials") if isinstance(raw.get("credentials"), dict) else {}

    # 0) Sub2API 实际部署最常见的存法：`name` 字段就是一整行
    #    `邮箱||密码||2FA`（实测 1988 条远端账号里大量如此）。
    name_field = str(item.get("name") or raw.get("name") or "").strip()
    if name_field and any(sep in name_field for sep in ("||", "----", "|")):
        parsed = parse_credential_line(name_field)
        if parsed:
            parsed.remote_id = str(item.get("remote_id") or raw.get("id") or "")
            return parsed

    # 1) credentials 里有整行凭据 → 直接解析
    for key in ("credential", "credential_line", "line", "raw", "text", "auth"):
        blob = creds.get(key)
        if isinstance(blob, str) and "||" in blob:
            parsed = parse_credential_line(blob)
            if parsed:
                parsed.remote_id = str(item.get("remote_id") or "")
                return parsed

    # 2) 结构化字段
    email = str(item.get("email") or "").strip().lower()
    for key in ("email", "username", "login", "account"):
        if email:
            break
        cand = creds.get(key)
        if isinstance(cand, str) and _EMAIL_RE.match(cand.strip()):
            email = cand.strip().lower()

    password = ""
    for key in ("login_password", "password", "passwd", "pass", "pwd"):
        cand = creds.get(key) or raw.get(key)
        if isinstance(cand, str) and cand.strip():
            password = cand.strip()
            break

    totp = ""
    for key in ("totp_secret", "totpSecret", "two_factor_secret", "twofaTotpSecret", "2fa"):
        cand = creds.get(key) or raw.get(key) or item.get(key)
        if isinstance(cand, str) and cand.strip():
            normalized = _normalize_totp_secret(cand.strip())
            if normalized:
                totp = normalized
                break
    if not totp:
        totp = str(item.get("totp_secret") or "")

    if not email:
        return None

    issues: list[str] = []
    if not password:
        issues.append("缺少密码")
    if not totp:
        issues.append("无 2FA（重登可能要求验证码）")
    return ParsedCredential(
        email=email, password=password, totp_secret=totp,
        remote_id=str(item.get("remote_id") or ""), issues=issues,
    )


class Sub2APIErrorAccountPuller:
    """从 Sub2API 拉错误账号 → 解析凭据 → 投递协议重登。"""

    def __init__(self, *, client=None, service=None):
        self._client = client
        self._service = service

    def _get_client(self):
        if self._client is not None:
            return self._client
        return sub2api_client_from_settings(timeout=30)

    def _get_service(self):
        if self._service is not None:
            return self._service
        from ..api.account_relogin import get_service as _api_get_service

        return _api_get_service()

    @staticmethod
    def _normalize_items(items: Any) -> list[dict[str, Any]]:
        """归一化 Sub2API 返回的账号列表。

        `Sub2APIClient.list_accounts()` 已经返回**归一化后**的 list（每项带
        remote_id/email/status/error_text/raw），直接再过一遍
        `normalize_sub2api_accounts()` 会把这些字段当原始 payload 再解析，
        结果 status/error_text 全丢 —— 表现为 scanned=0、误判率 100%。
        这里按形状分派：已是归一化结构就原样用，否则才走 raw 归一化。
        """
        if not isinstance(items, list):
            return normalize_sub2api_accounts(items)

        out: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            already = (
                "raw" in item
                and any(k in item for k in ("remote_id", "error_text", "status"))
            )
            if already:
                out.append(item)
            else:
                out.extend(normalize_sub2api_accounts([item]))
        return out

    async def collect(
        self,
        *,
        group_ids: Iterable[int] | None = None,
        include_all_groups: bool = True,
        only_error: bool = True,
        extra_credentials: str = "",
    ) -> PullResult:
        """拉取并解析，不投递。

        include_all_groups 默认 True：`Sub2APIClient.list_accounts` 在
        include_all_groups=False 且未指定 group 时会返回空列表（实测远端有
        1988 条却返回 0 条），"从 Sub2API 拉错误账号"天然要看全量。

        extra_credentials：手工粘贴的 `邮箱||密码||2FA` 多行文本，与远端结果合并。
        """
        result = PullResult()

        # ---- 远端 ----
        client = self._get_client()
        close_client = self._client is None
        try:
            items = await client.list_accounts(
                list(group_ids) if group_ids else None,
                include_all_groups=include_all_groups,
            )
        except Sub2APIError as exc:
            raise Sub2APIError(f"拉取 Sub2API 账号失败：{exc}") from exc
        finally:
            if close_client and hasattr(client, "aclose"):
                try:
                    await client.aclose()
                except Exception:  # noqa: BLE001
                    pass

        normalized = self._normalize_items(items)
        result.scanned = len(normalized)

        seen: set[str] = set()
        for item in normalized:
            is_err = is_sub2api_error_account(item)
            if only_error and not is_err:
                continue
            if is_err:
                result.error_accounts += 1

            parsed = extract_credential_from_remote(item)
            if parsed is None:
                result.skipped.append({
                    "email": str(item.get("email") or "")[:80],
                    "reason": "无法解析出邮箱",
                })
                continue
            if not parsed.usable:
                result.skipped.append({
                    "email": parsed.email,
                    "reason": "；".join(parsed.issues) or "凭据不完整",
                })
                continue
            if parsed.email in seen:
                continue
            seen.add(parsed.email)
            result.parsed.append(parsed)

        # ---- 手工补充 ----
        for line in str(extra_credentials or "").splitlines():
            parsed = parse_credential_line(line)
            if parsed is None:
                if line.strip():
                    result.skipped.append({"email": line[:60], "reason": "无法解析"})
                continue
            if not parsed.usable:
                result.skipped.append({
                    "email": parsed.email,
                    "reason": "；".join(parsed.issues) or "凭据不完整",
                })
                continue
            if parsed.email in seen:
                continue
            seen.add(parsed.email)
            result.parsed.append(parsed)

        return result

    async def pull_and_queue(
        self,
        *,
        group_ids: Iterable[int] | None = None,
        include_all_groups: bool = True,
        only_error: bool = True,
        extra_credentials: str = "",
        proxy: str = "",
        concurrency: int = 1,
        limit: int = 20,
        dry_run: bool = False,
    ) -> PullResult:
        """拉取解析后直接投递协议重登任务。"""
        result = await self.collect(
            group_ids=group_ids,
            include_all_groups=include_all_groups,
            only_error=only_error,
            extra_credentials=extra_credentials,
        )
        candidates = [p for p in result.parsed if p.usable][: max(1, int(limit))]
        if dry_run or not candidates:
            return result

        service = self._get_service()
        job = await service.create_job(
            [p.to_job_item() for p in candidates],
            proxy=proxy,
            concurrency=max(1, min(3, int(concurrency))),
        )
        result.job = job
        return result
