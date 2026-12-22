"""외부 파트너용 read-only API (sub-app)

런타임 허브에서 생성된 디자인 코드·디스크립션과 그 생성 과정의 대화 내역을
외부 시스템(보험사 백오피스 등)이 crid(=room_id)로 조회할 수 있도록 노출합니다.

## 마운트 구조
- 본 모듈은 별도 FastAPI sub-app(`external_app`)으로 노출됩니다.
- main.py에서 `app.mount("/external", external_app)`으로 마운트됩니다.
- 결과:
  - 외부 파트너용 스웨거: `https://{host}/external/docs`
  - 외부 파트너용 OpenAPI JSON: `https://{host}/external/openapi.json`
  - 실제 호출 URL: `/external/code/{crid}`, `/external/description/{crid}`,
    `/external/messages/{crid}`
- 메인 `/docs`에는 내부 API만 노출되므로 외부 파트너에게 내부 스펙이 새지 않습니다.

## 인증
- 헤더 `X-API-Key` 필수 (내부 BFF와 헤더 이름 통일)
- 키 값(secret)은 외부 전용으로 분리 발급. 환경변수 `X_EXTERNAL_KEY` 로 관리.
- 내부용 X-API-Key 값으로 본 라우터 호출 불가 (반대도 동일).

## 사용 시나리오
- 외부 시스템이 런타임 허브 URL의 `crid` 파라미터를 추출하여 본 API 호출
- 최신 산출물만 필요하면 `/code/{crid}`, `/description/{crid}`
- 어떤 요청으로 이 화면이 만들어졌는지 이력이 필요하면 `/messages/{crid}`
  (코드 본문은 기본 제외 — 응답 크기 때문. `has_code`/`code_hash` 로 판별)
- 로컬 환경 또는 사내망 사용 가정 (방화벽 이슈 없음)
"""
import logging
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Path, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse

from app.core.auth import verify_external_api_key
from app.core.hashing import content_hash
from app.schemas.external import (
    ExternalCodeHashResponse,
    ExternalCodeResponse,
    ExternalDescriptionHashResponse,
    ExternalDescriptionResponse,
    ExternalErrorResponse,
    ExternalMessageItem,
    ExternalMessagesResponse,
)
from app.services.supabase_db import (
    DatabaseError,
    get_chat_room,
    get_latest_code_hash,
    get_latest_code_message,
    get_latest_description,
    get_latest_description_hash,
    get_messages_paginated,
)

logger = logging.getLogger(__name__)

# DB 장애 응답 — 호출자가 재시도 여부를 판단할 수 있도록 500 과 구분한다.
_DB_UNAVAILABLE_DETAIL = "Database temporarily unavailable. Please retry shortly."
_DB_UNAVAILABLE_RETRY_AFTER_SECONDS = 10

# 라우터 레벨 공통 응답 (모든 엔드포인트에 자동 적용)
_COMMON_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {
        "model": ExternalErrorResponse,
        "description": "X-API-Key 헤더 누락",
        "content": {
            "application/json": {
                "example": {"detail": "Missing API key. Provide X-API-Key header."}
            }
        },
    },
    403: {
        "model": ExternalErrorResponse,
        "description": "X-API-Key 값 불일치",
        "content": {
            "application/json": {"example": {"detail": "Invalid API key"}}
        },
    },
    404: {
        "model": ExternalErrorResponse,
        "description": "채팅방에 해당 데이터가 아직 생성되지 않음",
        "content": {
            "application/json": {
                "example": {
                    "detail": "No code found for crid: 5169a302-629f-4759-8568-c0a7849f4439"
                }
            }
        },
    },
    422: {
        "model": ExternalErrorResponse,
        "description": "crid 형식이 UUID 가 아님",
        "content": {
            "application/json": {
                "example": {
                    "detail": "Invalid crid format. Expected UUID, got 'abc-not-uuid'."
                }
            }
        },
    },
    500: {
        "model": ExternalErrorResponse,
        "description": "서버 내부 오류",
        "content": {
            "application/json": {"example": {"detail": "Internal server error"}}
        },
    },
    503: {
        "model": ExternalErrorResponse,
        "description": "DB 일시 장애 (응답 지연·연결 실패). `Retry-After` 초 뒤 재시도",
        "content": {
            "application/json": {"example": {"detail": _DB_UNAVAILABLE_DETAIL}}
        },
    },
}

