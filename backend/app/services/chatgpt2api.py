from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from typing import Any
from urllib.parse import urljoin

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import Account, AccountChatGPT2ApiUpload, utcnow


RequestFn = Callable[..., Awaitable[httpx.Response]]


# 强制直连哨兵（与 Sub2API 同义）：gptGrok2api 无地区准入，默认直连即可。
CHATGPT2API_DIRECT_PROXY_ALIASES = {"direct", "none", "off", "no", "d"}


def resolve_chatgpt2api_proxy(explicit: str | None = None) -> str:
    """解析出口代理：显式配置 > 设置项；direct/none 等哨兵与空串都表示直连。"""
    raw = str(settings.chatgpt2api_proxy if explicit is None else explicit).strip()
    if raw.lower() in CHATGPT2API_DIRECT_PROXY_ALIASES:
        return ""
    return raw


def describe_chatgpt2api_http_error(status_code: int, body: str) -> str:
    """把非 2xx 响应翻译成可诊断文案；body 只用于辅助判断，不会拼进返回值。"""
    sample = str(body or "")[:2048]
    if status_code == 401:
        return "ChatGPT2API 返回 HTTP 401：认证失败，请检查管理员 Admin Key（X-API-Key）是否正确"
    if status_code == 403:
        hint = "账号导入 API 未启用或密钥无效" if "导入" in sample or "import" in sample.lower() else "拒绝访问"
        return f"ChatGPT2API 返回 HTTP 403：{hint}，请确认使用管理员 Admin Key"
    return f"ChatGPT2API 返回 HTTP {status_code}"


class ChatGPT2APIError(RuntimeError):
    """ChatGPT2API 请求错误；错误文本不得携带远端响应正文。"""

    def __init__(self, detail: str, *, status_code: int | None = None, fatal: bool = False):
        super().__init__(detail)
        self.status_code = status_code
        self.fatal = fatal


# ============================================================
# 上传状态（本地持久化 account_chatgpt2api_uploads）
# ============================================================

UPLOAD_STATUS_NOT_UPLOADED = "not_uploaded"
UPLOAD_STATUS_UPLOADED = "uploaded"
UPLOAD_STATUS_UP_TO_DATE = "up_to_date"
UPLOAD_STATUS_REPLACED = "replaced"
UPLOAD_STATUS_TOKEN_ERROR = "token_error"
UPLOAD_STATUS_ERROR = "error"

UPLOAD_STATUSES = {
    UPLOAD_STATUS_NOT_UPLOADED,
    UPLOAD_STATUS_UPLOADED,
    UPLOAD_STATUS_UP_TO_DATE,
    UPLOAD_STATUS_REPLACED,
    UPLOAD_STATUS_TOKEN_ERROR,
    UPLOAD_STATUS_ERROR,
}

# 视为「已同步」的状态：用于「只传未同步」过滤。
SYNCED_UPLOAD_STATUSES = {UPLOAD_STATUS_UPLOADED, UPLOAD_STATUS_UP_TO_DATE, UPLOAD_STATUS_REPLACED}

# 单次 import-api 请求携带的账号数上限；远端整批写 accounts.json，太大容易超时。
CHATGPT2API_IMPORT_CHUNK = 50
# DELETE /api/accounts 按 email 引用每次最多移除一条同名条目（远端
# resolveAccountRefTokens 首个命中即返回），重复条目靠多轮调用清理。
CHATGPT2API_MAX_DELETE_ROUNDS = 5


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _local_token_preview(token: str) -> str:
    """按远端 tokenPreview 的格式本地生成预览（前6位...后4位），用于状态表展示。"""
    token = token.strip()
    if len(token) <= 12:
        return "********"
    return f"{token[:6]}...{token[-4:]}"


def _preview_suffix(preview: str) -> str:
    preview = _as_text(preview)
    if "..." not in preview:
        return ""
    return preview.rsplit("...", 1)[-1]


def _preview_matches(preview: str, token: str) -> bool:
    """判断远端 token_preview 是否对应本地 token。

    远端列表把 token 脱敏成 `前6位...后4位`：JWT 前6位是通用的 header 前缀，
    真正有区分度的是后4位签名，因此只比后4位。token 过短时远端返回 `********`，
    无法比对，按不匹配处理（走删旧传新的安全路径）。
    """
    suffix = _preview_suffix(preview)
    token = token.strip()
    if not suffix or len(token) <= 12:
        return False
    return token[-4:] == suffix


def _chunked(items: list, size: int) -> Iterable[list]:
    for index in range(0, len(items), size):
        yield items[index:index + size]


