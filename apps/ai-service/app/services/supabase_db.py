import asyncio
import logging
import time
import uuid
from collections.abc import Callable, Coroutine
from datetime import datetime
from functools import wraps
from zoneinfo import ZoneInfo
from typing import Any, Literal, ParamSpec, TypedDict, TypeVar

from supabase import AsyncClient, AsyncClientOptions, acreate_client

from app.core.config import get_settings

logger = logging.getLogger(__name__)

# Default schema key for rooms without one
DEFAULT_SCHEMA_KEY = "exports/default/component-schema.json"


# ============================================================================
# Type Definitions
# ============================================================================

# 메시지 상태 타입
MessageStatus = Literal["GENERATING", "DONE", "ERROR"]


class RoomData(TypedDict, total=False):
    """채팅방 문서 타입"""

    id: str
    storybook_url: str | None
    schema_key: str | None
    user_id: str
    created_at: int


class MessageData(TypedDict, total=False):
    """채팅 메시지 문서 타입"""

    id: str
    question: str
    text: str
    content: str
    path: str
    room_id: str
    question_created_at: int
    answer_created_at: int
    status: str
    image_urls: list[str]  # Vision 모드에서 사용된 이미지 URL 목록
    code_hash: str | None  # content의 SHA-256 (DB 생성 컬럼, 마이그레이션 004). 코드 없으면 None


class PaginatedMessages(TypedDict):
    """페이지네이션된 메시지 응답"""

    messages: list[MessageData]
    next_cursor: int | None
    has_more: bool
    total_count: int


def get_timestamp_ms() -> int:
    """현재 시간을 밀리초 단위 timestamp로 반환"""
    return int(time.time() * 1000)


def _is_uuid(value: str) -> bool:
    """UUID 형식 여부. chat_rooms.id·chat_messages.id 는 uuid 컬럼이라 형식이 아니면 존재할 수 없다.

    형식이 아닌 값으로 조회하면 Postgres 가 22P02 를 내고, maybe_single() 이 이를
    "Missing response" APIError 로 바꿔 던져 404 대신 500 이 된다. 조회 전에 걸러 None 으로 돌린다.
    """
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


# ============================================================================
# Custom Exceptions
# ============================================================================


class DatabaseError(Exception):
    """데이터베이스 작업 실패 예외"""

    pass


class RoomNotFoundError(Exception):
    """채팅방을 찾을 수 없음"""

    pass


# ============================================================================
# Error Handling Decorator
# ============================================================================

P = ParamSpec("P")
T = TypeVar("T")


def handle_db_error(
    error_message: str,
) -> Callable[[Callable[P, Coroutine[Any, Any, T]]], Callable[P, Coroutine[Any, Any, T]]]:
    """
    데이터베이스 작업의 예외를 일관되게 처리하는 데코레이터

    Args:
        error_message: 에러 발생 시 사용할 메시지

    Usage:
        @handle_db_error("채팅방 생성 실패")
        async def create_chat_room(...):
            ...
    """

    def decorator(
        func: Callable[P, Coroutine[Any, Any, T]],
    ) -> Callable[P, Coroutine[Any, Any, T]]:
        @wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
            try:
                return await func(*args, **kwargs)
            except (DatabaseError, RoomNotFoundError):
                raise
            except Exception as e:
                logger.error(error_message, extra={"error": str(e)})
                raise DatabaseError(f"{error_message}: {str(e)}") from e

        return wrapper

    return decorator


# ============================================================================
# Async Supabase Client
# ============================================================================

_supabase_client: AsyncClient | None = None
_supabase_client_lock = asyncio.Lock()


async def get_supabase_client() -> AsyncClient:
    """비동기 Supabase 클라이언트 반환 (싱글톤, 동시성 안전)"""
    global _supabase_client

    if _supabase_client is not None:
        return _supabase_client

    async with _supabase_client_lock:
        # double-checked locking
        if _supabase_client is not None:
            return _supabase_client

        settings = get_settings()

        try:
            _supabase_client = await acreate_client(
                settings.supabase_url,
                settings.supabase_service_role_key,
                options=AsyncClientOptions(
                    postgrest_client_timeout=settings.supabase_postgrest_timeout,
                ),
            )
            logger.info(
                "Supabase client initialized",
                extra={
                    "url": settings.supabase_url,
                    "postgrest_timeout": settings.supabase_postgrest_timeout,
                },
            )
        except Exception as e:
            logger.error("Supabase initialization failed", extra={"error": str(e)})
            raise DatabaseError(f"Supabase 초기화 실패: {str(e)}") from e

    return _supabase_client


async def close_supabase_client() -> None:
    """Supabase 클라이언트 정리 (서버 종료 시 호출)"""
    global _supabase_client

    async with _supabase_client_lock:
        if _supabase_client is not None:
            _supabase_client = None
            logger.info("Supabase client closed")


