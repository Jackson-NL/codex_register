import asyncio
import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import browser_stack, http_client


def test_build_launch_options_limits_persistent_browser_startup():
    options = browser_stack.build_launch_options(
        proxy="http://127.0.0.1:7890",
        profile_path="D:/profiles/test",
        headless=True,
    )

    assert options["timeout"] == 60_000


ENV = {
    "viewport": {"width": 1440, "height": 900},
    "timezone_id": "Asia/Tokyo",
    "locale": "en-GB",
    "device_scale_factor": 2,
}


def test_env_applies_locale_screen_viewport_on_persistent_profile():
    options = browser_stack.build_launch_options(
        proxy="http://127.0.0.1:7890",
        profile_path="D:/profiles/test",
        headless=True,
        env=ENV,
    )

    # locale 是列表（首项 navigator.language，其余进 navigator.languages）。
    # 真实浏览器从不只报一种语言，单值本身就是可聚类特征。
    assert options["locale"] == ["en-GB", "en"]
    # 窗口：screen 从**真实主流分辨率池**挑，window 由 screen 反推上限。
    #
    # ★ 2026-11-13 变更 ★ 旧断言是 `screen == viewport == 1440x900` 且
    # `window == (1440, 985)`，那正是 bug 源头：screen 报成 viewport 同尺寸，
    # 而 window 是 viewport+85，于是 outer(985) > screen.height(900) —— 物理不可能。
    # DB registrations 实测 23%(67/284) 命中该组合。新语义：
    #   screen.width  ≥ viewport.width
    #   screen.height ≥ viewport.height + CHROME_HEIGHT   （窗口要放得下）
    #   window       = (min(viewport_w, screen_w), min(viewport_h+85, screen_h))
    # 即 outer 恒 ≤ screen。
    screen = options["screen"]
    assert screen.min_width == screen.max_width
    assert screen.min_height == screen.max_height
    scr_w, scr_h = screen.min_width, screen.min_height
    window_w, window_h = options["window"]
    chrome = window_h - ENV["viewport"]["height"]
    assert scr_w >= ENV["viewport"]["width"], "screen 必须至少与视口同宽"
    assert scr_h >= ENV["viewport"]["height"] + browser_stack.CHROME_HEIGHT, (
        "screen 高度必须容得下 视口+chrome，否则窗口会被裁成 outer>screen"
    )
    assert window_w <= scr_w and window_h <= scr_h, "outer 绝不能大于 screen"
    assert chrome >= 60, f"chrome 高度 {chrome}px 太小，会被识别为 headless 无边框"
    # window 宽高都必须显式给出，且等于上面推导值
    assert options["window"] == (window_w, window_h)
    # 这两个必须缺席，否则 outer 会退回「screen 高 − 48」的垃圾值
    assert "viewport" not in options
    assert "device_scale_factor" not in options
    # 历史教训（逐条都有实测数据）：
    #   2026-11-08：
    #     1) 只传 Screen(min_width=...) → Camoufox 随机放大 screen（1366x768
    #        跑成 2560x1440，"1080p 视口在 4K 屏上"）。
    #     2) viewport/dsf 各自随机 → 与视口不联动。
    #     3) no_viewport=True → headful 下 outer 变成 158x26（比 inner 还小）。
    #   2026-11-09（容器 + Xvfb 专项）：
    #     4) 同时传 viewport={w,h} 和 dsf=1.0 → Playwright 在持久化 context 下
    #        钉死 inner，但 headless 的 outer 由 Gecko 按「screen 高 − 48」独立
    #        估算，两者不联动 → 出现物理上不可能的 outer < inner：
    #          inner=[1920,1080] outer=[1920,1032]
    #          inner=[1600,900]  outer=[1440,852]
    #        容器内 0/6 合法；宿主机 Windows 5/5 合法（有真实 WM 协商边框）。
    #     5) 正解：只传 window=(w, h+85)，**不传 viewport、不传 dsf**。
    #        Gecko 自己按「window 高 − chrome」推导 inner，天然 outer > inner。
    #        dsf 由 Camoufox 指纹内部按 OS 决定（OS 已收敛 windows、主值 1.0），
    #        外部再锁会与 null viewport 冲突：
    #          "deviceScaleFactor" option is not supported with null viewport
    #   2026-11-13（screen 池修正，见下）：
    #     6) screen 曾经只有 4 个高分屏，挑不到就兜底成 viewport 同尺寸，而
    #        window 仍是 viewport+85 → outer > screen（物理不可能，实测 23%）。
    assert options["persistent_context"] is True
    # timezone 必须显式传：实测 Camoufox 的 geoip 只按出口 IP 伪装经纬度/WebRTC，
    # 算出 Asia/Tokyo 却不写进运行时（Intl 仍返回本机 Asia/Shanghai），
    # 日本出口 + 上海时区是稳定的风控反信号。补传 timezone_id 后 Intl 立即变 Tokyo。
    assert options["timezone_id"] == "Asia/Tokyo"