def build_chatgpt2api_account_payload(account: Account) -> dict[str, Any]:
    """构造远端 import-api 接受的账号 payload。

    远端按 access_token 去重，字段名兼容 accessToken/token 等别名，这里统一用
    snake_case 规范名。本地 proxy 不上传：本地代理地址对远端通常不可达。
    """
    access_token = str(account.access_token or "").strip()
    if not access_token:
        raise ValueError("缺少 access_token，无法上传")
    payload: dict[str, Any] = {
        "access_token": access_token,
        "status": "正常",
        "enabled": True,
    }
    # 来源标识从配置读，禁止硬编码仓库名：远端会把 source_type 落库并可按它枚举。
    # 留空则整个字段不出现（不是发空串），避免污染远端统计口径。
    source_name = str(getattr(settings, "upstream_source_name", "") or "").strip()
    if source_name:
        payload["source_type"] = source_name
    email = str(account.email or "").strip()
    if email:
        payload["email"] = email
    optional = {
        "refresh_token": str(account.refresh_token or "").strip(),
        "id_token": str(account.id_token or "").strip(),
        "login_password": str(account.password or "").strip(),
        "two_factor_secret": str(account.totp_secret or "").strip(),
        "account_id": str(account.account_id or "").strip(),
        "user_id": str(account.user_id or "").strip(),
        "plan_type": str(account.plan_type or "").strip(),
    }
    payload.update({key: value for key, value in optional.items() if value})
    return payload


