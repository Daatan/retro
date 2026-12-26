"""GET /leaderboard/matrix, the Phase 2 stub (Daatan/daatan#1644 item 2.7)."""
from fastapi.testclient import TestClient

from forecast_api.main import app
from forecast_api.models import LeaderboardMatrixColumn

HEADERS = {"x-api-key": "test-key"}

client = TestClient(app)


def test_stub_returns_no_columns():
    r = client.get("/leaderboard/matrix", headers=HEADERS)
    assert r.status_code == 200, r.text
    assert r.json() == {"columns": [], "count": 0}


def test_requires_the_api_key():
    assert client.get("/leaderboard/matrix").status_code == 422  # header missing, as on its neighbours
    assert client.get("/leaderboard/matrix", headers={"x-api-key": "wrong"}).status_code in (401, 403)


def test_every_statistic_defaults_to_null():
    column = LeaderboardMatrixColumn(column_key="source:example.test").model_dump()
    assert {k for k, v in column.items() if v is not None} == {"column_key"}
