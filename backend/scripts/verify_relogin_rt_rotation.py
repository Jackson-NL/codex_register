#!/usr/bin/env python3
"""端到端验证重登 RT 轮换兜底：走生产 SERVICE（协议登录 → 库内 RT 轮换 → 自动落库）。

只打印状态与长度，不打印任何 token 明文。
"""
from __future__ import annotations

import asyncio
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

from sqlalchemy import func, select  # noqa: E402

from app.api.account_relogin import SERVICE  # noqa: E402  生产 service 单例（session_factory=SessionLocal）
from app.config import settings  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import Account  # noqa: E402

ACCOUNT = sys.argv[1] if len(sys.argv) > 1 else "t16680316826_ua1hgv8rfu1@2925.com"


async def main() -> int:
    con = sqlite3.connect(BACKEND / "data" / "openai_register.db")
    con.row_factory = sqlite3.Row
    acc = con.execute(
        "SELECT id, email, password, totp_secret, length(refresh_token) rt_len FROM accounts WHERE email=?",
        (ACCOUNT,),
    ).fetchone()
    con.close()
    if not acc:
        print("account not found")
        return 1
    print(f"== 账号 {acc['email']} (id={acc['id']}) 库内 RT 长度: {acc['rt_len']}")

    created = await SERVICE.create_job(
        [
            {
                "email": acc["email"],
                "password": acc["password"],
                "totp_secret": acc["totp_secret"],
            }
        ],
        proxy=str(settings.default_proxy or ""),
        concurrency=1,
        timeout_s=90,
    )
    snap = created
    for _ in range(300):
        await asyncio.sleep(1)
        snap = SERVICE.get_job(created["id"])
        if snap["status"] not in {"pending", "running"}:
            break
    item = snap["items"][0]
    print(f"== 任务 {snap['status']} / item {item['status']} stage={item['stage']}")
    print(f"   token_source={item['token_source']}")
    print(f"   has_access_token={item['has_access_token']} has_refresh_token={item['has_refresh_token']}")
    print(f"   saved_account_id={item['saved_account_id']} save_error={item['save_error']!r}")
    if item["warning"]:
        print(f"   warning: {item['warning'][:200]}")
    if item["error"]:
        print(f"   error: {item['error_code']} {item['error'][:120]}")

    with SessionLocal() as db:
        row = db.scalar(select(Account).where(func.lower(Account.email) == acc["email"]))
        print(
            "== 落库核对: "
            f"at_len={len(row.access_token or '')} rt_len={len(row.refresh_token or '')} "
            f"idt_len={len(row.id_token or '')} oauth_refresh_status={row.oauth_refresh_status}"
        )
    await SERVICE.shutdown()
    ok = item["status"] == "succeeded" and item["has_refresh_token"] and item["save_error"] == ""
    print("== 结论:", "RT 轮换兜底生效，凭据完整" if ok else "未达成完整凭据（见上方原因）")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
