"""Independent protocol-login API with secret-free validation/status responses."""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, Coroutine, Self
from urllib.parse import urlsplit

import pyotp
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

from ..config import settings
from ..db import SessionLocal
from ..services.account_relogin import AccountReloginService, JobError
from .admin import require_admin


NO_STORE = {"Cache-Control": "no-store, private", "Pragma": "no-cache"}
LOGGER = logging.getLogger(__name__)


class SecretSafeRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                response = await original(request)
            except RequestValidationError:
                response = JSONResponse(
                    status_code=422,
                    content={
                        "detail": "输入格式无效，请检查邮箱、密码、2FA 和运行参数"
                    },
                )
            except JobError as error:
                response = JSONResponse(
                    status_code=error.status_code, content={"detail": error.message}
                )
            except HTTPException as error:
                response = JSONResponse(
                    status_code=error.status_code, content={"detail": error.detail}
                )
            except Exception as error:
                LOGGER.error("Relogin API failed; error_type=%s", type(error).__name__)
                response = JSONResponse(
                    status_code=500, content={"detail": "协议重登服务异常，请稍后重试"}
                )
            response.headers.update(NO_STORE)
            return response

        return handler


def guard(request: Request) -> None:
    if settings.admin_auth_enabled:
        require_admin(request)
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "拒绝跨站请求")
    origin = request.headers.get("origin")
    if origin is None:
        return  # Non-browser local clients do not send Origin.
    try:
        source, target = urlsplit(origin), urlsplit(str(request.url))
        same_origin = (source.scheme, source.netloc) == (target.scheme, target.netloc)
        local_dev = (
            source.scheme == target.scheme == "http"
            and source.hostname in {"127.0.0.1", "localhost", "::1"}
            and target.hostname in {"127.0.0.1", "localhost", "::1"}
            and source.port in {5173, 5174, 5180}
            and target.port == 8000
        )
        # ── 反向代理场景（Docker 部署）────────────────────────────────
        # 2026-11-09 实测事故：容器化后前端是 nginx（localhost:5180），
        # 它把 /api 反代到 http://backend:8000。于是：
        #   Origin      = http://localhost:5180   (hostname=localhost)
        #   request.url = http://backend:8000/...  (hostname=backend)
        # same_origin 不成立（netloc 不同），local_dev 也不成立
        # （target.hostname 是 backend 不是 localhost），→ 所有写操作 403，
        # 表现为「刷新 / 重登 / 删除全都不好用」。
        #
        # 判据：只要 X-Forwarded-Host 存在，且 Origin 的 host 与它一致，
        # 就认为同源。X-Forwarded-Host 由我们自己的 nginx 写入
        # （proxy_set_header Host $host → X-Forwarded-Host），
        # 外部伪造它没有收益：能伪造 Origin 的客户端本来就能伪造它。
        fwd_host = (request.headers.get("x-forwarded-host") or "").strip()
        if fwd_host:
            fwd_host = fwd_host.split(",")[0].strip().lower()
        origin_host = (source.netloc or "").lower()
        proxied_same_host = bool(
            fwd_host
            and origin_host
            and (origin_host == fwd_host or origin_host.split(":")[0] == fwd_host.split(":")[0])
        )
        valid_origin = (
            source.scheme in {"http", "https"}
            and source.path in {"", "/"}
            and not source.query
            and not source.fragment
            and not source.username
            and not source.password
        )
        if not valid_origin or not (same_origin or local_dev or proxied_same_host):
            raise HTTPException(403, "拒绝跨站请求")
    except ValueError:
        raise HTTPException(403, "拒绝无效来源") from None