# ============================================================================
# Sort Order Type
# ============================================================================

SortOrder = Literal["asc", "desc"]


# ============================================================================
# Chat Rooms Operations
# ============================================================================


@handle_db_error("채팅방 생성 실패")
async def create_chat_room(
    user_id: str,
    storybook_url: str | None = None,
) -> RoomData:
    """
    새 채팅방 생성

    Args:
        user_id: 사용자 ID
        storybook_url: Storybook URL (참고용, 선택)

    Returns:
        생성된 채팅방 문서 (기본 schema_key 사용)

    Raises:
        DatabaseError: DB 작업 실패
    """
    client = await get_supabase_client()
    room_id = str(uuid.uuid4())

    room_data: RoomData = {
        "id": room_id,
        "storybook_url": storybook_url,
        "schema_key": DEFAULT_SCHEMA_KEY,
        "user_id": user_id,
        "created_at": get_timestamp_ms(),
    }

    await client.table("chat_rooms").insert(room_data).execute()
    logger.info("Chat room created", extra={"room_id": room_id, "user_id": user_id})

    return room_data


@handle_db_error("채팅방 조회 실패")
async def get_chat_room(room_id: str) -> RoomData | None:
    """
    채팅방 조회

    Args:
        room_id: 채팅방 ID

    Returns:
        채팅방 문서 또는 None

    Raises:
        DatabaseError: DB 작업 실패
    """
    if not _is_uuid(room_id):
        return None

    client = await get_supabase_client()
    result = await client.table("chat_rooms").select("*").eq("id", room_id).maybe_single().execute()

    if result and result.data:
        room_data: RoomData = result.data  # type: ignore[assignment]
        # 기존 방에 schema_key가 없으면 기본값 설정
        if room_data.get("schema_key") is None:
            room_data["schema_key"] = DEFAULT_SCHEMA_KEY
        return room_data
    return None


@handle_db_error("채팅방 업데이트 실패")
async def update_chat_room(
    room_id: str,
    storybook_url: str | None = None,
    schema_key: str | None = None,
) -> RoomData:
    """
    채팅방 업데이트

    Args:
        room_id: 채팅방 ID
        storybook_url: Storybook URL (선택)
        schema_key: Storage 스키마 경로 (선택)

    Returns:
        업데이트된 채팅방 문서

    Raises:
        RoomNotFoundError: 채팅방을 찾을 수 없음
        DatabaseError: DB 작업 실패
    """
    # 먼저 존재 여부 확인
    room = await get_chat_room(room_id)
    if room is None:
        raise RoomNotFoundError(f"채팅방을 찾을 수 없습니다: {room_id}")

    client = await get_supabase_client()

    update_data: dict[str, str | None] = {}
    if storybook_url is not None:
        update_data["storybook_url"] = storybook_url
    if schema_key is not None:
        update_data["schema_key"] = schema_key

    if update_data:
        await client.table("chat_rooms").update(update_data).eq("id", room_id).execute()
        logger.info("Chat room updated", extra={"room_id": room_id, "fields": list(update_data.keys())})

    # 업데이트된 문서 반환
    updated_room = await get_chat_room(room_id)
    return updated_room  # type: ignore[return-value]


# ============================================================================
# Chat Messages Operations
# ============================================================================


@handle_db_error("메시지 저장 실패")
async def create_chat_message(
    room_id: str,
    question: str = "",
    text: str = "",
    content: str = "",
    path: str = "",
    question_created_at: int | None = None,
    status: MessageStatus = "DONE",
    image_urls: list[str] | None = None,
) -> MessageData:
    """
    새 채팅 메시지 생성

    Args:
        room_id: 채팅방 ID
        question: 사용자 질문
        text: AI 텍스트 응답
        content: React 코드 내용
        path: 파일 경로
        question_created_at: 질문 생성 시간 (ms timestamp)
        status: 응답 상태 ("DONE" | "ERROR")
        image_urls: Vision 모드에서 사용된 이미지 URL 목록

    Returns:
        생성된 메시지 문서

    Raises:
        DatabaseError: DB 작업 실패
    """
    client = await get_supabase_client()
    message_id = str(uuid.uuid4())
    now = get_timestamp_ms()

    message_data: MessageData = {
        "id": message_id,
        "question": question,
        "text": text,
        "content": content,
        "path": path,
        "room_id": room_id,
        "question_created_at": question_created_at or now,
        "answer_created_at": now,
        "status": status,
    }

    # 이미지 URL이 있으면 추가
    if image_urls:
        message_data["image_urls"] = image_urls

    await client.table("chat_messages").insert(message_data).execute()
    logger.info("Chat message created", extra={"message_id": message_id, "room_id": room_id})

    return message_data


