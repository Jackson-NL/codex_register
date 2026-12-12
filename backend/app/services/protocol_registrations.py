"""协议注册任务服务：注册工作台的「协议模式」。

与 `registrations.RegistrationService`（浏览器驱动）并列，共用：
  - `registrations` 表作为任务载体（protocol_mode=True 区分）
  - 内存日志缓冲 / 增量读取
  - 邮箱 provider（DuckDuckGo 自定义池 / iCloud / 临时邮箱）
  - `accounts` 表入库字段约定（phone 用占位值）

链路（实测于 2026-11-07，见 `account_signup_protocol.py`）：
  csrf → signin → authorize/continue（Sentinel）
  → email-otp/send → 等待邮件 → email-otp/validate
  → client_auth_session_dump → create_account（Sentinel）
  → 跟随 callback → /api/auth/session 取 AT
  → backend-api/accounts/mfa/enroll 绑 TOTP

与浏览器的差别：
  - 不启动 Camoufox，全部走 curl_cffi（http_version="v1" 是硬约束）
  - Sentinel 令牌由 Node vm 沙箱生成（`SentinelV8Runtime`）
  - 没有 password（`create_account` 不接受密码字段）
  - 没有 RT（passwordless 建号只给网页 AT）
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone

from sqlalchemy import select

from ..db import SessionLocal
from ..models import Account, Registration
from .account_signup_protocol import (
    SignupError,
    SignupResult,
    signup_via_protocol,
)
from .sentinel import SentinelChallengeRequired

# 邮箱 provider 名称映射到 accounts.mail_provider 的取值
_PROVIDER_ALIAS = {
    "cf_temp_email": "duck",
    "duckduckgo": "duck",
    "icloud": "icloud",
    "tempmail": "tempmail",
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _extract_code(mail: dict) -> str | None:
    """从邮件里提取 6 位验证码。

    复用 tempmail 模块的实现（它已覆盖中英日韩关键词与日期误判排除），
    这里只在它失败时做一次兜底。
    """
    try:
        from .tempmail import _extract_code as _impl

        for key in ("text", "html", "subject"):
            body = mail.get(key) or ""
            if not body:
                continue
            got = _impl(str(body))
            if got:
                return got
    except Exception:  # noqa: BLE001
        pass

    plain = " ".join(str(mail.get(k) or "") for k in ("text", "html", "subject"))
    plain = re.sub(r"<style.*?</style>", " ", plain, flags=re.S | re.I)
    plain = re.sub(r"<head.*?</head>", " ", plain, flags=re.S | re.I)
    plain = re.sub(r"<[^>]+>", " ", plain)
    plain = re.sub(r"&[a-z#0-9]+;", " ", plain)
    plain = re.sub(r"\s+", " ", plain)
    m = re.search(r"verification code[^0-9]{0,80}(\d{6})", plain, re.I)
    return m.group(1) if m else None


class ProtocolRegistrationService:
    """协议注册任务管理器。

    与浏览器服务共享 `Registration` 表：`protocol_mode=True` + `email` 列标记。
    每次 submit 起一个后台 task，用信号量限制并发。
    """

    def __init__(self, concurrency: int = 2):
        self.concurrency = max(1, int(concurrency))
        self._sem = asyncio.Semaphore(self.concurrency)
        self._tasks: dict[int, asyncio.Task] = {}
        self._logs: dict[int, list] = {}
        self._cancel: set[int] = set()
        self._seq = 0

    # -- 日志 ------------------------------------------------------------ #
    def _emit(self, reg_id: int, message: str) -> None:
        self._seq += 1
        line = {
            "seq": self._seq,
            "ts": _utcnow().isoformat(timespec="seconds"),
            "message": str(message),
        }
        self._logs.setdefault(reg_id, []).append(line)

    def get_logs(self, reg_id: int, after: int = 0, limit: int = 200) -> dict:
        lines = self._logs.get(reg_id) or []
        safe_after = max(0, int(after or 0))
        out = [x for x in lines if int(x.get("seq", 0)) > safe_after]
        safe_limit = max(0, int(limit or 0))
        if safe_limit > 0:
            out = out[:safe_limit]
        latest = int(lines[-1].get("seq", safe_after)) if lines else safe_after
        nxt = int(out[-1].get("seq", safe_after)) if out else latest
        return {
            "logs": out,
            "next": nxt,
            "latest": latest,
            "has_more": bool(out and nxt < latest),
            "total": len(lines),
        }

    def clear_logs(self, reg_id: int) -> bool:
        lines = self._logs.get(reg_id)
        if lines is not None:
            lines.clear()
        return True

    def pending(self) -> int:
        return len(self._tasks)

    # -- 取消 ------------------------------------------------------------ #
    def cancel(self, reg_id: int) -> bool:
        task = self._tasks.get(reg_id)
        if task is None or task.done():
            return False
        self._cancel.add(reg_id)
        task.cancel()
        return True

    # -- 提交 ------------------------------------------------------------ #
    async def submit(
        self,
        *,
        proxy: str = "",
        email: str = "",
        bind_mfa: bool = True,
        name: str = "",
        birthdate: str = "",
    ) -> int:
        """创建任务行并后台执行，返回 registration id。"""
        db = SessionLocal()
        try:
            reg = Registration(
                status="pending",
                proxy=proxy or "",
                headless=True,          # 协议模式不用浏览器，字段仅为兼容
                bind_totp=bool(bind_mfa),
                error="",
                result_json="",
                logs_json="[]",
                mail_provider="duck",
            )
            # 协议模式标记与目标邮箱：不去改表结构，复用 result_json 前置写入
            reg.result_json = json.dumps(
                {"protocol_mode": True, "email": email, "name": name, "birthdate": birthdate},
                ensure_ascii=False,
            )
            db.add(reg)
            db.commit()
            db.refresh(reg)
            reg_id = int(reg.id)
        finally:
            db.close()

        self._emit(reg_id, f"[协议] 任务已创建：email={email or '(自动取池)'}")
        task = asyncio.create_task(self._run(reg_id))
        self._tasks[reg_id] = task
        return reg_id

    # -- 执行 ------------------------------------------------------------ #
    async def _pick_email(self, wanted: str) -> tuple[str, object]:
        """确定目标邮箱，并返回可用于收信的 reader。

        指定邮箱时直接用；否则从当前 mail provider 取一个新地址。
        """
        if wanted:
            return wanted, None

        from ..config import settings
        from .mail_providers import get_provider

        provider = get_provider(settings.mail_provider)
        identity = await provider.create_address()
        return str(identity.address), identity

    async def _fetch_code(self, reg_id: int, email: str, identity, timeout_s: float = 180.0) -> str:
        """等验证码。所有 Duck 别名的信都进同一个主收件箱，按发件人别名匹配。"""
        import time as _t

        from ..config import settings
        from .tempmail import TempmailClient

        client = TempmailClient()
        # identity 自带 credential 时用它的，否则用主收件箱 JWT
        jwt = ""
        if identity is not None:
            jwt = str(getattr(identity, "credential", "") or "")
        if not jwt:
            jwt = str(getattr(settings, "cf_temp_email_inbox_jwt", "") or "")

        after_mail_id = 0
        if identity is not None:
            meta = getattr(identity, "meta", None) or {}
            after_mail_id = int(meta.get("after_mail_id") or 0)
        if after_mail_id <= 0:
            try:
                mails = await client.list_parsed_mails(jwt, limit=5)
                after_mail_id = max(
                    (int(m["id"]) for m in mails if str(m.get("id", "")).isdigit()),
                    default=0,
                )
            except Exception:  # noqa: BLE001
                after_mail_id = 0

        local = email.split("@")[0].lower()
        started = _t.monotonic()
        self._emit(reg_id, f"[邮箱] 开始等码（基准 id={after_mail_id}，上限 {int(timeout_s)}s）")

        while _t.monotonic() - started < timeout_s:
            if reg_id in self._cancel:
                raise SignupError("canceled", "任务已取消")
            await asyncio.sleep(2.0)
            try:
                mails = await client.list_parsed_mails(jwt, limit=15)
            except Exception as exc:  # noqa: BLE001
                self._emit(reg_id, f"[邮箱] 拉取失败（继续重试）：{type(exc).__name__}")
                continue
            for m in mails:
                mid = m.get("id")
                if not str(mid).isdigit() or int(mid) <= after_mail_id:
                    continue
                blob = json.dumps(m, ensure_ascii=False).lower()
                if local not in blob:
                    continue
                code = _extract_code(m)
                if code:
                    waited = _t.monotonic() - started
                    self._emit(reg_id, f"[邮箱] 收到验证码 {code}（{waited:.1f}s，mail id={mid}）")
                    return code
        raise SignupError("otp_timeout", f"{int(timeout_s)}s 内未收到验证码")


    async def _run(self, reg_id: int) -> None:
        async with self._sem:
            await self._run_inner(reg_id)

    async def _run_inner(self, reg_id: int) -> None:
        db = SessionLocal()
        started = _utcnow()
        try:
            reg = db.get(Registration, reg_id)
            if reg is None:
                return
            meta = {}
            try:
                meta = json.loads(reg.result_json or "{}") or {}
            except Exception:  # noqa: BLE001
                meta = {}

            wanted_email = str(meta.get("email") or "").strip()
            name = str(meta.get("name") or "Alex Chen")
            birthdate = str(meta.get("birthdate") or "")
            bind_mfa = bool(reg.bind_totp)
            proxy = str(reg.proxy or "")

            reg.status = "running"
            db.commit()

            self._emit(reg_id, "[协议] 解析目标邮箱…")
            email, identity = await self._pick_email(wanted_email)
            self._emit(reg_id, f"[协议] 目标邮箱 = {email}")
            if proxy:
                self._emit(reg_id, f"[协议] 代理 = {proxy}")
            else:
                self._emit(reg_id, "[协议] 未配置代理，直连（不推荐）")

            def on_stage(stage: str, detail: str = "") -> None:
                self._emit(reg_id, f"[{stage}] {detail}".rstrip())

            async def fetch() -> str:
                return await self._fetch_code(reg_id, email, identity)

            result: SignupResult = await signup_via_protocol(
                email=email,
                name=name,
                birthdate=birthdate,
                fetch_code=fetch,
                bind_mfa=bind_mfa,
                proxy=proxy,
                on_stage=on_stage,
            )

            # ---- 入库 ----
            phone = self._placeholder_phone(db)
            account = Account(
                email=result.email,
                password="",                       # 协议注册不设密码
                access_token=result.access_token,
                refresh_token=result.refresh_token,
                id_token=result.id_token,
                account_id=result.account_id,
                user_id=result.user_id,
                plan_type="free",
                totp_secret=result.totp_secret,
                phone=phone,
                proxy=proxy,
                profile_path="",
                profile_source="ephemeral",
                mail_provider=_PROVIDER_ALIAS.get(
                    str(getattr(reg, "mail_provider", "") or "duck"), "duck"
                ),
                status="active",
                note=f"协议注册 {result.name} 生日{result.birthdate}；passwordless 建号；"
                     f"{'已绑 TOTP' if result.mfa_bound else '未绑 TOTP'}",
                tag="",
                oauth_refresh_status="pending",
                quota_status="pending",
            )
            db.add(account)
            db.flush()

            reg = db.get(Registration, reg_id) or reg
            reg.status = "success"
            reg.account_id = int(account.id)
            reg.finished_at = _utcnow()
            reg.error = ""
            reg.result_json = json.dumps(
                {
                    "protocol_mode": True,
                    "email": result.email,
                    "account_id": result.account_id,
                    "user_id": result.user_id,
                    "has_access_token": bool(result.access_token),
                    "has_refresh_token": bool(result.refresh_token),
                    "mfa_bound": result.mfa_bound,
                    "duration_s": round((_utcnow() - started).total_seconds(), 1),
                },
                ensure_ascii=False,
            )
            reg.logs_json = json.dumps(self._logs.get(reg_id, []), ensure_ascii=False)
            db.commit()

            self._emit(
                reg_id,
                f"[协议] ✅ 成功：account_id={account.id} "
                f"AT={len(result.access_token)} TOTP={'有' if result.mfa_bound else '无'} "
                f"RT={'有' if result.refresh_token else '无'}",
            )
            if not result.refresh_token:
                self._emit(reg_id, "[协议] 提示：passwordless 建号只给网页 AT，无 RT（需 Codex OAuth 补）")

        except asyncio.CancelledError:
            self._fail(db, reg_id, "canceled", "任务已取消")
            self._emit(reg_id, "[协议] 已取消")
            raise
        except SentinelChallengeRequired as exc:
            self._fail(db, reg_id, "failed", f"Sentinel 挑战：{exc}（flow={exc.flow}）")
            self._emit(reg_id, f"[协议] ✗ Sentinel 要求浏览器挑战：{exc}")
        except SignupError as exc:
            self._fail(db, reg_id, "failed", f"{exc.code}: {exc.message}")
            self._emit(reg_id, f"[协议] ✗ {exc.code}: {exc.message}")
        except Exception as exc:  # noqa: BLE001
            self._fail(db, reg_id, "failed", f"{type(exc).__name__}: {exc}")
            self._emit(reg_id, f"[协议] ✗ {type(exc).__name__}: {exc}")
        finally:
            self._cancel.discard(reg_id)
            self._tasks.pop(reg_id, None)
            db.close()

    def _fail(self, db, reg_id: int, status: str, message: str) -> None:
        try:
            reg = db.get(Registration, reg_id)
            if reg is None:
                return
            reg.status = status
            reg.error = str(message)[:2000]
            reg.finished_at = _utcnow()
            reg.logs_json = json.dumps(self._logs.get(reg_id, []), ensure_ascii=False)
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()

    def _placeholder_phone(self, db) -> str:
        """`accounts.phone` 是 unique 列；邮箱注册账号用递增占位值。"""
        rows = db.scalars(select(Account.phone)).all()
        used = {str(p or "") for p in rows}
        nums: list[int] = []
        for p in used:
            m = re.fullmatch(r"mail_reg_(\d+)", p)
            if m:
                nums.append(int(m.group(1)))
        n = (max(nums) + 1) if nums else 1
        while f"mail_reg_{n:04d}" in used:
            n += 1
        return f"mail_reg_{n:04d}"


# 由 main.py lifespan 注入的单例
SERVICE: ProtocolRegistrationService | None = None


def get_service() -> ProtocolRegistrationService:
    global SERVICE
    if SERVICE is None:
        SERVICE = ProtocolRegistrationService()
    return SERVICE