router = APIRouter(
    # prefix는 main.py에서 app.mount("/external", external_app)로 부여 — 중복 방지 위해 여기서는 비움
    tags=["external"],
    dependencies=[Depends(verify_external_api_key)],
    responses=_COMMON_ERROR_RESPONSES,
)


@router.get(
    "/code/{crid}",
    response_model=ExternalCodeResponse,
    summary="디자인모드 최종 코드 조회",
    description=(
        "지정한 채팅방(`crid`)에서 가장 최근에 생성된 디자인모드 최종 코드를 반환합니다.\n\n"
        "**응답 필드**\n"
        "- `code` — 생성된 TSX 파일 본문 (그대로 사용 가능한 React 컴포넌트, UTF-8)\n"
        "- `path` — 코드 파일 경로 (AI 추정값, 참고용)\n"
        "- `generated_at` — 코드 생성 시각 (Unix epoch milliseconds)\n\n"
        "**에러**\n"
        "- `404` — 해당 crid 의 채팅방에 아직 생성된 코드가 없음\n"
        "- `422` — `crid` 가 UUID 형식이 아님\n"
        "- `401`/`403` — 인증 실패 (`X-API-Key` 헤더 누락/불일치)\n"
        "- `500` — 서버 내부 오류\n"
        "- `503` — DB 일시 장애. `Retry-After` 초 뒤 재시도"
    ),
    response_description="채팅방의 최신 생성 코드와 메타데이터",
)
async def get_external_code(
    crid: UUID = Path(
        ...,
        description=(
            "채팅방 ID. UUID v4 형식. "
            "런타임 허브 URL 의 `?crid=...` 파라미터와 동일한 값."
        ),
        examples=["5169a302-629f-4759-8568-c0a7849f4439"],
    ),
) -> ExternalCodeResponse:
    crid_str = str(crid)
    message = await get_latest_code_message(crid_str)
    if message is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No code found for crid: {crid_str}",
        )

    return ExternalCodeResponse(
        crid=crid_str,
        code=message.get("content", ""),
        code_hash=message.get("code_hash"),  # DB 저장 컬럼 (없으면 모델 validator가 code로 계산)
        path=message.get("path", ""),
        generated_at=message.get("answer_created_at", 0),
    )


@router.get(
    "/code/hash/{crid}",
    response_model=ExternalCodeHashResponse,
    summary="코드 해시만 조회 (경량)",
    description=(
        "지정한 채팅방(`crid`)의 최신 코드에 대한 **해시만** 반환합니다. 전체 코드 본문은 "
        "포함하지 않으므로 변경 탐지 폴링에 토큰/대역폭 효율적입니다.\n\n"
        "**사용법**\n"
        "- 주기적으로 본 EP를 호출해 `code_hash` 를 직전 값과 비교\n"
        "- 값이 다르면 코드가 변경된 것 → 그때만 `/code/{crid}` 로 전체 코드 수신\n\n"
        "**응답 필드**\n"
        "- `code_hash` — 최신 코드 본문의 SHA-256 해시(hex, 64자). `/code/{crid}` 의 `code_hash` 와 동일\n"
        "- `generated_at` — 코드 생성 시각 (Unix epoch milliseconds)\n\n"
        "**에러** — `/code/{crid}` 와 동일 (404/422/401/403/500/503)"
    ),
    response_description="채팅방 최신 코드의 해시와 생성 시각",
)
async def get_external_code_hash(
    crid: UUID = Path(
        ...,
        description=(
            "채팅방 ID. UUID v4 형식. "
            "런타임 허브 URL 의 `?crid=...` 파라미터와 동일한 값."
        ),
        examples=["5169a302-629f-4759-8568-c0a7849f4439"],
    ),
) -> ExternalCodeHashResponse:
    crid_str = str(crid)
    # 폴링 경로라 본문(content)을 읽지 않고 저장 컬럼만 조회한다.
    message = await get_latest_code_hash(crid_str)
    if message is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No code found for crid: {crid_str}",
        )

    code_hash = message.get("code_hash")
    generated_at = message.get("answer_created_at", 0)
    if not code_hash:
        # 저장 컬럼이 비어 있을 때만(마이그레이션 적용 전) 본문을 읽어 즉석 계산
        full = await get_latest_code_message(crid_str)
        if full is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No code found for crid: {crid_str}",
            )
        code_hash = content_hash(full.get("content", ""))
        generated_at = full.get("answer_created_at", 0)
    return ExternalCodeHashResponse(
        crid=crid_str,
        code_hash=code_hash,
        generated_at=generated_at,
    )