class AccountInput(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    email: str = Field(min_length=3, max_length=254)
    password: SecretStr = Field(min_length=1, max_length=512)
    totp_secret: SecretStr = Field(default=SecretStr(""), max_length=140)

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        value = value.strip().lower()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
            raise ValueError("邮箱格式无效")
        return value

    @field_validator("totp_secret")
    @classmethod
    def validate_totp(cls, value: SecretStr) -> SecretStr:
        raw = re.sub(r"\s+", "", value.get_secret_value()).upper()
        if raw:
            if not re.fullmatch(r"[A-Z2-7]{16,128}={0,6}", raw):
                raise ValueError("2FA 应为 Base32 密钥")
            try:
                pyotp.TOTP(raw).byte_secret()
            except (ValueError, TypeError):
                raise ValueError("2FA 密钥无效") from None
        return SecretStr(raw)


class CreateJob(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    accounts: list[AccountInput] = Field(min_length=1, max_length=20)
    proxy: SecretStr = Field(default=SecretStr(""), max_length=2048)
    concurrency: int = Field(default=1, ge=1, le=3)
    timeout_s: int = Field(default=90, ge=30, le=180)

    @field_validator("proxy")
    @classmethod
    def validate_proxy(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value().strip()
        if raw:
            parsed = urlsplit(raw)
            if (
                parsed.scheme not in {"http", "https", "socks5", "socks5h"}
                or not parsed.hostname
                or parsed.port is None
                or not 1 <= parsed.port <= 65535
                or parsed.path not in {"", "/"}
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("代理地址无效")
        return SecretStr(raw)

    @model_validator(mode="after")
    def unique_accounts(self) -> Self:
        emails = [account.email for account in self.accounts]
        if len(emails) != len(set(emails)):
            raise ValueError("同一邮箱请仅保留一条")
        return self


class CreateJobFromAccounts(BaseModel):
    """从本地账号库选号重登：只传 id，凭据由服务端读取，不经过浏览器。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    account_ids: list[int] = Field(min_length=1, max_length=20)
    proxy: SecretStr = Field(default=SecretStr(""), max_length=2048)
    concurrency: int = Field(default=1, ge=1, le=3)
    timeout_s: int = Field(default=90, ge=30, le=180)

    @field_validator("proxy")
    @classmethod
    def validate_proxy(cls, value: SecretStr) -> SecretStr:
        return CreateJob.validate_proxy(value)

    @field_validator("account_ids")
    @classmethod
    def unique_ids(cls, value: list[int]) -> list[int]:
        if len(value) != len(set(value)):
            raise ValueError("同一账号请仅选择一次")
        return value


class PullFromSub2API(BaseModel):
    """从 Sub2API 拉错误账号并投递重登。

    `extra_credentials` 支持手工粘贴 `邮箱||密码||2FA` 多行文本（与远端结果合并），
    方便在 Sub2API 侧凭据结构不标准时手动补。
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    group_ids: list[int] = Field(default_factory=list)
    include_all_groups: bool = True
    only_error: bool = True
    extra_credentials: SecretStr = Field(default=SecretStr(""), max_length=20000)
    proxy: SecretStr = Field(default=SecretStr(""), max_length=2048)
    concurrency: int = Field(default=1, ge=1, le=3)
    limit: int = Field(default=20, ge=1, le=20)
    dry_run: bool = False

    @field_validator("proxy")
    @classmethod
    def validate_proxy(cls, value: SecretStr) -> SecretStr:
        return CreateJob.validate_proxy(value)


SERVICE = AccountReloginService(session_factory=SessionLocal)
router = APIRouter(route_class=SecretSafeRoute, dependencies=[Depends(guard)])


def get_service() -> AccountReloginService:
    return SERVICE


@router.post("/jobs")
async def create_job(
    payload: CreateJob, service: AccountReloginService = Depends(get_service)
) -> dict:
    records = [
        {
            "email": account.email,
            "password": account.password.get_secret_value(),
            "totp_secret": account.totp_secret.get_secret_value(),
        }
        for account in payload.accounts
    ]
    proxy = payload.proxy.get_secret_value().strip() or str(
        settings.default_proxy or ""
    )
    # Default proxy is trusted local configuration; never echo it into snapshots.
    return await service.create_job(
        records,
        proxy=proxy,
        concurrency=payload.concurrency,
        timeout_s=payload.timeout_s,
    )


@router.post("/jobs/from-accounts")
async def create_job_from_accounts(
    payload: CreateJobFromAccounts, service: AccountReloginService = Depends(get_service)
) -> dict:
    """用本地账号库的 id 建重登任务。

    密码与 TOTP 只在这一层从库里读出并直接交给重登服务（落库→内存），从不回传前端；
    前端只传 id，因此选中正常账号也不会有凭据经过浏览器。
    """
    from sqlalchemy import select

    from ..models import Account

    records: list[dict] = []
    skipped: list[str] = []
    with SessionLocal() as db:
        accounts = db.scalars(
            select(Account).where(Account.id.in_(payload.account_ids))
        ).all()
        by_id = {account.id: account for account in accounts}
        for account_id in payload.account_ids:
            account = by_id.get(account_id)
            if account is None:
                skipped.append(f"#{account_id} 不存在")
                continue
            email = str(account.email or "").strip().lower()
            if not email:
                skipped.append(f"#{account_id} 无邮箱")
                continue
            if not (account.password or ""):
                # 没有密码无法走协议登录，明确拒绝而不是让它稳定失败。
                skipped.append(f"#{account_id} 本地无密码")
                continue
            records.append(
                {
                    "email": email,
                    "password": account.password or "",
                    "totp_secret": account.totp_secret or "",
                }
            )
    if not records:
        raise JobError(422, "所选账号均无法重登：" + "；".join(skipped[:3]))

    proxy = payload.proxy.get_secret_value().strip() or str(
        settings.default_proxy or ""
    )
    result = await service.create_job(
        records,
        proxy=proxy,
        concurrency=payload.concurrency,
        timeout_s=payload.timeout_s,
    )
    if skipped:
        result = {**result, "skipped": skipped}
    return result


@router.post("/jobs/from-sub2api")
async def create_job_from_sub2api(
    payload: PullFromSub2API, service: AccountReloginService = Depends(get_service)
) -> dict:
    """从 Sub2API 拉错误账号 → 解析 `邮箱||密码||2FA` → 投递协议重登。

    凭据只在服务端流转：拉取、解析、交给重登服务（内存），不回传明文。
    返回里只有 email / 是否有密码 / 是否有 2FA / 跳过原因。
    """
    from ..services.sub2api import Sub2APIError
    from ..services.sub2api_error_puller import Sub2APIErrorAccountPuller

    proxy = payload.proxy.get_secret_value().strip() or str(
        settings.default_proxy or ""
    )
    puller = Sub2APIErrorAccountPuller(service=service)
    try:
        result = await puller.pull_and_queue(
            group_ids=payload.group_ids,
            include_all_groups=payload.include_all_groups,
            only_error=payload.only_error,
            extra_credentials=payload.extra_credentials.get_secret_value(),
            proxy=proxy,
            concurrency=payload.concurrency,
            limit=payload.limit,
            dry_run=payload.dry_run,
        )
    except Sub2APIError as exc:
        raise JobError(502, str(exc)) from exc
    return result.public()


@router.post("/jobs/preview-sub2api")
async def preview_sub2api(
    payload: PullFromSub2API, service: AccountReloginService = Depends(get_service)
) -> dict:
    """只拉取解析、不投递，用于先看清能识别出哪些账号。"""
    from ..services.sub2api import Sub2APIError
    from ..services.sub2api_error_puller import Sub2APIErrorAccountPuller

    puller = Sub2APIErrorAccountPuller(service=service)
    try:
        result = await puller.collect(
            group_ids=payload.group_ids,
            include_all_groups=payload.include_all_groups,
            only_error=payload.only_error,
            extra_credentials=payload.extra_credentials.get_secret_value(),
        )
    except Sub2APIError as exc:
        raise JobError(502, str(exc)) from exc
    return result.public()


@router.get("/jobs")
async def list_jobs(service: AccountReloginService = Depends(get_service)) -> dict:
    return service.list_jobs()
    return service.list_jobs()


@router.get("/jobs/{job_id}")
async def get_job(
    job_id: str, service: AccountReloginService = Depends(get_service)
) -> dict:
    return service.get_job(job_id)


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(
    job_id: str, service: AccountReloginService = Depends(get_service)
) -> dict:
    return await service.cancel_job(job_id)


@router.post("/jobs/{job_id}/items/{item_id}/credentials")
async def credentials(
    job_id: str, item_id: str, service: AccountReloginService = Depends(get_service)
) -> dict:
    return service.credentials(job_id, item_id)


@router.get("/auto-queue")
async def auto_queue(request: Request) -> dict:
    """异常账号自动重登队列的只读状态（不含任何凭据）。"""
    scheduler = getattr(request.app.state, "abnormal_relogin_scheduler", None)
    if scheduler is None:
        return {"enabled": False, "reason": "自动入队未启用或初始化失败"}
    return {"enabled": True, **scheduler.snapshot()}


@router.post("/jobs/{job_id}/items/{item_id}/relogin")
async def relogin_item(
    job_id: str, item_id: str, service: AccountReloginService = Depends(get_service)
) -> dict:
    """对任务里某个账号重新登录一次（新建任务，凭据由服务端从库里取）。

    两种来源都支持：
    - 任务是通过「从本地账号选号」建的：直接按邮箱回查库里的密码与 TOTP；
    - 任务是用手输凭据建的：库里若有该邮箱同样能取到，否则明确提示需要重新输入。
    凭据始终不经过浏览器。
    """
    from sqlalchemy import func, select

    from ..models import Account

    item = service._item(job_id, item_id)  # noqa: SLF001 - 同模块内部读取邮箱
    email = str(item.email or "").strip().lower()
    if not email:
        raise JobError(422, "该行没有邮箱，无法重新登录")

    with SessionLocal() as db:
        account = db.scalars(
            select(Account).where(func.lower(Account.email) == email)
        ).first()
        if account is None:
            raise JobError(404, "本地没有该账号，请重新手动输入登录凭据")
        if not (account.password or ""):
            raise JobError(422, "本地该账号没有密码，请重新手动输入登录凭据")
        records = [
            {
                "email": email,
                "password": account.password,
                "totp_secret": account.totp_secret or "",
            }
        ]

    proxy = str(settings.default_proxy or "")
    return await service.create_job(records, proxy=proxy, concurrency=1, timeout_s=90)


class RemoveLocal(BaseModel):
    """按邮箱幂等删除本地账号：有就删，没有也算成功。"""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=1, max_length=254)

    @field_validator("email")
    @classmethod
    def normalize(cls, value: str) -> str:
        return value.strip().lower()


@router.post("/remove-local")
def remove_local(payload: RemoveLocal) -> dict:
    """本地有这个账号就删，没有就跳过——调用方不需要先查是否存在。

    重复点击、账号已在别处被删、任务来自手输凭据而库里本来没有，都会得到
    同样的 `removed: false` 结果，而不是 404，避免前端把它当成失败。
    """
    from sqlalchemy import func, select

    from ..models import Account, AccountSub2APIUpload, HealthCheck, Registration

    email = payload.email
    with SessionLocal() as db:
        account = db.scalars(
            select(Account).where(func.lower(Account.email) == email)
        ).first()
        if account is None:
            return {"ok": True, "removed": False, "email": email, "reason": "本地无此账号"}
        account_id = account.id
        profile_path = account.profile_path or ""
        db.query(HealthCheck).filter(HealthCheck.account_id == account_id).delete()
        db.query(AccountSub2APIUpload).filter(
            AccountSub2APIUpload.account_id == account_id
        ).delete()
        db.query(Registration).filter(Registration.account_id == account_id).update(
            {"account_id": None}
        )
        db.delete(account)
        db.commit()

    if profile_path:
        from ..services.profile_lifecycle import (
            profile_has_runtime_lock,
            remove_profile_tree,
        )

        try:
            if not profile_has_runtime_lock(profile_path):
                remove_profile_tree(profile_path)
        except (OSError, ValueError):
            # 删除账号必须成功，即使残留 profile 目录删不掉（路径不在 DB 契约内）。
            pass
    return {"ok": True, "removed": True, "email": email, "account_id": account_id}


@router.post("/jobs/{job_id}/items/{item_id}/save")
async def save_credentials(
    job_id: str,
    item_id: str,
    service: AccountReloginService = Depends(get_service),
) -> dict:
    return await service.save_async(job_id, item_id)