@handle_db_error("메시지 조회 실패")
async def get_messages_by_room(room_id: str, limit: int = 100) -> list[MessageData]:
    """
    채팅방의 메시지 목록 조회

    Args:
        room_id: 채팅방 ID
        limit: 최대 조회 개수

    Returns:
        메시지 목록

    Raises:
        DatabaseError: DB 작업 실패
    """
    client = await get_supabase_client()
    result = await (
        client.table("chat_messages")
        .select("*")
        .eq("room_id", room_id)
        .order("answer_created_at")
        .limit(limit)
        .execute()
    )
    return result.data  # type: ignore[return-value]


@handle_db_error("메시지 질문 조회 실패")
async def get_message_questions_by_room(room_id: str, limit: int = 100) -> list[dict]:
    """
    채팅방의 사용자 질문만 경량 조회 (디스크립션 추출용).

    content/text 등 대용량 컬럼을 제외하고 question 필드만 가져옵니다.

    Args:
        room_id: 채팅방 ID
        limit: 최대 조회 개수

    Returns:
        질문 목록 [{"question": "..."}, ...]
    """
    client = await get_supabase_client()
    result = await (
        client.table("chat_messages")
        .select("question")
        .eq("room_id", room_id)
        .neq("question", "")
        .order("answer_created_at")
        .limit(limit)
        .execute()
    )
    return result.data


@handle_db_error("메시지 조회 실패")
async def get_message_by_id(message_id: str) -> MessageData | None:
    """
    메시지 ID로 단일 메시지 조회

    Args:
        message_id: 메시지 ID

    Returns:
        메시지 데이터 또는 None
    """
    if not _is_uuid(message_id):
        return None

    client = await get_supabase_client()
    result = await (
        client.table("chat_messages")
        .select("*")
        .eq("id", message_id)
        .maybe_single()
        .execute()
    )
    # maybe_single() 은 0건이면 응답 객체 대신 None 을 돌려준다.
    return result.data if result else None  # type: ignore[return-value]


@handle_db_error("메시지 조회 실패")
async def get_messages_until(
    room_id: str,
    until_message_id: str,
    limit: int = 50,
) -> list[MessageData]:
    """
    특정 메시지까지의 히스토리 조회 (롤백 기능용)

    Args:
        room_id: 채팅방 ID
        until_message_id: 이 메시지까지 조회 (포함)
        limit: 최대 조회 개수

    Returns:
        메시지 목록 (오래된 순)
    """
    # 먼저 타겟 메시지 조회
    target_message = await get_message_by_id(until_message_id)
    if target_message is None:
        return []

    # room_id 검증
    if target_message.get("room_id") != room_id:
        return []

    target_timestamp = target_message.get("answer_created_at")

    client = await get_supabase_client()
    result = await (
        client.table("chat_messages")
        .select("*")
        .eq("room_id", room_id)
        .lte("answer_created_at", target_timestamp)
        .order("answer_created_at")
        .limit(limit)
        .execute()
    )
    return result.data  # type: ignore[return-value]


# content(코드 본문, 메시지당 평균 22KB)를 뺀 chat_messages 컬럼.
_MESSAGE_COLUMNS_WITHOUT_CONTENT = (
    "id, room_id, question, text, path, question_created_at, "
    "answer_created_at, status, image_urls, code_hash"
)


@handle_db_error("메시지 페이지네이션 조회 실패")
async def get_messages_paginated(
    room_id: str,
    limit: int = 20,
    cursor: int | None = None,
    order: SortOrder = "desc",
    *,
    include_content: bool = True,
) -> PaginatedMessages:
    """
    채팅방의 메시지 목록 페이지네이션 조회

    Args:
        room_id: 채팅방 ID
        limit: 페이지당 메시지 수 (기본 20, 최대 100)
        cursor: 페이지네이션 커서 (answer_created_at timestamp)
        order: 정렬 순서 ("asc" 또는 "desc", 기본 "desc" - 최신순)
        include_content: False 면 대용량 content(코드 본문) 컬럼을 빼고 조회한다.
            코드 유무는 code_hash(코드가 없으면 NULL)로 판정할 수 있다.

    Returns:
        PaginatedMessages: 메시지 목록, 다음 커서, 더 있는지 여부, 총 개수
    """
    limit = min(limit, 100)  # 최대 100개로 제한
    client = await get_supabase_client()

    # 병렬 실행: count 쿼리와 데이터 쿼리를 동시에
    async def get_count() -> int:
        result = await (
            client.table("chat_messages")
            .select("id", count="exact")
            .eq("room_id", room_id)
            .limit(1)
            .execute()
        )
        return result.count or 0

    async def get_docs() -> list[dict]:
        query = (
            client.table("chat_messages")
            .select("*" if include_content else _MESSAGE_COLUMNS_WITHOUT_CONTENT)
            .eq("room_id", room_id)
        )

        # 커서가 있으면 해당 시점 이후부터 조회
        if cursor is not None:
            if order == "desc":
                query = query.lt("answer_created_at", cursor)
            else:
                query = query.gt("answer_created_at", cursor)

        query = query.order("answer_created_at", desc=(order == "desc"))

        # limit + 1로 조회하여 다음 페이지 존재 여부 확인
        query = query.limit(limit + 1)

        result = await query.execute()
        return result.data

    total_count, docs = await asyncio.gather(get_count(), get_docs())

    has_more = len(docs) > limit
    messages = docs[:limit]  # 실제 반환할 메시지

    # 다음 커서 설정
    next_cursor = None
    if has_more and messages:
        next_cursor = messages[-1]["answer_created_at"]

    return PaginatedMessages(
        messages=messages,  # type: ignore[typeddict-item]
        next_cursor=next_cursor,
        has_more=has_more,
        total_count=total_count,
    )


