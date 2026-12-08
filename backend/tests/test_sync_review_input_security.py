"""同步审核表输入安全测试。"""

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from api.sync import SyncRequest
from main import app


client = TestClient(app)


def test_sync_request_rejects_server_side_review_path():
    with pytest.raises(ValidationError) as error:
        SyncRequest(review_file_path="C:/sensitive.xlsx")

    assert error.value.errors()[0]["type"] == "extra_forbidden"


def test_sync_api_rejects_review_path_override_before_task_lookup():
    response = client.post(
        "/api/tasks/not-a-task/sync",
        json={"review_file_path": "C:/sensitive.xlsx"},
    )

    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "extra_forbidden"


def test_sync_request_still_accepts_color_selection():
    request = SyncRequest(color_token="basetoken-table-bg-purple-02")

    assert request.color_token == "basetoken-table-bg-purple-02"


def test_sync_request_disables_field_visibility_wait_by_default():
    assert SyncRequest().wait_for_field_visibility is False


def test_sync_request_accepts_field_visibility_wait_selection():
    request = SyncRequest(wait_for_field_visibility=True)

    assert request.wait_for_field_visibility is True


def test_sync_request_overwrites_existing_values_by_default():
    assert SyncRequest().overwrite_existing_values is True


def test_sync_request_accepts_preserve_existing_values_selection():
    request = SyncRequest(overwrite_existing_values=False)

    assert request.overwrite_existing_values is False
