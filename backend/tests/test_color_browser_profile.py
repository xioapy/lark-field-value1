"""飞书填色浏览器持久目录配置测试。"""

from pathlib import Path

from components.color_service import ColorService, get_browser_profile_dir


def test_color_browser_profile_uses_settings_value(monkeypatch, tmp_path):
    configured = tmp_path / "configured-profile"
    monkeypatch.setattr(
        "components.color_service.settings.LARK_BROWSER_PROFILE_DIR",
        str(configured),
    )

    assert get_browser_profile_dir() == configured.resolve()
    assert configured.is_dir()


def test_color_browser_profile_falls_back_to_local_app_data(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "components.color_service.settings.LARK_BROWSER_PROFILE_DIR",
        "",
    )
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    expected = tmp_path / "lark-field-value" / "browser-profile"
    assert get_browser_profile_dir() == expected.resolve()
    assert expected.is_dir()


def test_login_and_color_tasks_share_the_same_lock():
    service = ColorService()
    assert service._lock.acquire(blocking=False)

    try:
        assert service.start_login("https://example.feishu.cn/base/test") is False
    finally:
        service._lock.release()


def test_login_worker_releases_lock_when_browser_launch_fails(monkeypatch):
    service = ColorService()
    assert service._lock.acquire(blocking=False)

    class FailingPlaywright:
        def __enter__(self):
            raise RuntimeError("browser launch failed")

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(
        "components.color_service.sync_playwright",
        lambda: FailingPlaywright(),
    )

    service._login_worker("https://example.feishu.cn/base/test")

    assert service._lock.acquire(blocking=False)
    service._lock.release()
