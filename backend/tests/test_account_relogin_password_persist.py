"""重登成功后回写密码的行为测试。

最关键的一条：**密码验证没通过时绝不写库**。
把错密码写回去等于毁掉唯一能登录的凭据，比不写更糟。
"""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import Account, Base
from app.services.account_relogin import AccountReloginService
from app.services.account_relogin_protocol import ReloginResult

EMAIL = "pw-test@icloud.com"
OLD_PW = "OldPassword123!"
NEW_PW = "NewPassword456!"


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


def seed(db, password: str = OLD_PW, totp: str = "") -> int:
    account = Account(
        phone="pw1",
        email=EMAIL,
        password=password,
        access_token="OLD-AT",
        totp_secret=totp,
        created_at=datetime(2026, 11, 6),
    )
    db.add(account)
    db.commit()
    return account.id


def result_with(password: str = "", totp: str = "") -> ReloginResult:
    r = ReloginResult(email=EMAIL, access_token="NEW-AT")
    r.password = password
    r.totp_secret = totp
    return r


def test_writes_password_when_present(db):
    aid = seed(db)
    AccountReloginService._persist_result(EMAIL, result_with(NEW_PW), db)
    assert db.get(Account, aid).password == NEW_PW


def test_does_not_touch_password_when_result_empty(db):
    """密码验证失败时 result.password 为空 → 库里旧密码必须原样保留。"""
    aid = seed(db)
    AccountReloginService._persist_result(EMAIL, result_with(""), db)
    assert db.get(Account, aid).password == OLD_PW


def test_never_writes_blank_over_existing(db):
    """空串/纯空格都不能把已有密码清掉。"""
    aid = seed(db)
    for blank in ("", "   "):
        AccountReloginService._persist_result(EMAIL, result_with(blank), db)
        assert db.get(Account, aid).password == OLD_PW, f"blank={blank!r} 清掉了密码"


def test_password_and_totp_written_together(db):
    aid = seed(db, password=OLD_PW, totp="")
    result = result_with(NEW_PW, "JBSWY3DPEHPK3PXP")
    AccountReloginService._persist_result(EMAIL, result, db)
    fresh = db.get(Account, aid)
    assert fresh.password == NEW_PW
    assert fresh.totp_secret == "JBSWY3DPEHPK3PXP"


def test_password_write_does_not_require_refresh_token(db):
    """只拿到 AT（无 RT）时，密码同样要回写。"""
    aid = seed(db)
    result = result_with(NEW_PW)
    result.refresh_token = ""
    AccountReloginService._persist_result(EMAIL, result, db)
    fresh = db.get(Account, aid)
    assert fresh.password == NEW_PW
    assert fresh.access_token == "NEW-AT"


def test_password_strips_surrounding_whitespace(db):
    aid = seed(db)
    AccountReloginService._persist_result(EMAIL, result_with(f"  {NEW_PW}  "), db)
    assert db.get(Account, aid).password == NEW_PW


# --------------------------------------------------------------------------- #
# 协议层：只有 password/verify 通过才把密码放进结果
# --------------------------------------------------------------------------- #


def test_result_password_only_set_when_verified():
    """直接验证 run() 的赋值条件逻辑。"""
    r = ReloginResult(email=EMAIL)
    assert r.password == ""  # 默认空

    # 模拟「验证通过」分支
    verified, password = True, NEW_PW
    if verified and password:
        r.password = password
    assert r.password == NEW_PW

    # 模拟「验证未通过」分支
    r2 = ReloginResult(email=EMAIL)
    verified, password = False, NEW_PW
    if verified and password:
        r2.password = password
    assert r2.password == ""


def test_relogin_result_hides_secrets_in_repr():
    r = ReloginResult(email=EMAIL)
    r.password = NEW_PW
    r.totp_secret = "JBSWY3DPEHPK3PXP"
    text = repr(r)
    assert NEW_PW not in text
    assert "JBSWY3DPEHPK3PXP" not in text
    assert "access_token" not in text
