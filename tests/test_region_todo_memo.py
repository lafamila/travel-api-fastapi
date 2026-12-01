from __future__ import annotations

import asyncio
import json
import unittest
from contextlib import contextmanager
from email.message import Message
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request as UrlRequest

from cryptography.fernet import Fernet
from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pymysql.err import IntegrityError

from src import __main__ as app_module
from src.connectors import _create_region_todo_memo_bindings_table
from src.routers import region_todo_memo as router
from src.services import region_todo_memo as service


LINK_ID = "12345678-1234-5678-1234-567812345678"


class _Response:
    def __init__(self, payload, content_type: str = "application/json") -> None:
        self.status = 200
        self.headers = Message()
        self.headers["Content-Type"] = content_type
        self._body = BytesIO(
            payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        )
        self.closed = False

    def read(self, size: int = -1):
        return self._body.read(size)

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


class _Http:
    def __init__(self, result) -> None:
        self.result = result
        self.requests: list[UrlRequest] = []

    def open(self, request, timeout):
        self.requests.append(request)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class _Cursor:
    def __init__(
        self,
        error: Exception | None = None,
        rowcount: int = 1,
        row: dict | None = None,
    ) -> None:
        self.error = error
        self.rowcount = rowcount
        self.row = row
        self.calls: list[tuple[str, tuple | None]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql: str, values: tuple | None = None):
        self.calls.append((" ".join(sql.split()), values))
        if self.error:
            raise self.error

    def fetchone(self):
        return self.row


class _Connection:
    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    def cursor(self):
        return self._cursor


def _request(method: str = "POST", *, origin: str | None = None, marker="1"):
    headers = []
    if origin is not None:
        headers.append((b"origin", origin.encode()))
    if marker is not None:
        headers.append((b"x-travel-memo", marker.encode()))
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": method,
            "scheme": "https",
            "path": "/api/regions/JPN:ADM2:39212345/todo-memo/binding",
            "raw_path": b"",
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 1234),
            "server": ("travel.example", 443),
        }
    )


