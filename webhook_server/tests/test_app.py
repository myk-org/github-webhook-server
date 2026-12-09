import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
import pytest
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from starlette.datastructures import Headers

from webhook_server import app as app_module
from webhook_server.app import (
    _SKIP_AUDIT_MAX_WORKERS,
    FASTAPI_APP,
    HTTPException,
    _record_skipped_delivery,
    _shutdown_skip_audit_pool,
    _skip_audit_pool_for,
    get_log_viewer_controller,
    healthcheck,
    require_log_server_enabled,
    status,
    websocket_log_stream,
)
from webhook_server.libs.exceptions import RepositoryNotFoundInConfigError
from webhook_server.utils.context import get_context
from webhook_server.utils.github_repository_settings import InterruptedCheckRun, InterruptedPullRequest


class TestWebhookApp:
    """Comprehensive tests for the main FastAPI webhook application."""

    @pytest.fixture
    def client(self) -> TestClient:
        """FastAPI test client."""
        return TestClient(FASTAPI_APP)

    @pytest.fixture(autouse=True)
    def reset_allowed_ips(self) -> Iterator[None]:
        """Ensure ALLOWED_IPS is empty to avoid IP gating issues during tests."""
        with patch("webhook_server.app.ALLOWED_IPS", ()):
            yield

    @pytest.fixture
    def valid_webhook_payload(self) -> dict[str, Any]:
        """Valid webhook payload for testing."""
        return {
            "repository": {"name": "test-repo", "full_name": "my-org/test-repo"},
            "action": "opened",
            "pull_request": {"number": 123, "title": "Test PR"},
        }

    @pytest.fixture
    def webhook_secret(self) -> str:
        """Test webhook secret."""
        return "test-webhook-secret"

    def create_github_signature(self, payload: str, secret: str) -> str:
        """Create a valid GitHub webhook signature."""
        signature = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
        return f"sha256={signature}"

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    def test_healthcheck_endpoint(self, client: TestClient) -> None:
        """Test the healthcheck endpoint returns success."""
        response = client.get("/webhook_server/healthcheck")
        assert response.status_code == 200
        assert response.json() == {"status": 200, "message": "Alive"}

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.app.GithubWebhook")
    def test_process_webhook_success(
        self, mock_github_webhook: Mock, client: TestClient, valid_webhook_payload: dict[str, Any], webhook_secret: str
    ) -> None:
        """Test successful webhook processing."""
        payload_json = json.dumps(valid_webhook_payload)
        signature = self.create_github_signature(payload_json, webhook_secret)
        mock_github_webhook.return_value = Mock()

        headers = {
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "test-delivery-123",
            "x-hub-signature-256": signature,
            "Content-Type": "application/json",
        }

        response = client.post("/webhook_server", content=payload_json, headers=headers)

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == 200
        assert data["message"] == "Webhook queued for processing"
        assert data["delivery_id"] == "test-delivery-123"
        assert data["event_type"] == "pull_request"

    @patch("webhook_server.app.GithubWebhook")
    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    def test_payload_skip_acknowledges_without_constructing_client(
        self,
        mock_github_webhook: MagicMock,
        client: TestClient,
        webhook_secret: str,
        valid_webhook_payload: dict[str, Any],
    ) -> None:
        """A payload-only skip must cost zero API calls AND still be auditable."""
        payload_json = json.dumps(valid_webhook_payload)
        signature = self.create_github_signature(payload_json, webhook_secret)

        headers = {
            "X-GitHub-Event": "ping",
            "X-GitHub-Delivery": "skip-delivery-abc",
            "x-hub-signature-256": signature,
            "Content-Type": "application/json",
        }

        with (
            patch("webhook_server.app.asyncio.create_task") as mock_create_task,
            patch("webhook_server.app.write_webhook_log") as mock_write_log,
        ):
            response = client.post("/webhook_server", content=payload_json, headers=headers)

        assert mock_write_log.call_count == 1
        skipped_ctx = mock_write_log.call_args.args[0]
        assert skipped_ctx.hook_id == "skip-delivery-abc"
        assert "ping" in skipped_ctx.note
        assert "skip_delivery" in skipped_ctx.workflow_steps
        step_started = datetime.fromisoformat(skipped_ctx.workflow_steps["skip_delivery"]["timestamp"])
        assert step_started <= skipped_ctx.completed_at

        assert response.status_code == 200, response.text
        data = response.json()
        assert data["status"] == 200
        assert data["message"] == "Webhook acknowledged, no processing needed"
        assert data["skip_reason"] == "ping"
        assert data["delivery_id"] == "skip-delivery-abc"

        mock_github_webhook.assert_not_called()
        mock_create_task.assert_not_called()

    @pytest.mark.parametrize(
        ("content", "headers", "expected_detail"),
        [
            pytest.param("{}", {}, "Missing X-GitHub-Event header", id="missing-event-header"),
            pytest.param(
                "invalid json",
                {"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "d-1", "Content-Type": "application/json"},
                "Invalid JSON payload",
                id="invalid-json",
            ),
            pytest.param(
                json.dumps({"action": "opened"}),
                {"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "d-1", "Content-Type": "application/json"},
                "Missing repository in payload",
                id="missing-repository",
            ),
            pytest.param(
                json.dumps({"repository": {"full_name": "org/repo"}}),
                {"X-GitHub-Event": "push", "Content-Type": "application/json"},
                "Missing repository.name in payload",
                id="missing-repo-name",
            ),
            pytest.param(
                json.dumps({"repository": {"name": "repo"}}),
                {"X-GitHub-Event": "push", "Content-Type": "application/json"},
                "Missing repository.full_name in payload",
                id="missing-repo-full-name",
            ),
        ],
    )
    @patch("webhook_server.app.Config")
    def test_process_webhook_invalid_payloads_return_400(
        self,
        mock_config: Mock,
        client: TestClient,
        content: str,
        headers: dict[str, str],
        expected_detail: str,
    ) -> None:
        """Malformed headers/JSON or missing repository metadata return HTTP 400."""
        mock_config.return_value.root_data = {"webhook-secret": None}
        response = client.post("/webhook_server", content=content, headers=headers)
        assert response.status_code == 400
        assert expected_detail in response.json()["detail"]

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    def test_process_webhook_signature_verification_failure(
        self, client: TestClient, valid_webhook_payload: dict[str, Any]
    ) -> None:
        """Test webhook processing with signature verification failure."""
        payload_json = json.dumps(valid_webhook_payload)
        headers = {
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "test-delivery-123",
            "x-hub-signature-256": "sha256=invalid",
            "Content-Type": "application/json",
        }
        response = client.post("/webhook_server", content=payload_json, headers=headers)
        assert response.status_code == 403
        assert "Request signatures didn't match" in response.json()["detail"]

    @pytest.mark.parametrize(
        "exc",
        [
            pytest.param(RepositoryNotFoundInConfigError("Repository not found in configuration"), id="repo-not-found"),
            pytest.param(ConnectionError("API connection failed"), id="connection-error"),
            pytest.param(Exception("Unexpected error"), id="unexpected-error"),
        ],
    )
    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.app.GithubWebhook")
    def test_process_webhook_background_errors_still_return_200(
        self,
        mock_github_webhook: Mock,
        client: TestClient,
        valid_webhook_payload: dict[str, Any],
        webhook_secret: str,
        exc: Exception,
    ) -> None:
        """Background task errors return 200 OK immediately to avoid GitHub webhook timeouts."""
        mock_github_webhook.side_effect = exc
        payload_json = json.dumps(valid_webhook_payload)
        headers = {
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "test-delivery-123",
            "x-hub-signature-256": self.create_github_signature(payload_json, webhook_secret),
            "Content-Type": "application/json",
        }

        response = client.post("/webhook_server", content=payload_json, headers=headers)
        assert response.status_code == 200
        assert response.json()["message"] == "Webhook queued for processing"

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    def test_process_webhook_request_body_error(self, client: TestClient) -> None:
        """Test webhook processing when request body reading fails."""
        with patch("fastapi.Request.body", side_effect=Exception("Body read error")):
            headers = {
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "test-delivery-123",
                "Content-Type": "application/json",
            }
            response = client.post("/webhook_server", content="", headers=headers)
            assert response.status_code == 400
            assert "Failed to read request body" in response.json()["detail"]

    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    def test_process_webhook_configuration_error(
        self, client: TestClient, valid_webhook_payload: dict[str, Any]
    ) -> None:
        """Test webhook processing when configuration error occurs."""
        with patch("webhook_server.app.Config", side_effect=Exception("Config error")):
            headers = {
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "test-delivery-123",
                "Content-Type": "application/json",
            }
            response = client.post("/webhook_server", content=json.dumps(valid_webhook_payload), headers=headers)
            assert response.status_code == 500
            assert "Configuration error" in response.json()["detail"]

    @patch("webhook_server.app.GithubWebhook")
    def test_process_webhook_no_webhook_secret(
        self, mock_github_webhook: Mock, client: TestClient, valid_webhook_payload: dict[str, Any]
    ) -> None:
        """Test webhook processing when no webhook secret is configured."""
        with patch("webhook_server.app.Config") as mock_config:
            mock_config.return_value.root_data.get.return_value = None
            mock_github_webhook.return_value = Mock()
            headers = {
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "test-delivery-123",
                "Content-Type": "application/json",
            }
            response = client.post("/webhook_server", content=json.dumps(valid_webhook_payload), headers=headers)
            assert response.status_code == 200

    @pytest.mark.parametrize(
        ("process_exc", "logger_method", "expected_msg"),
        [
            pytest.param(
                httpx.ConnectError("Connection failed"),
                "exception",
                "API connection error - check network connectivity",
                id="connect-error",
            ),
            pytest.param(
                RepositoryNotFoundInConfigError("Repo not found"),
                "error",
                "Repository not found in configuration",
                id="repo-not-found",
            ),
        ],
    )
    @patch("webhook_server.app.GithubWebhook")
    @patch("webhook_server.app.Config")
    def test_process_webhook_background_error_logging(
        self,
        mock_config: Mock,
        mock_webhook_cls: Mock,
        client: TestClient,
        process_exc: Exception,
        logger_method: str,
        expected_msg: str,
    ) -> None:
        """Background handler logs ConnectError and RepositoryNotFoundInConfigError appropriately."""
        mock_config.return_value.root_data = {"webhook-secret": None}
        mock_instance = mock_webhook_cls.return_value
        mock_instance.process = AsyncMock(side_effect=process_exc)
        mock_instance.cleanup = AsyncMock()

        with patch("webhook_server.app.get_logger_with_params") as mock_get_logger:
            mock_logger = mock_get_logger.return_value
            headers = {"X-GitHub-Event": "push", "Content-Type": "application/json", "X-GitHub-Delivery": "123"}
            payload = {"repository": {"name": "repo", "full_name": "org/repo"}, "ref": "refs/tags/v1.0.0"}

            captured_coro: Any = None

            def capture(coro: Any) -> MagicMock:
                nonlocal captured_coro
                captured_coro = coro
                return MagicMock()

            with (
                patch("webhook_server.app._background_tasks", set()),
                patch("webhook_server.app.asyncio.create_task", side_effect=capture),
            ):
                response = client.post("/webhook_server", content=json.dumps(payload), headers=headers)
                assert response.status_code == 200
                assert captured_coro is not None
                asyncio.run(captured_coro)

            log_fn = getattr(mock_logger, logger_method)
            log_fn.assert_called()
            assert expected_msg in log_fn.call_args[0][0]

    @patch("webhook_server.app.get_github_allowlist")
    @patch("webhook_server.app.get_cloudflare_allowlist")
    @patch("webhook_server.app.Config")
    @patch("webhook_server.app.urllib3")
    async def test_lifespan_success(
        self, mock_urllib3: Mock, mock_config: Mock, mock_cf_allowlist: Mock, mock_gh_allowlist: Mock
    ) -> None:
        """Test successful lifespan function execution."""
        mock_config.return_value.root_data = {
            "verify-github-ips": True,
            "verify-cloudflare-ips": True,
            "disable-ssl-warnings": False,
        }
        mock_gh_allowlist.return_value = ["192.30.252.0/22"]
        mock_cf_allowlist.return_value = ["103.21.244.0/22"]
        mock_client = AsyncMock()
        with patch("httpx.AsyncClient", return_value=mock_client):
            async with app_module.lifespan(FASTAPI_APP):
                pass
            mock_client.aclose.assert_called_once()

    @patch("webhook_server.app.get_github_allowlist")
    @patch("webhook_server.app.get_cloudflare_allowlist")
    @patch("webhook_server.app.Config")
    @patch("webhook_server.app.urllib3")
    async def test_lifespan_with_ssl_warnings_disabled(
        self, mock_urllib3: Mock, mock_config: Mock, mock_cf_allowlist: Mock, mock_gh_allowlist: Mock
    ) -> None:
        """Test lifespan function with SSL warnings disabled."""
        mock_config.return_value.root_data = {
            "verify-github-ips": False,
            "verify-cloudflare-ips": False,
            "disable-ssl-warnings": True,
        }
        with patch.object(app_module, "_lifespan_http_client", AsyncMock()):
            async with app_module.lifespan(FASTAPI_APP):
                pass
            mock_urllib3.disable_warnings.assert_called_once()

    @pytest.mark.parametrize(
        ("root_data", "gh_behavior", "cf_behavior", "expected_match"),
        [
            pytest.param(
                {"verify-github-ips": True, "verify-cloudflare-ips": True, "disable-ssl-warnings": False},
                ["invalid-cidr"],
                ["also-invalid"],
                "IP verification enabled but no allowlist loaded",
                id="invalid-cidrs",
            ),
            pytest.param(
                {"verify-github-ips": True, "verify-cloudflare-ips": True, "disable-ssl-warnings": False},
                Exception("GitHub API error"),
                Exception("Cloudflare API error"),
                "IP verification enabled but no allowlist loaded",
                id="both-fetch-errors",
            ),
            pytest.param(
                {"verify-github-ips": False, "verify-cloudflare-ips": True},
                None,
                Exception("Cloudflare error"),
                "Cloudflare error",
                id="cloudflare-only-fail",
            ),
            pytest.param(
                {"verify-github-ips": True, "verify-cloudflare-ips": False},
                Exception("GitHub error"),
                None,
                "GitHub error",
                id="github-only-fail",
            ),
        ],
    )
    @patch("webhook_server.app.get_github_allowlist")
    @patch("webhook_server.app.get_cloudflare_allowlist")
    @patch("webhook_server.app.Config")
    async def test_lifespan_allowlist_failures(
        self,
        mock_config: Mock,
        mock_cf_allowlist: Mock,
        mock_gh_allowlist: Mock,
        root_data: dict[str, Any],
        gh_behavior: Any,
        cf_behavior: Any,
        expected_match: str,
    ) -> None:
        """Lifespan fails closed when IP verification is enabled and allowlists fail or are empty."""
        mock_config.return_value.root_data = root_data
        if isinstance(gh_behavior, Exception):
            mock_gh_allowlist.side_effect = gh_behavior
        elif gh_behavior is not None:
            mock_gh_allowlist.return_value = gh_behavior
        if isinstance(cf_behavior, Exception):
            mock_cf_allowlist.side_effect = cf_behavior
        elif cf_behavior is not None:
            mock_cf_allowlist.return_value = cf_behavior

        with patch("httpx.AsyncClient", return_value=AsyncMock()):
            with pytest.raises(Exception, match=expected_match):
                async with app_module.lifespan(FASTAPI_APP):
                    pass

    @pytest.mark.parametrize(
        ("exists_val", "isdir_val", "expected_exc"),
        [
            pytest.param(False, False, FileNotFoundError, id="not-found"),
            pytest.param(True, False, NotADirectoryError, id="not-a-directory"),
        ],
    )
    @patch("webhook_server.app.os.path.exists")
    @patch("webhook_server.app.os.path.isdir")
    async def test_lifespan_static_files_errors(
        self,
        mock_isdir: Mock,
        mock_exists: Mock,
        exists_val: bool,
        isdir_val: bool,
        expected_exc: type[Exception],
    ) -> None:
        """Lifespan raises FileNotFoundError/NotADirectoryError on invalid static files path."""
        mock_exists.return_value = exists_val
        mock_isdir.return_value = isdir_val
        with patch("httpx.AsyncClient", return_value=AsyncMock()):
            with pytest.raises(expected_exc):
                async with app_module.lifespan(FASTAPI_APP):
                    pass

    def test_require_log_server_enabled_raises(self) -> None:
        """Test that require_log_server_enabled raises 404 when disabled."""
        with patch("webhook_server.app.LOG_SERVER_ENABLED", False):
            with pytest.raises(HTTPException) as exc:
                require_log_server_enabled()
            assert exc.value.status_code == 404
            assert "Log server is disabled" in exc.value.detail

    @pytest.mark.asyncio
    @pytest.mark.parametrize("enabled", [False, True], ids=["disabled", "enabled"])
    async def test_websocket_log_stream(self, enabled: bool) -> None:
        """Test websocket connection closes when disabled and delegates to controller when enabled."""
        mock_ws = AsyncMock()
        mock_controller = AsyncMock()
        with (
            patch("webhook_server.app.LOG_SERVER_ENABLED", enabled),
            patch("webhook_server.app.get_log_viewer_controller", return_value=mock_controller),
        ):
            if enabled:
                await websocket_log_stream(mock_ws, hook_id="123")
                mock_controller.handle_websocket.assert_called_once()
                call_args = mock_controller.handle_websocket.call_args
                assert call_args.kwargs["websocket"] == mock_ws
                assert call_args.kwargs["hook_id"] == "123"
            else:
                await websocket_log_stream(mock_ws)
                mock_ws.close.assert_called_once_with(
                    code=status.WS_1008_POLICY_VIOLATION, reason="Log server is disabled"
                )

    def test_get_log_viewer_controller_singleton(self) -> None:
        """Test singleton behavior of get_log_viewer_controller."""
        with (
            patch("webhook_server.app._log_viewer_controller_singleton", None),
            patch("webhook_server.app.LogViewerController") as mock_controller,
        ):
            c1 = get_log_viewer_controller()
            c2 = get_log_viewer_controller()
            assert c1 is c2
            assert c1 is not None
            mock_controller.assert_called_once()

    @patch("webhook_server.app.LOG_SERVER_ENABLED", True)
    def test_log_viewer_http_endpoints(self, client: TestClient) -> None:
        """Test /logs, /logs/api/entries, and /logs/api/export endpoints."""
        mock_instance = MagicMock()
        mock_instance.get_log_page = AsyncMock(return_value="<html></html>")
        mock_instance.get_log_entries = AsyncMock(return_value={"entries": []})
        mock_instance.export_logs = AsyncMock(return_value=StreamingResponse(iter([b"data"])))

        with patch("webhook_server.app._log_viewer_controller_singleton", mock_instance):
            assert client.get("/logs").status_code == 200
            entries_resp = client.get("/logs/api/entries")
            assert entries_resp.status_code == 200
            assert entries_resp.json() == {"entries": []}
            export_resp = client.get("/logs/api/export?format_type=json")
            assert export_resp.status_code == 200
            assert export_resp.content == b"data"

    @patch("webhook_server.app.Config")
    async def test_lifespan_background_tasks(self, mock_config: Mock) -> None:
        """Test waiting for background tasks during shutdown."""

        async def dummy_coro() -> None:
            await asyncio.sleep(0)

        dummy_task = asyncio.create_task(dummy_coro())
        mock_config.return_value.root_data = {"verify-github-ips": False, "verify-cloudflare-ips": False}

        with (
            patch("webhook_server.app._background_tasks", {dummy_task}),
            patch("httpx.AsyncClient", return_value=AsyncMock()),
        ):
            async with app_module.lifespan(FASTAPI_APP):
                pass

        assert dummy_task.done()

    @patch("webhook_server.app.Config")
    async def test_lifespan_background_tasks_timeout(self, mock_config: Mock) -> None:
        """Test cancelling background tasks on shutdown timeout."""
        mock_task = Mock()
        mock_config.return_value.root_data = {"verify-github-ips": False, "verify-cloudflare-ips": False}

        with (
            patch("webhook_server.app._background_tasks", {mock_task}),
            patch("httpx.AsyncClient", return_value=AsyncMock()),
            patch("asyncio.wait", new_callable=AsyncMock) as mock_wait,
        ):
            mock_wait.side_effect = [(set(), {mock_task}), (set(), set())]
            async with app_module.lifespan(FASTAPI_APP):
                pass
            assert mock_wait.call_count == 2
            mock_task.cancel.assert_called_once()

    @patch("webhook_server.app.Config")
    @patch("webhook_server.app.claim_startup_recovery_manifest")
    @patch("webhook_server.app.recover_interrupted_pull_requests", new_callable=AsyncMock)
    async def test_lifespan_claims_startup_recovery_manifest(
        self, mock_recover: AsyncMock, mock_claim: Mock, mock_config: Mock
    ) -> None:
        """lifespan claims the recovery manifest and registers one named recovery task in _background_tasks."""
        item = InterruptedPullRequest(
            repository="org/repo", pr_number=7, head_sha="abc123", checks=[InterruptedCheckRun("tox", 5)]
        )
        claimed_path = "/tmp/webhook-startup-recovery.json.claimed-123"  # pragma: allowlist secret
        mock_claim.return_value = (claimed_path, [item])
        mock_config.return_value.root_data = {"verify-github-ips": False, "verify-cloudflare-ips": False}
        background_tasks: set[asyncio.Task[None]] = set()

        with (
            patch("webhook_server.app._background_tasks", background_tasks),
            patch("httpx.AsyncClient", return_value=AsyncMock()),
        ):
            async with app_module.lifespan(FASTAPI_APP):
                mock_claim.assert_called_once()
                assert len(background_tasks) == 1
                assert next(iter(background_tasks)).get_name() == "startup-recovery"

            mock_recover.assert_awaited_once_with([item], manifest_path=claimed_path)

    @patch("webhook_server.app.Config")
    @patch("webhook_server.app.claim_startup_recovery_manifest", return_value=(None, []))
    @patch("webhook_server.app.recover_interrupted_pull_requests", new_callable=AsyncMock)
    async def test_lifespan_empty_manifest_noops(
        self, mock_recover: AsyncMock, mock_claim: Mock, mock_config: Mock
    ) -> None:
        """An empty claimed manifest schedules no recovery task at all."""
        mock_config.return_value.root_data = {"verify-github-ips": False, "verify-cloudflare-ips": False}
        background_tasks: set[asyncio.Task[None]] = set()

        with (
            patch("webhook_server.app._background_tasks", background_tasks),
            patch("httpx.AsyncClient", return_value=AsyncMock()),
        ):
            async with app_module.lifespan(FASTAPI_APP):
                pass

        mock_claim.assert_called_once()
        mock_recover.assert_not_awaited()
        assert background_tasks == set()

    @patch("webhook_server.app.Config")
    async def test_lifespan_log_viewer_shutdown(self, mock_config: Mock) -> None:
        """Test LogViewerController shutdown in lifespan."""
        mock_config.return_value.root_data = {"verify-github-ips": False, "verify-cloudflare-ips": False}
        mock_controller = AsyncMock()
        with (
            patch("webhook_server.app._log_viewer_controller_singleton", mock_controller),
            patch("httpx.AsyncClient", return_value=AsyncMock()),
        ):
            async with app_module.lifespan(FASTAPI_APP):
                pass
            mock_controller.shutdown.assert_called_once()

    @patch("webhook_server.app.MCP_SERVER_ENABLED", True)
    @patch("webhook_server.app.Config")
    async def test_lifespan_mcp_init(self, mock_config: Mock) -> None:
        """Test MCP session manager initialization and shutdown in lifespan."""
        mock_config.return_value.root_data = {"verify-github-ips": False, "verify-cloudflare-ips": False}
        entered = exited = 0

        @contextlib.asynccontextmanager
        async def _fake_run() -> Any:
            nonlocal entered, exited
            entered += 1
            try:
                yield
            finally:
                exited += 1

        mock_session_manager = Mock()
        mock_session_manager.run.side_effect = _fake_run
        mock_mcp_instance = Mock(session_manager=mock_session_manager)
        mock_security_settings = Mock()
        mock_security_cls = Mock(return_value=mock_security_settings)

        with (
            patch("webhook_server.app.mcp", mock_mcp_instance),
            patch("webhook_server.app._mcp_transport_security_cls", mock_security_cls),
            patch("webhook_server.app.mcp_session_manager", None),
            patch("httpx.AsyncClient", return_value=AsyncMock()),
        ):
            async with app_module.lifespan(FASTAPI_APP):
                mock_security_cls.assert_called_once_with(enable_dns_rebinding_protection=False)
                mock_mcp_instance.streamable_http_app.assert_called_once_with(
                    streamable_http_path="/mcp",
                    json_response=True,
                    stateless_http=True,
                    transport_security=mock_security_settings,
                )
                assert (entered, exited) == (1, 0)
                assert app_module.mcp_session_manager is mock_session_manager

            assert exited == 1
            assert app_module.mcp_session_manager is None

    @pytest.mark.parametrize("fail_phase", ["streamable_http_app", "session_manager_run"])
    @patch("webhook_server.app.MCP_SERVER_ENABLED", True)
    @patch("webhook_server.app.Config")
    async def test_lifespan_mcp_init_failure_does_not_raise(self, mock_config: Mock, fail_phase: str) -> None:
        """MCP init or session_manager.run failure must not block lifespan and must reset mcp_session_manager."""
        mock_config.return_value.root_data = {"verify-github-ips": False, "verify-cloudflare-ips": False}
        mock_mcp_instance = Mock()
        if fail_phase == "streamable_http_app":
            mock_mcp_instance.streamable_http_app.side_effect = RuntimeError("MCP session manager boom")
        else:

            @contextlib.asynccontextmanager
            async def _failing_run() -> Any:
                raise RuntimeError("session_manager.run boom")
                yield  # pragma: no cover

            mock_session_manager = Mock()
            mock_session_manager.run.side_effect = _failing_run
            mock_mcp_instance.session_manager = mock_session_manager

        with (
            patch("webhook_server.app.mcp", mock_mcp_instance),
            patch("webhook_server.app._mcp_transport_security_cls", Mock(return_value=Mock())),
            patch("webhook_server.app.mcp_session_manager", Mock()),
            patch("httpx.AsyncClient", return_value=AsyncMock()),
        ):
            async with app_module.lifespan(FASTAPI_APP):
                assert healthcheck() == {"status": 200, "message": "Alive"}
                assert app_module.mcp_session_manager is None
            assert app_module.mcp_session_manager is None

    @patch("webhook_server.app.MCP_SERVER_ENABLED", True)
    @patch("webhook_server.app.Config")
    async def test_lifespan_mcp_init_closes_exit_stack_on_partial_failure(self, mock_config: Mock) -> None:
        """Failure after entering session_manager.run() must close AsyncExitStack and reset mcp_session_manager."""
        mock_config.return_value.root_data = {"verify-github-ips": False, "verify-cloudflare-ips": False}
        entered = exited = 0

        @contextlib.asynccontextmanager
        async def _fake_run() -> Any:
            nonlocal entered, exited
            entered += 1
            try:
                yield
            finally:
                exited += 1

        mock_session_manager = Mock()
        mock_session_manager.run.side_effect = _fake_run
        mock_mcp_instance = Mock(session_manager=mock_session_manager)
        real_info = app_module.LOGGER.info

        def _boom_after_enter(msg: object, *args: object, **kwargs: Any) -> None:
            if msg == "MCP session manager initialized in lifespan":
                raise RuntimeError("boom after enter_async_context")
            real_info(msg, *args, **kwargs)

        with (
            patch("webhook_server.app.mcp", mock_mcp_instance),
            patch("webhook_server.app._mcp_transport_security_cls", Mock(return_value=Mock())),
            patch("webhook_server.app.mcp_session_manager", None),
            patch.object(app_module.LOGGER, "info", side_effect=_boom_after_enter),
            patch("httpx.AsyncClient", return_value=AsyncMock()),
        ):
            async with app_module.lifespan(FASTAPI_APP):
                assert healthcheck() == {"status": 200, "message": "Alive"}
                assert (entered, exited) == (1, 1)
                assert app_module.mcp_session_manager is None
            assert app_module.mcp_session_manager is None

    @patch("webhook_server.app.MCP_SERVER_ENABLED", True)
    @patch("webhook_server.app.Config")
    async def test_lifespan_mcp_restart_recreates_session_manager(self, mock_config: Mock) -> None:
        """Second lifespan start after shutdown must recreate and run a fresh MCP session manager."""
        mock_config.return_value.root_data = {"verify-github-ips": False, "verify-cloudflare-ips": False}
        created_managers: list[Mock] = []
        lifecycle_events: list[tuple[int, str]] = []
        mock_mcp_instance = Mock(session_manager=None)

        def _make_streamable_app(**_kwargs: Any) -> Mock:
            idx = len(created_managers)

            @contextlib.asynccontextmanager
            async def _fake_run() -> Any:
                lifecycle_events.append((idx, "enter"))
                try:
                    yield
                finally:
                    lifecycle_events.append((idx, "exit"))

            session_manager = Mock()
            session_manager.run.side_effect = _fake_run
            created_managers.append(session_manager)
            mock_mcp_instance.session_manager = session_manager
            return Mock()

        mock_mcp_instance.streamable_http_app.side_effect = _make_streamable_app

        with (
            patch("webhook_server.app.mcp", mock_mcp_instance),
            patch("webhook_server.app._mcp_transport_security_cls", Mock(side_effect=lambda **kw: Mock(**kw))),
            patch("webhook_server.app.mcp_session_manager", None),
            patch("httpx.AsyncClient", return_value=AsyncMock()),
        ):
            async with app_module.lifespan(FASTAPI_APP):
                assert app_module.mcp_session_manager is created_managers[0]
                assert lifecycle_events == [(0, "enter")]
            assert app_module.mcp_session_manager is None
            assert lifecycle_events == [(0, "enter"), (0, "exit")]

            async with app_module.lifespan(FASTAPI_APP):
                assert app_module.mcp_session_manager is created_managers[1]
                assert created_managers[1] is not created_managers[0]
                assert lifecycle_events == [(0, "enter"), (0, "exit"), (1, "enter")]
            assert app_module.mcp_session_manager is None
            assert lifecycle_events == [(0, "enter"), (0, "exit"), (1, "enter"), (1, "exit")]


class TestWebhookConstructionThreading:
    """GithubWebhook construction must never run on the event loop."""

    PAYLOAD: dict[str, Any] = {
        "action": "opened",
        "repository": {"name": "repo", "full_name": "org/repo"},
        "sender": {"login": "someone"},
    }
    WORKER_TIMEOUT: float = 2.0

    @classmethod
    def _request(cls) -> Mock:
        request = Mock()
        request.headers = Headers({"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "d-1"})
        request.body = AsyncMock(return_value=json.dumps(cls.PAYLOAD).encode())
        request.app = app_module.FASTAPI_APP
        return request

    @classmethod
    def _constructor(cls, recorded: dict[str, Any], release: threading.Event, block: bool) -> Any:
        def _build(**kwargs: Any) -> Mock:
            recorded["thread"] = threading.get_ident()
            recorded["started"].set()
            if block:
                release.wait(timeout=cls.WORKER_TIMEOUT)
            instance = Mock()
            instance.process = AsyncMock()
            instance.cleanup = AsyncMock()
            recorded["instance"] = instance
            return instance

        return _build

    @classmethod
    async def _submit(cls) -> asyncio.Task[Any]:
        before = set(app_module._background_tasks)
        response = await app_module.process_webhook(cls._request())
        assert response.status_code == 200
        new_tasks = [task for task in app_module._background_tasks if task not in before]
        assert len(new_tasks) == 1, f"expected one background task, got {len(new_tasks)}"
        return new_tasks[0]

    @classmethod
    async def _drain(cls, task: asyncio.Task[Any]) -> None:
        await asyncio.wait_for(asyncio.shield(task), timeout=5)

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.app.verify_signature")
    @patch("webhook_server.app.GithubWebhook")
    async def test_constructor_runs_off_the_event_loop(self, mock_webhook_cls: Mock, mock_signature: Mock) -> None:
        """The constructor must run on a worker thread, not the loop thread."""
        recorded: dict[str, Any] = {"started": threading.Event()}
        release = threading.Event()
        release.set()
        mock_webhook_cls.side_effect = self._constructor(recorded, release, block=False)

        loop_thread = threading.get_ident()
        task = await self._submit()
        try:
            await self._drain(task)
        finally:
            task.cancel()

        assert recorded["thread"] != loop_thread, "GithubWebhook construction ran on the event loop"
        assert recorded["instance"].cleanup.await_count == 1

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.app.verify_signature")
    @patch("webhook_server.app.GithubWebhook")
    async def test_event_loop_stays_responsive_during_construction(
        self, mock_webhook_cls: Mock, mock_signature: Mock
    ) -> None:
        """A constructor blocked in a worker must not stop the loop from running tasks."""
        recorded: dict[str, Any] = {"started": threading.Event()}
        release = threading.Event()
        mock_webhook_cls.side_effect = self._constructor(recorded, release, block=True)

        task = await self._submit()
        try:
            for _ in range(10_000):
                if recorded["started"].is_set():
                    break
                await asyncio.sleep(0)
            assert recorded["started"].is_set(), "constructor never started"

            for _ in range(50):
                await asyncio.sleep(0)

            assert "instance" not in recorded, "event loop was blocked behind the constructor"
            release.set()
            await self._drain(task)
        finally:
            task.cancel()
            release.set()

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.app.verify_signature")
    @patch("webhook_server.app.GithubWebhook")
    async def test_cancelled_handler_cleans_up_orphaned_constructor(
        self, mock_webhook_cls: Mock, mock_signature: Mock
    ) -> None:
        """Cancelling mid-construction must still collect and clean up the instance."""
        recorded: dict[str, Any] = {"started": threading.Event()}
        release = threading.Event()
        mock_webhook_cls.side_effect = self._constructor(recorded, release, block=True)

        task = await self._submit()
        for _ in range(10_000):
            if recorded["started"].is_set():
                break
            await asyncio.sleep(0)
        assert recorded["started"].is_set(), "constructor never started"

        task.cancel()
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await task

        instance = recorded.get("instance")
        assert instance is not None, "orphaned constructor never completed"
        instance.cleanup.assert_awaited()
        instance.process.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_constructor_pool_is_bounded(self) -> None:
        """Constructor workers are capped so a webhook burst cannot spawn them unbounded."""
        pool = app_module._webhook_init_pool_for(self._request())
        assert pool._max_workers == app_module.WEBHOOK_INIT_MAX_WORKERS

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.app.verify_signature")
    @patch("webhook_server.app.GithubWebhook")
    async def test_constructor_inherits_webhook_context(self, mock_webhook_cls: Mock, mock_signature: Mock) -> None:
        """The worker must see the handler's contextvars."""
        seen: dict[str, Any] = {}

        def _constructor(**kwargs: Any) -> Mock:
            seen["ctx"] = get_context()
            instance = Mock()
            instance.process = AsyncMock()
            instance.cleanup = AsyncMock()
            return instance

        mock_webhook_cls.side_effect = _constructor

        task = await self._submit()
        await self._drain(task)

        assert seen["ctx"] is not None, "webhook context was lost in the worker - ctx would be None"
        assert seen["ctx"].hook_id == "d-1"

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"WEBHOOK_SERVER_DATA_DIR": "webhook_server/tests/manifests"})
    @patch("webhook_server.app.verify_signature")
    @patch("webhook_server.app.GithubWebhook")
    async def test_capacity_returns_503_so_github_retries(self, mock_webhook_cls: Mock, mock_signature: Mock) -> None:
        """At capacity the endpoint must reject with 503, never answer 200 and drop."""
        with patch.object(app_module, "try_admit_constructor", return_value=False):
            before = set(app_module._background_tasks)
            response = await app_module.process_webhook(self._request())

        assert response.status_code == 503
        mock_webhook_cls.assert_not_called()
        assert app_module._background_tasks == before

    @pytest.mark.asyncio
    async def test_admission_counts_constructors_not_background_tasks(self) -> None:
        """The reservation must bound constructors, not handler tasks."""
        app_module._constructors_in_flight = 0
        assert app_module.try_admit_constructor() is True
        assert app_module._constructors_in_flight == 1

        decoy = MagicMock()
        app_module._background_tasks.add(decoy)
        try:
            assert app_module.try_admit_constructor() is True
            assert app_module._constructors_in_flight == 2
        finally:
            app_module._background_tasks.discard(decoy)

        app_module.release_constructor_slot()
        app_module.release_constructor_slot()
        assert app_module._constructors_in_flight == 0

        with patch.object(app_module, "WEBHOOK_INIT_MAX_PENDING", 1):
            assert app_module.try_admit_constructor() is True
            assert app_module.try_admit_constructor() is False
            app_module.release_constructor_slot()

    @pytest.mark.asyncio
    async def test_each_app_instance_owns_its_own_pool(self) -> None:
        """One instance's shutdown must not retire another instance's pool."""
        first, second = Mock(), Mock()
        first.state = Mock(spec=[])
        second.state = Mock(spec=[])
        first_request, second_request = Mock(), Mock()
        first_request.app = first
        second_request.app = second

        first_pool = app_module._webhook_init_pool_for(first_request)
        second_pool = app_module._webhook_init_pool_for(second_request)

        assert first_pool is not second_pool
        first_pool.shutdown(wait=False, cancel_futures=True)
        assert second_pool.submit(lambda: 1).result(timeout=5) == 1

    @pytest.mark.asyncio
    async def test_lifespan_retires_the_pools_of_the_app_it_owns(self) -> None:
        """Shutdown must read _app.state, not FASTAPI_APP.state."""
        owned_app, other_app = Mock(), Mock()
        owned_app.state = Mock()
        other_app.state = Mock()
        owned_pool = app_module._new_webhook_init_pool()
        other_pool = app_module._new_webhook_init_pool()
        owned_app.state.webhook_init_pool = owned_pool
        other_app.state.webhook_init_pool = other_pool

        try:
            async with app_module.lifespan(owned_app):
                pass
        except Exception:  # pragma: no cover
            pass

        assert owned_pool._shutdown is True
        assert owned_app.state.webhook_init_pool is None
        assert other_pool._shutdown is False
        assert other_pool.submit(lambda: 1).result(timeout=5) == 1
        other_pool.shutdown(wait=False, cancel_futures=True)

    @pytest.mark.asyncio
    async def test_reservation_released_when_handler_cancelled_before_running(self) -> None:
        """A handler cancelled before its body runs must still return its slot."""
        app_module._constructors_in_flight = 0
        reservation = app_module.ConstructorReservation()
        assert app_module.try_admit_constructor() is True

        task = asyncio.create_task(asyncio.sleep(0))
        task.add_done_callback(lambda _done: reservation.release())
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)

        assert app_module._constructors_in_flight == 0

    @pytest.mark.asyncio
    async def test_reservation_release_is_idempotent(self) -> None:
        """Double release must not free a slot another webhook now owns."""
        app_module._constructors_in_flight = 0
        reservation = app_module.ConstructorReservation()
        assert app_module.try_admit_constructor() is True

        reservation.release()
        assert app_module.try_admit_constructor() is True
        assert app_module._constructors_in_flight == 1

        reservation.release()
        reservation.release()
        assert app_module._constructors_in_flight == 1
        app_module._constructors_in_flight = 0


class TestSkipAuditPool:
    """Skipped-delivery writes must not share workers with accepted webhook work."""

    @staticmethod
    def _dummy_app() -> Any:
        class _App:
            class state:  # noqa: N801
                pass

        return _App()

    @pytest.mark.asyncio
    async def test_pool_is_separate_reused_and_bounded(self) -> None:
        """Pool is separate from the default executor, reused per app, and bounded."""
        app = self._dummy_app()
        pool = _skip_audit_pool_for(app)

        assert isinstance(pool, ThreadPoolExecutor)
        assert pool is not asyncio.get_running_loop()._default_executor
        assert pool is _skip_audit_pool_for(app)
        assert app.state.skip_audit_pool is pool
        assert pool._max_workers == _SKIP_AUDIT_MAX_WORKERS

    @pytest.mark.asyncio
    async def test_shutdown_drains_pending_writes(self) -> None:
        """A write queued at shutdown must still run: GitHub already saw its 200."""
        app = self._dummy_app()
        pool = _skip_audit_pool_for(app)
        done = threading.Event()

        def _write() -> None:
            time.sleep(0.05)
            done.set()

        pool.submit(_write)
        await _shutdown_skip_audit_pool(app)

        assert done.is_set(), "shutdown abandoned a queued audit write"
        assert app.state.skip_audit_pool is None

    @pytest.mark.asyncio
    async def test_shutdown_does_not_block_the_event_loop(self) -> None:
        """shutdown(wait=True) on a slow write must not freeze the loop."""
        app = self._dummy_app()
        pool = _skip_audit_pool_for(app)
        ticks = 0

        async def _keep_ticking() -> None:
            nonlocal ticks
            while True:
                await asyncio.sleep(0.005)
                ticks += 1

        pool.submit(time.sleep, 0.3)
        ticker = asyncio.create_task(_keep_ticking())
        await _shutdown_skip_audit_pool(app)
        ticker.cancel()

        assert ticks > 0, "the event loop was blocked for the whole shutdown"

    @pytest.mark.asyncio
    async def test_stalled_drain_times_out_and_abandons(self, monkeypatch: Any) -> None:
        """A stalled drain times out and clears the pool reference."""
        monkeypatch.setattr("webhook_server.app._SKIP_AUDIT_SHUTDOWN_TIMEOUT", 0.05)
        app = self._dummy_app()
        pool = _skip_audit_pool_for(app)
        started = threading.Event()
        release = threading.Event()

        def _wedged() -> None:
            started.set()
            release.wait(5)

        pool.submit(_wedged)
        assert started.wait(5)

        try:
            await _shutdown_skip_audit_pool(app)
        finally:
            release.set()

        assert app.state.skip_audit_pool is None

    @pytest.mark.asyncio
    async def test_cancellation_propagates_but_still_cleans_up(self) -> None:
        """A cancelled shutdown re-raises CancelledError and still cleans up pool state."""
        app = self._dummy_app()
        pool = _skip_audit_pool_for(app)
        release = threading.Event()
        pool.submit(release.wait, 5)

        task = asyncio.create_task(_shutdown_skip_audit_pool(app))
        await asyncio.sleep(0)
        task.cancel()
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)

        assert app.state.skip_audit_pool is None

    @pytest.mark.asyncio
    async def test_cancellation_does_not_discard_queued_writes(self) -> None:
        """Queued writes for already-acknowledged deliveries must still run after cancel."""
        app = self._dummy_app()
        pool = _skip_audit_pool_for(app)
        release = threading.Event()
        ran: list[int] = []
        queued_done = threading.Event()

        def _occupy() -> None:
            release.wait(5)

        def _queued(index: int) -> None:
            ran.append(index)
            if len(ran) >= 1:
                queued_done.set()

        for _ in range(_SKIP_AUDIT_MAX_WORKERS):
            pool.submit(_occupy)
        await asyncio.to_thread(lambda: None)
        for index in range(_SKIP_AUDIT_MAX_WORKERS + 2):
            pool.submit(_queued, index)

        task = asyncio.create_task(_shutdown_skip_audit_pool(app))
        await asyncio.sleep(0)
        task.cancel()
        release.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)

        assert await asyncio.to_thread(queued_done.wait, 5)
        assert len(ran) == _SKIP_AUDIT_MAX_WORKERS + 2

    @pytest.mark.asyncio
    async def test_skip_record_during_shutdown_does_not_raise(self) -> None:
        """A real skip racing a real shutdown must not surface as an exception."""
        app = self._dummy_app()
        pool = _skip_audit_pool_for(app)
        release = threading.Event()
        pool.submit(release.wait, 5)

        shutdown = asyncio.create_task(_shutdown_skip_audit_pool(app))
        await asyncio.sleep(0.01)

        with patch("webhook_server.app.write_webhook_log") as mock_write:
            await _record_skipped_delivery(
                app=app,
                delivery_id="d-race",
                event_type="check_run",
                hook_data={"repository": {"name": "r", "full_name": "o/r"}},
                skip_reason="check_run (action=created, skipped)",
            )
        mock_write.assert_not_called()

        release.set()
        await asyncio.wait_for(shutdown, timeout=5)

    @pytest.mark.asyncio
    async def test_records_again_after_the_pool_is_recreated(self) -> None:
        """Recreating the pool clears the stopping flag so deliveries are recorded again."""
        app = self._dummy_app()
        _skip_audit_pool_for(app)
        app.state.skip_audit_stopping = True
        app.state.skip_audit_pool = None

        _skip_audit_pool_for(app)
        assert app.state.skip_audit_stopping is False

        with patch("webhook_server.app.write_webhook_log") as mock_write:
            await _record_skipped_delivery(
                app=app,
                delivery_id="d-after",
                event_type="check_run",
                hook_data={"repository": {"name": "r", "full_name": "o/r"}},
                skip_reason="check_run (action=created, skipped)",
            )
        assert mock_write.call_count == 1

    @pytest.mark.asyncio
    async def test_pool_reference_is_cleared_after_the_drain_not_before(self) -> None:
        """Pool reference remains visible during drain so concurrent requests don't spawn a second pool."""
        app = self._dummy_app()
        pool = _skip_audit_pool_for(app)
        observed: list[Any] = []
        done = threading.Event()

        def _write() -> None:
            time.sleep(0.2)
            done.set()

        pool.submit(_write)

        async def _peek() -> None:
            await asyncio.sleep(0.05)
            observed.append(getattr(app.state, "skip_audit_pool", None))

        await asyncio.gather(_shutdown_skip_audit_pool(app), _peek())

        assert observed[0] is pool
        assert done.is_set()
