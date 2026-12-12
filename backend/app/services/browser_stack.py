"""浏览器分层栈：引擎层 / 行为层 / 环境层

┌─ 引擎层: Camoufox (Gecko) + BrowserForge 指纹 + humanize + geoip + block_webrtc
├─ 行为层: 元素打分定位 + 随机延迟/节奏 + 多语言匹配
└─ 环境层: 每 worker 独立 profile + 代理绑定同出口 + 有头模式
"""
import asyncio
import os
import random
from contextlib import asynccontextmanager
from pathlib import Path

from ..config import settings

# ------------------------------------------------------------------
# 引擎层：Camoufox 启动参数
# ------------------------------------------------------------------


class ProfileInUseError(RuntimeError):
    """Raised when another task in this process already owns a profile."""


_PROFILE_LOCKS: dict[str, asyncio.Lock] = {}


def _profile_lock_key(profile_path: str) -> str:
    return os.path.normcase(os.path.abspath(profile_path))


def active_profile_paths() -> set[str]:
    """Return normalized profile paths currently leased by this backend process."""
    return {key for key, lock in _PROFILE_LOCKS.items() if lock.locked()}


@asynccontextmanager
async def profile_lease(profile_path: str):
    """Reserve a persistent Firefox profile for one browser task at a time."""
    if not profile_path:
        yield
        return

    key = _profile_lock_key(profile_path)
    lock = _PROFILE_LOCKS.setdefault(key, asyncio.Lock())
    if lock.locked():
        raise ProfileInUseError(f"浏览器 profile 正在被其他任务使用: {profile_path}")
    async with lock:
        yield


def strip_internal_keys(launch_options: dict) -> dict:
    """剥离本模块内部的私有键（`_ctx_*`），再交给 Camoufox。

    `_ctx_timezone_id` / `_ctx_viewport` / `_ctx_dsf` / `_ctx_locale` 只用于
    非持久化路径的 new_context 回填；Camoufox 的 launch() 不认这些关键字，
    直接展开会 TypeError。
    """
    return {k: v for k, v in (launch_options or {}).items() if not str(k).startswith("_ctx_")}


@asynccontextmanager
async def locked_camoufox(launch_options: dict, launcher):
    """Launch Camoufox while holding the lease for its persistent profile.

    Browser shutdown must complete before the lease is released.  OAuth job
    cancellation otherwise lets a replacement task reopen Firefox while its
    previous persistent context is still closing.
    """
    async with profile_lease(str(launch_options.get("user_data_dir") or "")):
        manager = launcher(**strip_internal_keys(launch_options))
        browser = await manager.__aenter__()
        exit_args = (None, None, None)
        try:
            yield browser
        except BaseException as exc:
            exit_args = (type(exc), exc, exc.__traceback__)
            raise
        finally:
            close_task = asyncio.create_task(manager.__aexit__(*exit_args))
            try:
                await asyncio.shield(close_task)
            except asyncio.CancelledError:
                # A cancelled OAuth job must still finish closing Firefox;
                # otherwise a following job collides with the profile lock.
                await asyncio.shield(close_task)
                raise
            finally:
                # Firefox can recreate these directories on every run; remove
                # them only after the process has fully exited.
                profile_path = launch_options.get("user_data_dir")
                if profile_path:
                    from .profile_lifecycle import cleanup_profile_runtime_artifacts

                    try:
                        cleanup_profile_runtime_artifacts(profile_path)
                    except (OSError, ValueError):
                        # Launch callers may use an ephemeral external profile;
                        # lifecycle cleanup is intentionally scoped to our root.
                        pass


@asynccontextmanager
async def ephemeral_camoufox(launch_options: dict, launcher, prefix: str = "tmp"):
    """启动 Camoufox，并在退出时把临时 profile 整个删掉。

    `launch_options` 里若已有 user_data_dir 就沿用它（调用方自己负责清理），
    否则现开一个临时目录再用后删除。专门给「不需要跨任务复用浏览器环境」
    的路径使用：注册、OAuth 补 RT、探测。
    """
    from .profile_lifecycle import remove_profile_tree

    existing = str(launch_options.get("user_data_dir") or "")
    own_profile = ""
    options = dict(launch_options)
    if not existing:
        own_profile = make_ephemeral_profile_path(prefix)
        options["user_data_dir"] = own_profile
        options["persistent_context"] = True
    try:
        async with locked_camoufox(options, launcher) as browser:
            yield browser
    finally:
        if own_profile:
            try:
                remove_profile_tree(own_profile)
            except (OSError, ValueError):
                pass


# Camoufox 只接受它自己录制过的 WebGL 组合，且 **按 os 分别录制**。
# 实测（2026-11-08）：
#   Windows: 11 组，含 Radeon HD 3200 / 8800 GTX / Intel Arc A750 等
#   macOS:   5 组，只有 ATI/Apple/Intel Inc. 系列
# 混用会直接 ValueError 并让浏览器启动失败，所以必须按 os 取。
_WEBGL_BY_OS: dict[str, tuple[str, str] | None] = {
    # Windows：挑录制列表里最新的一档（Intel Arc A750，2022 年），
    # 避免"2026 年还在用 2008 年集显"这种强异常信号。
    "windows": (
        "Google Inc. (Intel)",
        "ANGLE (Intel, Intel(R) Arc(TM) A750 Graphics Direct3D11 vs_5_0 ps_5_0), or similar",
    ),
    # macOS：Apple M1 是近年的主力机型，最不容易被当成异常。
    "macos": ("Apple", "Apple M1, or similar"),
}


def _locale_list_from_env(env: dict | None) -> list[str]:
    """env → Camoufox 的 locale 列表。

    优先级：env["languages"]（random_environment 已派生好）
            > 由 env["locale"] 现派生 > 兜底 en-US。
    兼容手工构造的 env（只有 locale、没有 languages），避免回落成 en-US。
    """
    e = env or {}
    languages = e.get("languages")
    if isinstance(languages, (list, tuple)) and languages:
        return [str(x) for x in languages]
    locale = str(e.get("locale") or "").strip()
    if locale:
        return languages_for_locale(locale)
    return ["en-US", "en"]


def _resolve_headless(headless: bool | str) -> bool | str:
    """容器内把 headless=True 升级成 "virtual"。

    ── 为什么必须这么做（2026-11-09 定位，参考 SunnyRegister 实现）──────

    Camoufox 源码 utils.py 注释（L322-325）写得很明确：

        headless='virtual' reaches here as headless=False (see async_api)
        with a 1x1 Xvfb (virtdisplay.py) that is not a real screen.

    也就是说：
      headless=True       → 真无头，**没有窗口**。Gecko 在无 WM 环境里
                            把 outerWidth/outerHeight 算成「screen 高 − 48」
                            这类值，于是出现物理上不可能的 outer < inner：
                              inner=[1920,1080] outer=[1920,1032]
                              inner=[1600,900]  outer=[1440,852]
                            容器内 0/6 命中；宿主机 Windows 5/5 合法
                            （Windows 有真实 WM 协商边框）。
      headless="virtual"  → **等价 headless=False（有真实窗口）**，
                            显示画在 Camoufox 自带的一小块 Xvfb 上。
                            有窗口 → 有 WM 语义 → outer > inner 天然自洽。

    SunnyRegister 的 python-worker/sunny_core/browser_backend.py:68 用的正是：
        "headless": "virtual" if os.getenv("SUNNY_CONTAINERIZED") ... else True

    另外 virtdisplay.py 说明：screen.* 来自生成的指纹（per-context 应用），
    Xvfb 的 root window 尺寸**不可观测**，所以默认 1x1x24 不影响指纹；
    需要真实帧缓冲时可用 CAMOUFOX_VIRTUAL_DISPLAY_SIZE 覆盖。

    容器判定：存在 /.dockerenv，或 cgroup 里能看到 docker/kubepods。
    """
    if headless != True:  # noqa: E712 - 显式只处理 True 这一种
        return headless

    import os
    from pathlib import Path

    containerized = os.path.exists("/.dockerenv")
    if not containerized:
        try:
            cgroup = Path("/proc/1/cgroup").read_text(encoding="utf-8", errors="ignore")
            containerized = any(k in cgroup for k in ("docker", "kubepods", "containerd"))
        except OSError:
            containerized = False

    # 也允许显式开关，方便在非容器环境做对照实验
    if os.getenv("BROWSER_HEADLESS_VIRTUAL", "").strip().lower() in {"1", "true", "yes"}:
        containerized = True

    return "virtual" if containerized else True