@handle_db_error("메시지 업데이트 실패")
async def update_chat_message(
    message_id: str,
    text: str | None = None,
    content: str | None = None,
    path: str | None = None,
    status: MessageStatus | None = None,
) -> None:
    """
    채팅 메시지 업데이트

    Args:
        message_id: 메시지 ID
        text: AI 텍스트 응답
        content: React 코드 내용
        path: 파일 경로
        status: 응답 상태 ("GENERATING" | "DONE" | "ERROR")

    Raises:
        DatabaseError: DB 작업 실패
    """
    client = await get_supabase_client()

    update_data: dict[str, str | int] = {"answer_created_at": get_timestamp_ms()}
    if text is not None:
        update_data["text"] = text
    if content is not None:
        update_data["content"] = content
    if path is not None:
        update_data["path"] = path
    if status is not None:
        update_data["status"] = status

    await client.table("chat_messages").update(update_data).eq("id", message_id).execute()
    logger.info("Chat message updated", extra={"message_id": message_id, "fields": list(update_data.keys())})


@handle_db_error("유저별 방 목록 조회 실패")
async def list_rooms_by_user(
    user_id: str,
    limit: int = 50,
    cursor: int | None = None,
) -> dict:
    """
    유저의 채팅방 목록을 최신순으로 조회

    Args:
        user_id: 사용자 ID
        limit: 페이지당 개수 (기본 50, 최대 100)
        cursor: 페이지네이션 커서 (created_at timestamp)

    Returns:
        {"rooms": [...], "next_cursor": int|None, "has_more": bool}
    """
    limit = min(limit, 100)
    client = await get_supabase_client()

    query = client.table("chat_rooms").select("*").eq("user_id", user_id)

    if cursor is not None:
        query = query.lt("created_at", cursor)

    query = query.order("created_at", desc=True).limit(limit + 1)
    result = await query.execute()

    docs = result.data
    has_more = len(docs) > limit
    rooms = docs[:limit]

    next_cursor = None
    if has_more and rooms:
        next_cursor = rooms[-1]["created_at"]

    return {"rooms": rooms, "next_cursor": next_cursor, "has_more": has_more}


@handle_db_error("최신 코드 메시지 조회 실패")
async def get_latest_code_message(room_id: str) -> MessageData | None:
    """
    채팅방에서 코드가 포함된 가장 최근 메시지 조회 (최적화).

    전체 메시지를 로드하지 않고 DESC + neq 필터로 1건만 조회합니다.

    Args:
        room_id: 채팅방 ID

    Returns:
        True if deleted, False if not found
    """
    client = await get_supabase_client()
    result = await (
        client.table("chat_messages")
        .select("*")
        .eq("room_id", room_id)
        .neq("content", "")
        .neq("path", "")
        .order("answer_created_at", desc=True)
        .limit(1)
        .execute()
    )
    if result.data:
        return result.data[0]  # type: ignore[return-value]
    return None


@handle_db_error("최신 코드 해시 조회 실패")
async def get_latest_code_hash(room_id: str) -> dict | None:
    """
    채팅방 최신 코드 메시지의 해시만 경량 조회 (변경 탐지 폴링용).

    get_latest_code_message 와 같은 행을 고르되 content 본문은 읽지 않는다.

    Args:
        room_id: 채팅방 ID

    Returns:
        {"code_hash": str | None, "answer_created_at": int} 또는 None
    """
    client = await get_supabase_client()
    result = await (
        client.table("chat_messages")
        .select("code_hash, answer_created_at")
        .eq("room_id", room_id)
        .neq("content", "")
        .neq("path", "")
        .order("answer_created_at", desc=True)
        .limit(1)
        .execute()
    )
    return result.data[0] if result.data else None


