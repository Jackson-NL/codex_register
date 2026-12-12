"""浏览器 profile「用完即删」的行为测试。

覆盖：
  1. ephemeral_camoufox 不传 user_data_dir 时自动建临时目录，退出后目录消失
  2. 调用方自带 user_data_dir 时沿用它，且**不由 ephemeral 清理**（避免误删）
  3. 异常路径（with 体内抛错）同样会清理
  4. make_ephemeral_profile_path 每次给出不同目录
"""

from __future__ import annotations

import os

import pytest

from app.services import browser_stack


class FakeLauncher:
    """伪造 Camoufox 启动器：只记录收到的参数，不做真正的浏览器启动。"""

    calls: list[dict] = []

    def __init__(self, **kwargs):
        FakeLauncher.calls.append(kwargs)
        self._kwargs = kwargs

    async def __aenter__(self):
        return {"fake": "browser"}

    async def __aexit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def _reset_calls():
    FakeLauncher.calls = []
    yield
    FakeLauncher.calls = []


@pytest.mark.asyncio
async def test_creates_and_removes_ephemeral_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_stack.settings, "profiles_dir", str(tmp_path), raising=False)

    seen_path = {}

    async with browser_stack.ephemeral_camoufox({}, FakeLauncher, prefix="test") as browser:
        assert browser == {"fake": "browser"}
        used = FakeLauncher.calls[0]["user_data_dir"]
        seen_path["p"] = used
        assert os.path.isdir(used), "浏览器运行期间目录必须存在"
        assert FakeLauncher.calls[0].get("persistent_context") is True

    assert not os.path.exists(seen_path["p"]), "退出后临时目录必须被删除"


@pytest.mark.asyncio
async def test_keeps_caller_supplied_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_stack.settings, "profiles_dir", str(tmp_path), raising=False)

    own = tmp_path / "caller_owned"
    own.mkdir()

    async with browser_stack.ephemeral_camoufox(
        {"user_data_dir": str(own)}, FakeLauncher
    ):
        assert FakeLauncher.calls[0]["user_data_dir"] == str(own)

    # 调用方自带的目录不能被 ephemeral 逻辑删掉
    assert own.exists(), "调用方自带 profile 不应被删除"


@pytest.mark.asyncio
async def test_removes_profile_even_when_body_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_stack.settings, "profiles_dir", str(tmp_path), raising=False)

    seen_path = {}
    with pytest.raises(RuntimeError, match="boom"):
        async with browser_stack.ephemeral_camoufox({}, FakeLauncher, prefix="err") as _:
            seen_path["p"] = FakeLauncher.calls[0]["user_data_dir"]
            raise RuntimeError("boom")

    assert not os.path.exists(seen_path["p"]), "异常退出同样要清理"


def test_make_ephemeral_profile_path_is_unique(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_stack.settings, "profiles_dir", str(tmp_path), raising=False)

    a = browser_stack.make_ephemeral_profile_path("x")
    b = browser_stack.make_ephemeral_profile_path("x")
    assert a != b, "两次调用必须给出不同目录，避免并发任务抢同一 profile"
    assert os.path.isdir(a) and os.path.isdir(b)
