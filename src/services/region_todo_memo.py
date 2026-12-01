from __future__ import annotations

import json
import re
from dataclasses import dataclass
from urllib import error, request
from urllib.parse import urlsplit
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken
from pymysql.err import IntegrityError

from ..config import (
    TRAVEL_TODO_MEMO_ENCRYPTION_KEY,
    TRAVEL_TODO_MEMO_ORIGIN,
    TRAVEL_TODO_MEMO_TIMEOUT_SECONDS,
)
from ..connectors import get_db_connection


TODO_RESOURCE_ID_MAX_LENGTH = 255
REGION_RESOURCE_PREFIX = "region:"
REGION_KEY_MAX_LENGTH = TODO_RESOURCE_ID_MAX_LENGTH - len(REGION_RESOURCE_PREFIX)
REGION_CODE_MAX_LENGTH = REGION_KEY_MAX_LENGTH - len("JPN:ADM2:")
REGION_KEY_PATTERN = re.compile(
    rf"^[A-Z]{{3}}:ADM[0-2]:[A-Za-z0-9._-]{{1,{REGION_CODE_MAX_LENGTH}}}$"
)
REVISION_PATTERN = re.compile(r"^[0-9a-f]{64}$")
SAFE_IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}


class RegionTodoMemoError(Exception):
    pass


class TodoMemoConfigurationError(RegionTodoMemoError):
    pass


class TodoMemoProtocolError(RegionTodoMemoError):
    pass


class TodoMemoCredentialError(RegionTodoMemoError):
    pass


class TodoMemoBindingConflict(RegionTodoMemoError):
    pass


class TodoMemoBindingChanged(RegionTodoMemoError):
    pass


class TodoMemoUpstreamError(RegionTodoMemoError):
    def __init__(self, status: int):
        super().__init__(f"Todo memo request failed with status {status}")
        self.status = status


@dataclass(frozen=True)
class RegionTodoMemoBinding:
    account_id: str
    region_key: str
    link_id: str
    encrypted_connection_credential: bytes


