"""重登成功后 2FA 回写账号库的行为测试。

覆盖三条安全边界：
  1. 库里没有密钥 → 写入本次使用的密钥
  2. 库里已有相同密钥 → 幂等，不报错
  3. 库里已有不同密钥 → 保留原值，不覆盖
  4. 输入不是合法 Base32 → 不写入（避免把密码/验证码当密钥）
"""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import Account, Base
from app.services.account_relogin import (
    AccountReloginService,
    _normalize_totp_secret,
)
from app.services.account_relogin_protocol import ReloginResult

SECRET = "JBSWY3DPEHPK3PXP"
OTHER = "KRSXG5CTMVRXEZLU"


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


def make_result(totp_secret: str = SECRET, **overrides) -> ReloginResult:
    result = ReloginResult(
        email="totp-test@icloud.com",
        access_token="AT-VALUE",
        refresh_token="",
        id_token="",
    )
    result.totp_secret = totp_secret
    for key, value in overrides.items():
        setattr(result, key, value)
    return result


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (SECRET, SECRET),
        ("jbswy3dp ehpk3pxp", SECRET),
        ("JBSWY3DP-EHPK3PXP", SECRET),
        ("JBSWY3DPEHPK3PXP====", SECRET),
        (f"otpauth://totp/x?secret={SECRET}&issuer=y", SECRET),
        ("", ""),
        ("123456", ""),          # 6 位验证码，不是密钥
        ("my-password!", ""),    # 密码
        ("abc", ""),             # 太短
    ],
)
def test_normalize_totp_secret(raw, expected):
    assert _normalize_totp_secret(raw) == expected


def test_writes_totp_when_account_has_none(db):
    account = Account(
        phone="p1",
        email="totp-test@icloud.com",
        access_token="OLD-AT",
        totp_secret="",
        created_at=datetime(2026, 11, 6),
    )
    db.add(account)
    db.commit()

    account_id = AccountReloginService._persist_result(
        "totp-test@icloud.com", make_result(), db
    )

    fresh = db.get(Account, account_id)
    assert fresh.totp_secret == SECRET
    assert fresh.access_token == "AT-VALUE"


def test_keeps_existing_totp_when_identical(db):
    account = Account(
        phone="p2",
        email="totp-test@icloud.com",
        access_token="OLD-AT",
        totp_secret=SECRET,
        created_at=datetime(2026, 11, 6),
    )
    db.add(account)
    db.commit()

    account_id = AccountReloginService._persist_result(
        "totp-test@icloud.com", make_result(SECRET), db
    )

    assert db.get(Account, account_id).totp_secret == SECRET


def test_does_not_overwrite_different_totp(db):
    """库里已有不同密钥时不覆盖——换绑 2FA 需要人工确认。"""
    account = Account(
        phone="p3",
        email="totp-test@icloud.com",
        access_token="OLD-AT",
        totp_secret=OTHER,
        created_at=datetime(2026, 11, 6),
    )
    db.add(account)
    db.commit()

    account_id = AccountReloginService._persist_result(
        "totp-test@icloud.com", make_result(SECRET), db
    )

    assert db.get(Account, account_id).totp_secret == OTHER


def test_ignores_invalid_totp_input(db):
    """误把密码/验证码填进密钥框时，绝不能写库。"""
    account = Account(
        phone="p4",
        email="totp-test@icloud.com",
        access_token="OLD-AT",
        totp_secret="",
        created_at=datetime(2026, 11, 6),
    )
    db.add(account)
    db.commit()

    account_id = AccountReloginService._persist_result(
        "totp-test@icloud.com", make_result("123456"), db
    )

    assert db.get(Account, account_id).totp_secret == ""


def test_does_not_clear_totp_when_result_has_none(db):
    """本次没传密钥时，不能把库里已有的密钥清空。"""
    account = Account(
        phone="p5",
        email="totp-test@icloud.com",
        access_token="OLD-AT",
        totp_secret=SECRET,
        created_at=datetime(2026, 11, 6),
    )
    db.add(account)
    db.commit()

    account_id = AccountReloginService._persist_result(
        "totp-test@icloud.com", make_result(""), db
    )

    assert db.get(Account, account_id).totp_secret == SECRET


def test_totp_written_even_when_only_at_obtained(db):
    """只拿到 AT（无 RT）时也要回写 2FA，否则下次还得手输。"""
    account = Account(
        phone="p6",
        email="totp-test@icloud.com",
        access_token="OLD-AT",
        totp_secret="",
        created_at=datetime(2026, 11, 6),
    )
    db.add(account)
    db.commit()

    result = make_result(SECRET, refresh_token="")
    account_id = AccountReloginService._persist_result(
        "totp-test@icloud.com", result, db
    )

    fresh = db.get(Account, account_id)
    assert fresh.totp_secret == SECRET
    assert fresh.access_token == "AT-VALUE"
