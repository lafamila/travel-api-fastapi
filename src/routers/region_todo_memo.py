from __future__ import annotations

import asyncio
from collections.abc import Iterator
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse

from ..config import TRAVEL_TODO_MEMO_TRUSTED_ORIGINS
from ..schemas import (
    RegionTodoMemoBindingRequest,
    RegionTodoMemoBindingResponse,
    RegionTodoMemoResponse,
    RegionTodoMemoUpdateRequest,
)
from ..services import region_todo_memo
from ..services.session_auth import TravelSession, get_session_service


router = APIRouter(prefix="/api/regions", tags=["region-todo-memo"])
PRIVATE_RESPONSE_HEADERS = {
    "Cache-Control": "private, no-store",
    "Pragma": "no-cache",
    "X-Content-Type-Options": "nosniff",
}


@router.get(
    "/{region_key}/todo-memo/binding",
    response_model=RegionTodoMemoBindingResponse,
)
async def get_region_todo_memo_binding(request: Request, region_key: str):
    session = await _require_session(request)
    try:
        binding = await asyncio.to_thread(
            region_todo_memo.get_binding,
            session.user["account_id"],
            region_key,
        )
    except Exception as exc:
        _raise_safe_error(exc)
    return {
        "connected": binding is not None,
        "linkId": binding.link_id if binding else None,
    }


@router.post(
    "/{region_key}/todo-memo/binding",
    response_model=RegionTodoMemoBindingResponse,
)
async def post_region_todo_memo_binding(
    request: Request,
    region_key: str,
    body: RegionTodoMemoBindingRequest,
):
    require_memo_mutation_request(request)
    session = await _require_session(request)
    try:
        binding = await asyncio.to_thread(
            region_todo_memo.create_binding,
            session.user["account_id"],
            region_key,
            session.access_token,
            body.key,
        )
    except Exception as exc:
        _raise_safe_error(exc)
    return {"connected": True, "linkId": binding.link_id}


@router.delete(
    "/{region_key}/todo-memo/binding",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_region_todo_memo_binding(
    request: Request,
    region_key: str,
    link_id: str = Query(alias="linkId", min_length=1, max_length=50),
):
    require_memo_mutation_request(request)
    session = await _require_session(request)
    try:
        await asyncio.to_thread(
            region_todo_memo.delete_binding,
            session.user["account_id"],
            region_key,
            link_id,
        )
    except Exception as exc:
        _raise_safe_error(exc)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{region_key}/todo-memo",
    response_model=RegionTodoMemoResponse,
)
async def get_region_todo_memo(
    request: Request,
    region_key: str,
    link_id: str = Query(alias="linkId", min_length=1, max_length=50),
):
    session = await _require_session(request)
    try:
        return await asyncio.to_thread(
            region_todo_memo.load_memo,
            session.user["account_id"],
            region_key,
            link_id,
            session.access_token,
        )
    except Exception as exc:
        _raise_safe_error(exc)


@router.put(
    "/{region_key}/todo-memo",
    response_model=RegionTodoMemoResponse,
)
async def put_region_todo_memo(
    request: Request,
    region_key: str,
    body: RegionTodoMemoUpdateRequest,
    link_id: str = Query(alias="linkId", min_length=1, max_length=50),
):
    require_memo_mutation_request(request)
    session = await _require_session(request)
    try:
        return await asyncio.to_thread(
            region_todo_memo.save_memo,
            session.user["account_id"],
            region_key,
            link_id,
            session.access_token,
            body.content,
            body.baseRevision,
        )
    except Exception as exc:
        _raise_safe_error(exc)


@router.get("/{region_key}/todo-memo/images/{attachment_id}")
async def get_region_todo_memo_image(
    request: Request,
    region_key: str,
    attachment_id: UUID,
    link_id: str = Query(alias="linkId", min_length=1, max_length=50),
):
    session = await _require_session(request)
    try:
        upstream, content_type = await asyncio.to_thread(
            region_todo_memo.open_memo_image,
            session.user["account_id"],
            region_key,
            link_id,
            session.access_token,
            attachment_id,
        )
    except Exception as exc:
        _raise_safe_error(exc)
    return StreamingResponse(
        _stream_and_close(upstream),
        media_type=content_type,
        headers=PRIVATE_RESPONSE_HEADERS,
    )


def is_region_todo_memo_path(path: str) -> bool:
    return path.startswith("/api/regions/") and "/todo-memo" in path


def require_memo_mutation_request(request: Request) -> None:
    if request.headers.get("x-travel-memo") != "1":
        raise HTTPException(
            status_code=403,
            detail={"code": "invalid_travel_memo_request"},
        )
    origin = _normalize_origin(request.headers.get("origin"))
    trusted = {
        normalized
        for value in TRAVEL_TODO_MEMO_TRUSTED_ORIGINS
        if (normalized := _normalize_origin(value)) is not None
    }
    if origin is None or origin not in trusted:
        raise HTTPException(
            status_code=403,
            detail={"code": "invalid_travel_memo_origin"},
        )


async def _require_session(request: Request) -> TravelSession:
    session = await get_session_service().require_valid_session(request)
    if session.user.get("permission") not in {"user", "admin", "superadmin"}:
        raise HTTPException(
            status_code=403,
            detail={"code": "travel_access_required"},
        )
    return session


def _normalize_origin(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        return None
    default_port = (parsed.scheme == "http" and port == 80) or (
        parsed.scheme == "https" and port == 443
    )
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    port_suffix = "" if port is None or default_port else f":{port}"
    return f"{parsed.scheme}://{host}{port_suffix}"


def _stream_and_close(upstream) -> Iterator[bytes]:
    try:
        while chunk := upstream.read(64 * 1024):
            yield chunk
    finally:
        upstream.close()


def _raise_safe_error(exc: Exception) -> None:
    if isinstance(exc, ValueError):
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_region_key"},
        ) from None
    if isinstance(exc, LookupError):
        raise HTTPException(
            status_code=404,
            detail={"code": "todo_memo_binding_not_found"},
        ) from None
    if isinstance(exc, region_todo_memo.TodoMemoBindingConflict):
        raise HTTPException(
            status_code=409,
            detail={"code": "todo_memo_binding_conflict"},
        ) from None
    if isinstance(exc, region_todo_memo.TodoMemoBindingChanged):
        raise HTTPException(
            status_code=409,
            detail={"code": "todo_memo_binding_changed"},
        ) from None
    if isinstance(
        exc,
        (
            region_todo_memo.TodoMemoConfigurationError,
            region_todo_memo.TodoMemoCredentialError,
        ),
    ):
        raise HTTPException(
            status_code=503,
            detail={"code": "todo_memo_not_configured"},
        ) from None
    if isinstance(exc, region_todo_memo.TodoMemoProtocolError):
        raise HTTPException(
            status_code=502,
            detail={"code": "todo_memo_invalid_response"},
        ) from None
    if isinstance(exc, region_todo_memo.TodoMemoUpstreamError):
        raise HTTPException(
            status_code=exc.status,
            detail={"code": "todo_memo_request_failed"},
        ) from None
    raise exc
