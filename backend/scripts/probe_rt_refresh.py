#!/usr/bin/env python3
"""探测 refresh_token grant 的真实响应：对比 json / form 两种形态，定位轮换失败原因。

成功时按生产逻辑把新凭据回写账号库（RT 是轮换式的，不回写=丢 RT）。
只打印状态码与错误码，不打印 token。
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

from curl_cffi.requests import AsyncSession  # noqa: E402

from app.config import settings  # noqa: E402
from app.services.account_relogin_protocol import CLIENT_ID  # noqa: E402

ACCOUNT = sys.argv[1] if len(sys.argv) > 1 else "t16680316826_ua1hgv8rfu1@2925.com"
TOKEN_URL = "https://auth.openai.com/oauth/token"


def describe(status: int, body: str) -> str:
    try:
        data = json.loads(body)
        err = data.get("error", data) if isinstance(data, dict) else {}
        if isinstance(err, dict):
            codes = {k: str(v)[:60] for k, v in err.items() if k in ("code", "type", "status")}
            has = {k: bool(data.get(k)) for k in ("access_token", "refresh_token", "id_token") if isinstance(data, dict)}
            return f"err={codes} tokens={has}"
        return f"err={str(err)[:80]}"
    except Exception:  # noqa: BLE001
        return f"body[:80]={body[:80]!r}"


async def main() -> int:
    con = sqlite3.connect(BACKEND / "data" / "openai_register.db")
    con.row_factory = sqlite3.Row
    acc = con.execute(
        "SELECT id, email, refresh_token FROM accounts WHERE email=?", (ACCOUNT,)
    ).fetchone()
    con.close()
    rt = acc["refresh_token"].strip()
    proxy = (settings.default_proxy or "").strip()
    print(f"== 账号 {acc['email']} rt_len={len(rt)} proxy={'有' if proxy else '直连'}")

    variants = [
        ("json", {"Accept": "application/json"}, None,
         {"grant_type": "refresh_token", "client_id": CLIENT_ID, "refresh_token": rt}),
        ("form", {"Accept": "application/json"}, 
         {"grant_type": "refresh_token", "client_id": CLIENT_ID, "refresh_token": rt},
         None),
    ]
    for name, headers, json_body, data_body in variants:
        print(f"\n-- 形态 {name} --")
        async with AsyncSession(impersonate="safari", proxy=proxy or None, trust_env=False) as session:
            kwargs = {"headers": headers, "timeout": 30}
            if json_body is not None:
                kwargs["json"] = json_body
            if data_body is not None:
                kwargs["data"] = data_body
            response = await session.request("POST", TOKEN_URL, **kwargs)
        print(f"HTTP {response.status_code} {describe(response.status_code, str(response.text or ''))}")
        if response.status_code == 200:
            data = response.json()
            new_at = data.get("access_token") or ""
            new_rt = data.get("refresh_token") or ""
            new_idt = data.get("id_token") or ""
            if new_rt:
                con = sqlite3.connect(BACKEND / "data" / "openai_register.db")
                con.execute(
                    "UPDATE accounts SET access_token=?, refresh_token=?, id_token=?, oauth_refresh_status='success', oauth_refreshed_at=datetime('now') WHERE email=?",
                    (new_at, new_rt, new_idt, acc["email"]),
                )
                con.commit()
                con.close()
                print("新凭据已回写账号库（RT 轮换完成）")
            return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