async def cleanup_stuck_generating_messages(*, max_age_minutes: int = 15) -> int:
    """
    GENERATING 상태로 일정 시간 이상 남아있는 고아 메시지를 ERROR로 전환.

    Args:
        max_age_minutes: 이 시간(분)보다 오래된 GENERATING 메시지만 정리 (기본 15분)

    Returns:
        정리된 메시지 수
    """
    try:
        client = await get_supabase_client()
        cutoff_ms = get_timestamp_ms() - (max_age_minutes * 60 * 1000)
        result = await (
            client.table("chat_messages")
            .update({
                "status": "ERROR",
                "text": "응답 생성이 중단되었습니다. 다시 시도해주세요.",
            })
            .eq("status", "GENERATING")
            .lt("question_created_at", cutoff_ms)
            .execute()
        )
        count = len(result.data)
        if count > 0:
            logger.info("Cleaned up stuck GENERATING messages", extra={"count": count, "max_age_minutes": max_age_minutes})
        return count
    except Exception as e:
        logger.error("Failed to cleanup stuck messages", extra={"error": str(e)})
        return 0


@handle_db_error("채팅방 삭제 실패")
async def _archive_room_before_delete(client, room_id: str, deleted_by: str | None) -> None:
    """방 hard delete 직전에 방+메시지+디스크립션 스냅샷을 deleted_room_archive에 보관.

    복구·감사 안전망. 아카이브 실패가 삭제를 막지 않도록(기존 동작 유지) best-effort로 동작한다.
    (deleted_room_archive 테이블 미생성 등으로 실패해도 경고만 남기고 삭제는 진행)
    """
    try:
        room = (await client.table("chat_rooms").select("*").eq("id", room_id).execute()).data
        if not room:
            return  # 방이 없으면 아카이브할 것도 없음
        messages = (await client.table("chat_messages").select("*").eq("room_id", room_id).execute()).data
        try:
            descriptions = (await client.table("descriptions").select("*").eq("room_id", room_id).execute()).data
        except Exception:
            descriptions = []
        await client.table("deleted_room_archive").insert({
            "room_id": room_id,
            "deleted_by": deleted_by,
            "payload": {"room": room[0], "messages": messages, "descriptions": descriptions},
        }).execute()
        logger.info("Room archived before delete", extra={
            "room_id": room_id, "messages": len(messages), "descriptions": len(descriptions),
        })
    except Exception as e:
        logger.warning(
            "Room archive before delete failed (deleting anyway)",
            extra={"room_id": room_id, "error": f"{type(e).__name__}: {e}"},
        )


async def delete_chat_room(room_id: str, deleted_by: str | None = None) -> bool:
    """
    채팅방 삭제 (CASCADE로 메시지도 함께 삭제됨)

    삭제 전 방+메시지+디스크립션을 deleted_room_archive에 스냅샷 보관(복구 안전망).

    Args:
        room_id: 채팅방 ID
        deleted_by: 삭제 요청 사용자 ID (감사 로그용)

    Returns:
        True if deleted, False if not found
    """
    client = await get_supabase_client()

    # 삭제 전 스냅샷 → 아카이브 (best-effort: 실패해도 삭제는 진행)
    await _archive_room_before_delete(client, room_id, deleted_by)

    result = await client.table("chat_rooms").delete().eq("id", room_id).execute()
    deleted = len(result.data) > 0
    if deleted:
        logger.info("Chat room deleted", extra={"room_id": room_id, "deleted_by": deleted_by})
    return deleted


@handle_db_error("메시지 삭제 실패")
async def _archive_message_before_delete(client, message_id: str, deleted_by: str | None) -> None:
    """메시지 hard delete 직전에 메시지 스냅샷을 deleted_message_archive에 보관.

    복구·감사 안전망. 아카이브 실패가 삭제를 막지 않도록 best-effort로 동작한다.
    """
    try:
        msg = (await client.table("chat_messages").select("*").eq("id", message_id).execute()).data
        if not msg:
            return  # 메시지가 없으면 아카이브할 것도 없음
        m = msg[0]
        await client.table("deleted_message_archive").insert({
            "message_id": message_id,
            "room_id": m.get("room_id"),
            "deleted_by": deleted_by,
            "payload": m,
        }).execute()
        logger.info("Message archived before delete", extra={
            "message_id": message_id, "room_id": m.get("room_id"),
        })
    except Exception as e:
        logger.warning(
            "Message archive before delete failed (deleting anyway)",
            extra={"message_id": message_id, "error": f"{type(e).__name__}: {e}"},
        )


async def delete_chat_message(message_id: str, deleted_by: str | None = None) -> bool:
    """
    개별 메시지 삭제 (삭제 전 deleted_message_archive에 스냅샷 보관)

    Args:
        message_id: 메시지 ID
        deleted_by: 삭제 요청 사용자 ID (감사 로그용)

    Returns:
        True if deleted, False if not found
    """
    client = await get_supabase_client()

    # 삭제 전 스냅샷 → 아카이브 (best-effort: 실패해도 삭제는 진행)
    await _archive_message_before_delete(client, message_id, deleted_by)

    result = await client.table("chat_messages").delete().eq("id", message_id).execute()
    deleted = len(result.data) > 0
    if deleted:
        logger.info("Chat message deleted", extra={"message_id": message_id, "deleted_by": deleted_by})
    return deleted


