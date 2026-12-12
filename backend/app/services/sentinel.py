"""OpenAI Sentinel 反机器人令牌生成。

为什么需要这个模块：
  auth.openai.com 的 /api/accounts/* 写操作（authorize/continue、create_account 等）
  都受 Sentinel 保护。请求不带 `openai-sentinel-token` 头时，服务端返回
  401 login_failed 或 403 challenge —— 无关于验证码是否正确，也无关于 IP。

  本项目此前的 sentinel.py 是 6 行 NotImplementedError 桩，所以协议注册
  从来没能过这一关。本实现移植自 SunnyRegister（python-worker/sunny_core/sentinel.py，
  已在其生产流程中验证）。

机制（三步）：
  1. 本地生成 requirements proof（纯 Python，无需浏览器）
        requirements_token() → "gAAAAAC" + base64(config)
  2. POST https://sentinel.openai.com/backend-api/sentinel/req
        {"p": proof, "id": device_id, "flow": flow}
        → {"token": <challenge>, "proofofwork": {"required","seed","difficulty"}, "turnstile": {...}}
  3. 若工作量为证明：解 PoW
        proof_token(seed, difficulty) → "gAAAAAB" + base64(config) + "~S"
     组装请求头
        openai-sentinel-token: {"p": <proof>, "t": "", "c": <challenge>, "id": <device_id>, "flow": <flow>}

  若响应要求 Turnstile / 设备挑战，纯协议无法通过，抛 SentinelChallengeRequired，
  由上层决定是否切浏览器（这是设计上的安全边界，不是失败）。

flow 取值（对齐 SunnyRegister 的挑战流程命名）：
  authorize_continue       提交邮箱
  username_password_create 创建密码
  password_verify          校验密码
  oauth_create_account     提交 about-you
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import random
import re
import secrets
import time
import uuid
from typing import Any

SENTINEL_BASE = os.environ.get("SENTINEL_BASE_URL", "https://sentinel.openai.com")
SENTINEL_SDK_VERSION = os.environ.get("SENTINEL_SDK_VERSION", "20260124ceb8")
SENTINEL_FRAME_VERSION = os.environ.get("SENTINEL_FRAME_VERSION", "20260219f9f6")
SENTINEL_SDK_URL = f"{SENTINEL_BASE}/sentinel/{SENTINEL_SDK_VERSION}/sdk.js"
SENTINEL_REQ_URL = f"{SENTINEL_BASE}/backend-api/sentinel/req"
SENTINEL_FRAME_URL = f"{SENTINEL_BASE}/backend-api/sentinel/frame.html?sv={SENTINEL_FRAME_VERSION}"

SENTINEL_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/136.0.0.0 Safari/537.36"
)

# 已知需要的 flow
FLOW_AUTHORIZE_CONTINUE = "authorize_continue"
FLOW_CREATE_ACCOUNT = "oauth_create_account"
FLOW_PASSWORD_CREATE = "username_password_create"
FLOW_PASSWORD_VERIFY = "password_verify"


class SentinelError(RuntimeError):
    """Sentinel 相关错误的基类。"""


class SentinelChallengeRequired(SentinelError):
    """服务端要求 Turnstile / 设备挑战，纯协议无法继续。"""

    def __init__(self, message: str, *, flow: str = "", payload: dict | None = None):
        super().__init__(message)
        self.flow = flow
        self.payload = payload or {}


def generate_datadog_trace_headers() -> dict[str, str]:
    """生成 Datadog RUM 追踪头（浏览器真实请求必带）。"""
    trace_hex = secrets.token_hex(8).rjust(16, "0")
    parent_hex = secrets.token_hex(8).rjust(16, "0")
    return {
        "traceparent": f"00-0000000000000000{trace_hex}-{parent_hex}-01",
        "tracestate": "dd=s:1;o:rum",
        "x-datadog-origin": "rum",
        "x-datadog-parent-id": str(int(parent_hex, 16)),
        "x-datadog-sampling-priority": "1",
        "x-datadog-trace-id": str(int(trace_hex, 16)),
    }


class SentinelTokenGenerator:
    """纯 Python 生成 Sentinel proof token。不需要浏览器。"""

    def __init__(self, device_id: str, user_agent: str = SENTINEL_USER_AGENT):
        self.device_id = device_id or str(uuid.uuid4())
        self.user_agent = user_agent
        self.sid = str(uuid.uuid4())

    @staticmethod
    def _fnv1a32(text: str) -> str:
        value = 2166136261
        for char in text:
            value ^= ord(char)
            value = (value * 16777619) & 0xFFFFFFFF
        value ^= value >> 16
        value = (value * 2246822507) & 0xFFFFFFFF
        value ^= value >> 13
        value = (value * 3266489909) & 0xFFFFFFFF
        value ^= value >> 16
        return f"{value & 0xFFFFFFFF:08x}"

    @staticmethod
    def _b64(data: Any) -> str:
        payload = json.dumps(data, separators=(",", ":")).encode("utf-8")
        return base64.b64encode(payload).decode("ascii")

    def _config(self) -> list[Any]:
        perf_now = 1000 + random.random() * 49000
        return [
            "1920x1080",
            time.strftime("%a, %d %b %Y %H:%M:%S GMT+0000 (Coordinated Universal Time)", time.gmtime()),
            4294705152,
            random.random(),
            self.user_agent,
            SENTINEL_SDK_URL,
            None,
            None,
            "ja-JP",
            "ja-JP,ja",
            random.random(),
            "webkitTemporaryStorage√undefined",
            "location",
            "Object",
            perf_now,
            self.sid,
            "",
            random.choice([4, 8, 12, 16]),
            int(time.time() * 1000 - perf_now),
        ]

    def requirements_token(self) -> str:
        """生成 initial proof。前缀 gAAAAAC。"""
        config = self._config()
        config[3] = 1
        config[9] = round(5 + random.random() * 45)
        return "gAAAAAC" + self._b64(config)

    def proof_token(self, seed: str, difficulty: str) -> str:
        """解工作量证明。前缀 gAAAAAB，后缀 ~S。"""
        config = self._config()
        started = int(time.time() * 1000)
        target = str(difficulty or "0")
        for nonce in range(500000):
            config[3] = nonce
            config[9] = round(int(time.time() * 1000) - started)
            encoded = self._b64(config)
            if self._fnv1a32((seed or "") + encoded)[: len(target)] <= target:
                return "gAAAAAB" + encoded + "~S"
        raise SentinelError("PoW 求解超过 500000 次迭代仍未命中")


def _parse_challenge(payload: dict) -> tuple[str, dict, dict]:
    """从 sentinel/req 响应里取出 challenge / pow / turnstile。"""
    challenge = str(payload.get("token") or "").strip()
    if not challenge:
        raise SentinelError("sentinel/req 未返回 challenge token")
    pow_meta = payload.get("proofofwork") if isinstance(payload.get("proofofwork"), dict) else {}
    turnstile = payload.get("turnstile") if isinstance(payload.get("turnstile"), dict) else {}
    return challenge, pow_meta, turnstile


def build_sentinel_header(
    *,
    device_id: str,
    flow: str,
    proof: str,
    challenge: str,
) -> dict[str, str]:
    """组装最终的 openai-sentinel-token 头。"""
    return {
        "openai-sentinel-token": json.dumps(
            {
                "p": proof,
                "t": "",
                "c": challenge,
                "id": device_id,
                "flow": flow,
            },
            separators=(",", ":"),
        )
    }


async def get_sentinel_headers(
    session,
    *,
    device_id: str,
    flow: str,
    user_agent: str = SENTINEL_USER_AGENT,
    timeout: float = 30.0,
    browser_runtime=None,
    v8_runtime: SentinelV8Runtime | None = None,
    page_url: str = "",
) -> dict[str, str]:
    """一步拿到可用的 openai-sentinel-token 头。

    session 需要是已注入指纹的 curl_cffi 会话（或兼容对象），
    以便与主流程共享 cookie / TLS 指纹。

    三级策略（与 SunnyRegister 一致，优先纯协议）：

      1. 纯 Python proof（默认）：最快，但服务端要 Turnstile 时无效
      2. v8_runtime（SentinelV8Runtime）：Node vm 沙箱跑 SDK，不用浏览器
      3. browser_runtime（SentinelBrowserRuntime）：真浏览器兜底

    抛出：
      SentinelChallengeRequired —— 要求 Turnstile 且 2/3 级都不可用
      SentinelError            —— 其它失败
    """
    if not device_id:
        device_id = str(uuid.uuid4())

    # 2/3 级：VS/浏览器运行时自己搞定 PoW 与 Turnstile
    if v8_runtime is not None or browser_runtime is not None:
        return await _get_headers_via_runtime(
            session,
            device_id=device_id,
            flow=flow,
            user_agent=user_agent,
            timeout=timeout,
            browser_runtime=browser_runtime,
            v8_runtime=v8_runtime,
            page_url=page_url,
        )

    generator = SentinelTokenGenerator(device_id, user_agent)
    requirements_proof = generator.requirements_token()

    body = json.dumps(
        {"p": requirements_proof, "id": device_id, "flow": flow},
        separators=(",", ":"),
    )
    resp = await session.post(
        SENTINEL_REQ_URL,
        data=body,
        timeout=timeout,
        allow_redirects=False,
        headers={
            "accept": "*/*",
            "content-type": "text/plain;charset=UTF-8",
            "origin": SENTINEL_BASE,
            "referer": SENTINEL_FRAME_URL,
        },
    )
    if resp.status_code != 200:
        raise SentinelError(
            f"sentinel/req {resp.status_code}: {str(resp.text)[:160]}"
        )
    try:
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001
        raise SentinelError(f"sentinel/req 返回非 JSON: {str(resp.text)[:160]}") from exc
    if not isinstance(payload, dict):
        raise SentinelError("sentinel/req 返回格式异常")

    challenge, pow_meta, turnstile = _parse_challenge(payload)

    # PoW 必解，否则证明无效
    proof = requirements_proof
    if pow_meta.get("required") and pow_meta.get("seed"):
        proof = generator.proof_token(
            str(pow_meta.get("seed") or ""),
            str(pow_meta.get("difficulty") or "0"),
        )

    # Turnstile / 设备挑战：纯协议过不去，明确交给上层
    if bool(turnstile.get("required")) or bool(str(turnstile.get("dx") or "").strip()):
        raise SentinelChallengeRequired(
            f"Sentinel {flow} 要求浏览器挑战（Turnstile={'是' if turnstile.get('required') else '否'}）",
            flow=flow,
            payload=payload,
        )

    return build_sentinel_header(
        device_id=device_id,
        flow=flow,
        proof=proof,
        challenge=challenge,
    )


def is_challenge_response(status_code: int, body: str = "") -> bool:
    """判断响应是不是 Sentinel/CF 挑战。

    对齐 SunnyRegister 的判定：403/429，或正文出现 challenge/turnstile/captcha/sentinel。
    注意排除账号被停用的响应（那是业务错误，不该当挑战重试）。
    """
    low = (body or "").lower()
    if re.search(r"account_deactivated|deactivated|account has been (?:disabled|deleted)", low):
        return False
    if status_code in (403, 429):
        return True
    return any(k in low for k in ("challenge", "turnstile", "captcha", "sentinel"))


# --------------------------------------------------------------------------- #
# 浏览器运行时：纯 Python 过不了 Turnstile 时，用 Camoufox 跑真 SDK 出令牌
# --------------------------------------------------------------------------- #
import pathlib  # noqa: E402

_SDK_PATH = pathlib.Path(__file__).with_name("sentinel_assets") / "sentinel_sdk_full.js"

# SDK 内部符号注入点。缺少这些钩子时 SDK 只暴露公共 token()，
# 拿不到 Turnstile 的 t token，服务端会继续判定挑战。
_HOOK_ORIG = "t.token=ye,t}({});"
_HOOK_PATCH = "t.___n=_n,t.__Nt=Nt,t.__D=D,t.__jt=jt,t.token=ye,t}({});"
_RUNTIME_ORIG = "var P=new _;"
_RUNTIME_PATCH = "var P=new _;globalThis.__debugP=P;"


def _load_sdk_code() -> str:
    """读取打包的 Sentinel SDK，并注入内部符号钩子。"""
    if not _SDK_PATH.is_file():
        raise SentinelError(f"缺少 Sentinel SDK 文件: {_SDK_PATH}")
    code = _SDK_PATH.read_text(encoding="utf-8")
    if _HOOK_ORIG in code:
        code = code.replace(_HOOK_ORIG, _HOOK_PATCH)
    if _RUNTIME_ORIG in code:
        code = code.replace(_RUNTIME_ORIG, _RUNTIME_PATCH)
    return code


# --------------------------------------------------------------------------- #
# V8 运行时（首选）：Node 里用 vm 沙箱跑 SDK，不启浏览器
# --------------------------------------------------------------------------- #
_VM_DIR = pathlib.Path(__file__).with_name("sentinel_assets") / "sentinel_vm"
_NODE_CANDIDATES = (
    os.environ.get("SENTINEL_NODE_BINARY", ""),
    os.environ.get("NODE_BINARY", ""),
)


def _find_node() -> str:
    """定位 node 可执行文件。"""
    import shutil as _shutil

    for cand in _NODE_CANDIDATES:
        if cand and os.path.isfile(cand):
            return cand
    found = _shutil.which("node")
    if found:
        return found
    for p in (r"C:\Program Files\nodejs\node.exe", "/usr/bin/node", "/usr/local/bin/node"):
        if os.path.isfile(p):
            return p
    raise SentinelError("未找到 node 可执行文件（Sentinel V8 运行时需要 Node.js）")


class SentinelV8Runtime:
    """用 Node 的 vm 沙箱跑 Sentinel SDK，产出带 Turnstile 的令牌。

    与浏览器路线的区别：不启动任何浏览器，速度快、可并发，且不受
    Firefox Xray / CSP 限制。它是 SunnyRegister 的首选实现
    （sentinel_protocol），失败才回退浏览器。

    用法：
        rt = SentinelV8Runtime()
        await rt.start()
        try:
            headers = await get_sentinel_headers(
                session, device_id=did, flow="authorize_continue", v8_runtime=rt,
            )
        finally:
            await rt.close()
    """

    def __init__(self, *, language: str = "ja-JP", locales: str = "ja-JP,ja"):
        self._language = language
        self._locales = locales
        self._proc = None
        self._port = 0

    # -- 进程管理 -------------------------------------------------------- #
    async def start(self) -> None:
        # asyncio 的 Process 没有 poll()，用 returncode 判断存活
        if self._proc is not None and self._proc.returncode is None and self._port:
            return
        server = _VM_DIR / "sentinel-server.js"
        if not server.is_file():
            raise SentinelError(f"缺少 Sentinel V8 服务脚本: {server}")
        node = _find_node()

        env = {**os.environ, "SENTINEL_SERVER_PORT": "0"}
        creation = 0
        if os.name == "nt":
            creation = getattr(__import__("subprocess"), "CREATE_NO_WINDOW", 0)
        self._proc = await asyncio.create_subprocess_exec(
            node, "sentinel-server.js",
            cwd=str(_VM_DIR),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=creation,
        )
        try:
            line = await asyncio.wait_for(self._proc.stdout.readline(), timeout=20)
        except asyncio.TimeoutError as exc:
            await self.close()
            raise SentinelError("Sentinel V8 服务启动超时") from exc
        text = (line or b"").decode("utf-8", "replace").strip()
        if not text:
            err = b""
            try:
                err = await asyncio.wait_for(self._proc.stderr.read(2000), timeout=3)
            except Exception:  # noqa: BLE001
                pass
            await self.close()
            raise SentinelError(
                f"Sentinel V8 服务未就绪: {err.decode('utf-8', 'replace')[:400]}"
            )
        try:
            info = json.loads(text)
            port = int(info.get("port") or 0)
        except Exception as exc:  # noqa: BLE001
            await self.close()
            raise SentinelError(f"Sentinel V8 就绪行解析失败: {text[:200]}") from exc
        if not info.get("ready") or port <= 0:
            await self.close()
            raise SentinelError(f"Sentinel V8 服务报告未就绪: {text[:200]}")
        self._port = port

    async def _post_token(self, payload: dict, timeout: float = 120.0) -> dict:
        await self.start()
        import urllib.error
        import urllib.request

        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self._port}/token",
            data=body,
            headers={"content-type": "application/json"},
        )

        def _do() -> dict:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))

        try:
            # urlopen 是阻塞调用，放线程池避免堵事件循环
            return await asyncio.to_thread(_do)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:400]
            except Exception:  # noqa: BLE001
                pass
            raise SentinelError(f"Sentinel V8 /token HTTP {exc.code}: {detail}") from exc
        except Exception as exc:  # noqa: BLE001
            raise SentinelError(f"Sentinel V8 /token 请求失败: {exc}") from exc

    async def build_headers(
        self,
        *,
        challenge_payload: dict,
        python_proof: str,
        device_id: str,
        flow: str,
        page_url: str = "",
        user_agent: str = SENTINEL_USER_AGENT,
    ) -> dict[str, str]:
        """用 sentinel/req 的响应生成最终 header。"""
        challenge = dict(challenge_payload)
        # 服务端要求：把 Python 侧生成的 proof 一并带进去，
        # V8 侧据此完成 enforcement 计算
        challenge["_python_proof"] = python_proof
        data = await self._post_token({
            "challenge": challenge,
            "flow": flow,
            "device_id": device_id,
            "user_agent": user_agent,
            "page_url": page_url or "https://auth.openai.com/create-account",
            "language": self._language,
            "languages": self._locales,
            "width": 1920,
            "height": 1080,
            "cores": 8,
        })
        if not data.get("ok"):
            raise SentinelError(f"Sentinel V8 生成失败: {str(data.get('error'))[:400]}")
        raw = str(data.get("token") or "")
        if not raw:
            raise SentinelError("Sentinel V8 返回空 token")
        return {"openai-sentinel-token": raw}

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        self._port = 0
        if proc is None:
            return
        if proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=3)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass


class SentinelBrowserRuntime:
    """在 Camoufox 里跑 Sentinel SDK，产出可过 Turnstile 的令牌。

    只把「证明生成」交给浏览器；注册请求本身仍然走 curl_cffi 协议，
    所以 TLS/指纹不会退化成浏览器，速度也基本不受影响。

    用法：
        runtime = SentinelBrowserRuntime(proxy="http://127.0.0.1:7890")
        await runtime.start()
        try:
            headers = await get_sentinel_headers(
                session, device_id=did, flow="authorize_continue",
                browser_runtime=runtime,
            )
        finally:
            await runtime.close()
    """

    def __init__(self, *, proxy: str = "", locale: str = "ja-JP"):
        self._proxy = proxy
        self._locale = locale
        self._manager = None
        self._browser = None
        self._page = None

    async def start(self) -> None:
        if self._page is not None:
            return
        from camoufox.async_api import AsyncCamoufox

        launch: dict[str, Any] = {
            "headless": True,
            "locale": self._locale,
            "block_webrtc": True,
        }
        if self._proxy:
            launch["proxy"] = {"server": self._proxy}
            launch["geoip"] = True
        self._manager = AsyncCamoufox(**launch)
        self._browser = await self._manager.__aenter__()
        try:
            # Camoufox 的 Firefox 协议不接受 Playwright 的 isMobile 视口字段
            self._page = await self._browser.new_page(no_viewport=True, locale=self._locale)
        except TypeError:
            self._page = await self._browser.new_page()

        # 必须让 SDK 跑在它自己的源里：
        #  - auth.openai.com 有 CSP，add_script_tag 的内联 <script> 会被拦，SentinelSDK 变 undefined
        #  - window.eval 能注入但脚本处于跨 compartment，SDK 内部访问 TypedArray 会被
        #    Firefox 的 Xray 保护拦下（堆栈落在 buildGenerateFailMessage）
        # sentinel.openai.com 的 frame.html 本来就是承载 SDK 的页面，直接用它做上下文。
        try:
            await self._page.goto(SENTINEL_FRAME_URL, wait_until="domcontentloaded", timeout=30000)
        except Exception:  # noqa: BLE001
            await self._page.goto("about:blank", wait_until="domcontentloaded", timeout=10000)
        # 给 frame 自带的 SDK 一点加载时间
        for _ in range(10):
            kind = await self._page.evaluate("() => typeof window.SentinelSDK")
            if kind in ("object", "function"):
                break
            await asyncio.sleep(0.5)

        if kind not in ("object", "function"):
            # frame 没自带 SDK 时，用 eval 兜底注入
            sdk = _load_sdk_code()
            await self._page.evaluate("code => { window.eval(code); return undefined; }", sdk)
            kind = await self._page.evaluate("() => typeof window.SentinelSDK")

        if kind not in ("object", "function"):
            await self.close()
            raise SentinelError(f"Sentinel SDK 初始化失败（typeof SentinelSDK={kind}）")

    async def requirements_token(self) -> str:
        await self.start()
        # SDK 的 getRequirementsToken 走 async/Promise，返回值经 Playwright
        # 序列化时会碰到 Firefox Xray（TypedArray 跨 compartment 被禁）。
        # 让它把结果先落到 window 上的普通字符串，再单独取，绕开序列化。
        await self._page.evaluate(
            """() => {
              window.__sent_req = undefined;
              window.__sent_req_err = '';
              try {
                const rt = window.__debugP;
                if (!rt || typeof rt.getRequirementsToken !== 'function') {
                  window.__sent_req_err = 'requirements API unavailable';
                  return undefined;
                }
                Promise.resolve(rt.getRequirementsToken()).then(
                  v => { window.__sent_req = String(v || ''); },
                  e => { window.__sent_req_err = String((e && e.message) || e); }
                );
              } catch (e) {
                window.__sent_req_err = String((e && e.message) || e);
              }
              return undefined;
            }"""
        )
        token = ""
        for _ in range(40):
            await asyncio.sleep(0.25)
            token = str(await self._page.evaluate("() => window.__sent_req || ''") or "")
            if token:
                break
            err = str(await self._page.evaluate("() => window.__sent_req_err || ''") or "")
            if err:
                raise SentinelError(f"Sentinel SDK requirements 失败: {err}")
        if not token:
            raise SentinelError("Sentinel SDK 返回空 requirements token")
        return token

    async def build_headers(
        self,
        *,
        challenge_payload: dict,
        cached_proof: str,
        device_id: str,
        flow: str,
    ) -> dict[str, str]:
        await self.start()
        result = await self._page.evaluate(
            """async ({chatReq, cachedProof, flow}) => {
              const sdk = window.SentinelSDK;
              const rt = window.__debugP;
              if (rt && typeof rt.getEnforcementToken === 'function' &&
                  typeof sdk.__D === 'function' && typeof sdk.___n === 'function') {
                const enforcement = await rt.getEnforcementToken(chatReq);
                sdk.__D(chatReq, cachedProof);
                const turnstile = chatReq.turnstile || {};
                const observer = chatReq.so || {};
                const t = turnstile.dx ? await sdk.___n(chatReq, turnstile.dx) : '';
                let so = '';
                if (observer.collector_dx && typeof sdk.__Nt === 'function') {
                  so = await sdk.__Nt(observer.collector_dx);
                }
                if (!so && observer.snapshot_dx && typeof sdk.__jt === 'function') {
                  so = await sdk.__jt(observer.snapshot_dx, cachedProof);
                }
                return {mode: 'internal', enforcement, t, so};
              }
              const token = await sdk.token(flow);
              const so = typeof sdk.sessionObserverToken === 'function'
                ? await sdk.sessionObserverToken(flow) : null;
              return {mode: 'public', token, so};
            }""",
            {"chatReq": challenge_payload, "cachedProof": cached_proof, "flow": flow},
        )
        result = result if isinstance(result, dict) else {}

        if result.get("mode") == "public":
            token = result.get("token")
            if isinstance(token, str):
                try:
                    token = json.loads(token)
                except Exception as exc:  # noqa: BLE001
                    raise SentinelError(f"SDK token 不是合法 JSON: {token[:80]}") from exc
            if not isinstance(token, dict):
                raise SentinelError("Sentinel SDK 未返回有效 token")
        else:
            turnstile = challenge_payload.get("turnstile") or {}
            t_value = str(result.get("t") or "")
            if turnstile.get("required") and not t_value:
                raise SentinelError("Sentinel Turnstile 未生成 t token")
            token = {
                "p": str(result.get("enforcement") or ""),
                "t": t_value,
                "c": str(challenge_payload.get("token") or ""),
                "id": device_id,
                "flow": flow,
            }

        # 服务端没要第二段 PoW 时 enforcement 为空，此时沿用 requirements proof
        token["p"] = token.get("p") or cached_proof
        headers = {"openai-sentinel-token": json.dumps(token, separators=(",", ":"))}

        so_value = result.get("so")
        if isinstance(so_value, str) and so_value:
            try:
                parsed = json.loads(so_value)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                headers["openai-sentinel-so-token"] = json.dumps(parsed, separators=(",", ":"))
            else:
                headers["openai-sentinel-so-token"] = json.dumps(
                    {
                        "so": so_value,
                        "c": str(challenge_payload.get("token") or ""),
                        "id": device_id,
                        "flow": flow,
                    },
                    separators=(",", ":"),
                )
        return headers

    async def close(self) -> None:
        page, manager = self._page, self._manager
        self._page = None
        self._browser = None
        self._manager = None
        if page is not None:
            try:
                await page.close()
            except Exception:  # noqa: BLE001
                pass
        if manager is not None:
            try:
                await manager.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass


async def _post_sentinel_req(
    session,
    *,
    proof: str,
    device_id: str,
    flow: str,
    timeout: float = 30.0,
) -> dict:
    """POST sentinel/req，带 SSL 抖动重试。

    代理偶发 BoringSSL SSL_ERROR_SYSCALL（连接被突然关闭），
    这是传输层问题，重试即可，不应让整次注册失败。
    """
    body = json.dumps({"p": proof, "id": device_id, "flow": flow}, separators=(",", ":"))
    headers = {
        "accept": "*/*",
        "content-type": "text/plain;charset=UTF-8",
        "origin": SENTINEL_BASE,
        "referer": SENTINEL_FRAME_URL,
    }
    last: Exception | None = None
    for attempt in range(3):
        try:
            resp = await session.post(
                SENTINEL_REQ_URL, data=body, timeout=timeout,
                allow_redirects=False, headers=headers,
            )
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt >= 2:
                raise SentinelError(f"sentinel/req 传输失败: {type(exc).__name__}: {exc}") from exc
            await asyncio.sleep(1.2 * (attempt + 1))
            continue

        if resp.status_code != 200:
            raise SentinelError(f"sentinel/req {resp.status_code}: {str(resp.text)[:160]}")
        try:
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise SentinelError(f"sentinel/req 返回非 JSON: {str(resp.text)[:160]}") from exc
        if not isinstance(payload, dict) or not str(payload.get("token") or "").strip():
            raise SentinelError("sentinel/req 未返回 challenge token")
        return payload

    if last is not None:
        raise SentinelError(f"sentinel/req 失败: {last}")
    raise SentinelError("sentinel/req 无响应")


async def _get_headers_via_runtime(
    session,
    *,
    device_id: str,
    flow: str,
    user_agent: str = SENTINEL_USER_AGENT,
    timeout: float = 30.0,
    browser_runtime=None,
    v8_runtime: SentinelV8Runtime | None = None,
    page_url: str = "",
) -> dict[str, str]:
    """用 V8 或浏览器运行时走 sentinel/req + SDK 出令牌。"""
    # 第 2 级：V8（Node vm），不需要浏览器
    if v8_runtime is not None:
        await v8_runtime.start()
        generator = SentinelTokenGenerator(device_id, user_agent)
        proof = generator.requirements_token()
        payload = await _post_sentinel_req(
            session, proof=proof, device_id=device_id, flow=flow, timeout=timeout
        )
        return await v8_runtime.build_headers(
            challenge_payload=payload,
            python_proof=proof,
            device_id=device_id,
            flow=flow,
            page_url=page_url,
            user_agent=user_agent,
        )

    # 第 3 级：浏览器
    if browser_runtime is not None:
        return await _get_headers_via_browser(
            session, browser_runtime, device_id=device_id, flow=flow, timeout=timeout
        )

    raise SentinelError("没有可用的 Sentinel 运行时")


async def _get_headers_via_browser(
    session,
    runtime: SentinelBrowserRuntime,
    *,
    device_id: str,
    flow: str,
    timeout: float = 30.0,
) -> dict[str, str]:
    """用浏览器运行时完整走一遍 sentinel/req + SDK 出令牌。"""
    await runtime.start()
    cached_proof = await runtime.requirements_token()

    body = json.dumps({"p": cached_proof, "id": device_id, "flow": flow}, separators=(",", ":"))
    resp = await session.post(
        SENTINEL_REQ_URL,
        data=body,
        timeout=timeout,
        allow_redirects=False,
        headers={
            "accept": "*/*",
            "content-type": "text/plain;charset=UTF-8",
            "origin": SENTINEL_BASE,
            "referer": SENTINEL_FRAME_URL,
        },
    )
    if resp.status_code != 200:
        raise SentinelError(f"sentinel/req {resp.status_code}: {str(resp.text)[:160]}")
    try:
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001
        raise SentinelError(f"sentinel/req 返回非 JSON: {str(resp.text)[:160]}") from exc
    if not isinstance(payload, dict):
        raise SentinelError("sentinel/req 返回格式异常")
    if not str(payload.get("token") or "").strip():
        raise SentinelError("sentinel/req 未返回 challenge token")

    return await runtime.build_headers(
        challenge_payload=payload,
        cached_proof=cached_proof,
        device_id=device_id,
        flow=flow,
    )


# --------------------------------------------------------------------------- #
# 兼容旧接口：项目里已有代码调用 SentinelClient().get_token(flow)
# --------------------------------------------------------------------------- #
class SentinelClient:
    """保留旧类名，避免改动既有调用点。

    用法：
        client = SentinelClient(session=session, device_id=did)
        headers = await client.get_token("authorize_continue")
    """

    def __init__(self, session=None, device_id: str = "", user_agent: str = SENTINEL_USER_AGENT):
        self.session = session
        self.device_id = device_id
        self.user_agent = user_agent

    async def get_token(self, flow: str) -> dict:
        if self.session is None:
            raise SentinelError("SentinelClient 缺少 session；构造时传入 curl_cffi 会话")
        return await get_sentinel_headers(
            self.session,
            device_id=self.device_id,
            flow=flow,
            user_agent=self.user_agent,
        )

    async def get_so_token(self, flow: str) -> dict:
        # so-token 是另一套（非注册流程用），当前复用同一实现
        return await self.get_token(flow)