class RegionKeyTests(unittest.TestCase):
    def test_valid_region_key_maps_to_todo_resource(self):
        key = "JPN:ADM2:39212345"
        self.assertEqual(service.validate_region_key(key), key)
        self.assertEqual(service.region_resource_id(key), f"region:{key}")

    def test_region_key_rejects_non_iso_or_unsafe_code(self):
        for value in (
            "jpn:ADM2:39212345",
            "JPN:ADM3:39212345",
            "JPN:ADM2:with/slash",
            "JPN:ADM2:",
            "JPN:ADM2:" + "a" * (service.REGION_CODE_MAX_LENGTH + 1),
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                service.validate_region_key(value)


class CredentialCipherTests(unittest.TestCase):
    def test_credential_is_encrypted_and_round_trips(self):
        cipher = service.TodoMemoCredentialCipher(Fernet.generate_key().decode())
        encrypted = cipher.seal("tmlc_server-only")

        self.assertNotIn(b"tmlc_server-only", encrypted)
        self.assertEqual(cipher.open(encrypted), "tmlc_server-only")

    def test_missing_or_wrong_key_fails_closed(self):
        with self.assertRaises(service.TodoMemoConfigurationError):
            service.TodoMemoCredentialCipher("")
        encrypted = service.TodoMemoCredentialCipher(
            Fernet.generate_key().decode()
        ).seal("tmlc_secret")
        with self.assertRaises(service.TodoMemoCredentialError):
            service.TodoMemoCredentialCipher(
                Fernet.generate_key().decode()
            ).open(encrypted)


class TodoMemoClientTests(unittest.TestCase):
    def test_redeem_uses_fixed_origin_and_server_headers(self):
        memo = {
            "id": "memo-1",
            "title": "Trip",
            "content": "body",
            "revision": "a" * 64,
        }
        client = service.TodoMemoClient("http://127.0.0.1:20024")
        http = _Http(
            _Response(
                {
                    "linkId": LINK_ID,
                    "connectionCredential": "tmlc_secret-value",
                    "memo": memo,
                }
            )
        )
        client._http = http

        result = client.redeem(
            "travel-access", "tmlk_registration-value", "region:JPN:ADM2:39212345"
        )

        self.assertEqual(
            result,
            {"linkId": LINK_ID, "connectionCredential": "tmlc_secret-value"},
        )
        sent = http.requests[0]
        self.assertEqual(
            sent.full_url,
            "http://127.0.0.1:20024/api/external-memo-links/redeem",
        )
        self.assertEqual(sent.get_header("Authorization"), "Bearer travel-access")
        self.assertEqual(
            json.loads(sent.data),
            {
                "key": "tmlk_registration-value",
                "resourceId": "region:JPN:ADM2:39212345",
            },
        )

    def test_client_rejects_redirect_and_invalid_response_shapes(self):
        headers = Message()
        headers["Location"] = "https://attacker.example/steal"
        redirect = HTTPError(
            "http://127.0.0.1:20024/api/external-memo-links/content",
            302,
            "Found",
            headers,
            BytesIO(b""),
        )
        client = service.TodoMemoClient("http://127.0.0.1:20024")
        client._http = _Http(redirect)
        with self.assertRaises(service.TodoMemoUpstreamError) as raised:
            client.load("access", "connection")
        self.assertEqual(raised.exception.status, 502)

        client._http = _Http(_Response({"id": "memo-1", "content": "body"}))
        with self.assertRaises(service.TodoMemoProtocolError):
            client.load("access", "connection")

    def test_client_allows_only_documented_image_types(self):
        client = service.TodoMemoClient("http://127.0.0.1:20024")
        response = _Response(b"not-an-image", "text/html")
        client._http = _Http(response)
        with self.assertRaises(service.TodoMemoProtocolError):
            client.open_image(
                "access", "connection", service.UUID("12345678-1234-5678-1234-567812345678")
            )
        self.assertTrue(response.closed)

    def test_non_loopback_http_origin_is_rejected(self):
        with self.assertRaises(service.TodoMemoConfigurationError):
            service.TodoMemoClient("http://todo.example")


class BindingRaceTests(unittest.TestCase):
    def test_binding_lookup_is_scoped_by_account_and_exact_region(self):
        cursor = _Cursor(
            row={
                "account_id": "account-1",
                "region_key": "JPN:ADM0:JP",
                "todo_link_id": "link-1",
                "encrypted_connection_credential": b"encrypted",
            }
        )

        @contextmanager
        def db():
            yield _Connection(cursor)

        with patch.object(service, "get_db_connection", side_effect=db):
            binding = service.get_binding("account-1", "JPN:ADM0:JP")

        self.assertEqual(binding.link_id, "link-1")
        self.assertEqual(
            cursor.calls[0][1], ("account-1", "JPN:ADM0:JP")
        )

    def test_duplicate_insert_is_reported_as_binding_conflict(self):
        winning = service.RegionTodoMemoBinding(
            "account-1", "JPN:ADM2:39212345", "link-1", b"encrypted"
        )
        client = Mock()
        client.redeem.return_value = {
            "linkId": "link-1",
            "connectionCredential": "tmlc_secret",
        }
        cipher = Mock()
        cipher.seal.return_value = b"encrypted"
        cursor = _Cursor(IntegrityError(1062, "duplicate"))

        @contextmanager
        def db():
            yield _Connection(cursor)

        with (
            patch.object(service, "get_binding", side_effect=[None, winning]),
            patch.object(service, "configured_client", return_value=client),
            patch.object(service, "configured_cipher", return_value=cipher),
            patch.object(service, "get_db_connection", side_effect=db),
        ):
            with self.assertRaises(service.TodoMemoBindingConflict):
                service.create_binding(
                    "account-1",
                    "JPN:ADM2:39212345",
                    "access",
                    "tmlk_registration-value",
                )
        client.redeem.assert_called_once_with(
            "access", "tmlk_registration-value", "region:JPN:ADM2:39212345"
        )

    def test_existing_binding_returns_conflict_without_switching_credentials(self):
        existing = service.RegionTodoMemoBinding(
            "account-1", "JPN:ADM0:JP", "link-1", b"encrypted"
        )
        with (
            patch.object(service, "get_binding", return_value=existing),
            patch.object(service, "configured_client") as client,
            patch.object(service, "configured_cipher") as cipher,
        ):
            with self.assertRaises(service.TodoMemoBindingConflict):
                service.create_binding(
                    "account-1",
                    "JPN:ADM0:JP",
                    "access",
                    "tmlk_registration-value",
                )
        client.assert_not_called()
        cipher.assert_not_called()

    def test_stale_link_id_never_loads_current_binding_credential(self):
        current = service.RegionTodoMemoBinding(
            "account-1", "JPN:ADM0:JP", "new-link", b"encrypted"
        )
        with (
            patch.object(service, "get_binding", return_value=current),
            patch.object(service, "configured_client") as client,
            patch.object(service, "configured_cipher") as cipher,
        ):
            with self.assertRaises(service.TodoMemoBindingChanged):
                service.load_memo(
                    "account-1", "JPN:ADM0:JP", "old-link", "access"
                )
        client.assert_not_called()
        cipher.assert_not_called()

    def test_delete_compares_link_id_in_the_database_predicate(self):
        cursor = _Cursor(rowcount=0)

        @contextmanager
        def db():
            yield _Connection(cursor)

        with patch.object(service, "get_db_connection", side_effect=db):
            with self.assertRaises(service.TodoMemoBindingChanged):
                service.delete_binding(
                    "account-1", "JPN:ADM0:JP", "stale-link"
                )
        sql, values = cursor.calls[0]
        self.assertIn("todo_link_id = %s", sql)
        self.assertEqual(values, ("account-1", "JPN:ADM0:JP", "stale-link"))


class RequestSecurityTests(unittest.TestCase):
    def test_mutations_require_custom_header_and_exact_trusted_origin(self):
        with patch.object(
            router,
            "TRAVEL_TODO_MEMO_TRUSTED_ORIGINS",
            ["http://localhost:3043", "https://map.lafamila.xyz"],
        ):
            router.require_memo_mutation_request(
                _request(origin="http://localhost:3043")
            )
            with self.assertRaises(HTTPException) as missing_header:
                router.require_memo_mutation_request(
                    _request(origin="http://localhost:3043", marker=None)
                )
            with self.assertRaises(HTTPException) as wrong_origin:
                router.require_memo_mutation_request(
                    _request(origin="https://attacker.example")
                )
            with self.assertRaises(HTTPException) as malformed_origin:
                router.require_memo_mutation_request(_request(origin="http://["))
        self.assertEqual(missing_header.exception.status_code, 403)
        self.assertEqual(wrong_origin.exception.status_code, 403)
        self.assertEqual(malformed_origin.exception.status_code, 403)

    def test_session_permission_is_an_explicit_allowlist(self):
        async def run(permission: str):
            session = SimpleNamespace(user={"permission": permission})
            session_service = SimpleNamespace(
                require_valid_session=Mock(return_value=None)
            )

            async def require_valid_session(_request):
                return session

            session_service.require_valid_session = require_valid_session
            with patch.object(
                router, "get_session_service", return_value=session_service
            ):
                return await router._require_session(_request(method="GET"))

        for permission in ("user", "admin", "superadmin"):
            self.assertEqual(
                asyncio.run(run(permission)).user["permission"], permission
            )
        for permission in ("visitor", "owner", "unknown", ""):
            with self.subTest(permission=permission), self.assertRaises(HTTPException):
                asyncio.run(run(permission))

    def test_validation_handler_does_not_echo_registration_key(self):
        secret = "tmlk_do-not-echo-this"
        validation = RequestValidationError(
            [
                {
                    "type": "string_too_short",
                    "loc": ("body", "key"),
                    "msg": "String should have at least 16 characters",
                    "input": secret,
                }
            ]
        )
        response = asyncio.run(
            app_module.safe_region_todo_memo_validation_error(_request(), validation)
        )
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(secret, response.body.decode())
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")


class SchemaTests(unittest.TestCase):
    def test_binding_table_is_account_and_region_scoped(self):
        cursor = _Cursor()
        _create_region_todo_memo_bindings_table(cursor)
        sql = cursor.calls[0][0]
        self.assertIn("PRIMARY KEY (account_id, region_key)", sql)
        self.assertIn("region_key VARCHAR(248) CHARACTER SET ascii COLLATE ascii_bin", sql)
        self.assertIn("encrypted_connection_credential BLOB NOT NULL", sql)
        self.assertIn("UNIQUE KEY uq_region_todo_memo_link (todo_link_id)", sql)

    def test_openapi_requires_link_id_for_stale_editor_protection(self):
        paths = app_module.app.openapi()["paths"]
        operations = (
            paths["/api/regions/{region_key}/todo-memo"]["get"],
            paths["/api/regions/{region_key}/todo-memo"]["put"],
            paths["/api/regions/{region_key}/todo-memo/binding"]["delete"],
            paths[
                "/api/regions/{region_key}/todo-memo/images/{attachment_id}"
            ]["get"],
        )
        for operation in operations:
            link = next(
                parameter
                for parameter in operation["parameters"]
                if parameter["name"] == "linkId"
            )
            self.assertEqual(link["in"], "query")
            self.assertTrue(link["required"])


if __name__ == "__main__":
    unittest.main()
