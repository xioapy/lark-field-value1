from fastapi.testclient import TestClient

from main import app


client = TestClient(app)


def _preflight(origin: str):
    return client.options(
        "/api/tasks",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "GET",
        },
    )


def test_allows_configurable_localhost_frontend_port():
    response = _preflight("http://localhost:3024")

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:3024"


def test_allows_configurable_loopback_frontend_port():
    response = _preflight("http://127.0.0.1:4173")

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://127.0.0.1:4173"


def test_allows_private_network_frontend_origin():
    response = _preflight("http://192.168.1.132:3003")

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://192.168.1.132:3003"


def test_rejects_non_loopback_origin():
    response = _preflight("https://example.com")

    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers
