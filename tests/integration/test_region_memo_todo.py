"""Opt-in Travel BFF to Todo external-memo integration tests.

Prerequisites:
- MariaDB is listening on ``127.0.0.1:33306`` (or the host/port supplied by
  ``TRAVEL_TODO_TEST_DB_HOST`` and ``TRAVEL_TODO_TEST_DB_PORT``).
- Database credentials are available through the current environment or the
  Travel ``.env`` and may create/use only the fixed ``*_integration_test``
  scratch databases below.
- The sibling Todo repository and its ``venv`` exist; no Auth service is needed
  because the fixture creates an ephemeral RSA key and loopback JWKS server.

Run exactly from ``travel-api-fastapi``::

    RUN_TRAVEL_TODO_INTEGRATION=1 \
    TRAVEL_TODO_TEST_DB_HOST=127.0.0.1 \
    TRAVEL_TODO_TEST_DB_PORT=33306 \
    ../todo-api-fastapi/venv/bin/python -m unittest \
      tests.integration.test_region_memo_todo -v

Tokens, registration keys, connection credentials, and the generated Fernet
key remain in process memory and are never persisted or printed.
"""

from __future__ import annotations

import json as json_module
import multiprocessing
import os
from pathlib import Path
import runpy
import socket
import sys
from threading import Thread
import time
import types
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[3]
TODO_HARNESS = ROOT / ".scripts/tests/todo-external-memo-link-integration.py"
TRAVEL_SCRATCH_DATABASE = "travel_region_todo_memo_integration_test"
TODO_SCRATCH_DATABASE = "todo_external_memo_link_integration_test"
REGION_KEY = "JPN:ADM1:13"
TRUSTED_ORIGIN = "http://travel-integration.example"


def _serve_todo(control) -> None:
    os.environ["TODO_SYNC_TEST_DB"] = TODO_SCRATCH_DATABASE
    os.environ["DB_HOST"] = os.environ.get("TRAVEL_TODO_TEST_DB_HOST", "127.0.0.1")
    os.environ["DB_PORT"] = os.environ.get("TRAVEL_TODO_TEST_DB_PORT", "33306")
    for module_name in tuple(sys.modules):
        if module_name == "tests" or module_name.startswith("tests."):
            del sys.modules[module_name]
        if module_name == "src" or module_name.startswith("src."):
            del sys.modules[module_name]
    todo_tests = types.ModuleType("tests")
    todo_tests.__path__ = [str(ROOT / "todo-api-fastapi/tests")]
    sys.modules["tests"] = todo_tests
    namespace = runpy.run_path(str(TODO_HARNESS), run_name="todo_external_memo_harness")
    suite = namespace["ExternalMemoIntegrationTests"]
    case = suite(methodName="test_real_http_routes_complete_bff_flow_and_revoke")
    suite.setUpClass()
    try:
        control.send({"ready": True, "origin": suite.http_origin})
        while True:
            command = control.recv()
            if command["name"] == "stop":
                return
            if command["name"] == "reset":
                case.setUp()
                minted = case._mint()
                control.send(
                    {
                        "key": minted["key"],
                        "ownerToken": suite.jwks.token(),
                        "otherToken": suite.jwks.token(
                            account_id=namespace["OTHER_ACCOUNT_ID"]
                        ),
                    }
                )
                continue
            if command["name"] == "revoke":
                with namespace["get_db_connection"]() as connection:
                    with connection.cursor() as cursor:
                        namespace["links"].revoke_link(
                            cursor,
                            namespace["MEMO_ID"],
                            command["linkId"],
                            case._todo_user(),
                        )
                control.send({"revoked": True})
    finally:
        suite.tearDownClass()
        control.close()