def test_env_skips_context_only_kwargs_for_temporary_profile():
    options = browser_stack.build_launch_options(
        proxy="http://127.0.0.1:7890",
        profile_path="",
        headless=True,
        env=ENV,
    )

    assert options["locale"] == ["en-GB", "en"]
    # screen 是 Camoufox 原生参数，两种路径都传（引擎内消费）
    assert "screen" in options
    # 非持久化：launch() 不接受 context 级参数，viewport/dsf 留给 new_context()
    assert "viewport" not in options
    assert "device_scale_factor" not in options
    assert "persistent_context" not in options


def test_profile_lease_rejects_concurrent_access_for_same_profile():
    async def run():
        async with browser_stack.profile_lease("D:/profiles/worker_reg_1"):
            with pytest.raises(browser_stack.ProfileInUseError, match="正在被其他任务使用"):
                async with browser_stack.profile_lease("D:/profiles/worker_reg_1"):
                    pass

    asyncio.run(run())


def test_profile_lease_allows_distinct_profiles():
    async def run():
        async with browser_stack.profile_lease("D:/profiles/worker_reg_1"):
            async with browser_stack.profile_lease("D:/profiles/worker_reg_2"):
                await asyncio.sleep(0)

    asyncio.run(run())


def test_locked_camoufox_finishes_cleanup_after_task_cancellation():
    events = []

    class FakeManager:
        async def __aenter__(self):
            events.append("enter")
            return self

        async def __aexit__(self, *_args):
            await asyncio.sleep(0)
            events.append("exit")

    async def worker():
        async with browser_stack.locked_camoufox(
            {"user_data_dir": "D:/profiles/worker_reg_cancel"},
            lambda **_options: FakeManager(),
        ):
            await asyncio.Event().wait()

    async def run():
        task = asyncio.create_task(worker())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert events == ["enter", "exit"]


def test_detect_proxy_region_uses_proxy_and_returns_country(monkeypatch):
    calls = []

    def fake_get(url, *, proxy, timeout):
        calls.append((url, proxy, timeout))
        return '{"country_code":"JP"}'

    monkeypatch.setattr(http_client, "get_sync", fake_get)

    result = asyncio.run(browser_stack.detect_proxy_region("http://127.0.0.1:7890"))

    assert result == "JP"
    assert calls == [("https://api.ip.sb/geoip", "http://127.0.0.1:7890", 8)]


def test_detect_proxy_region_times_out_without_blocking_event_loop(monkeypatch):
    def slow_get(url, *, proxy, timeout):
        import time

        time.sleep(0.1)
        return '{"country_code":"JP"}'

    monkeypatch.setattr(http_client, "get_sync", slow_get)
    monkeypatch.setattr(browser_stack, "PROXY_REGION_TIMEOUT_SECONDS", 0.01)

    async def run():
        task = asyncio.create_task(browser_stack.detect_proxy_region("http://127.0.0.1:7890"))
        await asyncio.sleep(0)
        result = await task
        return result

    assert asyncio.run(run()) == ""


