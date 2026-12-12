#!/usr/bin/env python3
"""诊断单账号协议重登：包装 session 记录每一步请求（只记方法/路径/状态码，不含敏感值）。

用法：
    python scripts/diag_protocol_relogin.py <account_id 或邮箱> [--no-proxy] [--fresh]

输出：
- 每个请求一行：序号 | 方法 | host+path | 状态码 | 响应 page.type（若可解析）
- on_stage 阶段回调
- 最终结果（AT/RT 是否拿到、completeness、warning）或错误码
"""
from __future__ import annotations

import asyncio
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

from app.config import settings  # noqa: E402
from app.services import account_relogin_protocol as proto  # noqa: E402


class LoggingSession:
    """包装 curl_cffi AsyncSession，逐请求打印（脱敏：只记 host+path 与状态码）。"""

    def __init__(self, inner):
        self._inner = inner
        self.seq = 0

    @property
    def impersonate(self):
        return getattr(self._inner, "impersonate", None)

    @property
    def cookies(self):
        return self._inner.cookies

    async def request(self, method, url, **kwargs):
        self.seq += 1
        parsed = proto.urlsplit(url)
        path = f"{parsed.hostname}{parsed.path}"
        started = time.monotonic()
        response = await self._inner.request(method, url, **kwargs)
        cost = (time.monotonic() - started) * 1000
        note = ""
        try:
            data = response.json()
            if isinstance(data, dict):
                page = data.get("page") or {}
                ptype = page.get("type") if isinstance(page, dict) else data.get("type")
                if ptype:
                    note = f" page.type={ptype}"
        except Exception:  # noqa: BLE001
            pass
        cf = response.headers.get("cf-mitigated", "")
        if cf:
            note += f" cf-mitigated={cf}"
        # 3xx：记录重定向目标（脱敏 query 值，只保留 path 和 query 的 key）
        if 300 <= response.status_code < 400:
            loc = response.headers.get("location", "")
            if loc:
                p = proto.urlsplit(loc)
                keys = "&".join(k + "=…" for k in proto.parse_qs(p.query)) if p.query else ""
                note += f" -> {p.hostname}{p.path}" + (f"?{keys}" if keys else "")
        # >=400：记录错误码/类型（不回显 message 原文，防止透出敏感信息）
        if response.status_code >= 400:
            try:
                data = response.json()
                err = data.get("error", data) if isinstance(data, dict) else {}
                if isinstance(err, dict):
                    codes = {k: str(v)[:60] for k, v in err.items() if k in ("code", "type", "status", "detail")}
                else:
                    codes = {"raw": str(err)[:60]}
                note += f" err={codes}"
            except Exception:  # noqa: BLE001
                note += " err=<non-json>"
        print(f"  #{self.seq:02d} {method:6s} {path[:80]} -> {response.status_code} ({cost:.0f}ms){note}")
        return response

    def __getattr__(self, name):
        return getattr(self._inner, name)


async def run(account, *, proxy: str, fresh_session: bool) -> int:
    email = account["email"]
    password = account["password"]
    totp = account["totp_secret"]
    print(f"== 账号 {email} (id={account['id']}) proxy={'直连' if not proxy else '配置代理'}")
    print("== 密码/TOTP 从 DB 读取（不回显）")

    def stage(value: str) -> None:
        print(f"  [stage] {value}")

    def session_factory():
        inner = proto.AsyncSession(
            impersonate="safari180",
            http_version="v1",
            proxy=proxy or None,
            trust_env=False,
        )
        return LoggingSession(inner)

    started = time.monotonic()
    try:
        result = await proto.relogin_via_protocol(
            email=email,
            password=password,
            totp_secret=totp,
            proxy=proxy,
            timeout_s=float(sys.argv[sys.argv.index("--timeout") + 1]) if "--timeout" in sys.argv else 420,
            on_stage=stage,
            session_factory=session_factory,
        )
        cost = time.monotonic() - started
        print(f"\n== 成功 ({cost:.0f}s)")
        print(f"   web AT: {'有' if result.web_access_token else '无'}  codex AT: {'有' if result.access_token else '无'}  RT: {'有' if result.refresh_token else '无'}")
        print(f"   source={result.token_source} completeness={result.credential_completeness}")
        print(f"   account_id={result.account_id} user_id={result.user_id} plan={result.plan_type}")
        if result.warning:
            print(f"   warning: {result.warning}")
        return 0
    except proto.ReloginError as error:
        cost = time.monotonic() - started
        print(f"\n== 失败 ({cost:.0f}s) code={error.code}")
        print(f"   message: {error.message}")
        return 2
    except Exception as error:  # noqa: BLE001
        print(f"\n== 异常 {type(error).__name__}: {error}")
        return 3


async def main() -> int:
    target = sys.argv[1] if len(sys.argv) > 1 else "bright-halves-bust@duck.com"
    no_proxy = "--no-proxy" in sys.argv
    con = sqlite3.connect(BACKEND / "data" / "openai_register.db")
    con.row_factory = sqlite3.Row
    if target.isdigit():
        acc = con.execute("SELECT id, email, password, totp_secret, proxy FROM accounts WHERE id=?", (int(target),)).fetchone()
    else:
        acc = con.execute("SELECT id, email, password, totp_secret, proxy FROM accounts WHERE email=?", (target,)).fetchone()
    con.close()
    if not acc:
        print(f"account not found: {target}")
        return 1

    proxy = "" if no_proxy else (acc["proxy"] or settings.default_proxy or "").strip()
    return await run(acc, proxy=proxy, fresh_session=True)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