# 마이그레이션 004 의 STORED 생성 컬럼 — 본문에서 자동 계산되므로 직접 INSERT/UPDATE 불가.
# 아카이브 스냅샷(select *)엔 포함되지만, 복구 재삽입 시엔 반드시 제외해야 Postgres가 거부하지 않는다.
_GENERATED_COLUMNS = ("code_hash", "description_hash")


def _strip_generated_columns(row: dict) -> dict:
    """DB 생성 컬럼(code_hash/description_hash)을 제거한 새 dict 반환."""
    return {k: v for k, v in row.items() if k not in _GENERATED_COLUMNS}


async def restore_room_from_archive(
    room_id: str, message_ids: list[str] | None = None,
) -> dict:
    """deleted_room_archive에서 방을 복구한다.

    - message_ids=None  → 방 + 전체 메시지 + 디스크립션 복원
    - message_ids=[...] → 방 + 지정 메시지만 복원 (부분 복구)
    이미 존재하는 행은 upsert로 안전 처리. 방이 살아있으면 메시지/디스크립션만 복원된다.

    Returns: {"room": bool, "messages": int, "descriptions": int}
    Raises: ValueError (아카이브 없음)
    """
    client = await get_supabase_client()
    rows = (
        await client.table("deleted_room_archive").select("*")
        .eq("room_id", room_id).order("deleted_at", desc=True).limit(1).execute()
    ).data
    if not rows:
        raise ValueError(f"No archive found for room {room_id}")

    payload = rows[0].get("payload") or {}
    room = payload.get("room")
    messages = payload.get("messages") or []
    descriptions = payload.get("descriptions") or []
    restored = {"room": False, "messages": 0, "descriptions": 0}

    # 1. 방 복원 (이미 있으면 스킵 — FK 부모)
    existing = (await client.table("chat_rooms").select("id").eq("id", room_id).execute()).data
    if not existing and room:
        await client.table("chat_rooms").insert(_strip_generated_columns(room)).execute()
        restored["room"] = True

    # 2. 메시지 복원 (부분 지정 가능). 생성 컬럼(code_hash) 제외하고 재삽입.
    to_restore = messages
    if message_ids is not None:
        idset = set(message_ids)
        to_restore = [m for m in messages if m.get("id") in idset]
    if to_restore:
        await client.table("chat_messages").upsert(
            [_strip_generated_columns(m) for m in to_restore]
        ).execute()
        restored["messages"] = len(to_restore)

    # 3. 디스크립션 복원 (전체 복구일 때만). 생성 컬럼(description_hash) 제외.
    if message_ids is None and descriptions:
        await client.table("descriptions").upsert(
            [_strip_generated_columns(d) for d in descriptions]
        ).execute()
        restored["descriptions"] = len(descriptions)

    logger.info("Room restored from archive", extra={"room_id": room_id, **restored})
    return restored


async def restore_message_from_archive(message_id: str) -> bool:
    """deleted_message_archive에서 개별 메시지를 복구한다.

    메시지의 방이 살아있어야 한다(FK). 없으면 ValueError — 방부터 복구 필요.
    """
    client = await get_supabase_client()
    rows = (
        await client.table("deleted_message_archive").select("*")
        .eq("message_id", message_id).order("deleted_at", desc=True).limit(1).execute()
    ).data
    if not rows:
        raise ValueError(f"No archive found for message {message_id}")

    msg = rows[0].get("payload") or {}
    room_id = msg.get("room_id")
    room = (await client.table("chat_rooms").select("id").eq("id", room_id).execute()).data
    if not room:
        raise ValueError(f"Cannot restore message: room {room_id} does not exist (restore room first)")

    await client.table("chat_messages").upsert(_strip_generated_columns(msg)).execute()
    logger.info("Message restored from archive", extra={"message_id": message_id, "room_id": room_id})
    return True


# ============================================================================
# Room Copy / Move (다른 유저에게 공유·이관)
# ============================================================================


