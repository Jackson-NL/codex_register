"""账号状态两态口径测试：正常 / 异常（backend/app/services/account_status.py）。

覆盖三层同一口径：Python 判定、SQL 过滤（含 stats 聚合与 list 伪值）、以及
底层保留多值时对外仍只有两态这一约束。
"""
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.api import accounts as accounts_api
from app.api import stats as stats_api
from app.db import Base
from app.models import Account
from app.services.account_status import ABNORMAL, NORMAL, bucket, is_normal, status_case


def memory_session_factory():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine), engine


def _account(db, email, status):
    account = Account(phone=f"p_{email}", email=email, status=status, access_token="at")
    db.add(account)
    db.commit()
    return account


STATUSES = ["active", "cooling", "paused", "disabled", "unhealthy", "", "suspended"]


def test_two_bucket_split_of_every_underlying_status():
    """每个底层取值都恰好落进一个桶，且只有两个桶。"""
    assert {bucket(s) for s in STATUSES} == {NORMAL, ABNORMAL}
    assert [bucket(s) for s in STATUSES] == [NORMAL, NORMAL] + [ABNORMAL] * 5


def test_normal_bucket_is_exactly_active_and_cooling():
    assert is_normal("active") and is_normal("cooling")
    assert not is_normal("paused")
    assert not is_normal("disabled")


def test_unknown_status_fails_closed_to_abnormal():
    """未来新增的底层取值默认算异常，不需要改调用方。"""
    assert is_normal("some_brand_new_state") is False
    assert bucket(None) == ABNORMAL


def test_status_comparison_is_case_and_space_insensitive():
    assert is_normal("Active") and is_normal("  COOLING  ")
    factory, _ = memory_session_factory()
    db = factory()
    _account(db, "mixed@example.com", "Active")
    assert len(accounts_api.list_accounts(status=NORMAL, db=db)) == 1
    db.close()


def test_stats_reports_only_two_states_and_is_conserved():
    factory, _ = memory_session_factory()
    db = factory()
    for index, status in enumerate(STATUSES):
        _account(db, f"a{index}@example.com", status)

    payload = stats_api.get_stats(db)

    assert {"normal_accounts", "abnormal_accounts"} <= set(payload)
    # 旧的分类计数不再上报：同一字段被拆成多口径是本次要消除的问题。
    for legacy in ("active_accounts", "cooling", "paused", "unhealthy"):
        assert legacy not in payload
    assert payload["normal_accounts"] == 2  # active + cooling
    assert payload["abnormal_accounts"] == 5
    assert payload["normal_accounts"] + payload["abnormal_accounts"] == payload["total_accounts"] == len(STATUSES)
    db.close()


def test_list_accepts_two_state_pseudo_values():
    factory, _ = memory_session_factory()
    db = factory()
    for index, status in enumerate(STATUSES):
        _account(db, f"b{index}@example.com", status)

    normal = accounts_api.list_accounts(status=NORMAL, db=db)
    abnormal = accounts_api.list_accounts(status=ABNORMAL, db=db)

    assert {a.status for a in normal} == {"active", "cooling"}
    assert {a.status for a in abnormal} == {"paused", "disabled", "unhealthy", "", "suspended"}
    assert len(normal) + len(abnormal) == len(STATUSES)
    db.close()


def test_list_keeps_raw_status_filter_for_backwards_compatibility():
    """原有按底层具体取值过滤的行为保留（Go 网关同样保持这条兼容）。"""
    factory, _ = memory_session_factory()
    db = factory()
    _account(db, "one@example.com", "disabled")
    _account(db, "two@example.com", "active")

    assert len(accounts_api.list_accounts(status="disabled", db=db)) == 1
    assert len(accounts_api.list_accounts(status="all", db=db)) == 2
    assert len(accounts_api.list_accounts(db=db)) == 2
    db.close()


def test_status_case_matches_python_predicate():
    """SQL 表达式与 Python 判定必须同一口径，否则徽标与分布会互相矛盾。"""
    factory, _ = memory_session_factory()
    db = factory()
    for index, status in enumerate(STATUSES):
        _account(db, f"c{index}@example.com", status)

    sql_normal = {a.status for a in db.scalars(select(Account).where(status_case(NORMAL))).all()}
    sql_abnormal = {a.status for a in db.scalars(select(Account).where(status_case(ABNORMAL))).all()}
    py_normal = {s for s in STATUSES if is_normal(s)}
    assert sql_normal == py_normal
    assert sql_normal & sql_abnormal == set()
    assert sql_normal | sql_abnormal == set(STATUSES)
    db.close()


def test_sql_bucket_matches_python_for_blank_and_padded_values():
    """SQL 口径必须与 Python 判定逐值一致：空串、带空格、大小写差异都不掉桶。

    status 列 NOT NULL（ORM 传 None 会被列默认值补成 active），所以 coalesce()
    只是防御手工改库产生的脏值；这里用空串与" PAUSED "覆盖归一化行为。
    """
    assert Account.status.expression.nullable is False
    assert is_normal(None) is False  # Python 侧仍按异常兜底，不抛异常

    factory, _ = memory_session_factory()
    db = factory()
    _account(db, "blank@example.com", "")
    _account(db, "padded@example.com", " PAUSED ")
    _account(db, "mixed@example.com", "Cooling")

    normal = accounts_api.list_accounts(status=NORMAL, db=db)
    abnormal = accounts_api.list_accounts(status=ABNORMAL, db=db)

    assert {a.email for a in normal} == {"mixed@example.com"}  # 大小写不敏感
    assert {a.email for a in abnormal} == {"blank@example.com", "padded@example.com"}
    payload = stats_api.get_stats(db)
    assert (payload["normal_accounts"], payload["abnormal_accounts"]) == (1, 2)
    assert payload["normal_accounts"] + payload["abnormal_accounts"] == payload["total_accounts"]
    db.close()