# ------------------------------------------------------------------
# human_mouse_move：起点全视口随机 + 单一缓动曲线
# ------------------------------------------------------------------

class _FakeMouse:
    def __init__(self):
        self.points = []

    async def move(self, x, y):
        self.points.append((x, y))


class _FakePage:
    def __init__(self, width=1536, height=864):
        self.viewport_size = {"width": width, "height": height}
        self.mouse = _FakeMouse()


class _FakeLocator:
    def __init__(self, box):
        self._box = box

    @property
    def first(self):
        return self

    async def count(self):
        return 1

    async def bounding_box(self):
        return self._box


def test_human_mouse_move_start_points_spread_across_viewport():
    """起点必须覆盖视口边缘区域，不再固定在旧版 (200-800, 200-600) 中部。"""
    target = {"x": 700, "y": 400, "width": 100, "height": 40}

    async def run_many():
        starts = []
        for _ in range(60):
            page = _FakePage()
            await browser_stack.human_mouse_move(page, _FakeLocator(target))
            starts.append(page.mouse.points[0])
        return starts

    starts = asyncio.run(run_many())
    # 旧实现起点 x∈[200,800]；新实现 ~5% 边缘留白后均匀分布，
    # 60 次采样必然出现旧范围之外的点（P(全部落入旧范围) < 1e-12）
    assert any(x < 200 or x > 800 for x, _ in starts)
    assert all(0 <= x <= 1536 and 0 <= y <= 864 for x, y in starts)


def test_human_mouse_move_lands_near_target_and_stays_in_viewport():
    target = {"x": 300, "y": 250, "width": 120, "height": 48}

    async def run_once():
        page = _FakePage(width=1280, height=720)
        ok = await browser_stack.human_mouse_move(page, _FakeLocator(target))
        return ok, page.mouse.points

    ok, points = asyncio.run(run_once())
    assert ok and len(points) >= 3
    last_x, last_y = points[-1]
    # 终点落在目标元素附近（中心 ± 元素比例偏移 + jitter + 步进抖动余量）
    cx, cy = 360, 274
    assert abs(last_x - cx) <= 90 and abs(last_y - cy) <= 70
    # 轨迹不越出视口（抖动 ±6px 余量内）
    assert all(-8 <= x <= 1288 and -8 <= y <= 728 for x, y in points)


def test_human_mouse_move_returns_false_without_target():
    class _EmptyLocator:
        @property
        def first(self):
            return self

        async def count(self):
            return 0

    async def run():
        return await browser_stack.human_mouse_move(_FakePage(), _EmptyLocator())

    assert asyncio.run(run()) is False


# ------------------------------------------------------------------
# 指纹一致性：时区/locale/OS 必须跟着出口地区走（风控聚类维度）
# ------------------------------------------------------------------

def test_random_environment_pins_timezone_and_locale_to_region():
    for _ in range(40):
        env = browser_stack.random_environment("JP")
        assert env["timezone_id"] == "Asia/Tokyo"
        assert env["locale"] in browser_stack.locale_pool_for_region("JP")
    for _ in range(40):
        env = browser_stack.random_environment("US")
        assert env["timezone_id"] in browser_stack.TIMEZONE_BY_REGION["US"]
        assert env["locale"] == "en-US"


def test_random_environment_unknown_region_falls_back_without_crashing():
    env = browser_stack.random_environment("")
    assert env["timezone_id"] in {tz for pool in browser_stack.TIMEZONE_BY_REGION.values() for tz in pool}
    assert env["locale"] == browser_stack.LOCALES[0] or env["locale"] in browser_stack.locale_pool_for_region("")


def test_random_environment_couples_device_scale_factor_with_os():
    """macOS 只会是 1.0/2.0（Retina），Windows 才出现 1.25/1.5 显示缩放。"""
    for _ in range(80):
        env = browser_stack.random_environment("JP")
        if env["os"] == "macos":
            assert env["device_scale_factor"] in (1.0, 2.0)
        else:
            assert env["device_scale_factor"] in (1.0, 1.25, 1.5)


