import asyncio
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..db import SessionLocal, get_db
from ..models import Account, AccountChatGPT2ApiUpload
from ..schemas import ChatGPT2APIUploadStatusOut
from ..services.chatgpt2api import (
    UPLOAD_STATUSES,
    ChatGPT2APIError,
    chatgpt2api_client_from_settings,
    filter_chatgpt2api_upload_accounts,
    write_chatgpt2api_upload_status_rows,
)

router = APIRouter()
_UPLOAD_JOBS: dict[str, dict[str, Any]] = {}


class ChatGPT2APIUploadBody(BaseModel):
    ids: list[int] = Field(min_length=1)
    # 只上传尚未同步过的账号（本地状态已是 uploaded/up_to_date/replaced 即跳过）。
    only_not_uploaded: bool = False
    # 是否把上次因缺少 access_token 失败的账号也重新上传。
    include_token_error: bool = False


async def _perform_chatgpt2api_upload(
    payload: ChatGPT2APIUploadBody,
    db: Session,
    *,
    selected: list[Account] | None = None,
    skipped: list[dict[str, Any]] | None = None,
    missing_ids: list[int] | None = None,
    progress_callback=None,
) -> dict[str, Any]:
    if selected is None:
        accounts = db.scalars(select(Account).where(Account.id.in_(payload.ids))).all()
        found_ids = {account.id for account in accounts}
        missing_ids = [account_id for account_id in payload.ids if account_id not in found_ids]
        if not accounts:
            raise HTTPException(404, "未找到可上传的账号")

        selected, skipped = filter_chatgpt2api_upload_accounts(
            db,
            accounts,
            only_not_uploaded=payload.only_not_uploaded,
            include_token_error=payload.include_token_error,
        )
    else:
        skipped = skipped or []
        missing_ids = missing_ids or []

    if not selected:
        return {
            "count": 0,
            "requested_count": len(payload.ids),
            "success": 0,
            "failed": 0,
            "results": [],
            "errors": [],
            "skipped": skipped,
            "message": "所选账号均无需上传（已同步或被过滤规则跳过）",
        }

    client = chatgpt2api_client_from_settings()
    upload_kwargs: dict[str, Any] = {}
    if progress_callback is not None:
        upload_kwargs["progress_callback"] = progress_callback
    try:
        result = await client.upload_accounts(selected, **upload_kwargs)
    except ChatGPT2APIError as error:
        raise HTTPException(502, str(error)) from error
    finally:
        close = getattr(client, "aclose", None)
        if close is not None:
            await close()

    # 上传成功/失败后立即写入/更新本地状态表（幂等 upsert）
    write_chatgpt2api_upload_status_rows(
        db,
        selected,
        result,
        missing_ids=missing_ids,
    )
    db.commit()
    errors = list(result.get("errors") or [])
    errors.extend(
        {"account_id": account_id, "email": "", "error": "本地账号不存在", "kind": ""}
        for account_id in missing_ids
    )
    return {
        **result,
        "requested_count": len(payload.ids),
        "skipped": skipped,
        "errors": errors[:50],
    }


def _upload_job_snapshot(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": job["job_id"],
        "status": job["status"],
        "total": job["total"],
        "processed": job["processed"],
        "success": job["success"],
        "failed": job["failed"],
        "current_account_id": job.get("current_account_id"),
        "current_email": job.get("current_email", ""),
        "error": job.get("error", ""),
        "result": job.get("result"),
    }


async def _run_chatgpt2api_upload_job(job_id: str) -> None:
    job = _UPLOAD_JOBS.get(job_id)
    if not job:
        return
    job["status"] = "running"
    db = SessionLocal()

    async def progress_callback(event: dict[str, Any]) -> None:
        job["current_account_id"] = event.get("account_id")
        job["current_email"] = str(event.get("email") or "")
        if event.get("status") not in {"success", "failed"}:
            return
        job["processed"] += 1
        if event["status"] == "success":
            job["success"] += 1
        else:
            job["failed"] += 1

    try:
        selected = db.scalars(select(Account).where(Account.id.in_(job["selected_ids"]))).all()
        result = await _perform_chatgpt2api_upload(
            job["payload"],
            db,
            selected=selected,
            skipped=job["skipped"],
            missing_ids=job["missing_ids"],
            progress_callback=progress_callback,
        )
        job["result"] = result
        # 过滤为空时没有账号事件，任务仍然是正常完成。
        job["processed"] = job["total"]
        job["success"] = result.get("success", job["success"])
        job["failed"] = result.get("failed", job["failed"])
        job["status"] = "completed"
    except HTTPException as error:
        job["status"] = "failed"
        job["error"] = str(error.detail)
    except Exception:  # noqa: BLE001
        job["status"] = "failed"
        job["error"] = "上传任务失败"
    finally:
        db.close()