@unittest.skipUnless(
    os.environ.get("RUN_TRAVEL_TODO_INTEGRATION") == "1",
    "set RUN_TRAVEL_TODO_INTEGRATION=1 to run the scratch MariaDB/Todo integration",
)
class RegionMemoTodoIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not TODO_HARNESS.is_file():
            raise unittest.SkipTest("Todo external-memo harness is unavailable")

        context = multiprocessing.get_context("spawn")
        cls.control, child_control = context.Pipe()
        cls.todo_process = context.Process(target=_serve_todo, args=(child_control,))
        cls.todo_process.start()
        cls.addClassCleanup(cls._cleanup_todo_process)
        child_control.close()
        if not cls.control.poll(20):
            raise RuntimeError("Todo integration process did not become ready")
        ready = cls.control.recv()

        cls._original_environment = {
            name: os.environ.get(name) for name in ("DB_HOST", "DB_PORT", "DB_NAME")
        }
        cls.addClassCleanup(cls._restore_environment)
        os.environ["DB_HOST"] = os.environ.get(
            "TRAVEL_TODO_TEST_DB_HOST", "127.0.0.1"
        )
        os.environ["DB_PORT"] = os.environ.get("TRAVEL_TODO_TEST_DB_PORT", "33306")
        os.environ["DB_NAME"] = TRAVEL_SCRATCH_DATABASE

        from cryptography.fernet import Fernet
        from fastapi import FastAPI
        from src.connectors import DB_CONFIG, init_db
        from src.routers import region_todo_memo as router_module
        from src.services import region_todo_memo, session_auth
        import uvicorn

        cls._db_config = DB_CONFIG
        cls._original_db_config = DB_CONFIG.copy()
        cls._region_todo_memo = region_todo_memo
        cls._router_module = router_module
        cls._original_region_config = (
            region_todo_memo.TRAVEL_TODO_MEMO_ORIGIN,
            region_todo_memo.TRAVEL_TODO_MEMO_ENCRYPTION_KEY,
            router_module.TRAVEL_TODO_MEMO_TRUSTED_ORIGINS,
        )
        cls.session_auth = session_auth
        cls._session_service = session_auth.get_session_service()
        cls._original_sessions = cls._session_service._sessions.copy()
        cls.addClassCleanup(cls._restore_travel_state)

        DB_CONFIG.update(
            host=os.environ["DB_HOST"],
            port=int(os.environ["DB_PORT"]),
            database=TRAVEL_SCRATCH_DATABASE,
        )
        if not DB_CONFIG["database"].endswith("_test"):
            raise RuntimeError("Travel integration database is not a scratch database")
        init_db()

        region_todo_memo.TRAVEL_TODO_MEMO_ORIGIN = ready["origin"]
        region_todo_memo.TRAVEL_TODO_MEMO_ENCRYPTION_KEY = (
            Fernet.generate_key().decode("ascii")
        )
        router_module.TRAVEL_TODO_MEMO_TRUSTED_ORIGINS = [TRUSTED_ORIGIN]

        app = FastAPI()
        app.include_router(router_module.router)
        cls.http_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        cls.addClassCleanup(cls._cleanup_http_server)
        cls.http_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        cls.http_socket.bind(("127.0.0.1", 0))
        cls.http_socket.listen(128)
        cls.http_origin = f"http://127.0.0.1:{cls.http_socket.getsockname()[1]}"
        cls.http_server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        cls.http_thread = Thread(
            target=cls.http_server.run,
            kwargs={"sockets": [cls.http_socket]},
            daemon=True,
        )
        cls.http_thread.start()
        for _ in range(100):
            if cls.http_server.started:
                break
            cls.http_thread.join(0.02)
        if not cls.http_server.started:
            raise RuntimeError("Travel integration server did not become ready")
        cls.get_db_connection = staticmethod(
            __import__(
                "src.connectors", fromlist=["get_db_connection"]
            ).get_db_connection
        )

    @classmethod
    def _cleanup_http_server(cls) -> None:
        if getattr(cls, "http_server", None) is not None:
            cls.http_server.should_exit = True
        if getattr(cls, "http_thread", None) is not None:
            cls.http_thread.join(timeout=5)
        if getattr(cls, "http_socket", None) is not None:
            cls.http_socket.close()

    @classmethod
    def _restore_travel_state(cls) -> None:
        cls._db_config.clear()
        cls._db_config.update(cls._original_db_config)
        (
            cls._region_todo_memo.TRAVEL_TODO_MEMO_ORIGIN,
            cls._region_todo_memo.TRAVEL_TODO_MEMO_ENCRYPTION_KEY,
            cls._router_module.TRAVEL_TODO_MEMO_TRUSTED_ORIGINS,
        ) = cls._original_region_config
        cls._session_service._sessions.clear()
        cls._session_service._sessions.update(cls._original_sessions)

    @classmethod
    def _restore_environment(cls) -> None:
        for name, value in cls._original_environment.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    @classmethod
    def _cleanup_todo_process(cls) -> None:
        if getattr(cls, "control", None) is not None:
            try:
                if getattr(cls, "todo_process", None) is not None:
                    if cls.todo_process.is_alive():
                        cls.control.send({"name": "stop"})
            except (BrokenPipeError, EOFError, OSError):
                pass
            cls.control.close()
        if getattr(cls, "todo_process", None) is not None:
            cls.todo_process.join(timeout=5)
            if cls.todo_process.is_alive():
                cls.todo_process.terminate()
                cls.todo_process.join(timeout=5)

    def setUp(self) -> None:
        with self.get_db_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute("DELETE FROM travel_region_todo_memo_bindings")

        self.control.send({"name": "reset"})
        self.assertTrue(self.control.poll(10), "Todo reset did not complete")
        fixture = self.control.recv()
        self.registration_key = fixture["key"]

        service = self.session_auth.get_session_service()
        service._sessions.clear()
        expires_at = time.time() + 300
        for session_id, account_id, token in (
            ("owner-session", "qa-external-account", fixture["ownerToken"]),
            ("other-session", "qa-other-account", fixture["otherToken"]),
        ):
            service._sessions[session_id] = self.session_auth.TravelSession(
                id=session_id,
                access_token=token,
                refresh_token="unused-in-integration",
                access_token_expires_at=expires_at,
                session_expires_at=expires_at,
                user={"account_id": account_id, "permission": "user"},
            )

    def test_redeems_loads_and_updates_memo_through_travel_bff(self) -> None:
        binding = self._request(
            "POST",
            "/binding",
            json={"key": self.registration_key},
            mutation=True,
        )
        self.assertEqual(binding.status_code, 200)
        link_id = binding.json()["linkId"]

        loaded = self._request("GET", "", link_id=link_id)
        self.assertEqual(loaded.status_code, 200)
        saved = self._request(
            "PUT",
            "",
            json={
                "content": "Saved through the Travel BFF",
                "baseRevision": loaded.json()["revision"],
            },
            mutation=True,
            link_id=link_id,
        )

        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()["content"], "Saved through the Travel BFF")

    def test_returns_conflict_for_stale_revision(self) -> None:
        self._bind_owner()
        stale_revision = self._request(
            "GET", "", link_id=self.link_id
        ).json()["revision"]
        first = self._request(
            "PUT",
            "",
            json={"content": "Current content", "baseRevision": stale_revision},
            mutation=True,
            link_id=self.link_id,
        )
        self.assertEqual(first.status_code, 200)

        stale = self._request(
            "PUT",
            "",
            json={"content": "Stale overwrite", "baseRevision": stale_revision},
            mutation=True,
            link_id=self.link_id,
        )

        self.assertEqual(stale.status_code, 409)
        self.assertEqual(
            self._request("GET", "", link_id=self.link_id).json()["content"],
            "Current content",
        )

    def test_revoke_blocks_later_load_through_travel_bff(self) -> None:
        link_id = self._bind_owner()["linkId"]
        self.control.send({"name": "revoke", "linkId": link_id})
        self.assertTrue(self.control.poll(10), "Todo revoke did not complete")
        self.assertEqual(self.control.recv(), {"revoked": True})

        response = self._request("GET", "", link_id=link_id)

        self.assertEqual(response.status_code, 401)

    def test_other_account_cannot_load_owner_binding(self) -> None:
        self._bind_owner()

        binding = self._request("GET", "/binding", session_id="other-session")
        memo = self._request(
            "GET", "", session_id="other-session", link_id=self.link_id
        )

        self.assertEqual(binding.status_code, 200)
        self.assertEqual(binding.json(), {"connected": False, "linkId": None})
        self.assertEqual(memo.status_code, 404)

    def test_existing_binding_rejects_second_post(self) -> None:
        self._bind_owner()

        duplicate = self._request(
            "POST",
            "/binding",
            json={"key": self.registration_key},
            mutation=True,
        )

        self.assertEqual(duplicate.status_code, 409)

    def test_binding_delete_uses_public_link_id(self) -> None:
        self._bind_owner()

        deleted = self._request(
            "DELETE",
            "/binding",
            mutation=True,
            link_id=self.link_id,
        )

        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(
            self._request("GET", "/binding").json(),
            {"connected": False, "linkId": None},
        )

    def test_binding_delete_rejects_wrong_link_id(self) -> None:
        self._bind_owner()

        response = self._request(
            "DELETE",
            "/binding",
            mutation=True,
            link_id="wrong-public-link-id",
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            self._request("GET", "/binding").json(),
            {"connected": True, "linkId": self.link_id},
        )

    def test_memo_update_rejects_wrong_link_id(self) -> None:
        self._bind_owner()
        loaded = self._request("GET", "", link_id=self.link_id)

        response = self._request(
            "PUT",
            "",
            json={
                "content": "Must not persist",
                "baseRevision": loaded.json()["revision"],
            },
            mutation=True,
            link_id="wrong-public-link-id",
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            self._request("GET", "", link_id=self.link_id).json()["content"],
            loaded.json()["content"],
        )

    def _bind_owner(self) -> dict:
        response = self._request(
            "POST",
            "/binding",
            json={"key": self.registration_key},
            mutation=True,
        )
        self.assertEqual(response.status_code, 200, response.text)
        binding = response.json()
        self.link_id = binding["linkId"]
        return binding

    def _request(
        self,
        method: str,
        suffix: str,
        *,
        session_id: str = "owner-session",
        mutation: bool = False,
        json: dict | None = None,
        link_id: str | None = None,
    ):
        headers = {"Origin": TRUSTED_ORIGIN}
        if mutation:
            headers["X-Travel-Memo"] = "1"
        headers["Cookie"] = (
            f"{self.session_auth.TRAVEL_SESSION_COOKIE_NAME}={session_id}"
        )
        body = None
        if json is not None:
            body = json_module.dumps(json).encode("utf-8")
            headers["Content-Type"] = "application/json"
        query = f"?{urlencode({'linkId': link_id})}" if link_id else ""
        request = Request(
            f"{self.http_origin}/api/regions/{REGION_KEY}/todo-memo{suffix}{query}",
            data=body,
            headers=headers,
            method=method,
        )
        try:
            with urlopen(request, timeout=5) as response:
                return _HttpResult(response.status, response.read())
        except HTTPError as exc:
            with exc:
                return _HttpResult(exc.code, exc.read())


class _HttpResult:
    def __init__(self, status_code: int, body: bytes):
        self.status_code = status_code
        self._body = body

    @property
    def text(self) -> str:
        return self._body.decode("utf-8", errors="replace")

    def json(self):
        return json_module.loads(self._body)


if __name__ == "__main__":
    unittest.main()