@router.get(
    "/description/{crid}",
    response_model=ExternalDescriptionResponse,
    summary="디스크립션 값 조회",
    description=(
        "지정한 채팅방(`crid`)의 최신 디스크립션을 반환합니다.\n\n"
        "**응답 필드**\n"
        "- `content` — 디스크립션 본문(Markdown). 편집본 있으면 그것, 없으면 AI 원본.\n"
        "- `version` — 디스크립션 버전 (1부터 시작, 새 추출 시마다 +1)\n"
        "- `is_edited` — 사용자 편집본 여부\n"
        "- `updated_at` — 해당 버전 생성 시각 (Unix epoch milliseconds)\n\n"
        "**에러**\n"
        "- `404` — 해당 crid 의 채팅방에 아직 추출된 디스크립션이 없음\n"
        "- `422` — `crid` 가 UUID 형식이 아님\n"
        "- `401`/`403` — 인증 실패 (`X-API-Key` 헤더 누락/불일치)\n"
        "- `500` — 서버 내부 오류\n"
        "- `503` — DB 일시 장애. `Retry-After` 초 뒤 재시도"
    ),
    response_description="채팅방의 최신 디스크립션과 버전 정보",
)
async def get_external_description(
    crid: UUID = Path(
        ...,
        description=(
            "채팅방 ID. UUID v4 형식. "
            "런타임 허브 URL 의 `?crid=...` 파라미터와 동일한 값."
        ),
        examples=["5169a302-629f-4759-8568-c0a7849f4439"],
    ),
) -> ExternalDescriptionResponse:
    crid_str = str(crid)
    record = await get_latest_description(crid_str)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No description found for crid: {crid_str}",
        )

    edited = record.get("edited_content")
    is_edited = bool(edited)
    content = edited if is_edited else record.get("content", "")

    return ExternalDescriptionResponse(
        crid=crid_str,
        content=content,
        description_hash=record.get("description_hash"),  # DB 저장 컬럼 (없으면 validator가 content로 계산)
        version=record.get("version", 0),
        is_edited=is_edited,
        updated_at=record.get("created_at", 0),
    )