class _NoRedirectHandler(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TodoMemoCredentialCipher:
    def __init__(self, key: str):
        if not key:
            raise TodoMemoConfigurationError(
                "Todo memo credential encryption is not configured"
            )
        try:
            self._fernet = Fernet(key.encode("ascii"))
        except (UnicodeEncodeError, ValueError) as exc:
            raise TodoMemoConfigurationError(
                "Todo memo credential encryption is misconfigured"
            ) from exc

    def seal(self, credential: str) -> bytes:
        if not isinstance(credential, str) or not credential:
            raise TodoMemoProtocolError("Todo returned an invalid connection credential")
        return self._fernet.encrypt(credential.encode("utf-8"))

    def open(self, encrypted: bytes) -> str:
        try:
            return self._fernet.decrypt(bytes(encrypted)).decode("utf-8")
        except (InvalidToken, UnicodeDecodeError, TypeError, ValueError) as exc:
            raise TodoMemoCredentialError(
                "Stored Todo memo credential cannot be decrypted"
            ) from exc


class TodoMemoClient:
    def __init__(self, origin: str, timeout_seconds: float = 10.0):
        try:
            parsed = urlsplit(origin)
            port = parsed.port
        except ValueError as exc:
            raise TodoMemoConfigurationError(
                "Configure a fixed HTTPS Todo origin or loopback HTTP for development"
            ) from exc
        is_loopback_http = parsed.scheme == "http" and parsed.hostname in {
            "localhost",
            "127.0.0.1",
            "::1",
        }
        if (
            (parsed.scheme != "https" and not is_loopback_http)
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or (port is not None and not 1 <= port <= 65535)
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise TodoMemoConfigurationError(
                "Configure a fixed HTTPS Todo origin or loopback HTTP for development"
            )
        self._base = origin.rstrip("/") + "/api/external-memo-links"
        self._timeout_seconds = timeout_seconds
        self._http = request.build_opener(_NoRedirectHandler())

    def redeem(self, access_token: str, key: str, resource_id: str) -> dict:
        payload = self._call_json(
            "POST",
            "/redeem",
            access_token,
            payload={"key": key, "resourceId": resource_id},
        )
        if not isinstance(payload, dict):
            raise TodoMemoProtocolError("Todo returned an invalid redeem response")
        link_id = payload.get("linkId")
        credential = payload.get("connectionCredential")
        if not _bounded_string(link_id, 50) or not _bounded_string(credential, 512):
            raise TodoMemoProtocolError("Todo returned an invalid redeem response")
        try:
            normalized_link_id = str(UUID(link_id))
        except ValueError:
            raise TodoMemoProtocolError("Todo returned an invalid redeem response") from None
        if link_id != normalized_link_id:
            raise TodoMemoProtocolError("Todo returned an invalid redeem response")
        _normalize_memo(payload.get("memo"))
        return {
            "linkId": normalized_link_id,
            "connectionCredential": credential,
        }

    def load(self, access_token: str, connection: str) -> dict:
        return _normalize_memo(
            self._call_json("GET", "/content", access_token, connection=connection)
        )

    def save(
        self,
        access_token: str,
        connection: str,
        content: str,
        base_revision: str,
    ) -> dict:
        return _normalize_memo(
            self._call_json(
                "PUT",
                "/content",
                access_token,
                connection=connection,
                payload={"content": content, "baseRevision": base_revision},
            )
        )

    def open_image(
        self, access_token: str, connection: str, attachment_id: UUID
    ):
        upstream_request = request.Request(
            f"{self._base}/images/{attachment_id}",
            headers={
                "Authorization": f"Bearer {access_token}",
                "X-Todo-Memo-Connection": connection,
            },
            method="GET",
        )
        try:
            response = self._http.open(
                upstream_request, timeout=self._timeout_seconds
            )
        except error.HTTPError as exc:
            exc.close()
            raise TodoMemoUpstreamError(_safe_upstream_status(exc.code)) from None
        except (error.URLError, TimeoutError, ValueError, OSError):
            raise TodoMemoUpstreamError(502) from None

        if response.status != 200:
            response.close()
            raise TodoMemoUpstreamError(502)
        content_type = response.headers.get_content_type().lower()
        if content_type not in SAFE_IMAGE_TYPES:
            response.close()
            raise TodoMemoProtocolError("Todo returned an unsupported image type")
        return response, content_type

    def _call_json(
        self,
        method: str,
        path: str,
        access_token: str,
        *,
        connection: str | None = None,
        payload: dict | None = None,
    ):
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        }
        body = None
        if connection is not None:
            headers["X-Todo-Memo-Connection"] = connection
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        upstream_request = request.Request(
            self._base + path,
            data=body,
            headers=headers,
            method=method,
        )
        try:
            with self._http.open(
                upstream_request, timeout=self._timeout_seconds
            ) as response:
                if response.status != 200:
                    raise TodoMemoUpstreamError(502)
                if response.headers.get_content_type().lower() != "application/json":
                    raise TodoMemoProtocolError("Todo returned a non-JSON response")
                try:
                    return json.load(response)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    raise TodoMemoProtocolError("Todo returned invalid JSON") from None
        except error.HTTPError as exc:
            exc.close()
            raise TodoMemoUpstreamError(_safe_upstream_status(exc.code)) from None
        except (error.URLError, TimeoutError, ValueError, OSError):
            raise TodoMemoUpstreamError(502) from None


def validate_region_key(region_key: str) -> str:
    if not REGION_KEY_PATTERN.fullmatch(region_key):
        raise ValueError(
            "region_key must match ISO3:ADM0|ADM1|ADM2:code with an ASCII code"
        )
    return region_key


def region_resource_id(region_key: str) -> str:
    validated = validate_region_key(region_key)
    resource_id = REGION_RESOURCE_PREFIX + validated
    if len(resource_id) > TODO_RESOURCE_ID_MAX_LENGTH:
        raise ValueError("region resource id exceeds Todo's resource limit")
    return resource_id


def get_binding(account_id: str, region_key: str) -> RegionTodoMemoBinding | None:
    validate_region_key(region_key)
    with get_db_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT account_id, region_key, todo_link_id,
                       encrypted_connection_credential
                FROM travel_region_todo_memo_bindings
                WHERE account_id = %s AND region_key = %s
                """,
                (account_id, region_key),
            )
            row = cursor.fetchone()
    return _binding_from_row(row) if row else None


def create_binding(
    account_id: str,
    region_key: str,
    access_token: str,
    registration_key: str,
) -> RegionTodoMemoBinding:
    validated_region_key = validate_region_key(region_key)
    existing = get_binding(account_id, validated_region_key)
    if existing is not None:
        raise TodoMemoBindingConflict("The region already has a local binding")

    client = configured_client()
    cipher = configured_cipher()
    redeemed = client.redeem(
        access_token,
        registration_key,
        region_resource_id(validated_region_key),
    )
    encrypted = cipher.seal(redeemed["connectionCredential"])
    try:
        with get_db_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO travel_region_todo_memo_bindings
                        (account_id, region_key, todo_link_id,
                         encrypted_connection_credential)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (
                        account_id,
                        validated_region_key,
                        redeemed["linkId"],
                        encrypted,
                    ),
                )
    except IntegrityError:
        raise TodoMemoBindingConflict(
            "The region binding changed while the Todo link was redeemed"
        ) from None
    return RegionTodoMemoBinding(
        account_id=account_id,
        region_key=validated_region_key,
        link_id=redeemed["linkId"],
        encrypted_connection_credential=encrypted,
    )


def delete_binding(account_id: str, region_key: str, expected_link_id: str) -> None:
    validate_region_key(region_key)
    with get_db_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM travel_region_todo_memo_bindings "
                "WHERE account_id = %s AND region_key = %s AND todo_link_id = %s",
                (account_id, region_key, expected_link_id),
            )
            if cursor.rowcount != 1:
                raise TodoMemoBindingChanged(
                    "The region binding no longer matches the requested link"
                )


def load_memo(
    account_id: str, region_key: str, expected_link_id: str, access_token: str
) -> dict:
    client, connection = _client_and_connection(
        account_id, region_key, expected_link_id
    )
    return client.load(access_token, connection)


def save_memo(
    account_id: str,
    region_key: str,
    expected_link_id: str,
    access_token: str,
    content: str,
    base_revision: str,
) -> dict:
    client, connection = _client_and_connection(
        account_id, region_key, expected_link_id
    )
    return client.save(access_token, connection, content, base_revision)


def open_memo_image(
    account_id: str,
    region_key: str,
    expected_link_id: str,
    access_token: str,
    attachment_id: UUID,
):
    client, connection = _client_and_connection(
        account_id, region_key, expected_link_id
    )
    return client.open_image(access_token, connection, attachment_id)


def configured_client() -> TodoMemoClient:
    return TodoMemoClient(TRAVEL_TODO_MEMO_ORIGIN, TRAVEL_TODO_MEMO_TIMEOUT_SECONDS)


def configured_cipher() -> TodoMemoCredentialCipher:
    return TodoMemoCredentialCipher(TRAVEL_TODO_MEMO_ENCRYPTION_KEY)


def _client_and_connection(
    account_id: str, region_key: str, expected_link_id: str
):
    binding = get_binding(account_id, region_key)
    if binding is None:
        raise LookupError("Region Todo memo binding was not found")
    if binding.link_id != expected_link_id:
        raise TodoMemoBindingChanged(
            "The region binding no longer matches the requested link"
        )
    connection = configured_cipher().open(binding.encrypted_connection_credential)
    return configured_client(), connection


def _binding_from_row(row: dict) -> RegionTodoMemoBinding:
    encrypted = row["encrypted_connection_credential"]
    if isinstance(encrypted, str):
        encrypted = encrypted.encode("ascii")
    return RegionTodoMemoBinding(
        account_id=str(row["account_id"]),
        region_key=str(row["region_key"]),
        link_id=str(row["todo_link_id"]),
        encrypted_connection_credential=bytes(encrypted),
    )


def _normalize_memo(value) -> dict:
    if not isinstance(value, dict):
        raise TodoMemoProtocolError("Todo returned an invalid memo response")
    memo_id = value.get("id")
    title = value.get("title")
    content = value.get("content")
    revision = value.get("revision")
    if (
        not _bounded_string(memo_id, 50)
        or not isinstance(title, str)
        or len(title) > 255
        or not isinstance(content, str)
        or not isinstance(revision, str)
        or not REVISION_PATTERN.fullmatch(revision)
    ):
        raise TodoMemoProtocolError("Todo returned an invalid memo response")
    return {
        "id": memo_id,
        "title": title,
        "content": content,
        "revision": revision,
    }


def _bounded_string(value, maximum: int) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= maximum


def _safe_upstream_status(status: int) -> int:
    if status in {401, 403, 404, 409, 422, 423, 429, 503}:
        return status
    return 502