def build_launch_options(
    proxy: str = "",
    profile_path: str = "",
    headless: bool | str = False,
    block_webrtc: bool | None = None,
    env: dict | None = None,
) -> dict:
    """组装 Camoufox 启动参数（引擎层 + 环境层）

    - 有头模式（headless=False）：贴近真实用户，降低风控
    - **容器内必须用 headless="virtual"**（见下方 _resolve_headless），
      这是 Camoufox 官方方案，等价于 `headless=False` + 自带 Xvfb。
    - humanize + geoip + os + locale：拟人化节奏 + IP 地理一致 + 系统指纹一致
      （screen/navigator 由 Camoufox 基于 os 自动生成；WebRTC 公网地址由 geoip 伪造成
      出口 IP，需要彻底关闭时传 block_webrtc=True；timezone 见下方 env 分支——
      geoip 不会注入运行时时区，必须显式传 Playwright 的 timezone_id）
    - user_data_dir：独立 profile（每 worker/账号）

    env（random_environment 产物）：
    - locale：走 Camoufox 原生参数，同时一致地影响 navigator.language 与
      Accept-Language 头（禁止 add_init_script 只改 JS 层——会与请求头不一致）
    - viewport/device_scale_factor：Playwright 布局视口默认是硬编码 1280x720，
      不传则所有注册账号共享同一 innerViewport（强聚类信号）。必须同时用
      Camoufox 原生 screen 约束锁死指纹屏幕尺寸，否则可能出现
      "innerWidth > screen.width" 的现实中不可能组合。
    """
    headless = _resolve_headless(headless)
    # os 只许抽一次：下面 os 与 webgl_config 必须用同一个值。
    # 曾经两次独立 random.choice —— os 抽到 windows、webgl 抽到 macos 表时，
    # Camoufox 直接抛 ValueError（No recorded WebGL data for 'Apple' on Windows）。
    launch_os = (env or {}).get("os") or random.choice(["windows", "macos"])
    options = {
        "headless": headless,
        "humanize": True,
        "geoip": True,
        "os": launch_os,
        # Camoufox 的 locale 接受列表：首项是 navigator.language，
        # 其余进 navigator.languages / Accept-Language。真实浏览器从不只报一种语言，
        # 单一 "en-US" 本身就是可聚类的特征。
        # 来源优先级：env["languages"] > 由 env["locale"] 派生 > 兜底。
        "locale": _locale_list_from_env(env),
        # WebRTC 默认屏蔽。此前的注释担心 "typeof RTCPeerConnection === 'undefined'"
        # 会被一行 JS 判出来，但实测 headless 下暴露真实 ICE 更危险：真实出口 IP
        # 一旦泄漏，代理就白搭了。SunnyRegister 全程 True，对齐它。
        "block_webrtc": True if block_webrtc is None else bool(block_webrtc),
        # WebGL 显卡必须与 os 匹配。
        #
        # 2026-11-08 实测事故：只在 Windows 下测过就把 webgl_config 写成
        # Windows 专用的 ('Google Inc. (Intel)', 'ANGLE (Intel, Intel(R) Arc(TM) A750 ...)')，
        # 而 os 是 random.choice(["windows","macos"]) 抽的。一旦抽到 macos，
        # Camoufox 直接抛
        #   ValueError: No recorded WebGL data for vendor 'Google Inc. (Intel)' ...
        #   from Firefox on macOS
        # 整个浏览器启动失败。所以这里按 os 分表，不匹配就回退到不指定
        # （让引擎自己挑它录制过的合法组合，虽然不一定好但绝不会崩）。
        "webgl_config": _WEBGL_BY_OS.get(launch_os),
        "timeout": BROWSER_LAUNCH_TIMEOUT_MS,
    }
    if proxy:
        options["proxy"] = {"server": proxy}
    if profile_path:
        options["user_data_dir"] = profile_path
        options["persistent_context"] = True
    if env:
        # env["locale"] 已被上面的 "locale" 列表覆盖（列表首项即 locale）；
        # 这里不再单独赋字符串，避免把 languages 打回单值。
        # geoip 只负责按出口 IP 伪装 WebRTC/经纬度；实测它不会把 timezone 写进
        # 浏览器运行时（Camoufox 算出 Asia/Tokyo，Intl 仍返回本机 Asia/Shanghai），
        # 所以时区必须由这里显式注入，否则日本出口 + 本机时区是稳定的风控反信号。
        if env.get("timezone_id"):
            # timezone_id 是 Playwright context 级参数：persistent 时进
            # launch_persistent_context（0.5.x 的 launch() 不再容错非 context
            # 关键字，0.4.11 时代会静默转发给 new_context）；非 persistent 由
            # 调用方在 browser.new_context(timezone_id=...) 单独注入。
            if options.get("persistent_context"):
                options["timezone_id"] = env["timezone_id"]
        # ---- 窗口尺寸：一个常规分辨率，锁死到底 ----
        #
        # 2026-11-08 反复实测后的最简方案。此前踩过的坑：
        #   1) 只传 Screen(min_width=...) → Camoufox 随机放大 screen，
        #      计划 1366x768 实际跑成 2560x1440（"1080p 视口在 4K 屏上"）。
        #   2) viewport / dsf 各自随机 → windows+1.5、macos+1.0 与视口不联动。
        #   3) no_viewport=True → headful 下 outer 变成 158x26（比 inner 还小），
        #      比 headless 的 dw=0 更露。
        #
        # 现在只做三件事：常规 viewport + screen 同尺寸锁死 + dsf=1.0。
        # 实测（headless）inner=1366x768 outer=1366x853 screen=1366x800 dpr=1，
        # inner ≤ screen、outer > inner，全部合法。
        # 注：headless 下 outerWidth-innerWidth 恒为 0（无窗口边框），这是
        # Camoufox/Gecko 的固有行为，任何参数都改不了，也不再追。
        # ★ screen 必须独立于 viewport 选择（2026-11-10 定位）★
        #
        # 曾把 screen 锁成与 viewport 同尺寸（min==max==viewport），这在
        # 「viewport=1920x1080」时会把 availHeight 压到 1040，于是
        # window=(1920,1165) 触发 Camoufox 的 _repair_window_chrome 截断：
        #     outer 1165 → 1040，且 avail 被改写成截断值
        # 结果是 outer ≠ window、avail 数值也不自然。
        #
        # 实测对照（fingerprint screen 决定 clamp 上限）：
        #   screen=1920x1080 window=(1920,1165) → outer=1040  ❌ 被截
        #   screen=1920x1200 window=(1920,1165) → outer=1152  ❌ 仍被截
        #   screen=2560x1440 window=(1920,1165) → outer=1165  ✅ 完整保留
        #                                        inner=1920x1080（=viewport）
        # 后者与存活样本 pep 的实测指纹完全一致：
        #   pep: viewport=1920x1080 screen=1920x1080 outer=1920x1165
        # 区别只在于 pep 时宿主显示缩放是 100%（CSS 2560x1600），
        # 而当前是 150%（CSS 1706x1066），导致同一份 window 被压。
        # 因此 screen 取「独立的高分辨率屏幕池」，保证 avail 始终容得下 window。
        from camoufox.fingerprints import Screen

        if env:
            viewport = env.get("viewport") or {}
            width = int(viewport.get("width", 0))
            height = int(viewport.get("height", 0))
        else:
            width = height = 0
        if width <= 0 or height <= 0:
            width, height = 1920, 1080

        # ★ 2026-11-13 结构性修正：screen 由 random_environment 一并给出 ★
        #
        # 旧顺序「先随机 viewport → 事后凑 screen」会让屏幕与视口不匹配，
        # 例如 1366 视口配 2K 屏、16:9 视口配 16:10 屏 —— 几何自洽但真人罕有。
        # 现在 random_environment 先选屏、再由屏推导视口，screen 是真正的
        # 因果起点。这里优先用 env 带来的 screen，只有老 env（无 screen 键）
        # 才回落到同族推导，保证向后兼容。
        screen = (env or {}).get("screen") or {}
        scr_w = int(screen.get("width", 0) or 0)
        scr_h = int(screen.get("height", 0) or 0)
        if scr_w <= 0 or scr_h <= 0:
            scr_w, scr_h = _screen_for_viewport(width, height)
        if scr_w <= 0 or scr_h <= 0:
            # 没有屏装得下这个视口：把视口降到 1920x1080 档再选一次。
            width, height = 1920, 1080
            scr_w, scr_h = _screen_for_viewport(width, height)
        # ★ screen 必须 min==max 精确锁死 ★
        #
        # 2026-11-13 试过 min 锁目标、max 给 24px 余量，结果 Camoufox 在
        # 区间内随机取值，实测冒出 3440x1440 / 2176x1224 这类**池里不存在的
        # 屏幕**（它用的是自己的面板库），反而更假。因此保持 min==max。
        # 已知副作用：1366x768 会被就近抬到 1366x800，availHeight 从 720 变
        # 752 —— 这个方向是安全的（窗口放得下），不做额外纠正。
        options["screen"] = Screen(
            min_width=scr_w, max_width=scr_w,
            min_height=scr_h, max_height=scr_h,
        )
        # ── 窗口高度必须落在宿主物理工作区内，否则会被 Windows 截断 ──────
        #
        # 2026-11-10 实测（本机工作区 1707x1019）：
        #   window=(1920,1165) → outer=1032  ← 请求 1165 被截到 1032，avail 也变 1032
        #   window=(1920, 965) → outer= 965  ← 未超工作区，请求值完整保留
        #                                     avail=1050（与存活样本 pep 一致）
        # 被截断时 outer ≠ window，且 avail 被改写成「截断后的值」，这两处都会
        # 与真实浏览器不符。因此：window 高度取 min(视口高+chrome, 工作区高-margin)。
        #
        # 工作区高度用 Camoufox 自带的 display 探测拿（它已处理 Windows DPI）。
        #
        # ★ 2026-11-10 二次修正 ★
        # 上一版把 window_h 夹到 largest_display().height - 48（本机 1066-48=1018），
        # 结果是 window 被人为改小，outer 永远到不了 pep 的 1165。
        # 真正的问题是「指纹 screen 太小」而不是「窗口太大」——见 _screen_for_viewport
        # 的注释与实测表。screen 抬到 2560x1440 后 avail 足够，window 不再被截断，
        # 因此这里不再夹取，直接用目标值。
        window_h = height + CHROME_HEIGHT
        # ★ 2026-11-13 修正：window 必须从 screen 反推，不能直接用 viewport+85 ★
        # 旧实现直接 `window_h = height + CHROME_HEIGHT`，而 screen 由另一条
        # （有 bug 的）路径挑成 viewport 同尺寸，于是造出：
        #     viewport=1920x1080 screen=1920x1080 outer=1920x1165   ❌ outer>screen
        # 23% 的注册命中这个组合（284 条日志里 67 条）。这里让 outer 恒 ≤ screen。
        window_w, window_h = _window_for_viewport(width, height, scr_w, scr_h)
        # PEP_EXACT_FP：window 也要原样用 pep 的 (1920,1165)。
        # 注意 pep 的 outer(1165) 确实大于 screen(1080) —— 这是最大化窗口含
        # 边框的正常形态，不是穿帮，此前把它当 bug 修掉的方向是错的。
        if PEP_EXACT_FP:
            window_w, window_h = PEP_WINDOW
        # ── 显式声明窗口尺寸（Xvfb/headless 下 outer 自洽的唯一办法）──────
        #
        # 2026-11-09 实测事故：容器（Xvfb + headless）里 outerWidth/outerHeight
        # 恒为「screen 纵向尺寸 − 48」，出现物理上不可能的组合：
        #   inner=[1920,1080] outer=[1920,1032]   ← outer 高比 inner 还小
        #   inner=[1600,900]  outer=[1440,852]    ← outer 宽高都比 inner 小
        # 容器内 5/5 命中；宿主机 Windows 5/5 合法（Windows 有真实 WM 协商边框）。
        # 把 Xvfb 屏幕放大到 5120x2880 也没用——不是屏幕不够，是没有 WM。
        #
        # 解决：给 Camoufox 传 window=(w, h)。它会把窗口尺寸写进指纹，
        # 由 Gecko 内部按 "窗口尺寸 − chrome 高度" 反推 innerViewport，
        # 于是 outer(inch 即 window) 恒大于 inner，自洽。
        # 实测（容器，Xvfb 5120x2880）：
        #   window=(1920,1165) → inner=[1920,946] outer=[1920,1032] ✅
        #   window=(1600,1000) → inner=[1600,914] outer=[1600,1000] ✅
        #   window=(2560,1525) → inner=[2560,1018] outer=[2560,1104] ✅
        # chrome 高度取 85px（≈1920x1080 屏上的 Windows Firefox 工具栏高度），
        # 即 window 高度 = 目标视口高度 + 85。
        #
        # ★ 2026-11-10 回退修正 ★
        # 曾在容器化期间删掉这一行（理由是 headless="virtual" 自带真实窗口），
        # 但宿主机 Windows 从不走 virtual，删掉后 outer 立刻退回
        # 「screen 高 − 48」的估算值，产生 outer < inner 的非法指纹。
        # 证据（DB registrations 日志对照）：
        #   pep 注册 reg 4520（11-08，有 window）：
        #     viewport=1920x1080 screen=1920x1080 outer=1920x1165  ✅ 1080+85
        #   change-crust-rush reg 4522（11-10，window 被删）：
        #     viewport=1536x731  screen=1536x864  outer=1536x816   ❌ outer < inner
        # 因此 window 必须在两条路径上都传，不能依赖 virtual。
        options["window"] = (window_w, window_h)
        # ★ 2026-12-12 修正：windows 指纹强制 dpr=1（config 层，非 Playwright dsf）★
        #
        # fpgen 的 window.devicePixelRatio 不在 FPGEN_DATA 映射里（fpgen.yml 注释：
        # "devicePixelRatio is not mapped: any value but 1 is a spoofing tell unless
        # the whole geometry is scaled with it"），但历史批次实测 dpr=2 有 96 条、
        # 1.25/1.5 有 105 条 —— 说明运行时 dpr 并不是恒 1。实测 fpgen 120 抽：
        #   {1: 62, 1.25: 25, 1.5: 13, 2: 5, 2.5: 2, 3: 1, 1.71: 2, 1.94: 3, …}
        # 其中 1.714/1.935/1.052 连 Camoufox 自己的 PLAUSIBLE_DPR['win'] 都不在
        # （coherence.py:43 注释称其为 "scraped artefacts"）。
        #
        # 而 SCREEN_POOL 的 CSS 尺寸全部按 100% 缩放选择：
        #   dpr=2 + screen=2560x1440(CSS) → 物理面板 5120x2880，不存在
        #   dpr=2 + screen=1792x1120      → 3584x2240，不存在（reg_4463 实测）
        # 「计划 dsf=1.0、运行时 dpr≠1」本身就是计划值与实际值脱节的自查项。
        #
        # 修复：通过 CAMOU_CONFIG 键 'window.devicePixelRatio' 钉死 1。
        # 不能走 Playwright 的 device_scale_factor（持久化 context 拒收，
        # 见下方 B 实测）；config 键是 Camoufox 自己的指纹配置通道，
        # coherence.apply() 的 device-pixel-ratio 规则也读这个键。
        # 代价：放弃 Windows 125%/150% 缩放人群（约 28%），换来全部组合自洽。
        if launch_os == "windows":
            options.setdefault("config", {})["window.devicePixelRatio"] = 1
        # ★ 绝不设置 options["viewport"]，也绝不设置 device_scale_factor ★
        #
        # 2026-11-09 三次试错的实测结论（容器 + Xvfb + persistent_context）：
        #
        #  A) + viewport={1366,768}  →  inner=[1366,768] outer=[1366,720] ❌
        #     Playwright 的 viewport 直接钉死 innerWidth/Height，但 headless
        #     下 outerWidth/Height 由 Gecko 按「screen 高 − 48」独立估算，
        #     两者不联动 → viewport 高 ≥ outer 高时出现 outer < inner。
        #
        #  B) + device_scale_factor=1.0
        #       →  ERR BrowserType.launch_persistent_context:
        #              "deviceScaleFactor" option is not supported with
        #              null viewport
        #     Playwright 在持久化 context 下禁止 dsf 与 null viewport 共存。
        #     此前代码没报错，是因为同时传了 viewport（掩盖了这个冲突），
        #     而 viewport 又把 outer 弄坏 —— 两个问题互相掩盖。
        #
        #  C) 只给 window=(w, h)，其余全不传  →  实测 ✅
        #       window=(1920,1165) → inner=[1920,1079] outer=[1920,1165]
        #       window=(1600,1000) → inner=[1600,914]  outer=[1600,1000]
        #     Gecko 自己按「window 高 − chrome」推导 inner，天然 outer > inner。
        #     dsf 由 Camoufox 指纹内部按 OS 决定（OS 已收敛为 windows、主值 1.0），
        #     不需要外部再锁。
        #
        # 结论：持久化路径下 window 是唯一正确入口，viewport/dsf 都必须缺席。
    return options