@router.get(
    "/description/hash/{crid}",
    response_model=ExternalDescriptionHashResponse,
    summary="디스크립션 해시만 조회 (경량)",
    description=(
        "지정한 채팅방(`crid`)의 최신 디스크립션에 대한 **해시만** 반환합니다. 전체 본문(Markdown)은 "
        "포함하지 않으므로 변경 탐지 폴링에 토큰/대역폭 효율적입니다.\n\n"
        "**사용법**\n"
        "- 주기적으로 본 EP를 호출해 `description_hash` 를 직전 값과 비교\n"
        "- 값이 다르면 디스크립션이 변경된 것 → 그때만 `/description/{crid}` 로 전체 본문 수신\n\n"
        "**응답 필드**\n"
        "- `description_hash` — 최신 디스크립션(편집본 우선) 본문의 SHA-256 해시(hex, 64자)\n"
        "- `description_hash_short` — git 약식(앞 7자, 표시용)\n"
        "- `version` / `updated_at` — 버전·생성 시각\n\n"
        "**에러** — `/description/{crid}` 와 동일 (404/422/401/403/500/503)"
    ),
    response_description="채팅방 최신 디스크립션의 해시와 버전/시각",
)
async def get_external_description_hash(
    crid: UUID = Path(
        ...,
        description=(
            "채팅방 ID. UUID v4 형식. "
            "런타임 허브 URL 의 `?crid=...` 파라미터와 동일한 값."
        ),
        examples=["5169a302-629f-4759-8568-c0a7849f4439"],
    ),
) -> ExternalDescriptionHashResponse:
    crid_str = str(crid)
    # 폴링 경로라 본문(content·edited_content)을 읽지 않고 저장 컬럼만 조회한다.
    record = await get_latest_description_hash(crid_str)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No description found for crid: {crid_str}",
        )

    description_hash = record.get("description_hash")
    if not description_hash:
        # 저장 컬럼이 비어 있을 때만(마이그레이션 적용 전) 본문을 읽어 즉석 계산
        full = await get_latest_description(crid_str)
        if full is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No description found for crid: {crid_str}",
            )
        record = full
        edited = full.get("edited_content")
        description_hash = content_hash(edited if edited else full.get("content", ""))
    return ExternalDescriptionHashResponse(
        crid=crid_str,
        description_hash=description_hash,
        version=record.get("version", 0),
        updated_at=record.get("created_at", 0),
    )


# ============================================================================
# Sub-app — 외부 파트너 전용 스웨거 격리
# ============================================================================
# 메인 ai-service `/docs` 에는 내부 API(rooms·chat·description·components)만 노출되도록
# 외부 라우터는 별도 sub-app 으로 분리합니다.
# main.py 에서 `app.mount("/external", external_app)` 로 마운트합니다.

@router.get(
    "/messages/{crid}",
    response_model=ExternalMessagesResponse,
    summary="대화 내역 조회",
    description=(
        "지정한 채팅방(`crid`)의 대화 내역(요청/응답)을 오래된 순으로 반환합니다.\n\n"
        "**코드 본문은 기본 제외됩니다.** 메시지당 18~24KB 라 전체를 실으면 한 페이지가 "
        "수백 KB 가 됩니다. 코드 유무는 `has_code`, 변경 탐지는 `code_hash` 로 하고, "
        "본문이 필요하면 `/code/{crid}`(최신 코드) 또는 `include_code=true` 를 쓰세요.\n\n"
        "**페이지네이션** — `has_more` 가 true 면 `next_cursor` 값을 `cursor` 파라미터로 "
        "넘겨 다음 페이지를 받습니다. 메시지가 0건인 방은 빈 배열과 `total_count: 0` 으로 "
        "응답합니다(404 아님).\n\n"
        "**에러**\n"
        "- `404` — 해당 crid 의 채팅방이 존재하지 않음\n"
        "- `422` — `crid` 가 UUID 형식이 아님\n"
        "- `401`/`403` — 인증 실패 (`X-API-Key` 헤더 누락/불일치)\n"
        "- `500` — 서버 내부 오류\n"
        "- `503` — DB 일시 장애. `Retry-After` 초 뒤 재시도"
    ),
    response_description="대화 내역과 페이지네이션 정보",
)
async def get_external_messages(
    crid: UUID = Path(
        ...,
        description=(
            "채팅방 ID. UUID v4 형식. 런타임 허브 URL 의 `?crid=...` 파라미터와 동일한 값."
        ),
        examples=["5169a302-629f-4759-8568-c0a7849f4439"],
    ),
    limit: int = Query(50, ge=1, le=100, description="페이지당 메시지 수 (1~100)"),
    cursor: int | None = Query(
        None, description="페이지네이션 커서. 직전 응답의 `next_cursor` 값을 그대로 넘긴다."
    ),
    order: Literal["asc", "desc"] = Query(
        "asc",
        description="정렬 순서. `asc`(기본, 오래된 순 — 대화를 처음부터 읽는 용도) | `desc`(최신순)",
    ),
    include_code: bool = Query(
        False,
        description=(
            "각 메시지의 TSX 코드 본문 포함 여부. 기본 false — 응답 크기가 수 MB 로 "
            "커지는 것을 막기 위함. false 여도 `code_hash` 는 제공된다."
        ),
    ),
) -> ExternalMessagesResponse:
    crid_str = str(crid)
    # 오타 crid 를 빈 대화로 오인하지 않도록 방 존재를 먼저 확인한다.
    if await get_chat_room(crid_str) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Room not found for crid: {crid_str}",
        )

    # include_code=false(기본)면 코드 본문 컬럼을 DB 에서 아예 읽지 않는다.
    page = await get_messages_paginated(
        crid_str, limit=limit, cursor=cursor, order=order, include_content=include_code
    )
    items = []
    for m in page.get("messages") or []:
        content = m.get("content") or ""
        # code_hash 는 코드가 없으면 NULL 인 저장 컬럼이라 본문 없이도 코드 유무를 알 수 있다.
        has_code = bool(content) or bool(m.get("code_hash"))
        items.append(
            ExternalMessageItem(
                id=str(m.get("id", "")),
                question=m.get("question") or "",
                answer=(m.get("text") or None),
                status=m.get("status") or "",
                question_created_at=m.get("question_created_at"),
                answer_created_at=m.get("answer_created_at"),
                has_code=has_code,
                # 저장 컬럼이 비어 있으면 모델 validator 가 code 로 계산한다.
                code_hash=m.get("code_hash") or (content_hash(content) if content else None),
                code_path=m.get("path") or None,
                image_count=len(m.get("image_urls") or []),
                code=content or None if include_code else None,
            )
        )

    logger.info(
        "External messages fetched",
        extra={
            "crid": crid_str,
            "returned": len(items),
            "total": page.get("total_count", 0),
            "include_code": include_code,
        },
    )

    response = ExternalMessagesResponse(
        crid=crid_str,
        messages=items,
        next_cursor=page.get("next_cursor"),
        has_more=bool(page.get("has_more")),
        total_count=page.get("total_count", 0),
    )
    if include_code:
        return response
    # 기본 요청에서는 code 필드를 응답에서 아예 제외한다(null 로 실어 보내지 않음).
    return JSONResponse(  # type: ignore[return-value]
        content=response.model_dump(mode="json", exclude={"messages": {"__all__": {"code"}}})
    )


