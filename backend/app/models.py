from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .config import settings
from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    phone: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    email: Mapped[str] = mapped_column(String(128), default="", index=True)
    password: Mapped[str] = mapped_column(String(128), default="")
    access_token: Mapped[str] = mapped_column(Text, default="")
    refresh_token: Mapped[str] = mapped_column(Text, default="")
    id_token: Mapped[str] = mapped_column(Text, default="")
    account_id: Mapped[str] = mapped_column(String(128), default="")
    user_id: Mapped[str] = mapped_column(String(128), default="")
    plan_type: Mapped[str] = mapped_column(String(32), default="free")
    totp_secret: Mapped[str] = mapped_column(Text, default="")
    proxy: Mapped[str] = mapped_column(String(512), default="")
    profile_path: Mapped[str] = mapped_column(String(512), default="")
    # Profile 生命周期元数据：用于判断是否仍需保留浏览器登录态及清理来源。
    profile_source: Mapped[str] = mapped_column(String(32), default="unknown", index=True)
    profile_last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    warmup_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")
    # 批次/来源标签（如 pre-fix-20260823 / post-fix-20260823），用于区分风控修复前后的账号
    tag: Mapped[str] = mapped_column(String(64), default="", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_check_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    oauth_refresh_status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    oauth_refresh_error: Mapped[str] = mapped_column(Text, default="")
    oauth_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    quota_status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    quota_error: Mapped[str] = mapped_column(Text, default="")
    quota_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    quota_json: Mapped[str] = mapped_column(Text, default="")
    mail_provider: Mapped[str] = mapped_column(String(32), default="unknown", index=True)


class Registration(Base):
    """浏览器自动注册任务（邮箱 + 2FA）"""

    __tablename__ = "registrations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending/running/debug_waiting/success/failed/canceled
    proxy: Mapped[str] = mapped_column(String(512), default="")
    headless: Mapped[bool] = mapped_column(default=True)
    debug_mode: Mapped[bool] = mapped_column(default=False)
    debug_trace: Mapped[bool] = mapped_column(default=False)
    bind_totp: Mapped[bool] = mapped_column(default=True)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id"), nullable=True)
    batch_id: Mapped[int | None] = mapped_column(ForeignKey("batches.id"), nullable=True)
    error: Mapped[str] = mapped_column(Text, default="")
    result_json: Mapped[str] = mapped_column(Text, default="")
    logs_json: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    gmail_alias: Mapped[str] = mapped_column(String(128), default="")
    gmail_mail_id: Mapped[str] = mapped_column(String(64), default="")
    mail_provider: Mapped[str] = mapped_column(String(32), default="unknown")


class Batch(Base):
    """批量注册任务：普通模式按尝试数，Gmail 模式按主邮箱订单数完成。"""

    __tablename__ = "batches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    status: Mapped[str] = mapped_column(String(16), default="running", index=True)  # running/completed/canceled
    target: Mapped[int] = mapped_column(Integer, default=1)
    concurrency: Mapped[int] = mapped_column(Integer, default=1)
    proxy: Mapped[str] = mapped_column(String(512), default="")
    headless: Mapped[bool] = mapped_column(default=True)
    debug_mode: Mapped[bool] = mapped_column(default=False)
    debug_trace: Mapped[bool] = mapped_column(default=False)
    bind_totp: Mapped[bool] = mapped_column(default=True)
    gmail_mode: Mapped[bool] = mapped_column(default=False)
    succeeded: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    gmail_orders_completed: Mapped[int] = mapped_column(Integer, default=0)
    logs_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AccountSub2APIUpload(Base):
    """Sub2API 上传状态（本地持久化）：按 account + group 唯一记录每个账号在每个分组的远端状态。

    status 取值：
    - not_uploaded   远端未找到该账号（或本地缺少可上传凭据，见 last_error）
    - uploaded       远端存在且已保存 access_token
    - uploaded_error 本地/远端有缺失导致上传不完整（本地缺 token 或上传过程报错）
    - token_error    远端存在但无 access_token（Sub2API 会报 No access token available）
    - remote_error   远端账号自身报错（error_text 非空）
    - group_mismatch 远端存在但不在目标分组
    """

    __tablename__ = "account_sub2api_uploads"
    __table_args__ = (
        UniqueConstraint("account_id", "group_id", name="uq_account_sub2api_uploads_account_group"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    email: Mapped[str] = mapped_column(String(128), default="", index=True)
    remote_id: Mapped[str] = mapped_column(String(128), default="")
    group_id: Mapped[int] = mapped_column(Integer, index=True)
    group_name: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(String(24), default="not_uploaded", index=True)
    remote_status: Mapped[str] = mapped_column(String(64), default="")
    remote_error: Mapped[str] = mapped_column(Text, default="")
    has_access_token: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    has_refresh_token: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    remote_concurrency: Mapped[int | None] = mapped_column(Integer, nullable=True)
    remote_load_factor: Mapped[int | None] = mapped_column(Integer, nullable=True)
    uploaded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class AccountChatGPT2ApiUpload(Base):
    """ChatGPT2API（gptGrok2api）上传状态（本地持久化）：单实例、每账号一行。

    status 取值：
    - not_uploaded   从未同步（或本地账号不存在）
    - uploaded       本次通过 import-api 新写入远端
    - up_to_date     远端已有相同 access_token（token_preview 后缀比对命中），无需改动
    - replaced       远端旧 token 条目已删除并重新导入新 token
    - token_error    本地缺少 access_token，无法上传
    - error          上传过程报错（删除/导入 HTTP 失败等，见 last_error）
    """

    __tablename__ = "account_chatgpt2api_uploads"
    __table_args__ = (
        UniqueConstraint("account_id", name="uq_account_chatgpt2api_uploads_account"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    email: Mapped[str] = mapped_column(String(128), default="", index=True)
    status: Mapped[str] = mapped_column(String(24), default="not_uploaded", index=True)
    # 远端把 token 脱敏成 token_preview（前6位...后4位）；比对只能靠后4位。
    # 这里保存命中/写入时使用的 preview，便于人工核对。
    token_preview: Mapped[str] = mapped_column(String(64), default="")
    remote_status: Mapped[str] = mapped_column(String(64), default="")
    last_error: Mapped[str] = mapped_column(Text, default="")
    uploaded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class GmailSession(Base):
    """SMSBower Mail 临时 Gmail 会话：租一次可复用多次注册。"""

    __tablename__ = "gmail_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    base_email: Mapped[str] = mapped_column(String(128), default="")
    mail_id: Mapped[str] = mapped_column(String(64), default="")
    alias_counter: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active/expired
    # 本地兜底上限（真实可收码次数由 SMSBower 决定），与 settings 同源避免两处漂移。
    max_aliases: Mapped[int] = mapped_column(Integer, default=lambda: settings.smsbower_gmail_alias_ceiling)
    otp_timeout_streak: Mapped[int] = mapped_column(Integer, default=0)  # 连续未收到验证码次数
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expired_reason: Mapped[str] = mapped_column(String(256), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class CustomMailbox(Base):
    """自定义邮箱池地址的持久化使用状态。

    status 状态机：unused → in_use → used / failed；disabled 为人工停用。
    - in_use 带租约（lease_owner/lease_expires_at），进程崩溃后由收敛器回收；
    - failed 带 reason_code：pre_submit（可证明未消费，自动回收）/ unknown（保守）；
    - used 带凭据快照（account_id/has_refresh_token），区分"完整"与"仅 AT"。
    """

    __tablename__ = "custom_mailboxes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    address: Mapped[str] = mapped_column(String(256), unique=True, index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    status: Mapped[str] = mapped_column(String(16), default="unused", index=True)  # unused/in_use/used/failed/disabled
    allocated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    # ---------- v2 生命周期字段 ----------
    reason_code: Mapped[str] = mapped_column(String(32), default="", index=True)
    lease_owner: Mapped[str] = mapped_column(String(64), default="")
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    recycle_count: Mapped[int] = mapped_column(Integer, default=0)
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    has_refresh_token: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    credential_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class UiSetting(Base):
    """前端设置 JSON 持久化（按 key 存整组配置）"""

    __tablename__ = "ui_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="{}")


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    phone: Mapped[str] = mapped_column(String(32), default="")
    country: Mapped[int] = mapped_column(Integer, default=33)
    proxy: Mapped[str] = mapped_column(String(512), default="")
    concurrency_group: Mapped[str] = mapped_column(String(64), default="default")
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SmsActivation(Base):
    __tablename__ = "sms_activations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id"), nullable=True)
    activation_id: Mapped[str] = mapped_column(String(64), index=True)
    phone: Mapped[str] = mapped_column(String(32), default="")
    service: Mapped[str] = mapped_column(String(16), default="dr")
    status: Mapped[str] = mapped_column(String(32), default="")
    cost: Mapped[float] = mapped_column(Float, default=0.0)
    raw: Mapped[str] = mapped_column(Text, default="")


class OAuthLog(Base):
    """OAuth 实时日志持久化：emit_log(oauth 来源) 落库，重启不丢，可回溯查询。"""
    __tablename__ = "oauth_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, index=True)
    ts: Mapped[str] = mapped_column(String(16), default="")
    msg: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Proxy(Base):
    __tablename__ = "proxies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    url: Mapped[str] = mapped_column(String(512), unique=True, index=True)
    country: Mapped[str] = mapped_column(String(16), default="")
    status: Mapped[str] = mapped_column(String(16), default="ok", index=True)
    used_count: Mapped[int] = mapped_column(Integer, default=0)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class HealthCheck(Base):
    __tablename__ = "health_checks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    check_type: Mapped[str] = mapped_column(String(16), default="register")
    result: Mapped[str] = mapped_column(String(16), default="ok")
    detail: Mapped[str] = mapped_column(Text, default="")
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class IcloudExhaustedRoot(Base):
    """iCloud 分裂模式：被 OpenAI 判定「账号可能已存在」而耗尽的主邮箱 root。

    持久化保证进程重启后仍跳过该邮箱的全部别名——内存集合重启即忘，
    会导致同一个烧毁的基础邮箱被反复取出、反复撞同一堵墙。
    """

    __tablename__ = "icloud_exhausted_roots"

    root: Mapped[str] = mapped_column(String(255), primary_key=True)
    marked_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class IcloudKnownRegistered(Base):
    """iCloud：已确认「账号已注册」的邮箱地址（密码阶段被甩到登录页）。

    与 accounts 表的区别：accounts 只记*我们注册成功*的账号；本表记
    *池里取到才发现已有账号*的地址——不记的话每次轮询都会重新取出、
    重新烧一轮浏览器会话（10 分钟分配窗一过就复发）。
    """

    __tablename__ = "icloud_known_registered"

    email: Mapped[str] = mapped_column(String(255), primary_key=True)
    marked_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class IcloudCodeTimeout(Base):
    """iCloud：等验证码超时的邮箱地址（收信 API 收不到码）。

    单次超时即永久跳过（用户明确选择）：共享池环境下这类地址反复中招，
    10 分钟分配窗挡不住跨批次复发，每复发一次白烧一个浏览器会话 + 3 分钟。
    只标地址本身，不连带 root。
    """

    __tablename__ = "icloud_code_timeouts"

    email: Mapped[str] = mapped_column(String(255), primary_key=True)
    marked_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