def context_options_from_env(env: dict | None, *, locale_fallback: str = "en-US") -> dict:
    env = env or {}
    locale = str(env.get("locale") or locale_fallback)
    languages = env.get("languages") or languages_for_locale(locale)
    out: dict = {
        # Playwright context 的 locale 只接受单值；语言列表由 Camoufox 启动参数提供。
        "locale": locale,
    }
    if env.get("timezone_id"):
        out["timezone_id"] = env["timezone_id"]
    # 窗口：一个常规分辨率，screen 同尺寸锁死，dsf 固定 1.0（与启动参数一致）。
    # 这三者必须一起给，否则 Playwright 会回落成硬编码 1280x720 或与
    # launch 里的 screen 打架。
    from camoufox.fingerprints import Screen
    vp = (env or {}).get("viewport") or {}
    w = int(vp.get("width", 0)) or 1920
    h = int(vp.get("height", 0)) or 1080
    out["viewport"] = {"width": w, "height": h}
    out["screen"] = Screen(min_width=w, max_width=w, min_height=h, max_height=h)
    out["device_scale_factor"] = 1.0
    # 供调用方记录日志用
    out["_languages"] = languages
    return out


def context_options_for(launch_options: dict | None) -> dict:
    """从 build_launch_options 的产物反推 browser.new_context(**...) 参数。

    为什么需要这层：那 5 个调用点手里只有 launch_options，没有原始的 env 字典，
    而 locale / timezone / viewport / dsf 全都写在 launch_options 里。
    非持久化路径下这些值没进 launch()，必须在 new_context 补上，否则
    回落到 Playwright 默认（locale=en-US、视口 1280x720、时区=本机），
    直接造出「日本出口 + en-US + 上海时区」三重矛盾。

    注意：Playwright context 的 locale 只接受单值字符串；语言列表由
    Camoufox 启动参数（launch_options["locale"] 列表）负责。
    """
    lo = launch_options or {}
    out: dict = {}

    # locale：优先用 build_launch_options 存下的 _ctx_locale，
    # 否则取 launch_options["locale"] 列表首项
    lib_loc = str(lo.get("_ctx_locale") or "")
    if lib_loc:
        out["locale"] = lib_loc
    else:
        loc = lo.get("locale")
        if isinstance(loc, (list, tuple)):
            out["locale"] = str(loc[0]) if loc else "en-US"
        elif isinstance(loc, str) and loc:
            out["locale"] = loc

    # timezone：非持久化路径存在 _ctx_timezone_id；persistent 路径在 timezone_id
    tz = str(lo.get("_ctx_timezone_id") or lo.get("timezone_id") or "")
    if tz:
        out["timezone_id"] = tz

    # ── 窗口尺寸：交给 Camoufox（对齐 SunnyRegister）───────────────────
    # SunnyRegister 的 python-worker/sunny_core/browser_backend.py:87-91
    # 在 context 层只设三样：no_viewport / locale / timezone_id。
    #
    # no_viewport=True 的正确含义是「别用 Playwright 的默认视口
    # （硬编码 1280x720）」，让浏览器用自己窗口的真实尺寸。
    # 它只有在 headless="virtual"（= headless=False，有真实窗口）时才有意义；
    # 在真无头（headless=True）下传它反而会让 outer 退回垃圾值。
    # 所以两者必须配套：_resolve_headless 负责切 virtual，这里负责 no_viewport。
    out["no_viewport"] = True

    if "locale" not in out:
        out["locale"] = "en-US"
    return out