def test_build_launch_options_uses_single_os_source_from_env():
    """os 由 env 一次决定，避免 env 与启动参数各随机一次导致互相矛盾。"""
    env = dict(browser_stack.random_environment("JP"), os="macos")
    options = browser_stack.build_launch_options("http://127.0.0.1:7890", "D:/p/x", headless=True, env=env)
    assert options["os"] == "macos"
    assert options["timezone_id"] == env["timezone_id"]


def test_build_launch_options_actually_passes_block_webrtc():
    """形参 block_webrtc 必须进 options：历史上它被接收后直接丢弃，形同虚设。

    默认 True（对齐 SunnyRegister）—— headless 下暴露真实 ICE 会让代理白搭，
    风险高于 "typeof RTCPeerConnection === 'undefined'" 这点可检测性。
    显式传 False 才保留 RTCPeerConnection。
    """
    default = browser_stack.build_launch_options("http://127.0.0.1:7890", "D:/p/x", headless=True, env=None)
    assert default["block_webrtc"] is True
    blocked = browser_stack.build_launch_options(
        "http://127.0.0.1:7890", "D:/p/x", headless=True, env=None, block_webrtc=True
    )
    assert blocked["block_webrtc"] is True
    allowed = browser_stack.build_launch_options(
        "http://127.0.0.1:7890", "D:/p/x", headless=True, env=None, block_webrtc=False
    )
    assert allowed["block_webrtc"] is False


def test_viewport_pool_follows_market_share_weights():
    """视口必须按市场份额加权：头部分辨率占比高、冷门值低，且无池外值。

    均匀随机（旧行为）会产生「每个值 ~14%」的人类群体中统计不可能的边缘分布，
    反欺诈侧单看边际分布即可判定非人类——这里锁死加权形态。
    """
    draws = [browser_stack.random_environment("JP")["viewport"] for _ in range(3000)]
    sizes = {(d["width"], d["height"]) for d in draws}
    assert sizes <= set(browser_stack.VIEWPORTS)

    def share(size):
        return sum(1 for d in draws if (d["width"], d["height"]) == size) / len(draws)

    top = share((1920, 1080))
    second = share((1366, 768))
    tail = share((1024, 768))
    assert top > 0.15, f"1920x1080 占比应接近 22%: {top:.3f}"
    assert top > second > tail, f"头部递增收敛失败: {top:.3f}/{second:.3f}/{tail:.3f}"
    assert tail < 0.02, f"冷门值 1024x768 应 <2%: {tail:.3f}"
    # 前三款合计应覆盖多数样本（真实人口前三大分辨率 ~50%）
    top3 = top + second + share((1536, 864))
    assert top3 > 0.35, f"前三分辨率合计应 ~45%: {top3:.3f}"


def test_os_is_pinned_to_windows():
    """os 收敛为 windows 单一值。

    此前 windows 78% / macos 22%，但 dsf 固定 1.0 后，「macOS + dpr=1」
    是稀有组合（真实 Mac 几乎全是 Retina dpr=2），而 headless 下的 webgl
    renderer 又会随机落到 AMD Radeon HD 3200 这类 2008 年集显，
    配上 macOS 更不合理。收敛到 windows 让平台/显卡/缩放三者自洽。
    """
    draws = {browser_stack.random_environment("JP")["os"] for _ in range(500)}
    assert draws == {"windows"}, f"os 应恒为 windows，实测出现 {draws}"


def test_dsf_is_pinned_to_one():
    """dsf 固定 1.0。

    screen 已按 viewport 同尺寸锁死，再让 dsf 随机 1.5/2.0 会让「计划值」与
    「运行时实际值」脱节——实测 Camoufox 在 screen 锁死时 dpr 恒为 1.0，
    计划写 1.5 只会让日志骗人，排查时误判成"dsf 没生效"。
    """
    values = {browser_stack.random_environment("JP")["device_scale_factor"]
              for _ in range(500)}
    assert values == {1.0}, f"dsf 应恒为 1.0，实测出现 {values}"


