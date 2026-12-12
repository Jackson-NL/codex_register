"""注册记录删除（DELETE /registrations/{id} 与 POST /registrations/batch-delete）回归测试。

背景：注册记录页只有「日志 / 复制 / 凭据」三个按钮，没有任何删除入口，
后端也缺 DELETE 接口，导致失败记录只能永久堆积（实测库里有 4520 条）。

本文件锁定补齐后的契约：
  * 单条删除、批量删除都能真删掉记录；
  * 只删注册记录，绝不动 accounts（账号是产物）；
  * 运行中的任务拒绝删除（409），避免后台 worker 失去轨迹；
  * 空 ids / 非法 ids / 不存在的 id 分别返回 400 / 404。
"""

import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.api import registrations as reg_api
from app.db import Base, get_db
from app.models import Account, Registration


@pytest.fixture()
def client(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'regdel.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    app = FastAPI()
    # 真实前缀是 /api/registrations（api_router 挂在 /api 下）
    app.include_router(reg_api.router, prefix="/api/registrations")

    def override():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override
    with TestClient(app) as c:
        c.session_factory = Session  # type: ignore[attr-defined]
        yield c
    app.dependency_overrides.clear()
    engine.dispose()


def _mk(session, status="failed", **kwargs) -> Registration:
    reg = Registration(
        status=status,
        proxy=kwargs.pop("proxy", ""),
        headless=True,
        debug_mode=False,
        debug_trace=False,
        bind_totp=False,
        error=kwargs.pop("error", ""),
        result_json=kwargs.pop("result_json", ""),
        logs_json=kwargs.pop("logs_json", ""),
        gmail_alias="",
        gmail_mail_id="",
        mail_provider="",
    )
    for k, v in kwargs.items():
        setattr(reg, k, v)
    session.add(reg)
    session.commit()
    session.refresh(reg)
    return reg


def test_delete_single_removes_record(client):
    session = client.session_factory()
    reg = _mk(session)
    rid = reg.id
    session.close()

    resp = client.delete(f"/api/registrations/{rid}")

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["deleted"] is True
    session = client.session_factory()
    assert session.get(Registration, rid) is None
    session.close()


def test_batch_delete_removes_all(client):
    session = client.session_factory()
    ids = [_mk(session, status="failed").id for _ in range(3)]
    session.close()

    resp = client.post("/api/registrations/batch-delete", json={"ids": ids})

    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 3
    assert sorted(body["ids"]) == sorted(ids)
    session = client.session_factory()
    assert session.query(Registration).filter(Registration.id.in_(ids)).count() == 0
    session.close()


def test_delete_does_not_touch_accounts(client):
    """删注册记录不能连带删账号——账号是产物，可能是唯一凭据来源。"""
    session = client.session_factory()
    acc = Account(
        email="keep-me@example.invalid",
        phone="keep_me",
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
    session.add(acc)
    session.commit()
    session.refresh(acc)
    acc_id = acc.id

    reg = _mk(session, status="success", account_id=acc_id)
    rid = reg.id
    session.close()

    resp = client.delete(f"/api/registrations/{rid}")
    assert resp.status_code == 200

    session = client.session_factory()
    assert session.get(Registration, rid) is None
    # 账号必须还在
    assert session.get(Account, acc_id) is not None
    session.close()


def test_delete_running_registration_rejected(client):
    session = client.session_factory()
    rid = _mk(session, status="running").id
    session.close()

    resp = client.delete(f"/api/registrations/{rid}")

    assert resp.status_code == 409
    session = client.session_factory()
    assert session.get(Registration, rid) is not None
    session.close()


def test_batch_delete_running_rejected_keeps_others(client):
    """批量里混了运行中任务时整体拒绝，不能删一半。"""
    session = client.session_factory()
    ok_id = _mk(session, status="failed").id
    run_id = _mk(session, status="running").id
    session.close()

    resp = client.post("/api/registrations/batch-delete", json={"ids": [ok_id, run_id]})

    assert resp.status_code == 409
    session = client.session_factory()
    assert session.get(Registration, ok_id) is not None
    assert session.get(Registration, run_id) is not None
    session.close()


def test_batch_delete_empty_ids_rejected(client):
    resp = client.post("/api/registrations/batch-delete", json={"ids": []})
    assert resp.status_code == 400


def test_batch_delete_unknown_ids_returns_404(client):
    resp = client.post("/api/registrations/batch-delete", json={"ids": [987654]})
    assert resp.status_code == 404


def test_delete_unknown_id_returns_404(client):
    resp = client.delete("/api/registrations/987654")
    assert resp.status_code == 404


def test_batch_delete_ignores_non_integer_ids(client):
    session = client.session_factory()
    rid = _mk(session).id
    session.close()

    resp = client.post(
        "/api/registrations/batch-delete",
        json={"ids": [rid, "not-a-number", None]},
    )

    assert resp.status_code == 200
    assert resp.json()["count"] == 1
    session = client.session_factory()
    assert session.get(Registration, rid) is None
    session.close()