# 运行时真实指纹探针：页面内读取实际生效值，用于日志核验（计划值 ≠ 实际值）
# 覆盖两组信号：
# 1) 计划值核对：timezone/viewport/dpr/screen/language（启动参数是否真生效）
# 2) 自洽性核对：outer(浏览器 chrome 高度)/platform/colorDepth（headless 完整性与
#    os 声明是否矛盾——Camoufox 升级或配置漂移导致穿帮时，日志当天可见）
FINGERPRINT_PROBE_JS = """
() => ({
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    viewport: `${window.innerWidth}x${window.innerHeight}`,
    outer: `${window.outerWidth}x${window.outerHeight}`,
    screenX: window.screenX,
    screenY: window.screenY,
    dpr: window.devicePixelRatio,
    screen: `${screen.width}x${screen.height}`,
    platform: navigator.platform,
    hardwareConcurrency: navigator.hardwareConcurrency,
    colorDepth: screen.colorDepth,
    language: navigator.language,
    languages: Array.from(navigator.languages || []),
})
"""


async def probe_runtime_fingerprint(page) -> dict:
    """读取浏览器运行时的真实指纹值；异常或非 dict 结果返回空 dict（不阻塞主流程）。"""
    try:
        result = await page.evaluate(FINGERPRINT_PROBE_JS)
        return result if isinstance(result, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


# ------------------------------------------------------------------
# 指纹随机化：每次注册不同的视口/时区/语言组合（避免指纹簇）
# 关键约束：时区/语言必须与代理出口 IP 地区一致，否则"欧洲时区+日本IP"是风控反信号
# ------------------------------------------------------------------

VIEWPORTS = [
    (1366, 768), (1440, 900), (1536, 864), (1920, 1080), (1280, 800), (1600, 900), (1680, 1050),
]
# 视口池按真实桌面市场份额加权（statcounter 桌面分辨率分布的近似）。
# 为什么必须加权：均匀随机会产生「每个分辨率占比 ~14%」的边缘分布，而真实人口
# 1920x1080 一款占 ~23%、前三款覆盖 ~50%——均匀分布在人类群体中统计不可能出现，
# 反欺诈侧单看边际分布即可判定非人类。加权后与真实网民群体混同，聚类信号消失。
# 视口池：只保留 Camoufox 有录像数据的 **主流桌面分辨率**。
#
# 2026-11-08 实测事故：池里的 (1280, 800) 走 Screen(min==max) 时，
# Camoufox 找不到该分辨率的录像，就近取整成 1366x800，于是
#   计划 viewport=1280x800，运行时 screen=1366x800
# inner/screen 关系突然不自洽。这类"非主流"值（1280x800/1360x768/
# 1152x864/1280x960/1280x1024）收益极低、风险极高，直接移除。
#
# 保留的 9 个都是真实桌面市场的主力分辨率，权重按 StatCounter 桌面口径近似。
VIEWPORT_POOL: list[tuple[tuple[int, int], float]] = [
    ((1920, 1080), 24.0),   # FHD，绝对主力
    ((1366, 768), 14.0),    # 老笔记本
    ((1536, 864), 11.0),    # 125% 缩放的 FHD
    ((1440, 900), 7.0),     # MacBook Air 13
    ((1600, 900), 5.0),     # HD+
    ((1680, 1050), 2.0),    # 16:10 老款
    # ★ 2026-11-13 补齐小屏档 ★
    # screen→viewport 反推后，1280/1366 这类小屏找不到能放下的主流档，
    # 会落到「屏宽-16 / 屏高-40-85」的非标准值（1264x595、1350x643），
    # 而真实小屏用户的视口恰恰是这些标准档 —— 补进来让兜底也命中。
    ((1280, 720), 3.0),     # 1280x720 屏的原生视口
    ((1280, 800), 2.0),     # 1280x800 屏（16:10 小本）
    ((1366, 683), 3.0),     # 1366x768 屏的「非最大化」窗口
    ((1366, 635), 4.0),     # 1366x768 屏最大化的**实测**视口（720-85，Camoufox 实报）
    # ★ 2026-11-13 移除 (2560,1440) 视口 ★
    # 视口 2560x1440 需要 screen 高 ≥ 1440+85=1525，而主流屏最高就是 1440，
    # 等于「窗口比屏幕还高」——物理不可能。要保留它就必须报 4K/2K 屏，而 2K 屏
    # 上开满 2560x1440 视口本身也是极罕见的形态。同时它会让 _screen_for_viewport
    # 找不到可容纳的 screen（实测 40/40 返回 NO SCREEN）。
    # 顺带移除 (1280,720)：与 11-08 已移除的 (1280,800) 是同一个坑（非主流分辨率
    # 走 Screen(min==max) 会被 Camoufox 就近取整，inner/screen 关系不自洽）。
]
VIEWPORTS = [vp for vp, _w in VIEWPORT_POOL]
_VIEWPORT_WEIGHTS = [w for _vp, w in VIEWPORT_POOL]
# macOS 侧视口子池：剔除 4K(3840x2160)——Retina Mac 配 8K 显示器真实占比
# ~0.01%，抽中即产生稀有组合；4K 留给 Windows（dpr=1 的 4K 屏是常见形态）。
_MACOS_EXCLUDE = {(3840, 2160)}
VIEWPORTS_MACOS = [vp for vp in VIEWPORTS if vp not in _MACOS_EXCLUDE]
_VIEWPORT_WEIGHTS_MACOS = [w for vp, w in VIEWPORT_POOL if vp not in _MACOS_EXCLUDE]
# os 按桌面端市场份额加权（Windows ~72% / macOS ~16% / 其它，池内两选项归一）
# os 收敛为 windows 单一值。
#
# 此前是 windows 78% / macos 22%，但 dsf 现固定 1.0，而真实 Mac 几乎全是
# Retina（dpr=2）。「macOS + dpr=1」是稀有组合，等于凭空制造矛盾。
# 同时 webgl renderer 在 headless 下会随机落到 AMD Radeon HD 3200（2008 年
# 集显）这类老古董上，配上 macOS 更不合理。
# 收敛到 windows 后，平台/显卡/缩放三者天然自洽。
OS_POOL: list[tuple[str, float]] = [("windows", 1.0)]
OS_NAMES = [name for name, _w in OS_POOL]
_OS_WEIGHTS = [w for _name, w in OS_POOL]

# Gecko 窗口 chrome 高度（标题栏 + 标签栏 + 地址栏 + 书签栏，Windows Firefox）。
# 传 window=(w, h + CHROME_HEIGHT) 时，Gecko 按「窗口高 − chrome」推导
# innerHeight，于是 outer(=window) 恒大于 inner，指纹自洽。
# 实测锚点（11-08 pep 注册日志）：window=(1920,1165) → inner 高 1080。
CHROME_HEIGHT = 85

# 任务栏占用的高度（Windows 底部任务栏，100% 缩放下 40px）。
TASKBAR_HEIGHT = 40

# Camoufox 报出的 availHeight 相对 screen.height 的固定差额。
# 实测 10/10 都是 48：1920x1080→1032(=1080-48)、1440x900→852、
# 1366x768→720(=768-48)、2560x1440→1392。少数样本是 40（1040/1400/1560），
# 取较大的 48 作为安全上界，避免挑中放不下的视口档。
AVAIL_HEIGHT_INSET = 48

# 窗口高度相对宿主物理显示高度的预留量（任务栏 + 边框）。
WORKAREA_MARGIN = 48

# screen 锁定时 max 相对 min 放宽的像素。
# 实测 Screen(min==max==1366x768) 会被 Camoufox 就近抬到 1366x800，
# 导致 availHeight 变成 screen_h-48 的低值、视口被连累成非标准值。
# 给 max 留一点余量，让它稳定落在目标面板附近。
SCREEN_MAX_SLACK = 24

# ── PEP_EXACT_FP：原样复刻存活样本 pep 的指纹（2026-11-13 新增）───────────
#
# 唯一活过 39h+ 的账号 pep（reg 4520）实测指纹：
#   viewport=1920x1080  screen=1920x1080  outer=1920x1165  inner=1920x1080
# 关键形态：**innerHeight == screen.height**（最大化窗口，视口高等于屏高）。
#
# 而 2026-11-10 ~ 11-13 所有死号都是 inner < screen
# （例：turbine vp=1600x900 screen=1920x1080，5 分钟即死）。
#
# 此前几轮把「outer(1165) > screen(1080)」当成穿帮并据此改造推导逻辑，
# 恰恰消除了 pep 的存活形态。本开关用于 A/B 验证：置 1 时无视一切推导，
# 直接产出 pep 的三个值。
PEP_EXACT_FP = os.environ.get("PEP_EXACT_FP", "0").strip() == "1"
PEP_VIEWPORT = (1920, 1080)
# ★ 方案 Y（2026-11-13 实测定型）★
# 经真实浏览器 4 组对照（.runtime/_test_window_break.py）：
#   screen=1920x1080 win=(1920,1165) → outer=1032  ❌ clamp 到 availHeight
#   screen=1920x1080 win=(1920,1300) → outer=1032  ❌ 加高也没用
#   screen=2560x1600 win=(1920,1165) → outer=1165  ✅ inner=1920x1080
#   screen=3840x2160 win=(1920,1165) → outer=1165  ✅ inner=1920x1080
# 结论：Camoufox 的 clamp 上界是 screen.availHeight，screen 必须够高才能让
# window 完整落地。pep 的 (screen=1920x1080, outer=1165) 在本机 150% 缩放下
# 物理不可复现，因此取 screen=2560x1600 保住 inner=1920x1080 + outer=1920x1165
# 这两个「页面实际渲染、协议侧直接可见」的值。
PEP_SCREEN = (2560, 1600)
PEP_WINDOW = (1920, 1165)

# 指纹 screen 的候选面板：**真实主流桌面分辨率**，按 StatCounter 桌面口径加权。
#
# ★ 2026-11-13 修正：上一版这里是 (2560x1440/2560x1600/3840x2160/3440x1440)
#   四个高分屏，理由是「screen 必须容得下 window=viewport+85，否则被 clamp」。
#   那个方向是错的，实测数据证明它把指纹推到了更糟的状态：
#     DB registrations 日志（284 条可解析的实际指纹行）
#       23% (67/284) 出现 outerHeight > screen.height
#       reg 4520: viewport=1920x1080 screen=1920x1080 outer=1920x1165
#       reg 4511: viewport=1536x864  screen=1536x864  outer=1536x949
#   即 window 的请求值没被 clamp（因为宿主 WM 放行了），但 screen 报的还是
#   viewport 同尺寸 —— 于是 outer 比 screen 还大。这是**几何上不可能**的状态：
#   窗口不可能大于屏幕，`window.outerHeight > screen.height` 一行 JS 就能抓。
#
#   正确关系是「screen 决定 window 上限」，不是「window 决定 screen 下限」：
#   真实浏览器里 outer 恒 ≤ screen 高度（任务栏/边框在内），所以要么把 screen
#   抬到能容纳 window，要么把 window 压到 screen 以内 —— 后者才是真人形态，
#   因为 1920x1080 屏上真的跑不了 1165 高的窗口。
#
#   因此候选池改回真实分辨率，并由 `_window_for_viewport()` 反推合法 window。
SCREEN_POOL: list[tuple[tuple[int, int], float]] = [
    ((1920, 1080), 24.0),   # FHD，绝对主力
    ((1366, 768), 14.0),    # 老笔记本（1366 视口的原生屏）
    ((1536, 864), 11.0),    # 125% 缩放的 1920x1080 屏
    ((2560, 1440), 8.0),    # QHD
    ((1440, 900), 7.0),     # MacBook Air 13
    ((1600, 900), 5.0),     # HD+
    ((1680, 1050), 2.0),    # 16:10 老款
    ((1920, 1200), 3.0),    # 16:10 FHD+，1920 视口的原生同宽屏
    ((2560, 1600), 3.0),    # 16:10 QHD+（2560 视口同宽）
    # ★ 2026-11-13 移除 1280x720 / 1280x800 ★
    # 逐档实测（.runtime/_screen_rounding.py）Camoufox 对 Screen 目标的响应：
    #   1366x768  → 1366x768   ✅ 精确
    #   1280x720  → 1366x768   ⚠ 被就近抬走
    #   1280x800  → 1366x800   ⚠ 被就近抬走
    #   1440x900 / 1536x864 / 1600x900 / 1680x1050 / 1920x1080 / 2560x1440 全部精确
    # 即 Camoufox 的面板库里没有 1280 宽的低分屏，请求它只会得到 1366 系列，
    # 于是「screen 与 viewport 配对」的假设失效（视口按 1280 推导、屏幕却是 1366）。
    # 与其留着产出错配，不如从池里去掉 —— 1280 低分屏在 2026 年确实已属边缘。
]
_SCREEN_SIZES = [s for s, _w in SCREEN_POOL]
_SCREEN_WEIGHTS = [w for _s, w in SCREEN_POOL]


def _screen_for_viewport(
    viewport_w: int, viewport_h: int, *, rng: random.Random | None = None
) -> tuple[int, int]:
    """为给定视口挑一个**与视口同族**的真实屏幕。

    ★ 2026-11-13 二次修正：从「随机加权挑一块能装下的屏」改成「同族配对」★

    上一版按权重随机挑，实测 8 次里出现：
        viewport=1366x768 → screen=2560x1440   ❌ 1366 的笔记本配 2K 屏
        viewport=1536x864 → screen=1680x1050   ❌ 16:9 视口配 16:10 屏
        viewport=1920x1080 → screen=2560x1440  （可接受，但概率偏高）
    这些组合单独看几何自洽，但**屏幕与视口不匹配**在真实用户里占比极低
    （1366 笔记本几乎一定是 1366x768 屏），是典型的自动化特征。

    正确关系：视口尺寸是 screen 的「窗口化结果」，screen 就该是这块屏本身。
    Windows 上 100% 缩放时 inner == screen - chrome 高度，因此屏幕取
    「与视口宽相同、高最小的那档」，即同一块屏。

    规则：
      1. 优先取 screen.width == viewport_w 且 screen.height >= viewport_h + CHROME_HEIGHT
         的档（同宽同族，最自然）；
      2. 没有则取 screen.width 略大（≤ viewport_w * 1.15）里最接近的一档；
      3. 再没有则返回 (0, 0)，由调用方把 viewport 降档。
    """
    picker = rng or random
    need_h = viewport_h + CHROME_HEIGHT

    # ★ 2026-12-12 修正：加「视口不超屏」硬约束 ★
    #
    # 旧实现的 near 阶段只要求 screen.width >= viewport_w，没有反向约束——
    # 于是「先选大屏再由屏推小视口」的另一条路径（_viewport_for_screen）与
    # 「先选视口再找屏」的本函数在两种调用序下可能配出**视口比屏幕还宽**的组合：
    #   reg_4496: viewport=1600x900  screen=1440x900   ❌ 视口宽于屏，物理不可能
    #   reg_4487: viewport=1440x900  screen=1600x900   ❌ 16:10 视口配 16:9 屏
    # 反欺诈侧 window.innerWidth > screen.width 一行 JS 就能抓。
    # 所有候选阶段统一要求 scr_w >= viewport_w（screen 是物理事实，视口必须
    # 装得进屏），near 阶段同时保留「宽不超 1.15 倍」的上界避免 1366 配 2K。
    same_w = [
        s for s in _SCREEN_SIZES
        if s[0] == viewport_w and s[1] >= need_h
    ]
    if same_w:
        # 同宽的多档（如 1920x1080 / 1920x1200）取高度最小的一档
        return min(same_w, key=lambda s: s[1])

    near = [
        s for s in _SCREEN_SIZES
        if viewport_w <= s[0] <= int(viewport_w * 1.15) and s[1] >= need_h
    ]
    if near:
        return min(near, key=lambda s: (s[0] - viewport_w, s[1]))

    # 视口太小/太大而池里没有同族屏：退回到「能装下的最接近宽度」
    fits = [s for s in _SCREEN_SIZES if s[0] >= viewport_w and s[1] >= need_h]
    if fits:
        return min(fits, key=lambda s: (s[0] - viewport_w, s[1]))

    return (0, 0)


def _window_for_viewport(
    viewport_w: int, viewport_h: int, screen_w: int, screen_h: int
) -> tuple[int, int]:
    """反推合法的 window 尺寸：**outer 绝不超过 screen，也不超过工作区**。

    真人浏览器的硬约束（反欺诈侧零成本可测）：
        window.outerHeight <= screen.height
        window.outerWidth  <= screen.width
        screen.availWidth  == screen.width        （左右无 dock 时）
        screen.availHeight == screen.height - 任务栏(≈40)
        window.outerHeight - window.innerHeight ≈ chrome 高度(60~120px)

    ★ 2026-11-13 修正：宽度也必须留出余量 ★
    实测 screen=1366x768 时给出 window=(1366,853)，跑出来
        avail=[1313, 728]
    availWidth 被压到 1313 —— 窗口与屏同宽时，Windows 的边框/停靠区会
    侵蚀可用宽度，导致 availWidth ≠ screen.width。真实浏览器里
    availWidth 几乎总等于 screen.width，差异本身就是异常信号。
    因此窗口宽度最多取 screen_w - 16（左右各留 8px）。
    """
    # 宽度：视口就是窗口的内容宽度，二者必须一致（window 宽度决定 innerWidth）。
    window_w = max(viewport_w, 320)
    # 高度：Gecko 恒按「outer - 85」推 inner（10 次实测 chrome 全部 = 85）。
    # 因此要拿到目标高，window 高必须 = 目标高 + 85，且 window 高不能超过
    # 工作区可用高度（screen_h - 任务栏 40），否则会被压、inner 随之缩水。
    # 2026-11-13 实测对照：
    #   screen=1366x768 avail=1366x728，window=768（=683+85 但>728）
    #     → outer=728 inner=643   ❌ 目标 683，实际 643
    #   screen=1366x768 avail=1366x728，window=728
    #     → outer=728 inner=643   同样被压
    # 结论：screen_h=768 时 inner 上限就是 728-85=643，想要 683 必须换更大的屏。
    # 这由 _viewport_for_screen 保证（它只会挑 vh+85 <= screen_h 的档），
    # 这里再夹一次作为兜底。
    window_h = min(viewport_h + CHROME_HEIGHT, max(screen_h, 240))
    return window_w, window_h


# 一块屏上浏览器窗口最可能占多大（视口 = 屏宽 × 比例，再扣 chrome）。
# 真人不最大化时窗口通常是屏宽的 70%~95%，高度扣掉任务栏与 chrome。
_VIEWPORT_FILL_RATIOS: tuple[tuple[float, float], ...] = (
    (1.00, 1.00),   # 最大化（最常见）
    (0.94, 0.96),
    (0.88, 0.92),
    (0.80, 0.86),
)


def _viewport_for_screen(screen_w: int, screen_h: int, os_name: str = "windows") -> tuple[int, int]:
    """由屏幕反推一个**自然的窗口视口**。

    真相是 viewport 从属于 screen：用户先有屏，浏览器窗口是屏上的窗口。
    因此这里从 screen 出发算 viewport，保证
        viewport_w <= screen_w
        viewport_h + CHROME_HEIGHT <= screen_h     （窗口含 chrome 不超出屏）
    并让结果落在真实分布的视口档附近（对齐到 VIEWPORTS 里最接近的档，
    避免产出 1918x1073 这种一眼假的非标准值）。
    """
    fill_w, fill_h = random.choices(_VIEWPORT_FILL_RATIOS, weights=[55.0, 20.0, 15.0, 10.0], k=1)[0]
    raw_w = int(screen_w * fill_w)
    # 最大化时：窗口高 = 屏高 − 任务栏(40) − 少量边框，且必须容得下 chrome
    raw_h = int(screen_h * fill_h) - 40
    max_h = screen_h - CHROME_HEIGHT
    raw_h = min(raw_h, max_h)
    raw_w = min(raw_w, screen_w)

    # 对齐到最接近的主流视口档。
    #
    # ★ 硬约束（2026-11-13 实测固化）★
    # Gecko 恒按 inner = outer - 85 推导，而 outer 被工作区压到 screen_h-40，
    # 因此**实际 inner 高 = screen_h - 40 - 85 = screen_h - 125**。
    # 想拿到目标视口高 vh，必须满足 vh <= screen_h - 125，等价于
    #     vh + 125 <= screen_h
    # 旧条件写的是 vh + CHROME_HEIGHT(85) <= screen_h，漏掉了任务栏 40，
    # 于是在 1366x768 屏上挑 1366x683（683+85=768 恰好等于屏高），
    # 实跑却被压成 643 —— 视口档落空。
    best: tuple[int, int] | None = None
    best_score = None
    # Camoufox 实际报出的 availHeight = screen_h - 48（实测 10/10：
    #   1920x1080 → 1032/1040、1440x900 → 852、1366x768 → 720、2560x1440 → 1392）
    # 而 inner 高 = availHeight - 85。因此可用视口高的上界是
    #     screen_h - 48 - 85 = screen_h - 133
    # 旧条件用 TASKBAR(40)+CHROME(85)=125，少算 8px，于是 1440x900 屏上
    # 挑中 1366x768（768+125=893<=900 判定可行），实跑 inner 只有 767。
    avail_like = screen_h - AVAIL_HEIGHT_INSET
    for vw, vh in VIEWPORTS:
        if vw > screen_w or vh + CHROME_HEIGHT > avail_like:
            continue
        score = abs(vw - raw_w) / max(raw_w, 1) + abs(vh - raw_h) / max(raw_h, 1)
        if best_score is None or score < best_score:
            best, best_score = (vw, vh), score
    if best is not None:
        return best
    # ★ 2026-12-12 修正：fallback 不再产出算术值 ★
    #
    # 旧实现兜底返回「屏宽 × (availHeight − chrome)」这类算术结果，实测产出
    #   reg_4526: viewport=1366x739  screen=1536x864
    # 以及 1366x731 / 1440x767 等一批非标准档。真实用户的视口几乎全是主流档
    # （1920x1080 / 1366x768 / 1536x864 / 1440x900…），1366x739 在任何真实
    # 人群里占比为 0 —— 反欺诈侧查一次 window.innerWidth 即可判定非人类，
    # 收益（流程能跑）远低于代价（整条指纹全废）。
    #
    # 正确兜底：把视口**降档**到一块真实屏幕能容纳的最大标准档。
    # 逐档降屏幕高度找标准视口；全部失败才用屏宽配「最大标准高度」。
    # 这保证产出的 (viewport_w, viewport_h) 恒属于 VIEWPORTS 主流档。
    narrower: tuple[int, int] | None = None
    for vw, vh in VIEWPORTS:
        if vw <= screen_w and vh + CHROME_HEIGHT <= avail_like:
            # 找「视口最宽优先、其次更高」的标准档（贴近最大化窗口形态）
            if narrower is None or (vw, vh) > (narrower[0], narrower[1]):
                narrower = (vw, vh)
    if narrower is not None:
        return narrower
    # 极端兜底（理论上不可达）：屏比最小标准档还小。
    # 此时只能用算术值保流程，但把宽度夹回屏宽以内。
    cand_w = max(320, min(screen_w, 1024))
    cand_h = max(240, avail_like - CHROME_HEIGHT)
    return cand_w, cand_h
# dsf 按 os 条件加权：macOS 绝大多数 Retina(2.0)；Windows 以 100% 缩放(1.0)为主，
# 125%/150% 为常见显示缩放。集合与历史一致，只把概率改成真实形态。
_DSF_BY_OS: dict[str, tuple[list[float], list[float]]] = {
    "macos": ([1.0, 2.0], [10.0, 90.0]),
    "windows": ([1.0, 1.25, 1.5], [72.0, 15.0, 13.0]),
}
# 地区 → 匹配的时区池（与出口 IP 地理一致）
TIMEZONE_BY_REGION = {
    "JP": ["Asia/Tokyo"],
    "SG": ["Asia/Singapore"],
    "HK": ["Asia/Hong_Kong"],
    "TW": ["Asia/Taipei"],
    "KR": ["Asia/Seoul"],
    "US": ["America/New_York", "America/Los_Angeles", "America/Chicago", "America/Denver"],
    "GB": ["Europe/London"],
    "DE": ["Europe/Berlin"],
    "FR": ["Europe/Paris"],
    "AU": ["Australia/Sydney", "Australia/Melbourne"],
    "CA": ["America/Toronto", "America/Vancouver"],
    "IN": ["Asia/Kolkata"],
    "NL": ["Europe/Amsterdam"],
    "SE": ["Europe/Stockholm"],
    "TH": ["Asia/Bangkok"],
    "MY": ["Asia/Kuala_Lumpur"],
    "VN": ["Asia/Ho_Chi_Minh"],
    "ID": ["Asia/Jakarta"],
    "PH": ["Asia/Manila"],
}
# 英文系 locale（OpenAI 界面保持英文，避免破坏流程文案匹配）
LOCALES = ["en-US", "en-GB", "en-CA", "en-AU"]
# 地区 → 与出口地理一致的 locale 子集。
#
# 关键修复（2026-11-08）：此前这张表只有 US/GB/CA/AU，日本出口全部落到兜底的
# en-US/en-GB，于是形成「Asia/Tokyo 时区 + en-GB 语言」这种现实中几乎不存在的组合
# —— 这是最强的一类风控反信号。Locale 与出口地区必须同源，宁可让界面变日语
# （流程文案匹配已改为多语言选择器），也不能留地理矛盾。
LOCALES_BY_REGION = {
    "US": ["en-US"],
    "GB": ["en-GB"],
    "CA": ["en-CA", "en-US"],
    "AU": ["en-AU", "en-GB"],
    "JP": ["ja-JP"],
    "KR": ["ko-KR"],
    "TW": ["zh-TW"],
    "HK": ["zh-HK"],
    "SG": ["en-SG", "en-US"],
    "DE": ["de-DE"],
    "FR": ["fr-FR"],
    "NL": ["nl-NL"],
    "SE": ["sv-SE"],
    "IN": ["en-IN"],
    "TH": ["th-TH"],
    "MY": ["ms-MY", "en-MY"],
    "VN": ["vi-VN"],
    "ID": ["id-ID"],
    "PH": ["en-PH"],
}
# 每种 locale 对应的次级语言偏好（写进 navigator.languages 与 Accept-Language）。
# SunnyRegister 用 ["ja-JP","ja"] 单 profile 全自洽；我们按 locale 派生，效果相同。
SUBLANGS_BY_LOCALE = {
    "ja-JP": ["ja"],
    "ko-KR": ["ko"],
    "zh-TW": ["zh-Hant", "zh"],
    "zh-HK": ["zh-Hant", "zh"],
    "zh-CN": ["zh-Hans", "zh"],
    "de-DE": ["de"],
    "fr-FR": ["fr"],
    "nl-NL": ["nl"],
    "sv-SE": ["sv"],
    "th-TH": ["th"],
    "ms-MY": ["ms"],
    "vi-VN": ["vi"],
    "id-ID": ["id"],
}
PROXY_REGION_TIMEOUT_SECONDS = 10
BROWSER_LAUNCH_TIMEOUT_MS = 60_000


async def detect_proxy_region(proxy: str = "") -> str:
    """探测出口 IP 的地区代码（如 JP/SG/US）。

    ── 2026-11-09 变更：白名单地区优先，不再盲信实际出口 ────────────
    此前只按 api.ip.sb/geoip 的实际出口判定，于是：
      · 节点被切到 US → region=US → locale=en-US → 注册出来是英文账号
      · 目标一直是日本出口 + ja-JP，节点一漂移整批就乱
    现在改为：
      1) 若 .env 的 CLASH_ALLOWED_REGION_KEYWORDS 能归一成单一地区代码
         （当前 "日本" → JP），**直接采用**，不再探测。
         目的：把 region/locale **锁死在日本**，与节点白名单保持一致。
      2) 白名单里没有地区信息时才回退到实际探测。
      3) 想强制探测设 BROWSER_FORCE_DETECT_REGION=1。

    返回空串时调用方会退回英文池，不会崩。
    """
    import os

    if os.getenv("BROWSER_FORCE_DETECT_REGION", "").strip().lower() not in {"1", "true", "yes"}:
        forced = forced_region_from_allowlist()
        if forced:
            return forced

    try:
        from .http_client import get_sync

        text = await asyncio.wait_for(
            asyncio.to_thread(
                get_sync,
                "https://api.ip.sb/geoip",
                proxy=proxy or None,
                timeout=8,
            ),
            timeout=PROXY_REGION_TIMEOUT_SECONDS,
        )
        import json as _json

        data = _json.loads(text)
        return str(data.get("country_code") or data.get("country") or "").upper()
    except Exception:
        return ""


# 关键字 → 地区代码。只覆盖项目实际会用到的地区，命中即可锁定。
_REGION_KEYWORD_MAP: dict[str, str] = {
    "日本": "JP", "japan": "JP",
    "新加坡": "SG", "singapore": "SG",
    "香港": "HK", "hong kong": "HK",
    "台湾": "TW", "taiwan": "TW",
    "韩国": "KR", "korea": "KR",
    "美国": "US", "united states": "US",
    "英国": "GB", "united kingdom": "GB",
    "德国": "DE", "germany": "DE",
}


def forced_region_from_allowlist() -> str:
    """从 CLASH_ALLOWED_REGION_KEYWORDS 推出被锁定的地区代码。

    多个关键字必须指向同一地区才返回，否则视为未锁定（返回空串）。
    于是「日本」→ JP 会被采用，而「日本,新加坡」这种混合配置会回退到探测。
    """
    from ..config import settings

    raw = str(getattr(settings, "clash_allowed_region_keywords", "") or "")
    if not raw.strip():
        return ""
    found: set[str] = set()
    for token in raw.replace("，", ",").split(","):
        token = token.strip().lower()
        if not token:
            continue
        for kw, code in _REGION_KEYWORD_MAP.items():
            if kw in token:
                found.add(code)
                break
    return found.pop() if len(found) == 1 else ""


def locale_pool_for_region(region: str = "") -> list[str]:
    """出口地区 → 可接受的 locale 池。

    表里没有的地区默认 en-US/en-GB；日本等非英语地区必须命中 LOCALES_BY_REGION，
    否则会造出「Asia/Tokyo + en-GB」这种地理矛盾组合。
    """
    return LOCALES_BY_REGION.get(str(region or "").upper()) or LOCALES[:2]


def languages_for_locale(locale: str) -> list[str]:
    """locale → navigator.languages 列表（真实浏览器从不只报一种语言）。"""
    sub = SUBLANGS_BY_LOCALE.get(locale)
    if sub:
        return [locale, *sub]
    # 英语系：en-GB → ["en-GB", "en"]；en-US → ["en-US", "en"]
    base = locale.split("-")[0]
    return [locale, base] if base != locale else [locale]


def random_environment(region: str = "") -> dict:
    """生成一组与环境（出口 IP 地区）一致的指纹参数。

    - 视口/DPI：按真实桌面市场份额加权随机（不是均匀随机——均匀分布本身
      就是可被聚类分析判定的非人类特征）
    - 时区：优先从 region 对应时区池选（与出口 IP 一致）；region 未知时回退随机池
    - locale：按 region 取子集（盎格鲁地区用本地变体，其余中性英文）
    - os 与 device_scale_factor 联动：2.0 基本等于 Retina/高分物理屏（macOS 常见），
      非整数缩放 1.25/1.5 属于 Windows 显示缩放；独立随机造出 macOS+1.25 这类罕见组合。
      os 在这里一次性决定，build_launch_options 不再另起一次随机，避免两处不一致。
    """
    os_name = random.choices(OS_NAMES, weights=_OS_WEIGHTS, k=1)[0]
    # PEP_EXACT_FP：直接返回 pep 的三元组，不做任何推导（A/B 验证用）
    if PEP_EXACT_FP:
        tz_pool = TIMEZONE_BY_REGION.get(region) if region else None
        if not tz_pool:
            tz_pool = [tz for pool in TIMEZONE_BY_REGION.values() for tz in pool]
        locale = random.choice(locale_pool_for_region(region))
        return {
            "viewport": {"width": PEP_VIEWPORT[0], "height": PEP_VIEWPORT[1]},
            "screen": {"width": PEP_SCREEN[0], "height": PEP_SCREEN[1]},
            "timezone_id": random.choice(tz_pool),
            "locale": locale,
            "languages": languages_for_locale(locale),
            "device_scale_factor": 1.0,
            "os": "windows",
        }
    # ★ 2026-11-13 结构性修正：先选屏幕，再由屏幕推导视口 ★
    #
    # 旧顺序是「先随机 viewport，再让 _screen_for_viewport 事后凑一块屏」，
    # 结果是几何自洽但**屏幕与视口不匹配**，真人里几乎不存在：
    #     viewport=1366x768  → screen=2560x1440   ❌ 1366 笔记本配 2K 屏
    #     viewport=1536x864  → screen=1680x1050   ❌ 16:9 视口配 16:10 屏
    # 正确的因果关系是：用户先有那块屏（screen 是物理事实），
    # 浏览器窗口是屏上的一个窗口（viewport = screen − chrome − 任务栏）。
    #
    # 因此现在：screen 从真实分辨率池按份额抽取 → 视口取这块屏上最常见的
    # 窗口化尺寸（扣掉任务栏 40~48 与 chrome 85，再对齐到主流视口档）。
    screen_w, screen_h = random.choices(_SCREEN_SIZES, weights=_SCREEN_WEIGHTS, k=1)[0]
    if os_name == "macos":
        # macOS 上 Retina 屏才有意义；池里的 Windows 主流分辨率在 Mac 上不成立
        screen_w, screen_h = random.choices(
            [(2560, 1600), (2880, 1800), (1920, 1200), (1440, 900)],
            weights=[35.0, 30.0, 20.0, 15.0], k=1,
        )[0]
    w, h = _viewport_for_screen(screen_w, screen_h, os_name)
    tz_pool = TIMEZONE_BY_REGION.get(region) if region else None
    if not tz_pool:
        # 回退：全部时区池拍平随机
        tz_pool = [tz for pool in TIMEZONE_BY_REGION.values() for tz in pool]
    # dsf 固定 1.0：screen 已按 viewport 同尺寸锁死，若再随机 1.5/2.0，
    # 计划值与运行时（实测恒为 1.0）就会对不上，日志与真实指纹脱节。
    dsf = 1.0
    locale = random.choice(locale_pool_for_region(region))
    return {
        "viewport": {"width": w, "height": h},
        "screen": {"width": screen_w, "height": screen_h},
        "timezone_id": random.choice(tz_pool),
        "locale": locale,
        # navigator.languages / Accept-Language 用；必须与 locale 同源
        "languages": languages_for_locale(locale),
        "device_scale_factor": dsf,
        "os": os_name,
    }


# ------------------------------------------------------------------
# 环境层：独立 profile 管理
# ------------------------------------------------------------------

def make_profile_path(worker_id: str | int) -> str:
    """为 worker 创建独立 profile 目录"""
    profiles_dir = Path(settings.profiles_dir)
    profile_dir = profiles_dir / f"worker_{worker_id}"
    profile_dir.mkdir(parents=True, exist_ok=True)
    return str(profile_dir)


def make_ephemeral_profile_path(prefix: str = "tmp") -> str:
    """创建一次性的临时 profile 目录，调用方用完必须删除。

    用途：浏览器（注册 / OAuth / 探测）需要 user_data_dir 才能跑持久上下文，
    但这套环境**不再跨任务复用**——历史持久 profile 已废弃（绝大多数目录早已
    不存在，账号表里只剩失效路径）。因此每次启动浏览器都给一个全新目录，
    任务结束由调用方 remove_profile_tree 删除。
    """
    import uuid

    profiles_dir = Path(settings.profiles_dir)
    profile_dir = profiles_dir / f"{prefix}_{uuid.uuid4().hex[:16]}"
    profile_dir.mkdir(parents=True, exist_ok=True)
    return str(profile_dir)


def resolve_profile(profile_path: str, worker_id: str | int = "default") -> str:
    """若未指定 profile，自动创建独立目录"""
    return profile_path or make_profile_path(worker_id)


# ------------------------------------------------------------------
# 行为层：随机节奏 / 元素打分定位 / 多语言匹配
# ------------------------------------------------------------------

async def random_pace(min_ms: int = 300, max_ms: int = 1200) -> None:
    """随机延迟节奏（模拟真人阅读/思考停顿）"""
    await asyncio.sleep(random.randint(min_ms, max_ms) / 1000)


async def human_pause(page=None, min_s: float = 3.0, max_s: float = 12.0) -> None:
    """大范围随机停顿（真实用户在页面间的思考/浏览时间，秒级）"""
    await asyncio.sleep(random.uniform(min_s, max_s))


def plan_mouse_path(
    sx: float,
    sy: float,
    tx: float,
    ty: float,
    rng=random,
    bounds: tuple[float, float] | None = None,
    profile: str | None = None,
) -> list[tuple[float, float, float]]:
    """规划一条拟人鼠标轨迹，返回 [(x, y, delay_ms), ...]（纯函数，可单测）。

    剖面族（profile 显式指定时跳过抽取，供测试钉死）：
    - standard（50%）：幂函数缓动 ease∈[1.2,1.8]，单调冲向目标
    - overshoot（30%）：冲过目标 5-15% 后慢速修正回位——真人瞄准的
      「弹道+修正」两阶段特征，最强的人类行为签名
    - variable（20%）：步数偏多、中段插一次 30-80ms 握持停顿

    基础运动学：步数随距离缩放（dist/150 夹到 3-12），每步延时随距离
    放大，总时长从几十到几百 ms 贴近真实瞄准。bounds 给定时坐标夹到
    视口内（真人也不会把鼠标移出屏幕）。
    """
    dist = max(((tx - sx) ** 2 + (ty - sy) ** 2) ** 0.5, 1.0)

    def clamp(x: float, y: float) -> tuple[float, float]:
        if bounds:
            x = min(max(x, 0.0), float(bounds[0]))
            y = min(max(y, 0.0), float(bounds[1]))
        # ±2px 手震颤：幅度小到不干扰剖面判定，但消除“数学完美轨迹”
        return x + rng.uniform(-2, 2), y + rng.uniform(-2, 2)

    if profile is None:
        profile = rng.choices(["standard", "overshoot", "variable"], weights=[50, 30, 20], k=1)[0]

    if profile == "overshoot":
        over = rng.uniform(0.05, 0.15)
        steps = max(4, min(12, int(dist / 120) + rng.randint(1, 3)))
        ballistic_steps = max(2, int(steps * 0.6))
        path: list[tuple[float, float, float]] = []
        for i in range(1, ballistic_steps + 1):
            t = i / ballistic_steps
            x, y = clamp(sx + (tx - sx) * (1 + over) * t, sy + (ty - sy) * (1 + over) * t)
            path.append((x, y, rng.uniform(4, 14)))
        corrective_steps = max(2, steps - ballistic_steps)
        for i in range(1, corrective_steps + 1):
            eased = (i / corrective_steps) ** rng.uniform(1.6, 2.4)
            frac = (1 + over) + (1 - (1 + over)) * eased
            x, y = clamp(sx + (tx - sx) * frac, sy + (ty - sy) * frac)
            path.append((x, y, rng.uniform(12, 30)))
        return path

    steps = max(3, min(12, int(dist / 150) + rng.randint(0, 2)))
    if profile == "variable":
        steps = min(12, steps + rng.randint(1, 4))
    ease = rng.uniform(1.2, 1.8)
    pause_step = rng.randint(2, max(2, steps - 1)) if profile == "variable" and steps >= 3 else -1
    path = []
    for i in range(1, steps + 1):
        t = i / steps
        frac = t**ease
        x, y = clamp(sx + (tx - sx) * frac, sy + (ty - sy) * frac)
        delay = rng.uniform(5, 20) * (1 + dist / 2000)
        if i == pause_step:
            delay += rng.uniform(30, 80)
        path.append((x, y, delay))
    return path


async def human_mouse_move(page, locator, jitter: int = 12) -> bool:
    """鼠标轨迹：分段移动到目标元素附近（带随机偏移），模拟真人握持移动"""
    try:
        # ElementHandle 没有 count()/.first；_find_clickable_by_labels 返回的
        # 就是 ElementHandle，直接调用会 AttributeError 并让整段轨迹静默失败。
        if not hasattr(locator, "count"):
            box = await locator.bounding_box()
        else:
            if await locator.count() == 0:
                return False
            box = await locator.first.bounding_box()
        if not box:
            return False
        tx = box["x"] + box["width"] * random.uniform(0.3, 0.7) + random.randint(-jitter, jitter)
        ty = box["y"] + box["height"] * random.uniform(0.3, 0.7) + random.randint(-jitter, jitter)

        # 起点：全视口随机（旧版本固定在 (200-800, 200-600) 屏幕中部区域，
        # 批量账号的轨迹起点分布会被统计聚类）。视口边缘留 ~5% 白，
        # 并保证起点与目标保持最小距离，避免出现"原地微动"的非人轨迹。
        viewport = {}
        try:
            viewport = page.viewport_size or {}
        except Exception:  # noqa: BLE001
            viewport = {}
        max_x = int(viewport.get("width") or 1280)
        max_y = int(viewport.get("height") or 720)
        pad_x = max(8, max_x // 20)
        pad_y = max(8, max_y // 20)

        def random_start() -> tuple[int, int]:
            return (
                random.randint(pad_x, max(pad_x + 1, max_x - pad_x)),
                random.randint(pad_y, max(pad_y + 1, max_y - pad_y)),
            )

        min_gap = 150
        sx, sy = random_start()
        for _ in range(8):
            if ((sx - tx) ** 2 + (sy - ty) ** 2) ** 0.5 >= min_gap:
                break
            sx, sy = random_start()

        # 轨迹剖面多样化：标准幂曲线 / 过冲修正 / 变速段按概率抽取。
        # 旧版单一幂曲线族 + 固定 3-6 步——几千次注册共用同一运动形态，
        # 鼠标动力学是反欺诈采集的标准信号，一致性可直接聚类。
        try:
            viewport = page.viewport_size or {}
        except Exception:  # noqa: BLE001
            viewport = {}
        bounds = None
        if viewport.get("width") and viewport.get("height"):
            bounds = (int(viewport["width"]), int(viewport["height"]))
        for x, y, delay_ms in plan_mouse_path(sx, sy, tx, ty, bounds=bounds):
            await page.mouse.move(x, y)
            await asyncio.sleep(delay_ms / 1000)
        return True
    except Exception:
        return False


async def human_scroll(page, min_px: int = 120, max_px: int = 420) -> None:
    """随机小幅滚动页面（模拟浏览行为）"""
    try:
        await page.mouse.wheel(0, random.randint(min_px, max_px))
        await asyncio.sleep(random.uniform(0.08, 0.2))
        await page.mouse.wheel(0, -random.randint(0, max_px // 2))
        await asyncio.sleep(random.uniform(0.05, 0.15))
    except Exception:
        pass


def score_candidate(page, element, *, label: str = "", kind: str = "") -> int:
    """元素打分：文本匹配度 + 可见性 + 类型权重

    用于"元素打分定位"——候选元素多时选最高分。
    """
    score = 0
    if label:
        text = ""
        try:
            text = (element.inner_text() or "").strip().lower()
        except Exception:
            pass
        if label.lower() in text:
            score += 100
            # 完全匹配加分
            if text == label.lower():
                score += 50
    if kind:
        # 类型权重：submit 按钮 > 普通按钮 > 链接
        weights = {"submit": 30, "button": 20, "link": 10, "input": 10}
        score += weights.get(kind, 0)
    try:
        if element.is_visible():
            score += 20
        if not element.is_disabled():
            score += 10
    except Exception:
        pass
    return score


async def click_best(page, candidates: list, *, label: str = "", timeout_ms: int = 15000) -> bool:
    """从候选元素中打分选最优点击（行为层）"""
    best = None
    best_score = -1
    for loc in candidates:
        try:
            if await loc.count() == 0:
                continue
            el = loc.first
            score = score_candidate(page, el, label=label)
            if score > best_score:
                best = loc
                best_score = score
        except Exception:
            continue
    if best is None:
        return False
    try:
        await best.first.click(timeout=timeout_ms)
        return True
    except Exception:
        try:
            return bool(await best.first.evaluate("el => { if (el.disabled) return false; el.click(); return true; }"))
        except Exception:
            return False


# 多语言匹配表（行为层）
#
# 2026-11-08 事故：把 locale 改成 ja-JP 后界面全变日语，而这张表只有中英文，
# 注册流程卡在「查找 Continue with password 入口」→ 日志打了
#   无 Continue with password，页面按钮: ['続行','メールを再送信',
#   'パスワードで続ける','利用規約','プライバシーポリシー']
# 明明按钮就在眼前却匹配不到，连续 3 轮耗尽重试后判失败。
# 教训：locale 与界面语言必须同步维护匹配表，否则换地区等于换掉整条流程。
ACTION_LABELS = {
    # 继续（提交邮箱后的主按钮）
    "continue": [
        "Continue", "继续",
        # 日语
        "続行", "続ける", "次へ",
        # 其他常见
        "Next", "Continuer", "Weiter", "Continuar", "계속",
    ],
    "submit": [
        "Submit", "提交", "完成", "Finish", "确定",
        "送信", "確定", "完了",
        "Absenden", "Envoyer", "Enviar", "제출",
    ],
    "verify": [
        "Verify", "验证", "确认", "Verify code",
        "確認", "確認する", "認証",
        "Bestätigen", "Vérifier", "Verificar", "확인",
    ],
    "phone": [
        "Continue with phone", "Phone number", "使用手机号", "手机号登录",
        "電話番号で続ける", "電話番号",
        "Mit Telefonnummer fortfahren", "Continuer avec un téléphone",
    ],
    "password": [
        "Continue with password", "使用密码", "密码登录",
        # 日语：「パスワードで続ける」= Continue with password
        "パスワードで続ける", "パスワードを使用", "パスワード",
        "Mit Passwort fortfahren", "Continuer avec un mot de passe",
        "Continuar con contraseña", "비밀번호로 계속",
    ],
}


def find_label_text(action: str, lang: str = "en") -> list[str]:
    """按语言取动作文案（多语言匹配）。

    lang="zh" 只返回含中文的项，其余返回不含中文的项。
    日语/欧洲语言都走 else 分支，所以日文文案必须写进 ACTION_LABELS 才生效。
    返回空时回退到全表，避免筛出空列表导致永远匹配不到。
    """
    labels = ACTION_LABELS.get(action, [])
    if lang == "zh":
        return [l for l in labels if any("\u4e00" <= c <= "\u9fff" for c in l)] or labels
    return [l for l in labels if not any("\u4e00" <= c <= "\u9fff" for c in l)] or labels