async def copy_room_to_user(source_room_id: str, target_user_id: str) -> RoomData:
    """방+메시지+디스크립션을 새 room_id로 target_user_id에게 복제.

    - 새 room_id/message id/description id 부여, room_id 참조 갱신
    - 방 created_at=현재(대상 목록 상단), schema_key·image_urls는 원본 그대로 참조
      (스토리지 재업로드 없음 — 원본 삭제 시 이미지 깨질 수 있음 = 알려진 한계)
    - 제목(storybook_url)엔 "(복제본 YYMMDD_HHmmss)" 접미사를 붙여 원본과 구분(원제목 보존)
    - 메시지 question_created_at은 보존(순서 유지)
    - 생성 컬럼(code_hash/description_hash)은 제외 (DB가 자동 계산)

    Returns: 생성된 새 방 RoomData
    Raises: RoomNotFoundError(원본 없음), DatabaseError
    """
    client = await get_supabase_client()

    src = (await client.table("chat_rooms").select("*").eq("id", source_room_id).execute()).data
    if not src:
        raise RoomNotFoundError(f"Room not found: {source_room_id}")
    src_room: dict[str, Any] = src[0]
    messages: list[dict[str, Any]] = (
        await client.table("chat_messages").select("*").eq("room_id", source_room_id).execute()
    ).data
    descriptions: list[dict[str, Any]]
    try:
        descriptions = (await client.table("descriptions").select("*").eq("room_id", source_room_id).execute()).data
    except Exception:
        descriptions = []

    new_room_id = str(uuid.uuid4())
    # 복제본 구분: 제목(storybook_url)에 "(복제본 YYMMDD_HHmmss)" 접미사. 원제목은 보존.
    # 초(ss)까지 넣어 같은 방을 연속 복제해도 사실상 이름이 겹치지 않는다(카운터/레이스 불필요).
    src_title = src_room.get("storybook_url")
    stamp = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%y%m%d_%H%M%S")
    copied_title = f"{src_title} (복제본 {stamp})" if src_title else f"(복제본 {stamp})"
    new_room: RoomData = {
        "id": new_room_id,
        "user_id": target_user_id,
        "schema_key": src_room.get("schema_key"),
        "storybook_url": copied_title,
        "created_at": get_timestamp_ms(),
    }
    await client.table("chat_rooms").insert(new_room).execute()

    if messages:
        new_msgs = []
        for m in messages:
            mm = _strip_generated_columns(m)
            mm["id"] = str(uuid.uuid4())
            mm["room_id"] = new_room_id
            new_msgs.append(mm)
        await client.table("chat_messages").insert(new_msgs).execute()

    if descriptions:
        new_descs = []
        for d in descriptions:
            dd = _strip_generated_columns(d)
            dd["id"] = str(uuid.uuid4())
            dd["room_id"] = new_room_id
            new_descs.append(dd)
        await client.table("descriptions").insert(new_descs).execute()

    logger.info(
        "Room copied to user",
        extra={
            "source_room_id": source_room_id, "new_room_id": new_room_id,
            "target_user_id": target_user_id, "messages": len(messages), "descriptions": len(descriptions),
        },
    )
    return new_room


async def move_room_to_user(room_id: str, target_user_id: str) -> RoomData:
    """방 소유권 이전 (chat_rooms.user_id 변경). 메시지/디스크립션은 room_id로 그대로 따라감.

    Returns: 업데이트된 방 RoomData
    Raises: RoomNotFoundError(방 없음), DatabaseError
    """
    client = await get_supabase_client()
    result = await client.table("chat_rooms").update({"user_id": target_user_id}).eq("id", room_id).execute()
    if not result.data:
        raise RoomNotFoundError(f"Room not found: {room_id}")
    logger.info("Room moved to user", extra={"room_id": room_id, "target_user_id": target_user_id})
    return result.data[0]  # type: ignore[return-value]


async def list_all_users() -> list[dict]:
    """전체 auth.users 멤버 목록 (id, email, name, avatar_url). Auth admin API 페이징 수집.

    조직/멤버 테이블이 없어 auth.users 전체를 반환한다. FE에서 클라이언트 검색.
    """
    client = await get_supabase_client()

    # 운영자 표시명 오버라이드 (user_display_names). 매핑이 있으면 user_metadata.name 보다 우선.
    # OAuth 재동기화로 metadata 이름이 덮어써지는 문제를 회피한다.
    # 테이블 미생성(마이그레이션 005 미적용) 등으로 실패해도 graceful 폴백.
    overrides: dict[str, str] = {}
    try:
        rows = (await client.table("user_display_names").select("user_id, display_name").execute()).data
        overrides = {r["user_id"]: r["display_name"] for r in rows if r.get("display_name")}
    except Exception as e:
        logger.warning("user_display_names overlay skipped", extra={"error": f"{type(e).__name__}: {e}"})

    users: list[dict] = []
    page = 1
    per_page = 200
    while page <= 100:  # 안전 상한(최대 2만명)
        batch = await client.auth.admin.list_users(page=page, per_page=per_page)
        if not batch:
            break
        for u in batch:
            meta = getattr(u, "user_metadata", None) or {}
            uid = str(getattr(u, "id", "") or "")
            users.append({
                "id": uid,
                "email": getattr(u, "email", None),
                "name": overrides.get(uid) or meta.get("full_name") or meta.get("name"),
                "avatar_url": meta.get("avatar_url") or meta.get("picture"),
            })
        if len(batch) < per_page:
            break
        page += 1
    logger.info("Listed auth users", extra={"count": len(users), "overrides": len(overrides)})
    return users


