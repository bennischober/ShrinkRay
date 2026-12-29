"""Tests for the dashboard's optional bearer-token authentication (issue #36).

Auth is opt-in: with no token configured the loopback development flow is
unchanged. With $SHRINKRAY_TOKEN set, every API route requires the token —
the middleware is the guard, so a new route cannot be added unauthenticated
by forgetting a decorator. The one exception is the SPA shell (issue #600):
the document and its static assets are the login surface, and a browser
navigation cannot send the header that would fetch them.
"""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import Request, Response
from fastapi.testclient import TestClient

import shrinkray.server.app as app_module
from shrinkray.server.app import AUTH_TOKEN_ENV, AppState
from shrinkray.server.app import app as fast_app

TOKEN = "s3cret-token"


class TestAuthDisabled(unittest.TestCase):
    """No token configured: the loopback development flow is unchanged."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop(AUTH_TOKEN_ENV, None)
        app_module.state = AppState(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        if app_module.state is not None:
            app_module.state.shutdown()
        app_module.state = None
        self.env.stop()
        self.tmp.cleanup()

    def test_routes_work_without_a_token(self) -> None:
        client = TestClient(fast_app)
        self.assertEqual(client.get("/api/status").status_code, 200)
        self.assertEqual(client.get("/api/library").status_code, 200)


class TestAuthEnabled(unittest.TestCase):
    """A configured token guards every API route and /metrics.

    The SPA shell is the one GET-only exception (issue #600): the document
    and its static assets load without a token.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {AUTH_TOKEN_ENV: TOKEN})
        self.env.start()
        app_module.state = AppState(Path(self.tmp.name) / "test.db")
        self.client = TestClient(fast_app)

    def tearDown(self) -> None:
        if app_module.state is not None:
            app_module.state.shutdown()
        app_module.state = None
        self.env.stop()
        self.tmp.cleanup()

    def test_every_api_route_rejects_a_missing_token(self) -> None:
        """A route added without auth must fail this test, not the deployment.

        The SPA shell is deliberately absent from this list (issue #600): the
        document and its static assets are the login surface, and their
        serving without a token is pinned by the shell tests below.
        """
        for method, path in (
            ("GET", "/api/status"),
            ("GET", "/api/library"),
            ("GET", "/api/jobs"),
            ("GET", "/api/jobs/x"),
            ("GET", "/api/snapshot"),
            ("GET", "/api/events"),
            ("GET", "/api/config"),
            ("GET", "/api/movie"),
            ("GET", "/api/retained"),
            ("GET", "/metrics"),
            ("POST", "/api/reveal"),
        ):
            with self.subTest(path=path):
                response = self.client.request(method, path)
                self.assertEqual(response.status_code, 401, f"{method} {path} was not guarded")

    def test_the_spa_document_is_not_a_401(self) -> None:
        """Issue #600: a browser navigation cannot send the Authorization
        header, so the document must not be rejected — the paste-token
        prompt (issue #36) lives inside the SPA and can never appear
        otherwise. This pin does not need a built UI: the route's own 404
        is still not a 401."""
        response = self.client.get("/")
        self.assertNotEqual(response.status_code, 401)

    def test_the_built_spa_document_is_html(self) -> None:
        """When the UI is built, the unauthenticated document is the app.

        The Python gate does not build ui/dist, so this skips there. The
        not-401 pin above still runs.
        """
        dist = Path(__file__).parent.parent / "ui" / "dist"
        if not (dist / "index.html").is_file():
            self.skipTest("UI not built")
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("<html", response.text.lower())

    def test_an_asset_traversal_under_auth_is_a_404(self) -> None:
        """The asset route's containment holds under auth — a traversal
        attempt is 404, never served and never a 401-shaped fallback.
        This does not need a built UI."""
        response = self.client.get("/assets/..%2F..%2Fpyproject.toml")
        self.assertEqual(response.status_code, 404)

    def test_a_built_shell_asset_serves_without_a_token(self) -> None:
        """Issue #600: a built static asset loads unauthenticated.

        Skips when ui/dist has no assets, which is the Python gate. The
        traversal pin above still runs.
        """
        dist = Path(__file__).parent.parent / "ui" / "dist" / "assets"
        if not dist.is_dir():
            self.skipTest("UI not built")
        names = sorted(p.name for p in dist.iterdir() if p.is_file())
        if not names:
            self.skipTest("UI not built")
        ok = self.client.get(f"/assets/{names[0]}")
        self.assertNotEqual(ok.status_code, 401)
        self.assertEqual(ok.status_code, 200)

    def test_a_nul_byte_in_an_asset_path_is_a_404_not_a_500(self) -> None:
        """Round-1 review finding 1: the shell is unauthenticated now, so its
        error paths are public too — a %00 in the asset path must be the
        route's own 404, never a server error."""
        response = self.client.get("/assets/%00")
        self.assertEqual(response.status_code, 404)

    def test_the_shell_exemption_is_get_only(self) -> None:
        """The shell paths are exempt for safe reads only: a write to them
        still needs the token."""
        for method, path in (("POST", "/"), ("PUT", "/assets/x.js")):
            with self.subTest(path=path):
                response = self.client.request(method, path)
                self.assertEqual(response.status_code, 401)

    def test_the_favicon_routes_serve_without_a_token(self) -> None:
        """Issue #600: the document references the favicon files from the dist
        root; a browser fetches them during the unauthenticated load."""
        for path in ("/favicon.ico", "/favicon.svg", "/apple-touch-icon.png"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertNotEqual(response.status_code, 401)

    def test_a_valid_token_is_accepted(self) -> None:
        response = self.client.get("/api/status", headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(response.status_code, 200)

    def test_a_wrong_token_is_rejected(self) -> None:
        response = self.client.get("/api/status", headers={"Authorization": "Bearer nope"})
        self.assertEqual(response.status_code, 401)

    def test_a_wrong_key_with_a_non_ascii_letter_is_a_401(self) -> None:
        """Issue #943: a presented key with a non-ASCII letter must be a 401,
        not a 500 from hmac.compare_digest refusing non-ASCII strings. UTF-8
        and latin-1 bytes both arrive decoded by Starlette as non-ASCII."""
        for header in ("Bearer schlüssel".encode(), b"Bearer schl\xfcssel"):
            with self.subTest(header=header):
                response = self.client.get("/api/status", headers={"Authorization": header})
                self.assertEqual(response.status_code, 401)

    def test_a_malformed_header_is_rejected(self) -> None:
        """The token must arrive as 'Bearer <token>', not bare or in another scheme."""
        for header in (TOKEN, f"Basic {TOKEN}", f"bearer {TOKEN}"):
            with self.subTest(header=header):
                response = self.client.get("/api/status", headers={"Authorization": header})
                self.assertEqual(response.status_code, 401)

    def test_the_sse_stream_accepts_a_query_token(self) -> None:
        """EventSource cannot set a header, so /api/events takes ?token=.

        The generator streams until the client disconnects, so the middleware
        decision is exercised directly rather than through an open response.
        """
        request = self._request("GET", "/api/events", query=f"token={TOKEN}")
        response = asyncio.run(app_module.require_token(request, self._passthrough))
        self.assertEqual(response.status_code, 200)

    def test_the_sse_stream_still_rejects_a_wrong_query_token(self) -> None:
        request = self._request("GET", "/api/events", query="token=nope")
        response = asyncio.run(app_module.require_token(request, self._passthrough))
        self.assertEqual(response.status_code, 401)

    def test_the_sse_stream_rejects_a_non_ascii_query_token(self) -> None:
        """Issue #943: the SSE query token is compared the same safe way."""
        request = self._request("GET", "/api/events", query="token=schl%C3%BCssel")
        response = asyncio.run(app_module.require_token(request, self._passthrough))
        self.assertEqual(response.status_code, 401)

    async def _passthrough(self, request: object) -> Response:
        return Response(status_code=200)

    def _request(self, method: str, path: str, query: str = "") -> Request:
        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "query_string": query.encode(),
            "headers": [],
        }
        return Request(scope)

    def test_a_query_token_is_only_accepted_on_the_sse_route(self) -> None:
        """A token in a URL is logged by proxies, so no other route reads it."""
        response = self.client.get(f"/api/status?token={TOKEN}")
        self.assertEqual(response.status_code, 401)

    def test_the_error_never_echoes_the_token(self) -> None:
        response = self.client.get("/api/status", headers={"Authorization": "Bearer wrong-value"})
        self.assertEqual(response.status_code, 401)
        self.assertNotIn(TOKEN, response.text)
        self.assertNotIn("wrong-value", response.text)

    def test_the_www_authenticate_header_names_the_scheme(self) -> None:
        response = self.client.get("/api/status")
        self.assertEqual(response.headers.get("WWW-Authenticate"), "Bearer")


class TestNonAsciiConfiguredToken(unittest.TestCase):
    """Issue #943: a configured token with a character outside ASCII refuses
    the start with a message that says why; it can never be sent reliably in
    an HTTP header and must not become a request-time 500."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "test.db"
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop(AUTH_TOKEN_ENV, None)
        os.environ.pop(app_module.TOKEN_FILE_ENV, None)

    def tearDown(self) -> None:
        app_module._file_token = None
        self.env.stop()
        self.tmp.cleanup()

    def _start_refusal(self) -> str:
        with (
            mock.patch("shrinkray.service.all_problems", return_value=["stop here"]),
            self.assertRaises(app_module.StartupRefusal) as caught,
        ):
            app_module.run_app(self.db, allowed_roots=[Path(self.tmp.name)])
        return str(caught.exception)

    def test_a_non_ascii_environment_token_refuses_to_start(self) -> None:
        token = "schlüssel"
        os.environ[AUTH_TOKEN_ENV] = token
        message = self._start_refusal()
        self.assertIn("ASCII", message)
        self.assertIn(f"${AUTH_TOKEN_ENV}", message)
        self.assertNotIn(f"${app_module.TOKEN_FILE_ENV}", message)
        self.assertNotIn(token, message)

    def test_a_non_ascii_token_file_refuses_to_start(self) -> None:
        token = "schlüssel"
        path = Path(self.tmp.name) / "token"
        path.write_text(token + "\n", encoding="utf-8")
        os.environ[app_module.TOKEN_FILE_ENV] = str(path)
        message = self._start_refusal()
        self.assertIn("ASCII", message)
        self.assertIn(f"${app_module.TOKEN_FILE_ENV}", message)
        self.assertIn(str(path), message)
        self.assertIn("delete", message)
        self.assertNotIn(token, message)


class TestNonLoopbackRequiresAToken(unittest.TestCase):
    """A published port with no auth is the failure mode this prevents."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop(AUTH_TOKEN_ENV, None)

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def test_binding_a_public_address_without_a_token_fails_fast(self) -> None:
        with self.assertRaises(ValueError) as caught:
            app_module.run_app(
                Path(self.tmp.name) / "test.db",
                host="0.0.0.0",  # noqa: S104 - the address the guard must reject
                allowed_roots=[Path(self.tmp.name)],
            )
        message = str(caught.exception)
        self.assertIn(AUTH_TOKEN_ENV, message)
        self.assertIn("authentication", message)

    def test_loopback_is_recognised_as_local(self) -> None:
        """The guard must not fire for the development default."""
        self.assertTrue(app_module._is_loopback("127.0.0.1"))
        self.assertTrue(app_module._is_loopback("::1"))
        self.assertTrue(app_module._is_loopback("localhost"))
        self.assertFalse(app_module._is_loopback("0.0.0.0"))  # noqa: S104
        self.assertFalse(app_module._is_loopback("192.168.1.10"))


class TestGeneratedToken(unittest.TestCase):
    """The image's generated token (issue #249): with $SHRINKRAY_TOKEN empty and
    $SHRINKRAY_TOKEN_FILE set, the server reads the file, generating it first,
    so a published container is never tokenless and never asks for a secret."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "token"
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop(AUTH_TOKEN_ENV, None)
        os.environ.pop(app_module.TOKEN_FILE_ENV, None)

    def tearDown(self) -> None:
        app_module._file_token = None
        if app_module.state is not None:
            app_module.state.shutdown()
        app_module.state = None
        self.env.stop()
        self.tmp.cleanup()

    def test_a_missing_file_gets_a_strong_token_that_is_never_logged(self) -> None:
        with (
            mock.patch.object(app_module, "log") as log,
            mock.patch.object(app_module, "log_warning") as log_warning,
        ):
            token = app_module.ensure_token_file(self.path)
        self.assertGreaterEqual(len(token), 43)  # 32 random bytes, urlsafe base64
        self.assertRegex(token, r"^[A-Za-z0-9_-]+$")
        self.assertEqual(self.path.read_text(encoding="utf-8").strip(), token)
        logged = [str(call) for call in log.call_args_list + log_warning.call_args_list]
        self.assertTrue(logged, "the generation must be reported")
        self.assertFalse([line for line in logged if token in line], "the token was logged")

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_the_file_is_private(self) -> None:
        app_module.ensure_token_file(self.path)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_the_token_is_reused_not_regenerated(self) -> None:
        first = app_module.ensure_token_file(self.path)
        self.assertEqual(app_module.ensure_token_file(self.path), first)

    def test_an_operator_written_token_is_kept(self) -> None:
        self.path.write_text("my-own-secret\n", encoding="utf-8")
        self.assertEqual(app_module.ensure_token_file(self.path), "my-own-secret")

    def test_an_empty_file_is_an_error_not_no_authentication(self) -> None:
        self.path.write_text("\n", encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            app_module.ensure_token_file(self.path)
        self.assertIn(str(self.path), str(caught.exception))

    def _boot_until_the_toolchain_check(self) -> str:
        """Runs run_app on a public address up to the check AFTER the auth
        guard: reaching it proves the guard let the bind through."""
        with (
            mock.patch("shrinkray.service.all_problems", return_value=["stop here"]),
            self.assertRaises(ValueError) as caught,
        ):
            app_module.run_app(
                Path(self.tmp.name) / "test.db",
                host="0.0.0.0",  # noqa: S104 - the public bind the token must allow
                allowed_roots=[Path(self.tmp.name)],
            )
        return str(caught.exception)

    def test_the_server_generates_the_file_and_binds(self) -> None:
        os.environ[app_module.TOKEN_FILE_ENV] = str(self.path)
        message = self._boot_until_the_toolchain_check()
        self.assertIn("toolchain", message)
        self.assertNotIn("authentication", message)
        self.assertTrue(self.path.is_file())
        self.assertEqual(app_module._configured_token(), self.path.read_text().strip())

    def test_an_explicit_token_wins_and_no_file_is_written(self) -> None:
        os.environ[AUTH_TOKEN_ENV] = TOKEN
        os.environ[app_module.TOKEN_FILE_ENV] = str(self.path)
        self._boot_until_the_toolchain_check()
        self.assertFalse(self.path.exists())
        self.assertEqual(app_module._configured_token(), TOKEN)

    def test_the_middleware_checks_the_generated_token(self) -> None:
        app_module.state = AppState(Path(self.tmp.name) / "test.db")
        app_module._file_token = "generated-token"
        client = TestClient(fast_app)
        self.assertEqual(client.get("/api/status").status_code, 401)
        ok = client.get("/api/status", headers={"Authorization": "Bearer generated-token"})
        self.assertEqual(ok.status_code, 200)

    def test_the_healthcheck_reads_the_same_source(self) -> None:
        import sys

        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
        import healthcheck

        self.path.write_text("from-the-file\n", encoding="utf-8")
        os.environ[app_module.TOKEN_FILE_ENV] = str(self.path)
        self.assertEqual(healthcheck.token(), "from-the-file")
        os.environ[AUTH_TOKEN_ENV] = TOKEN
        self.assertEqual(healthcheck.token(), TOKEN)

    def test_only_the_image_opts_in(self) -> None:
        """A native serve never generates a secret: the variable is the image's."""
        dockerfile = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text()
        self.assertIn(
            f"{app_module.TOKEN_FILE_ENV}=/data/token", dockerfile.split("FROM runtime AS dev")[0]
        )


if __name__ == "__main__":
    unittest.main()


class TestStatusPollSilence(unittest.TestCase):
    """Issue #471: the healthcheck's /api/status polls produce no transcript
    line; other /api routes still do."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop(AUTH_TOKEN_ENV, None)
        app_module.state = AppState(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        if app_module.state is not None:
            app_module.state.shutdown()
        app_module.state = None
        self.env.stop()
        self.tmp.cleanup()

    def test_status_polls_are_silent_other_routes_are_not(self) -> None:
        from loguru import logger

        captured: list[str] = []
        sink_id = logger.add(lambda message: captured.append(str(message)), level="INFO")
        try:
            client = TestClient(fast_app)
            self.assertEqual(client.get("/api/status").status_code, 200)
            self.assertEqual(client.get("/api/library").status_code, 200)
        finally:
            logger.remove(sink_id)
        text = "".join(captured)
        self.assertNotIn("GET /api/status", text, text)
        self.assertIn("GET /api/library", text, text)


class TestTokenNeverLogged(unittest.TestCase):
    """Issue #823: the token reaches no log line. It leaked through uvicorn's
    access log, which TestClient never starts: that log is switched off at the
    config seam, and test_watch_output's access_log=False pin is the test that
    fails without the fix. These tests hold the application's own lines to the
    same rule - the request line, the crash line and the refused line all
    carry the path only, never the query string."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ[AUTH_TOKEN_ENV] = TOKEN
        app_module.state = AppState(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        if app_module.state is not None:
            app_module.state.shutdown()
        app_module.state = None
        self.env.stop()
        self.tmp.cleanup()

    def _captured(self) -> tuple[list[str], int]:
        from loguru import logger

        captured: list[str] = []
        return captured, logger.add(lambda message: captured.append(str(message)), level="INFO")

    def test_the_request_line_of_a_live_update_carries_no_token(self) -> None:
        from loguru import logger

        captured, sink_id = self._captured()
        try:
            # end the stream deterministically: the generator checks the app
            # shutdown flag right after the hello frame (issue #431), so the
            # request completes instead of blocking on an open SSE connection
            app_module.state.app_shutdown.set()
            client = TestClient(fast_app)
            response = client.get("/api/events", params={"token": TOKEN})
            self.assertEqual(response.status_code, 200)
        finally:
            logger.remove(sink_id)
        text = "".join(captured)
        self.assertNotIn(TOKEN, text, text)
        # the request line is still written, without the query string
        self.assertIn("GET /api/events", text, text)

    def test_the_crash_line_carries_no_token(self) -> None:
        from loguru import logger

        captured, sink_id = self._captured()
        try:
            with mock.patch.object(app_module, "get_config", side_effect=RuntimeError("boom")):
                client = TestClient(fast_app, raise_server_exceptions=False)
                response = client.get(
                    "/api/config",
                    params={"token": TOKEN},
                    headers={"Authorization": f"Bearer {TOKEN}"},
                )
            self.assertEqual(response.status_code, 500)
        finally:
            logger.remove(sink_id)
        text = "".join(captured)
        self.assertIn("GET /api/config crashed", text, text)
        self.assertNotIn(TOKEN, text, text)

    def test_a_refused_request_is_logged_on_any_path_without_token_or_address(
        self,
    ) -> None:
        """uvicorn's access line was the operator's trace of a device trying the
        API without the token, /metrics included; with it off, the
        application's own line carries the refusal - and neither the token nor
        the client address, which can be personal data (hard invariant 11)."""
        from loguru import logger

        captured, sink_id = self._captured()
        try:
            client = TestClient(fast_app)
            wrong = "wrong-" + TOKEN
            self.assertEqual(client.get("/metrics", params={"token": wrong}).status_code, 401)
            self.assertEqual(client.get("/api/events", params={"token": wrong}).status_code, 401)
        finally:
            logger.remove(sink_id)
        text = "".join(captured)
        # the whole message, so the changelog's quoted line stays true
        self.assertRegex(text, r"GET /metrics -> 401 refused \(\d+ms\)\n")
        self.assertRegex(text, r"GET /api/events -> 401 refused \(\d+ms\)\n")
        self.assertNotIn(TOKEN, text, text)
        self.assertNotIn("testclient", text, text)


class TestEncodeWindowStatusField(unittest.TestCase):
    """Issue #434: the status payload carries the window's state."""

    def test_the_field_reflects_the_configured_window(self) -> None:
        from unittest.mock import patch

        from shrinkray import config as config_helper
        from shrinkray.server.app import _encode_window_state

        empty = config_helper.Conf({})
        configured = config_helper.Conf(
            {"app": {"encode_window_start": "09:00", "encode_window_end": "17:00"}}
        )
        with patch("shrinkray.server.app.refresh_config", return_value=empty):
            self.assertIsNone(_encode_window_state())
        with (
            patch("shrinkray.server.app.refresh_config", return_value=configured),
            patch("shrinkray.server.app.encode_window_open", return_value=True),
        ):
            self.assertEqual(_encode_window_state(), "open")
        with (
            patch("shrinkray.server.app.refresh_config", return_value=configured),
            patch("shrinkray.server.app.encode_window_open", return_value=False),
        ):
            self.assertEqual(_encode_window_state(), "closed")