def test_revoked_token_is_abnormal_even_when_jwt_not_expired():
    """上游吊销的 AT 不会改写 JWT 的 exp —— 必须靠「上次刷新失败」判出异常。

    实测：9 个账号的 AT 对上游返回 401 + code=token_revoked，但 JWT 仍写着
    「有效至 2026-11-08」。只校验 exp 会把它们当成正常（用户报的那个现象）。
    """
    from datetime import datetime, timedelta

    from app.services.account_status import health_of

    now = datetime(2026, 11, 4, 12, 0, 0)
    future = now + timedelta(days=4)  # exp 未过期

    # 未刷新过：按可用处理
    assert health_of(
        {"status": "active", "access_token": "at"}, expires_at=future, now=now
    ) == NORMAL
    # 刷新被上游拒绝（凭据失效）→ 即使 exp 未过，也判异常
    assert health_of(
        {
            "status": "active",
            "access_token": "at",
            "oauth_refresh_status": "failed",
            "oauth_refresh_error": "上游返回未授权，凭据可能已失效",
        },
        expires_at=future,
        now=now,
    ) == ABNORMAL
    # 巡检类失败（网络/额度/人机验证）不应影响可用性判断
    for benign in (
        "网络或代理错误，账号数据保持原样",
        "额度查询失败，账号信息保持原样",
        "上游要求人机验证或额外安全校验",
    ):
        assert health_of(
            {
                "status": "active",
                "access_token": "at",
                "oauth_refresh_status": "failed",
                "oauth_refresh_error": benign,
            },
            expires_at=future,
            now=now,
        ) == NORMAL, benign


def test_credential_fatal_error_markers():
    """错误文案 → 是否「凭据已失效」的分类必须稳定，避免误判把好号推去重登。"""
    from app.services.account_status import _is_credential_fatal

    fatal = [
        "上游返回未授权，凭据可能已失效",
        "Refresh Token 已失效，请重新登录",
        "token_revoked",
        "invalid_grant",
        "upstream_401",
    ]
    benign = [
        "",
        "网络或代理错误，账号数据保持原样",
        "额度查询失败，账号信息保持原样",
        "上游要求人机验证或额外安全校验",
        "上游接口返回错误",
    ]
    for text in fatal:
        assert _is_credential_fatal(text) is True, text
    for text in benign:
        assert _is_credential_fatal(text) is False, text


def test_credentials_usable_boundaries():
    """凭据可用性：过期 / 无 AT / 脏时间 → 不可用；无 exp → 按可用（非 JWT 场景）。"""
    from datetime import datetime, timedelta

    from app.services.account_status import credentials_usable

    now = datetime(2026, 11, 4, 12, 0, 0)
    assert credentials_usable("at", now + timedelta(days=1), now=now) is True
    assert credentials_usable("at", now - timedelta(days=1), now=now) is False
    assert credentials_usable("", now + timedelta(days=1), now=now) is False
    assert credentials_usable("at", None, now=now) is True
    assert credentials_usable("at", "not-a-date", now=now) is False


def test_health_requires_both_status_and_credentials():
    """核心口径：status 正常「且」凭据可用才算正常（用户报的那个矛盾的根因）。"""
    from datetime import datetime, timedelta

    from app.services.account_status import health_of

    now = datetime(2026, 11, 4, 12, 0, 0)
    future = now + timedelta(days=1)
    past = now - timedelta(days=1)

    # status=active 但 AT 过期 —— 以前算正常，现在必须异常
    assert health_of({"status": "active", "access_token": "at"}, expires_at=past, now=now) == ABNORMAL
    assert health_of({"status": "active", "access_token": "at"}, expires_at=future, now=now) == NORMAL
    # status 本身异常 —— 无论凭据如何都异常
    assert health_of({"status": "disabled", "access_token": "at"}, expires_at=future, now=now) == ABNORMAL
    # 无凭据 —— 异常
    assert health_of({"status": "active", "access_token": ""}, expires_at=None, now=now) == ABNORMAL


def test_stats_excludes_expired_credentials_from_normal():
    """stats 的 normal 必须排除「status 正常但 AT 已过期」的账号。"""
    from datetime import datetime, timedelta, timezone

    import jwt

    factory, _ = memory_session_factory()
    db = factory()

    def token(exp_at):
        return jwt.encode({"exp": int(exp_at.timestamp())}, "k" * 32, algorithm="HS256")

    future = datetime.now(timezone.utc) + timedelta(days=1)
    past = datetime.now(timezone.utc) - timedelta(days=1)

    fresh = Account(phone="p_fresh", email="fresh@example.com", status="active")
    fresh.access_token = token(future)
    stale = Account(phone="p_stale", email="stale@example.com", status="active")
    stale.access_token = token(past)
    off = Account(phone="p_off", email="off@example.com", status="disabled")
    off.access_token = token(future)
    for account in (fresh, stale, off):
        db.add(account)
    db.commit()

    payload = stats_api.get_stats(db)
    assert payload["total_accounts"] == 3
    assert payload["normal_accounts"] == 1      # 只有 fresh
    assert payload["abnormal_accounts"] == 2    # stale（过期）+ off（停用）
    db.close()