external_app = FastAPI(
    title="DS-Bridge External API",
    description=(
        "외부 파트너용 read-only API.\n\n"
        "런타임 허브(`ds-bridge-ui-web`)에서 AI 채팅으로 생성된 디자인 코드와 "
        "디스크립션, 그리고 그 생성 과정의 대화 내역을 `crid`(=room_id)로 조회합니다.\n\n"
        "## 사용 흐름\n"
        "1. 런타임 허브에서 채팅을 통해 코드/디스크립션 생성\n"
        "2. 런타임 허브 URL의 `?crid=<UUID>` 파라미터에서 crid 추출\n"
        "3. 본 API 호출\n"
        "   - 최신 코드: `/code/{crid}` · 최신 디스크립션: `/description/{crid}`\n"
        "   - 변경 탐지(경량 폴링): `/code/hash/{crid}` · `/description/hash/{crid}`\n"
        "   - 대화 내역: `/messages/{crid}` (커서 페이지네이션, 코드 본문 기본 제외)\n\n"
        "## 인증\n"
        "모든 엔드포인트는 `X-API-Key` 헤더가 필요합니다. 외부 파트너용 키 값은 "
        "내부 BFF 키 값과 별도로 발급되며 운영 담당자로부터 안전 채널로 전달받습니다.\n\n"
        "## 응답 / 에러 규약\n"
        "- `200` — 성공. JSON 페이로드 (각 엔드포인트별 스키마 참조)\n"
        "- `401` — `X-API-Key` 헤더 미전송\n"
        "- `403` — `X-API-Key` 값 불일치\n"
        "- `404` — 채팅방에 해당 데이터가 아직 생성되지 않음 "
        "(`/messages` 는 채팅방 자체가 없을 때만 404, 대화가 0건이면 빈 배열)\n"
        "- `422` — `crid` 가 UUID 형식이 아님\n"
        "- `500` — 서버 내부 오류\n"
        "- `503` — DB 일시 장애 (응답 지연·연결 실패). `Retry-After` 헤더의 초만큼 기다렸다 재시도\n\n"
        "모든 에러 응답은 `{\"detail\": \"<message>\"}` 형식으로 통일됩니다."
    ),
    version="0.1.0",
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
)
external_app.include_router(router)