@router.post("/upload")
async def upload_to_chatgpt2api(payload: ChatGPT2APIUploadBody, db: Session = Depends(get_db)):
    return await _perform_chatgpt2api_upload(payload, db)


@router.post("/upload/jobs")
async def create_chatgpt2api_upload_job(payload: ChatGPT2APIUploadBody, db: Session = Depends(get_db)):
    accounts = db.scalars(select(Account).where(Account.id.in_(payload.ids))).all()
    found_ids = {account.id for account in accounts}
    missing_ids = [account_id for account_id in payload.ids if account_id not in found_ids]
    if not accounts:
        raise HTTPException(404, "未找到可上传的账号")
    selected, skipped = filter_chatgpt2api_upload_accounts(
        db,
        accounts,
        only_not_uploaded=payload.only_not_uploaded,
        include_token_error=payload.include_token_error,
    )
    job_id = uuid.uuid4().hex
    job = {
        "job_id": job_id,
        "status": "pending",
        "total": len(selected),
        "processed": 0,
        "success": 0,
        "failed": 0,
        "current_account_id": None,
        "current_email": "",
        "error": "",
        "result": None,
        "payload": payload,
        "selected_ids": [account.id for account in selected],
        "skipped": skipped,
        "missing_ids": missing_ids,
    }
    _UPLOAD_JOBS[job_id] = job
    job["task"] = asyncio.create_task(_run_chatgpt2api_upload_job(job_id))
    return _upload_job_snapshot(job)


@router.get("/upload/jobs/{job_id}")
def get_chatgpt2api_upload_job(job_id: str):
    job = _UPLOAD_JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "ChatGPT2API 上传任务不存在")
    return _upload_job_snapshot(job)


@router.get("/upload-status", response_model=dict)
def list_chatgpt2api_upload_status(
    status: str = "all",
    q: str = "",
    account_id: int | None = None,
    page: int = 1,
    page_size: int = 20,
    db: Session = Depends(get_db),
):
    """分页查询本地持久化的 ChatGPT2API 上传状态（按 account / status / 关键词筛选）。"""
    if status not in ("all", *UPLOAD_STATUSES):
        raise HTTPException(400, f"无效的 status 值: {status}（可选: all/{'/'.join(sorted(UPLOAD_STATUSES))}）")

    qs = select(AccountChatGPT2ApiUpload)
    if account_id is not None:
        if account_id <= 0:
            raise HTTPException(400, "account_id 必须为正整数")
        qs = qs.where(AccountChatGPT2ApiUpload.account_id == account_id)
    if status != "all":
        qs = qs.where(AccountChatGPT2ApiUpload.status == status)
    if q:
        keyword = f"%{q.strip()}%"
        conditions = [AccountChatGPT2ApiUpload.email.like(keyword), AccountChatGPT2ApiUpload.token_preview.like(keyword)]
        if q.strip().isdigit():
            conditions.append(AccountChatGPT2ApiUpload.account_id == int(q.strip()))
        qs = qs.where(or_(*conditions))

    count_qs = select(func.count()).select_from(AccountChatGPT2ApiUpload)
    if qs.whereclause is not None:
        count_qs = count_qs.where(qs.whereclause)
    total = db.scalar(count_qs) or 0
    page = max(1, page)
    page_size = max(1, min(page_size, 200))
    rows = db.scalars(
        qs.order_by(AccountChatGPT2ApiUpload.updated_at.desc(), AccountChatGPT2ApiUpload.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return {
        "items": [ChatGPT2APIUploadStatusOut.model_validate(row) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "status": status,
    }


@router.get("/remote-accounts")
async def list_chatgpt2api_remote_accounts(q: str = ""):
    """透传远端账号列表（远端已脱敏 token），用于核对上传结果与排查重复条目。"""
    client = chatgpt2api_client_from_settings()
    try:
        items = await client.list_accounts()
    except ChatGPT2APIError as error:
        raise HTTPException(502, str(error)) from error
    finally:
        close = getattr(client, "aclose", None)
        if close is not None:
            await close()
    keyword = q.strip().lower()
    if keyword:
        items = [
            item for item in items
            if keyword in str(item.get("email") or "").lower()
            or keyword in str(item.get("token_preview") or "").lower()
            or keyword in str(item.get("account_id") or "").lower()
        ]
    return {"total": len(items), "items": items}
