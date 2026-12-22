"""DB 장애 시 빨리 실패하기 (2026-12-17 prod Supabase 장애 후속).

- PostgREST 요청 타임아웃을 supabase-py 기본 120초 대신 설정값(기본 15초)으로 건다
- 외부 API 는 DB 장애(DatabaseError)를 500 이 아닌 503 + Retry-After 로 응답한다
- /health 는 count="exact" 없이 행 1개만 읽는다
"""

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api import external as external_module
from app.core.auth import verify_external_api_key
from app.core.config import Settings
from app.main import app
from app.services import supabase_db
from app.services.supabase_db import DatabaseError

CRID = "48e81932-00fb-43d9-bb7f-88b126400203"


@pytest.fixture
def client():
    """외부 API 키 검증을 우회하고, 서버 예외를 응답으로 받는 클라이언트."""

    async def skip_external_auth() -> str:
        return "test-external-key"

    external_module.external_app.dependency_overrides[verify_external_api_key] = (
        skip_external_auth
    )
    yield TestClient(app, raise_server_exceptions=False)
    external_module.external_app.dependency_overrides.clear()


class _FakeQuery:
    """PostgREST 쿼리 빌더 대역: 체이닝 호출을 기록하고 execute 에서 지정 동작을 한다."""

    def __init__(self, *, execute_exc: Exception | None = None):
        self.calls: list[tuple[str, tuple, dict]] = []
        self._execute_exc = execute_exc

    def __getattr__(self, name):
        def _chain(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return self

        return _chain

    async def execute(self):
        if self._execute_exc is not None:
            raise self._execute_exc
        return httpx.Response(200)  # 호출부는 결과를 쓰지 않는다


class _FakeClient:
    def __init__(self, query: _FakeQuery):
        self.query = query

    def table(self, name):
        self.query.calls.append(("table", (name,), {}))
        return self.query


# ---------------------------------------------------------------------------
# 1) PostgREST 타임아웃
# ---------------------------------------------------------------------------


def test_postgrest_timeout_default_is_15_seconds():
    assert Settings(_env_file=None).supabase_postgrest_timeout == 15.0


async def test_client_applies_configured_postgrest_timeout(monkeypatch):
    class _S:
        supabase_url = "https://example.supabase.co"
        supabase_service_role_key = "x" * 40
        supabase_postgrest_timeout = 7.5

    monkeypatch.setattr(supabase_db, "get_settings", lambda: _S())
    monkeypatch.setattr(supabase_db, "_supabase_client", None)

    client = await supabase_db.get_supabase_client()

    assert client.postgrest.session.timeout == httpx.Timeout(7.5)
    monkeypatch.setattr(supabase_db, "_supabase_client", None)


# ---------------------------------------------------------------------------
# 2) 외부 API: DB 장애 → 503 + Retry-After
# ---------------------------------------------------------------------------


def _assert_db_unavailable(res):
    assert res.status_code == 503, res.text
    assert res.headers["retry-after"] == "10"
    assert res.json() == {"detail": "Database temporarily unavailable. Please retry shortly."}


def test_database_error_returns_503_with_retry_after(monkeypatch, client):
    async def failing_room(room_id):
        raise DatabaseError("채팅방 조회 실패: timed out")

    monkeypatch.setattr(external_module, "get_chat_room", failing_room)

    _assert_db_unavailable(client.get(f"/external/messages/{CRID}"))


def test_postgrest_timeout_through_real_db_layer_returns_503(monkeypatch, client):
    """실제 DB 함수(@handle_db_error)가 httpx 타임아웃을 DatabaseError 로 바꿔 503 이 된다."""
    query = _FakeQuery(execute_exc=httpx.ReadTimeout("timed out"))

    async def fake_get_client():
        return _FakeClient(query)

    monkeypatch.setattr(supabase_db, "get_supabase_client", fake_get_client)

    _assert_db_unavailable(client.get(f"/external/code/hash/{CRID}"))
    assert ("table", ("chat_messages",), {}) in query.calls


def test_non_database_error_still_returns_500(monkeypatch, client):
    async def buggy_room(room_id):
        raise RuntimeError("unexpected bug")

    monkeypatch.setattr(external_module, "get_chat_room", buggy_room)

    res = client.get(f"/external/messages/{CRID}")
    assert res.status_code == 500
    assert res.json() == {"detail": "Internal server error"}


def test_openapi_documents_503():
    spec = external_module.external_app.openapi()
    for path in ("/messages/{crid}", "/code/hash/{crid}"):
        assert "503" in spec["paths"][path]["get"]["responses"]


# ---------------------------------------------------------------------------
# 3) /health 경량화
# ---------------------------------------------------------------------------


def test_health_reads_one_row_without_exact_count(monkeypatch):
    query = _FakeQuery()

    async def fake_get_client():
        return _FakeClient(query)

    monkeypatch.setattr("app.main.get_supabase_client", fake_get_client)

    res = TestClient(app).get("/health")

    assert res.json() == {"status": "healthy", "database": "connected"}
    selects = [c for c in query.calls if c[0] == "select"]
    assert selects == [("select", ("id",), {})]
    assert ("limit", (1,), {}) in query.calls


def test_health_reports_degraded_on_timeout(monkeypatch):
    query = _FakeQuery(execute_exc=httpx.ReadTimeout("timed out"))

    async def fake_get_client():
        return _FakeClient(query)

    monkeypatch.setattr("app.main.get_supabase_client", fake_get_client)

    res = TestClient(app).get("/health")

    assert res.status_code == 200
    assert res.json() == {"status": "degraded", "database": "disconnected"}