# ============================================================================
# Description CRUD
# ============================================================================


@handle_db_error("디스크립션 생성 실패")
async def create_description(
    room_id: str,
    content: str,
    reason: str,
) -> dict:
    """
    새 디스크립션 버전 생성

    Args:
        room_id: 채팅방 ID
        content: AI 생성 디스크립션 텍스트
        reason: 생성 사유 (initial / regenerated_with_edits / regenerated)

    Returns:
        생성된 디스크립션 레코드
    """
    client = await get_supabase_client()

    # 현재 최신 버전 조회
    latest = (
        await client.table("descriptions")
        .select("version")
        .eq("room_id", room_id)
        .order("version", desc=True)
        .limit(1)
        .execute()
    )
    next_version = (latest.data[0]["version"] + 1) if latest.data else 1

    description_id = str(uuid.uuid4())
    now = get_timestamp_ms()

    record = {
        "id": description_id,
        "room_id": room_id,
        "content": content,
        "version": next_version,
        "reason": reason,
        "edited_content": None,
        "created_at": now,
    }

    await client.table("descriptions").insert(record).execute()
    logger.info(
        "Description created",
        extra={"id": description_id, "room_id": room_id, "version": next_version},
    )
    return record


@handle_db_error("최신 디스크립션 조회 실패")
async def get_latest_description(room_id: str) -> dict | None:
    """
    채팅방의 최신 디스크립션 조회

    Args:
        room_id: 채팅방 ID

    Returns:
        최신 디스크립션 레코드 또는 None
    """
    client = await get_supabase_client()
    result = (
        await client.table("descriptions")
        .select("*")
        .eq("room_id", room_id)
        .order("version", desc=True)
        .limit(1)
        .execute()
    )
    return result.data[0] if result.data else None


@handle_db_error("최신 디스크립션 해시 조회 실패")
async def get_latest_description_hash(room_id: str) -> dict | None:
    """
    채팅방 최신 디스크립션의 해시만 경량 조회 (변경 탐지 폴링용).

    content·edited_content 본문은 읽지 않는다.

    Args:
        room_id: 채팅방 ID

    Returns:
        {"description_hash": str | None, "version": int, "created_at": int} 또는 None
    """
    client = await get_supabase_client()
    result = (
        await client.table("descriptions")
        .select("description_hash, version, created_at")
        .eq("room_id", room_id)
        .order("version", desc=True)
        .limit(1)
        .execute()
    )
    return result.data[0] if result.data else None


@handle_db_error("디스크립션 버전 목록 조회 실패")
async def get_description_versions(room_id: str) -> list[dict]:
    """
    채팅방의 모든 디스크립션 버전 목록 (요약)

    Args:
        room_id: 채팅방 ID

    Returns:
        버전 목록 (id, version, reason, created_at)
    """
    client = await get_supabase_client()
    result = (
        await client.table("descriptions")
        .select("id, version, reason, created_at, description_hash")
        .eq("room_id", room_id)
        .order("version", desc=True)
        .execute()
    )
    return result.data


@handle_db_error("디스크립션 버전 조회 실패")
async def get_description_by_id(description_id: str) -> dict | None:
    """
    특정 디스크립션 버전 조회

    Args:
        description_id: 디스크립션 ID

    Returns:
        디스크립션 레코드 또는 None
    """
    client = await get_supabase_client()
    result = (
        await client.table("descriptions")
        .select("*")
        .eq("id", description_id)
        .limit(1)
        .execute()
    )
    return result.data[0] if result.data else None


@handle_db_error("편집 내용 저장 실패")
async def update_edited_content(room_id: str, edited_content: str) -> dict | None:
    """
    최신 버전의 edited_content 업데이트 (사용자 편집 이력 저장)

    Args:
        room_id: 채팅방 ID
        edited_content: 사용자가 편집한 디스크립션 텍스트

    Returns:
        업데이트된 디스크립션 레코드 또는 None
    """
    client = await get_supabase_client()

    # 최신 버전 조회
    latest = (
        await client.table("descriptions")
        .select("id, version")
        .eq("room_id", room_id)
        .order("version", desc=True)
        .limit(1)
        .execute()
    )
    if not latest.data:
        return None

    description_id = latest.data[0]["id"]
    result = (
        await client.table("descriptions")
        .update({"edited_content": edited_content})
        .eq("id", description_id)
        .execute()
    )
    logger.info(
        "Description edited_content updated",
        extra={"id": description_id, "room_id": room_id},
    )
    return result.data[0] if result.data else None


