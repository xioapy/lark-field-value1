import threading
import time
from pathlib import Path
from types import SimpleNamespace

from api import sync
from components.lark_client import LarkApiError, LarkClient


def test_auth_user_summary_uses_current_user_and_normalizes_scopes():
    summary = sync._auth_user_summary({
        "identity": "user",
        "verified": True,
        "identities": {
            "user": {
                "status": "active",
                "tokenStatus": "valid",
                "userName": "测试用户",
                "openId": "ou_test",
                "scope": "base:app:readonly,base:table:write",
            },
        },
    })

    assert summary == {
        "identity": "user",
        "verified": True,
        "status": "active",
        "token_status": "valid",
        "name": "测试用户",
        "open_id": "ou_test",
        "scopes": ["base:app:readonly", "base:table:write"],
    }


def test_check_sync_auth_reports_missing_cli(monkeypatch):
    class MissingCli:
        def __init__(self):
            raise LarkApiError("未找到 lark-cli，请先安装并登录 lark-cli")

    monkeypatch.setattr(sync, "LarkClient", MissingCli)
    response = sync.check_sync_auth()

    assert response["authenticated"] is False
    assert response["cli_available"] is False
    assert response["user"] is None


def test_check_sync_auth_requires_a_verified_current_user(monkeypatch):
    class InvalidTokenCli:
        def auth_status(self):
            return {
                "verified": False,
                "identities": {"user": {"status": "active", "tokenStatus": "expired"}},
            }

        @staticmethod
        def user_auth_ready(_status):
            return False

    monkeypatch.setattr(sync, "LarkClient", InvalidTokenCli)
    response = sync.check_sync_auth()

    assert response["authenticated"] is False
    assert response["cli_available"] is True
    assert response["user"]["token_status"] == "expired"
    assert "重新授权" in response["error"]


def test_lark_client_start_device_login_uses_base_domain(monkeypatch):
    client = LarkClient(binary=Path("lark-cli"))
    captured = []

    def fake_run(args, **_kwargs):
        captured.append(args)
        return {
            "device_code": "secret-device-code",
            "verification_url": "https://example.com/verify",
            "expires_in": 123,
        }

    monkeypatch.setattr(client, "_run", fake_run)
    result = client.start_device_login()

    assert captured == [["auth", "login", "--domain", "base", "--no-wait", "--json"]]
    assert result == {
        "device_code": "secret-device-code",
        "verification_url": "https://example.com/verify",
        "expires_in": 123,
    }


def test_lark_client_qrcode_returns_data_url_without_persistent_file(monkeypatch):
    client = LarkClient(binary=Path("lark-cli"))

    def fake_run(_command, **kwargs):
        (Path(kwargs["cwd"]) / "auth-qrcode.png").write_bytes(b"png-data")
        return SimpleNamespace(returncode=0, stderr=b"", stdout=b"")

    monkeypatch.setattr("components.lark_client.subprocess.run", fake_run)
    result = client.auth_qrcode_data_url("https://example.com/verify")

    assert result == "data:image/png;base64,cG5nLWRhdGE="


def test_device_login_manager_reuses_pending_session_and_hides_device_code(monkeypatch):
    release = threading.Event()
    calls = []

    class FakeClient:
        def start_device_login(self, domain):
            calls.append(("start", domain))
            return {
                "device_code": "secret-device-code",
                "verification_url": "https://example.com/verify",
                "expires_in": 60,
            }

        def auth_qrcode_data_url(self, url):
            calls.append(("qrcode", url))
            return "data:image/png;base64,qr"

        def complete_device_login(self, device_code):
            calls.append(("complete", device_code))
            assert release.wait(timeout=2)
            return {"ok": True}

        def auth_status(self):
            return {"verified": True}

        @staticmethod
        def user_auth_ready(_status):
            return True

    monkeypatch.setattr(sync, "LarkClient", FakeClient)
    manager = sync.DeviceLoginManager()
    first = manager.start()
    second = manager.start()

    assert first["login_id"] == second["login_id"]
    assert first["status"] == "pending"
    assert "device_code" not in first
    assert calls[:2] == [("start", "base"), ("qrcode", "https://example.com/verify")]

    release.set()
    for _ in range(50):
        if manager.get(first["login_id"])["status"] == "authenticated":
            break
        time.sleep(0.01)
    assert manager.get(first["login_id"])["status"] == "authenticated"


def test_device_login_manager_marks_cli_failure(monkeypatch):
    class FakeClient:
        def start_device_login(self, domain):
            return {
                "device_code": "secret-device-code",
                "verification_url": "https://example.com/verify",
                "expires_in": 60,
            }

        def auth_qrcode_data_url(self, _url):
            return "data:image/png;base64,qr"

        def complete_device_login(self, _device_code):
            raise LarkApiError("device code expired")

        def auth_status(self):
            return {"verified": True}

        @staticmethod
        def user_auth_ready(_status):
            return True

    monkeypatch.setattr(sync, "LarkClient", FakeClient)
    manager = sync.DeviceLoginManager()
    started = manager.start()
    for _ in range(50):
        result = manager.get(started["login_id"])
        if result["status"] != "pending":
            break
        time.sleep(0.01)

    result = manager.get(started["login_id"])
    assert result["status"] == "expired"
    assert result["error"] == "device code expired"
