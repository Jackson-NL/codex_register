"""账号批量删除（POST /api/accounts/batch action=delete）的回归测试。

背景：前端 BatchActionBar 长期只有暂停/恢复/打标签/上传四个按钮，
Accounts.jsx 里的 doBatchDelete 与 confirmDelete(kind="batch") 虽已存在却
无入口；后端 /accounts/batch 也只认 pause/resume。本文件锁定补齐后的契约。
"""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import Base, get_db
from app.main import app
from app.models import Account, AccountSub2APIUpload, HealthCheck, Registration


@pytest.fixture()
def client(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'batchdelete.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        c.session_factory = TestingSession  # type: ignore[attr-defined]
        yield c
    app.dependency_overrides.clear()
    engine.dispose()


def _mk_account(session, suffix: str, **kwargs) -> Account:
    acc = Account(
        email=f"batchdel-{suffix}@example.invalid",
        phone=f"batchdel_{suffix}",
        password="",
        access_token="",
        refresh_token="",
        id_token="",
        account_id="",
        user_id="",
        plan_type="free",
        proxy="",
        profile_path="",
        status="active",
        note="",
        tag="",
    )
    for k, v in kwargs.items():
        setattr(acc, k, v)
    session.add(acc)
    session.commit()
    session.refresh(acc)
    return acc


def test_batch_delete_removes_all_selected_accounts(client):
    session = client.session_factory()
    ids = [_mk_account(session, f"a{i}").id for i in range(3)]
    session.close()

    resp = client.post("/api/accounts/batch", json={"ids": ids, "action": "delete"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["count"] == 3
    assert sorted(body["ids"]) == sorted(ids)
    session = client.session_factory()
    remaining = session.query(Account).filter(Account.id.in_(ids)).count()
    session.close()
    assert remaining == 0


def test_batch_delete_cascades_related_rows(client):
    session = client.session_factory()
    acc = _mk_account(session, "cascade")
    session.add(HealthCheck(account_id=acc.id))
    session.add(AccountSub2APIUpload(account_id=acc.id, group_id=1))
    reg = Registration(account_id=acc.id)
    session.add(reg)
    session.commit()
    acc_id, reg_id = acc.id, reg.id
    session.close()

    resp = client.post("/api/accounts/batch", json={"ids": [acc_id], "action": "delete"})

    assert resp.status_code == 200
    session = client.session_factory()
    assert session.query(HealthCheck).filter(HealthCheck.account_id == acc_id).count() == 0
    assert session.query(AccountSub2APIUpload).filter(
        AccountSub2APIUpload.account_id == acc_id
    ).count() == 0
    # 注册记录保留，只解绑
    assert session.get(Registration, reg_id).account_id is None
    session.close()


def test_batch_delete_partial_ids_only_deletes_existing(client):
    session = client.session_factory()
    acc = _mk_account(session, "partial")
    acc_id = acc.id
    session.close()

    resp = client.post("/api/accounts/batch", json={"ids": [acc_id, 999999], "action": "delete"})

    assert resp.status_code == 200
    assert resp.json()["count"] == 1
    session = client.session_factory()
    assert session.get(Account, acc_id) is None
    session.close()


def test_batch_delete_rejects_empty_ids(client):
    resp = client.post("/api/accounts/batch", json={"ids": [], "action": "delete"})

    assert resp.status_code == 404


def test_batch_delete_unknown_ids_returns_404(client):
    resp = client.post("/api/accounts/batch", json={"ids": [123456], "action": "delete"})

    assert resp.status_code == 404


def test_batch_pause_still_works(client):
    """确认新增 delete 分支没有破坏既有的 pause/resume。"""
    session = client.session_factory()
    acc = _mk_account(session, "pause")
    acc_id = acc.id
    session.close()

    resp = client.post("/api/accounts/batch", json={"ids": [acc_id], "action": "pause"})

    assert resp.status_code == 200
    assert resp.json()["status"] == "paused"
    session = client.session_factory()
    assert session.get(Account, acc_id).status == "paused"
    session.close()


def test_batch_unknown_action_rejected(client):
    session = client.session_factory()
    acc = _mk_account(session, "unknown")
    acc_id = acc.id
    session.close()

    resp = client.post("/api/accounts/batch", json={"ids": [acc_id], "action": "explode"})

    assert resp.status_code == 400
