import pytest
from fastapi.testclient import TestClient

from main import app


client = TestClient(app)


@pytest.mark.parametrize(
    ("query", "location"),
    [
        ("page=0", "page"),
        ("page=-1", "page"),
        ("page_size=0", "page_size"),
        ("page_size=-1", "page_size"),
        ("page_size=101", "page_size"),
    ],
)
def test_task_list_rejects_invalid_pagination(query: str, location: str):
    response = client.get(f"/api/tasks?{query}")

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["query", location]


@pytest.mark.parametrize("page_size", [1, 10, 100])
def test_task_list_accepts_supported_page_sizes(page_size: int):
    response = client.get(f"/api/tasks?page=1&page_size={page_size}")

    assert response.status_code == 200
    payload = response.json()
    assert payload["page"] == 1
    assert payload["page_size"] == page_size
    assert len(payload["items"]) <= page_size