# ============================================================================
# 글로벌 Exception Handler — 모든 에러 응답을 {"detail": ...} 로 통일
# ============================================================================


@external_app.exception_handler(RequestValidationError)
async def _external_validation_exception_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Pydantic / path param 검증 실패 응답을 호출자 친화적으로 가공.

    기본 FastAPI 동작은 422 + `{"detail": [{...}]}` 배열인데, 외부 파트너 입장에서는
    문자열 한 줄이 더 친절. 첫 에러의 loc/msg 를 조합해서 평탄 detail 로 변환.
    """
    errors = exc.errors()
    if errors:
        first = errors[0]
        loc = ".".join(str(p) for p in first.get("loc", ()) if p not in {"path", "body"})
        msg = first.get("msg", "Invalid request")
        detail = f"{loc}: {msg}" if loc else msg
    else:
        detail = "Invalid request"
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={"detail": detail},
    )


@external_app.exception_handler(DatabaseError)
async def _external_database_exception_handler(
    request: Request, exc: DatabaseError
) -> JSONResponse:
    """DB 장애(타임아웃·연결 실패 등)는 503 + Retry-After 로 응답.

    외부 파트너는 대부분 주기 폴링이라, 일시 장애임을 알려야 즉시 재호출 대신 간격을 두고
    재시도할 수 있다. 원인은 서버 로그로만 남긴다.
    """
    logger.warning(
        "External API database unavailable",
        extra={"path": request.url.path, "method": request.method, "error": str(exc)},
    )
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": _DB_UNAVAILABLE_DETAIL},
        headers={"Retry-After": str(_DB_UNAVAILABLE_RETRY_AFTER_SECONDS)},
    )


@external_app.exception_handler(Exception)
async def _external_unhandled_exception_handler(
    request: Request, _exc: Exception
) -> JSONResponse:
    """예상 못한 예외에 대해 500 + 일관된 detail 형태로 응답.

    HTTPException 은 FastAPI 가 먼저 처리하므로 여기 안 옴. DB 장애(DatabaseError)는
    위 503 핸들러가 받는다. 네트워크 오류 / 예측 못한 버그가 주 케이스. 호출자에게 내부 stacktrace
    는 노출하지 않고 서버 로그로만 남김.
    """
    logger.exception(
        "External API unhandled error",
        extra={"path": request.url.path, "method": request.method},
    )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "Internal server error"},
    )


def _external_openapi() -> dict:
    """External sub-app 전용 OpenAPI 스펙. X-API-Key 를 security scheme 으로 노출."""
    if external_app.openapi_schema:
        return external_app.openapi_schema

    schema = get_openapi(
        title=external_app.title,
        version=external_app.version,
        description=external_app.description,
        routes=external_app.routes,
    )

    # 마운트 prefix(/external) 를 servers 로 명시 — Swagger UI 의 Try it out 이
    # 자기 자신을 root 로 인식해 /code/{crid} 로 호출하던 404 문제 해결.
    # `/` 로 시작하면 페이지 origin 기준 상대 경로로 합성됨.
    schema["servers"] = [{"url": "/external", "description": "External API base path"}]

    schema.setdefault("components", {})["securitySchemes"] = {
        "X-API-Key": {
            "type": "apiKey",
            "in": "header",
            "name": "X-API-Key",
            "description": "API 키 인증. 운영 담당자에게 발급 요청 후 안전한 채널로 전달받으세요.",
        }
    }

    for _path, methods in schema.get("paths", {}).items():
        for method in methods.values():
            if isinstance(method, dict):
                method["security"] = [{"X-API-Key": []}]

    external_app.openapi_schema = schema
    return external_app.openapi_schema


external_app.openapi = _external_openapi  # type: ignore[method-assign]