def test_viewport_pool_has_only_mainstream_resolutions():
    """视口池只允许主流桌面分辨率。

    2026-11-08 实测：池里放 (1280,800) 这类非主流值时，Camoufox 走
    Screen(min==max) 找不到对应录像，会就近取整成 1366x800，
    于是计划 viewport 与运行时 screen 不自洽（inner/screen 关系突然错位）。
    这类值收益极低、风险极高，池子里必须一个都不留。
    """
    forbidden = {
        (1280, 800), (1360, 768), (1152, 864),
        (1280, 960), (1280, 1024), (3840, 2160),
        (2560, 1600), (2048, 1152),
    }
    pool = set(browser_stack.VIEWPORTS)
    overlap = pool & forbidden
    assert not overlap, f"池里仍有非主流分辨率 {overlap}"
    # 主流主力必须在池内
    for must in ((1920, 1080), (1366, 768), (1536, 864)):
        assert must in pool, f"{must} 应保留"



def test_plan_mouse_path_scales_steps_with_distance():
    """步数必须随距离缩放：旧版固定 3-6 步，远近距离同形态是可聚类信号。"""
    def avg_steps(dist):
        total = 0
        for _ in range(200):
            path = browser_stack.plan_mouse_path(100, 100, 100 + dist, 100)
            total += len(path)
        return total / 200

    short = avg_steps(200)
    long = avg_steps(1200)
    assert long > short + 2, f"远距离步数应显著更多: {short:.1f} vs {long:.1f}"


def test_plan_mouse_path_overshoot_exceeds_target_then_returns():
    """过冲剖面：必须先冲过目标再修正回位——真人瞄准的最强行为签名。"""
    path = browser_stack.plan_mouse_path(100, 500, 1000, 500, rng=random.Random(7), profile="overshoot")
    xs = [x for x, _y, _d in path]
    assert max(xs) > 1000 + 30, f"应冲过目标 5-15%: max_x={max(xs):.0f}"
    assert abs(xs[-1] - 1000) <= 30, f"终点必须修回目标邻域: {xs[-1]:.0f}"
    # 修正阶段（冲过峰值之后）应比弹道阶段慢
    delays = [d for _x, _y, d in path]
    peak_idx = max(range(len(xs)), key=lambda i: xs[i])
    tail_avg = sum(delays[peak_idx + 1:]) / max(1, len(delays) - peak_idx - 1)
    head_avg = sum(delays[: peak_idx + 1]) / max(1, peak_idx + 1)
    assert tail_avg > head_avg * 1.3, f"修正阶段应显著更慢: {tail_avg:.1f} vs {head_avg:.1f}"


def test_plan_mouse_path_stays_within_bounds_and_ends_near_target():
    """所有剖面：坐标不越视口、终点落在目标邻域（含 ±2px 震颤余量）。"""
    bounds = (1280, 720)
    for profile in ("standard", "overshoot", "variable"):
        for seed in range(60):
            rng = random.Random(seed)
            path = browser_stack.plan_mouse_path(200, 150, 900, 600, rng=rng, bounds=bounds, profile=profile)
            assert len(path) >= 3
            assert all(0 <= x <= 1280 and 0 <= y <= 720 for x, y, _d in path), profile
            assert all(d > 0 for _x, _y, d in path), profile
            last_x, last_y = path[-1][0], path[-1][1]
            assert abs(last_x - 900) <= 30 and abs(last_y - 600) <= 30, profile


def test_plan_mouse_path_deterministic_with_seed():
    """同种子必须可复现（测试钉死行为用）。"""
    p1 = browser_stack.plan_mouse_path(100, 100, 800, 400, rng=random.Random(42))
    p2 = browser_stack.plan_mouse_path(100, 100, 800, 400, rng=random.Random(42))
    assert p1 == p2