class ChatGPT2APIClient:
    def __init__(
        self,
        base_url: str,
        admin_key: str = "",
        timeout: float = 30,
        request: RequestFn | None = None,
        proxy: str = "",
    ):
        self.base_url = base_url.rstrip("/")
        self.admin_key = admin_key.strip()
        self.timeout = timeout
        self.proxy = str(proxy or "").strip()
        self._request_fn = request or self._request
        self._http_client: httpx.AsyncClient | None = None

    def _headers(self) -> dict[str, str]:
        if not self.admin_key:
            raise ChatGPT2APIError("未配置 ChatGPT2API 管理员 Admin Key", fatal=True)
        return {"X-API-Key": self.admin_key, "Content-Type": "application/json"}

    async def _request(self, method: str, url: str, headers: dict[str, str], json: dict | None = None) -> httpx.Response:
        if self._http_client is None or self._http_client.is_closed:
            kwargs: dict[str, Any] = {
                "timeout": self.timeout,
                "limits": httpx.Limits(max_connections=20, max_keepalive_connections=20, keepalive_expiry=30),
            }
            if self.proxy:
                kwargs["proxy"] = self.proxy
            self._http_client = httpx.AsyncClient(**kwargs)
        return await self._http_client.request(method, url, headers=headers, json=json)

    async def aclose(self) -> None:
        """释放实例级 HTTP 连接池；注入 request 函数时无需执行任何操作。"""
        if self._http_client is None:
            return
        client = self._http_client
        self._http_client = None
        await client.aclose()

    async def _call(self, method: str, path: str, body: dict | None = None) -> Any:
        if not self.base_url:
            raise ChatGPT2APIError("未配置 ChatGPT2API 地址", fatal=True)
        url = urljoin(f"{self.base_url}/", path.lstrip("/"))
        try:
            response = await self._request_fn(method, url, self._headers(), json=body)
        except ChatGPT2APIError:
            raise
        except Exception as error:  # noqa: BLE001
            if self.proxy:
                raise ChatGPT2APIError(
                    f"无法通过代理 {self.proxy} 连接 ChatGPT2API（{type(error).__name__}），请确认代理已启动",
                    fatal=True,
                ) from error
            raise ChatGPT2APIError(f"ChatGPT2API 请求失败（{type(error).__name__}）", fatal=True) from error
        if not 200 <= response.status_code < 300:
            text = ""
            try:
                text = str(response.text or "")
            except Exception:  # noqa: BLE001
                text = ""
            raise ChatGPT2APIError(
                describe_chatgpt2api_http_error(response.status_code, text),
                status_code=response.status_code,
                fatal=response.status_code in (401, 403),
            )
        try:
            return response.json()
        except (TypeError, ValueError) as error:
            raise ChatGPT2APIError("ChatGPT2API 返回格式无效") from error

    async def list_accounts(self, *, page_size: int = 500) -> list[dict[str, Any]]:
        """分页拉取远端全部账号（条目已由远端脱敏：token 只有 token_preview）。"""
        items: list[dict[str, Any]] = []
        page = 1
        while page <= 200:
            payload = await self._call("GET", f"/api/accounts?page={page}&page_size={page_size}")
            data = payload if isinstance(payload, dict) else {}
            page_items = data.get("items") or data.get("accounts") or []
            if not isinstance(page_items, list):
                raise ChatGPT2APIError("ChatGPT2API 账号列表响应格式无效")
            items.extend(item for item in page_items if isinstance(item, dict))
            try:
                total = int(data.get("total") if data.get("total") is not None else data.get("all_total") or 0)
            except (TypeError, ValueError):
                total = 0
            if not page_items or (total > 0 and len(items) >= total):
                break
            page += 1
        return items

    async def delete_accounts(self, refs: list[str]) -> dict[str, Any]:
        """按引用删除远端账号；远端接受 email / account_id / token 等引用形式。"""
        clean = [_as_text(ref) for ref in refs if _as_text(ref)]
        if not clean:
            return {"removed": 0, "errors": []}
        payload = await self._call("DELETE", "/api/accounts", {"tokens": clean})
        return payload if isinstance(payload, dict) else {"removed": 0, "errors": []}

    async def import_accounts(self, accounts: list[dict[str, Any]]) -> dict[str, Any]:
        """批量导入账号；远端按 access_token 去重，已存在的条目计入 skipped。"""
        if not accounts:
            return {"added": 0, "skipped": 0, "items": []}
        payload = await self._call("POST", "/api/accounts/import-api", {"accounts": accounts})
        if not isinstance(payload, dict):
            raise ChatGPT2APIError("ChatGPT2API 导入响应格式无效")
        return payload

    async def upload_accounts(
        self,
        accounts: list[Account],
        progress_callback: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """上传编排：远端比对 → 删旧 token 条目 → 分块导入。

        远端按 access_token 去重、列表脱敏出 token_preview，因此：
        - email 命中且 preview 后4位 == 本地 token 后4位 → up_to_date，不动远端
        - email 命中但 token 不同 → 循环 DELETE 该 email 的全部旧条目后重新导入
        - email 未命中 → 直接导入（token 去重兜底）
        """
        async def notify_progress(event: dict[str, Any]) -> None:
            if progress_callback is None:
                return
            try:
                await progress_callback(event)
            except Exception:  # noqa: BLE001
                # 进度上报不能影响实际上传结果。
                return

        # 1. 本地预检：缺 access_token 的账号直接判 token_error。
        pending: list[tuple[Account, str, str]] = []
        errors: list[dict[str, Any]] = []
        for account in accounts:
            email = str(account.email or "").strip()
            token = str(account.access_token or "").strip()
            if not token:
                error = "缺少 access_token，无法上传"
                errors.append({"account_id": account.id, "email": email, "error": error, "kind": "token_error"})
                await notify_progress(
                    {"account_id": account.id, "email": email, "status": "failed", "error": error}
                )
                continue
            pending.append((account, email, token))

        # 2. 拉远端账号，按 email 建 token_preview 索引；无可上传账号时不打远端。
        remote_items = await self.list_accounts() if pending else []
        previews_by_email: dict[str, list[str]] = {}
        remote_status_by_email: dict[str, str] = {}
        for item in remote_items:
            email_key = _as_text(item.get("email")).lower()
            if not email_key:
                continue
            preview = _as_text(item.get("token_preview"))
            if preview:
                previews_by_email.setdefault(email_key, []).append(preview)
            remote_status_by_email.setdefault(email_key, _as_text(item.get("status")))

        # 3. 逐账号决策：up_to_date 直接出结果；需导入的收集删除引用。
        results: list[dict[str, Any]] = []
        to_import: list[tuple[Account, str, str, str]] = []
        delete_emails: set[str] = set()
        residual_duplicates: list[str] = []
        for account, email, token in pending:
            email_key = email.strip().lower()
            entries = previews_by_email.get(email_key, [])
            matched_preview = next(
                (preview for preview in entries if _preview_matches(preview, token)),
                "",
            )
            if matched_preview:
                if len(entries) > 1:
                    # 同名多条目里还有旧 token 残留；无法按 preview 精确删除，
                    # 只记录提示，避免误删当前命中的条目。
                    residual_duplicates.append(email)
                results.append(
                    {
                        "account_id": account.id,
                        "email": email,
                        "action": UPLOAD_STATUS_UP_TO_DATE,
                        "token_preview": matched_preview,
                        "remote_status": remote_status_by_email.get(email_key, ""),
                    }
                )
                await notify_progress({"account_id": account.id, "email": email, "status": "success"})
                continue
            action = UPLOAD_STATUS_REPLACED if entries else UPLOAD_STATUS_UPLOADED
            # 无 email 的账号无法按引用删旧条目，只能依赖远端 token 去重。
            if entries and email_key:
                delete_emails.add(email_key)
            to_import.append((account, email, token, action))

        # 4. 删除待替换账号的全部旧条目（每轮每个引用至多移除一条）。
        deleted_remote = 0
        if delete_emails:
            for _ in range(CHATGPT2API_MAX_DELETE_ROUNDS):
                response = await self.delete_accounts(sorted(delete_emails))
                try:
                    removed = int(response.get("removed") or 0)
                except (TypeError, ValueError):
                    removed = 0
                deleted_remote += removed
                missing = {str(ref) for ref in (response.get("errors") or []) if _as_text(ref)}
                delete_emails -= missing
                if removed <= 0 or not delete_emails:
                    break

        # 5. 分块导入，块内任一失败整块计错（远端整批写文件，无法部分提交）。
        import_added = 0
        import_skipped = 0
        for chunk in _chunked(to_import, CHATGPT2API_IMPORT_CHUNK):
            payload_accounts = [build_chatgpt2api_account_payload(account) for account, _, _, _ in chunk]
            try:
                response = await self.import_accounts(payload_accounts)
                try:
                    import_added += int(response.get("added") or 0)
                    import_skipped += int(response.get("skipped") or 0)
                except (TypeError, ValueError):
                    pass
            except ChatGPT2APIError as error:
                for account, email, _, _ in chunk:
                    errors.append({"account_id": account.id, "email": email, "error": str(error), "kind": ""})
                    await notify_progress(
                        {"account_id": account.id, "email": email, "status": "failed", "error": str(error)}
                    )
                continue
            for account, email, token, action in chunk:
                results.append(
                    {
                        "account_id": account.id,
                        "email": email,
                        "action": action,
                        "token_preview": _local_token_preview(token),
                        "remote_status": "正常",
                    }
                )
                await notify_progress({"account_id": account.id, "email": email, "status": "success"})

        return {
            "count": len(accounts),
            "success": len(results),
            "failed": len(errors),
            "results": results,
            "errors": errors[:50],
            "remote_total": len(remote_items),
            "import_added": import_added,
            "import_skipped": import_skipped,
            "deleted_remote": deleted_remote,
            "residual_duplicates": residual_duplicates[:20],
        }


def chatgpt2api_client_from_settings(timeout: float | None = None, proxy: str | None = None) -> ChatGPT2APIClient:
    """按后端配置构造 ChatGPT2API 客户端，统一带出口代理语义。"""
    return ChatGPT2APIClient(
        base_url=settings.chatgpt2api_base_url,
        admin_key=settings.chatgpt2api_admin_key,
        timeout=settings.chatgpt2api_timeout if timeout is None else timeout,
        proxy=resolve_chatgpt2api_proxy(proxy),
    )


# ============================================================
# 本地上传状态过滤与落库
# ============================================================

def filter_chatgpt2api_upload_accounts(
    db: Session,
    accounts: list[Account],
    *,
    only_not_uploaded: bool = False,
    include_token_error: bool = False,
) -> tuple[list[Account], list[dict[str, Any]]]:
    """按本地持久化状态过滤本次要上传的账号，返回 (选中, 跳过明细)。"""
    account_ids = [account.id for account in accounts]
    status_by_account: dict[int, str] = {}
    if account_ids:
        rows = db.scalars(
            select(AccountChatGPT2ApiUpload).where(AccountChatGPT2ApiUpload.account_id.in_(account_ids))
        ).all()
        status_by_account = {row.account_id: row.status for row in rows}

    selected: list[Account] = []
    skipped: list[dict[str, Any]] = []
    for account in accounts:
        status = status_by_account.get(account.id, UPLOAD_STATUS_NOT_UPLOADED)
        if only_not_uploaded and status in SYNCED_UPLOAD_STATUSES:
            skipped.append(
                {
                    "account_id": account.id,
                    "email": str(account.email or ""),
                    "upload_status": "skipped",
                    "reason": "已同步过，被「只传未同步」过滤",
                }
            )
            continue
        if not include_token_error and status == UPLOAD_STATUS_TOKEN_ERROR:
            skipped.append(
                {
                    "account_id": account.id,
                    "email": str(account.email or ""),
                    "upload_status": "skipped",
                    "reason": "上次缺少 access_token，需勾选「包含 token_error 账号」",
                }
            )
            continue
        selected.append(account)
    return selected, skipped


def upsert_account_chatgpt2api_upload(
    db: Session,
    status_payload: dict[str, Any],
) -> AccountChatGPT2ApiUpload:
    """写入/更新一条本地上传状态：account_id 唯一，重复调用走更新。

    不主动 commit，由调用方（API 层）统一提交。
    """
    row = db.scalar(
        select(AccountChatGPT2ApiUpload).where(
            AccountChatGPT2ApiUpload.account_id == int(status_payload["account_id"])
        )
    )
    now = utcnow()
    if row is None:
        row = AccountChatGPT2ApiUpload(**status_payload)
        row.created_at = now
        row.updated_at = now
        db.add(row)
    else:
        for key, value in status_payload.items():
            setattr(row, key, value)
        row.updated_at = now
    db.flush()
    return row


def write_chatgpt2api_upload_status_rows(
    db: Session,
    accounts: list[Account],
    upload_result: dict[str, Any],
    *,
    missing_ids: Iterable[int] = (),
) -> None:
    """上传完成后按结果写/更新 account_chatgpt2api_uploads（每账号一行）。

    - results 的 action -> uploaded / up_to_date / replaced
    - errors kind=token_error -> token_error，其余 -> error
    - missing_ids（本地不存在）-> not_uploaded
    - 被过滤跳过的账号不在这里写状态（避免覆盖已有记录），由响应里的 skipped 展示
    """
    result_by_account: dict[int, dict[str, Any]] = {}
    for item in upload_result.get("results") or []:
        try:
            result_by_account[int(item.get("account_id"))] = item
        except (TypeError, ValueError):
            continue
    error_by_account: dict[int, dict[str, Any]] = {}
    for item in upload_result.get("errors") or []:
        try:
            error_by_account[int(item.get("account_id"))] = item
        except (TypeError, ValueError):
            continue

    now = utcnow()
    for account in accounts:
        email = str(account.email or "").strip().lower()
        entry = result_by_account.get(account.id)
        if entry is not None:
            action = str(entry.get("action") or UPLOAD_STATUS_UPLOADED)
            status = action if action in SYNCED_UPLOAD_STATUSES else UPLOAD_STATUS_UPLOADED
            upsert_account_chatgpt2api_upload(
                db,
                {
                    "account_id": account.id,
                    "email": email,
                    "status": status,
                    "token_preview": str(entry.get("token_preview") or ""),
                    "remote_status": str(entry.get("remote_status") or ""),
                    "last_error": "",
                    "uploaded_at": now if status in {UPLOAD_STATUS_UPLOADED, UPLOAD_STATUS_REPLACED} else None,
                    "verified_at": now,
                },
            )
            continue
        error_entry = error_by_account.get(account.id)
        if error_entry is not None:
            is_token_error = str(error_entry.get("kind") or "") == "token_error"
            upsert_account_chatgpt2api_upload(
                db,
                {
                    "account_id": account.id,
                    "email": email,
                    "status": UPLOAD_STATUS_TOKEN_ERROR if is_token_error else UPLOAD_STATUS_ERROR,
                    "token_preview": "",
                    "remote_status": "",
                    "last_error": str(error_entry.get("error") or "")[:500],
                    "uploaded_at": None,
                    "verified_at": now,
                },
            )
            continue
        # 请求了但结果/错误里都没有（理论上不会发生）：按未上传兜底。
        upsert_account_chatgpt2api_upload(
            db,
            {
                "account_id": account.id,
                "email": email,
                "status": UPLOAD_STATUS_NOT_UPLOADED,
                "token_preview": "",
                "remote_status": "",
                "last_error": "上传结果缺失",
                "uploaded_at": None,
                "verified_at": now,
            },
        )

    for account_id in missing_ids:
        account = db.get(Account, int(account_id)) if account_id else None
        if account is None:
            continue
        upsert_account_chatgpt2api_upload(
            db,
            {
                "account_id": account.id,
                "email": str(account.email or "").strip().lower(),
                "status": UPLOAD_STATUS_NOT_UPLOADED,
                "token_preview": "",
                "remote_status": "",
                "last_error": "本地账号不存在",
                "uploaded_at": None,
                "verified_at": now,
            },
        )


def summarize_chatgpt2api_upload_status(row: AccountChatGPT2ApiUpload | None) -> dict[str, Any]:
    """把账号的上传状态行折叠成账号列表展示用的摘要（不含 token 明文）。"""
    if row is None:
        return {"status": UPLOAD_STATUS_NOT_UPLOADED, "last_error": "", "token_preview": "", "uploaded_at": None}

    def iso(value):
        return value.isoformat() + "Z" if value is not None else None

    return {
        "status": row.status,
        "last_error": row.last_error,
        "token_preview": row.token_preview,
        "uploaded_at": iso(row.uploaded_at),
    }
