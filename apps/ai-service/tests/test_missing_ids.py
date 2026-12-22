"""없는 방·메시지 조회가 500 이 아니라 None(→ 404)이 되는지.

prod 로그에서 확인된 500:
- 11-30 `/chat/stream`: 없는 메시지 조회 시 maybe_single() 이 None 을 돌려줘 `None.data` 로 터짐
- 12-12 `/rooms/nonexistent-11165`, 12-17 `/rooms/cccb159d`: uuid 컬럼에 UUID 아닌 값으로 조회 →
  Postgres 22P02 → maybe_single() 이 "Missing response" 로 바꿔 던짐
"""

import pytest

from app.services import supabase_db

ROOM_ID = "48e81932-00fb-43d9-bb7f-88b126400203"
NON_UUID_IDS = ["nonexistent-11165", "cccb159d", ""]


class _MaybeSingleQuery:
    """maybe_single() 쿼리 대역: 0건이면 실제 라이브러리처럼 None 을 돌려준다."""

    def __init__(self, result):
        self._result = result

    def __getattr__(self, name):
        return lambda *args, **kwargs: self

    async def execute(self):
        return self._result


class _FakeClient:
    def __init__(self, result):
        self._result = result

    def table(self, name):
        return _MaybeSingleQuery(self._result)


def _forbid_db(monkeypatch):
    async def must_not_be_called():
        raise AssertionError("UUID 가 아닌 ID 는 DB 를 조회하지 않아야 한다")

    monkeypatch.setattr(supabase_db, "get_supabase_client", must_not_be_called)


def _fake_db(monkeypatch, result):
    async def fake_get_client():
        return _FakeClient(result)

    monkeypatch.setattr(supabase_db, "get_supabase_client", fake_get_client)


@pytest.mark.parametrize("bad_id", NON_UUID_IDS)
async def test_get_chat_room_non_uuid_returns_none_without_db(monkeypatch, bad_id):
    _forbid_db(monkeypatch)
    assert await supabase_db.get_chat_room(bad_id) is None


@pytest.mark.parametrize("bad_id", NON_UUID_IDS)
async def test_get_message_by_id_non_uuid_returns_none_without_db(monkeypatch, bad_id):
    _forbid_db(monkeypatch)
    assert await supabase_db.get_message_by_id(bad_id) is None


async def test_get_message_by_id_missing_row_returns_none(monkeypatch):
    _fake_db(monkeypatch, None)  # maybe_single() 0건
    assert await supabase_db.get_message_by_id(ROOM_ID) is None


async def test_get_message_by_id_returns_row(monkeypatch):
    class _Resp:
        data = {"id": ROOM_ID, "content": "x"}

    _fake_db(monkeypatch, _Resp())
    assert await supabase_db.get_message_by_id(ROOM_ID) == {"id": ROOM_ID, "content": "x"}


@pytest.mark.parametrize("bad_id", ["nonexistent-11165", "cccb159d"])
def test_rooms_endpoint_returns_404_for_non_uuid(monkeypatch, client, bad_id):
    _forbid_db(monkeypatch)
    res = client.get(f"/rooms/{bad_id}")
    assert res.status_code == 404, res.text