def test_plan_mouse_path_variable_profile_has_mid_pause():
    """变速剖面：应存在一步延时显著高于其余步（30-80ms 握持停顿）。"""
    pauses = 0
    for seed in range(80):
        path = browser_stack.plan_mouse_path(100, 100, 1000, 500, rng=random.Random(seed), profile="variable")
        delays = sorted(d for _x, _y, d in path)
        if delays[-1] > delays[-2] * 1.8:
            pauses += 1
    assert pauses >= 40, f"多数变速手势应带停顿: {pauses}/80"


def test_fingerprint_geometry_never_reports_impossible_outer_exceeding_screen():
    """回归：outer 绝不能大于 screen —— 物理不可能，反欺诈一行 JS 可测。

    2026-11-13 定位的缺陷：screen 池只有 4 个高分屏，`_screen_for_viewport()`
    挑不到可容纳的组合时兜底返回 viewport 同尺寸，而 `window` 仍取
    viewport+CHROME_HEIGHT，于是造出
        viewport=1920x1080 screen=1920x1080 outer=1920x1165
    DB registrations 实测 284 条可解析指纹里 **67 条（23%）** 命中该组合。

    该测试遍历视口池里每一个分辨率 × 多次抽样，断言三件事：
    1. 一定能选出 screen（不返回 (0,0)）；
    2. outer 宽高都不超过 screen；
    3. chrome 高度落在人类区间（60~120px），否则是 headless 无边框特征。
    """
    rng = random.Random(20261113)
    checked = 0
    for viewport_w, viewport_h in browser_stack.VIEWPORT_POOL:
        vp_w, vp_h = viewport_w
        for _ in range(50):
            scr_w, scr_h = browser_stack._screen_for_viewport(vp_w, vp_h, rng=rng)
            assert (scr_w, scr_h) != (0, 0), f"viewport {vp_w}x{vp_h} 选不出 screen"
            win_w, win_h = browser_stack._window_for_viewport(vp_w, vp_h, scr_w, scr_h)
            assert win_w <= scr_w, f"outerWidth {win_w} > screen.width {scr_w}"
            assert win_h <= scr_h, f"outerHeight {win_h} > screen.height {scr_h}"
            chrome = win_h - vp_h
            assert 60 <= chrome <= 120, f"chrome {chrome}px 不在人类区间"
            checked += 1
    assert checked >= 100, f"覆盖组合过少：{checked}"


def test_viewport_pool_excludes_unrepresentable_resolutions():
    """视口池不能包含「任何真实屏幕都装不下」的分辨率。

    2560x1440 视口需要 screen 高 ≥ 1525，而主流屏最高就是 1440 —— 等于要求
    「窗口比屏幕还高」，物理不可能。1280x720 与已移除的 1280x800 是同一个坑
    （非主流值走 Screen(min==max) 会被 Camoufox 就近取整，inner/screen 失配）。
    """
    sizes = {vp for vp, _weight in browser_stack.VIEWPORT_POOL}
    assert (2560, 1440) not in sizes
    assert (1280, 720) not in sizes
    assert (1280, 800) not in sizes
    # 池里每个分辨率都必须能为某块真实屏幕选出 screen
    for viewport_w, viewport_h in sizes:
        scr_w, scr_h = browser_stack._screen_for_viewport(viewport_w, viewport_h)
        assert (scr_w, scr_h) != (0, 0), f"{viewport_w}x{viewport_h} 没有可容纳的屏幕"


def test_viewport_for_screen_fallback_returns_standard_viewport():
    """回归（2026-12-12）：_viewport_for_screen 的兜底绝不能产出算术值。

    旧实现兜底返回「屏宽 × (availHeight − chrome)」，实测产出 1366x739 /
    1536x731 / 1440x767 这类任何真实人群占比为 0 的非标准档
    （reg_4526 实跑 viewport=1366x739）。反欺诈侧查一次 window.innerWidth
    即可判定非人类。修复后兜底必须降档到主流档。
    """
    standard = {vp for vp, _w in browser_stack.VIEWPORT_POOL}
    # 覆盖 SCREEN_POOL 里全部屏幕 + 若干池外屏（1024x768 属于比最小标准档还小的
    # 极端屏，允许算术兜底 —— 但正常产线屏幕池不会出现它）
    screens = [s for s, _w in browser_stack.SCREEN_POOL]
    screens += [(1600, 900), (1728, 1117), (1792, 1120), (2048, 1152)]
    for scr_w, scr_h in screens:
        for _ in range(30):
            vw, vh = browser_stack._viewport_for_screen(scr_w, scr_h, "windows")
            assert (vw, vh) in standard, (
                f"screen {scr_w}x{scr_h} 兜底产出非标准视口 {vw}x{vh}"
            )


def test_screen_for_viewport_never_returns_narrower_than_viewport():
    """回归（2026-12-12）：screen 宽绝不能小于 viewport 宽。

    reg_4496 实测 viewport=1600x900 screen=1440x900 —— 视口比屏幕还宽，
    window.innerWidth > screen.width 一行 JS 就能抓。本函数所有候选阶段
    都必须满足 scr_w >= viewport_w。
    """
    rng = random.Random(20261212)
    # VIEWPORT_POOL 的元素是 ((w,h), weight) 二元组，须先解包
    for viewport, _weight in browser_stack.VIEWPORT_POOL:
        viewport_w, viewport_h = viewport
        for _ in range(50):
            scr_w, scr_h = browser_stack._screen_for_viewport(
                viewport_w, viewport_h, rng=rng
            )
            if (scr_w, scr_h) != (0, 0):
                assert scr_w >= viewport_w, (
                    f"viewport {viewport_w} 配到更窄的屏 {scr_w}x{scr_h}"
                )


def test_launch_options_pins_windows_dpr_to_one():
    """回归（2026-12-12）：windows 指纹必须在 config 层钉死 dpr=1。

    fpgen 的 window.devicePixelRatio 未映射到 config（fpgen.yml 明确不映射），
    运行时 dpr 由 fpgen 抽取，120 抽实测出现 13 种值（1.25×25 / 1.5×13 / 2×5 /
    2.5×2 / 3×1 / 1.714×2 …），其中 1.714/1.935 连 PLAUSIBLE_DPR['win'] 都不在。
    而 SCREEN_POOL 全部按 100% 缩放选尺寸，dpr≠1 会推出物理上不存在的面板
    （dpr=2 + 2560x1440 CSS → 5120x2880 物理）。修复：config 键钉死 1。
    """
    env = dict(browser_stack.random_environment("JP"))
    options = browser_stack.build_launch_options(
        "http://127.0.0.1:7890", "D:/p/x", headless=True, env=env
    )
    # config 键存在（不能走 Playwright dsf —— 持久化 context 拒收）
    assert "device_scale_factor" not in options
    config = options.get("config") or {}
    assert config.get("window.devicePixelRatio") == 1, (
        f"windows 指纹应钉死 dpr=1，实测 config={config}"
    )
    # strip_internal_keys 不能把 config 丢掉（它是 Camoufox 合法启动参数）
    stripped = browser_stack.strip_internal_keys(options)
    assert (stripped.get("config") or {}).get("window.devicePixelRatio") == 1


def test_screen_pool_is_real_mainstream_resolutions():
    """screen 池必须是真实主流分辨率，不能只有 4 个高分屏。"""
    sizes = {s for s, _weight in browser_stack.SCREEN_POOL}
    assert (1920, 1080) in sizes, "缺少绝对主力 1920x1080"
    assert (1366, 768) in sizes, "缺少主流笔记本 1366x768"
    assert len(sizes) >= 6, f"分辨率池过窄（{len(sizes)} 个），会产生指纹簇"
