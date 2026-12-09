"""Tests for webhook_server.utils.app_utils module."""

import datetime
import hashlib
import hmac
import ipaddress
from datetime import UTC, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from fastapi import HTTPException

from webhook_server.utils.app_utils import (
    format_duration,
    gate_by_allowlist_ips,
    get_cloudflare_allowlist,
    get_github_allowlist,
    log_webhook_summary,
    parse_datetime_string,
    verify_signature,
)
from webhook_server.utils.context import WebhookContext


class TestVerifySignature:
    """Test suite for verify_signature function."""

    def test_verify_signature_valid(self) -> None:
        """Test verify_signature succeeds with a valid HMAC-SHA256 signature."""
        payload_body = b"test payload"
        secret_token = "test_secret"  # pragma: allowlist secret
        expected_signature = (
            "sha256=" + hmac.new(secret_token.encode("utf-8"), msg=payload_body, digestmod=hashlib.sha256).hexdigest()
        )
        verify_signature(payload_body, secret_token, signature_header=expected_signature)

    @pytest.mark.parametrize(
        ("signature_header", "expected_detail"),
        [
            pytest.param(None, "x-hub-signature-256 header is missing", id="missing-header"),
            pytest.param("sha256=invalid_signature", "Request signatures didn't match", id="invalid-signature"),
        ],
    )
    def test_verify_signature_rejected(self, signature_header: str | None, expected_detail: str) -> None:
        """Test verify_signature raises HTTP 403 when header is missing or mismatched."""
        with pytest.raises(HTTPException) as exc_info:
            verify_signature(
                b"test payload", "test_secret", signature_header=signature_header
            )  # pragma: allowlist secret

        assert exc_info.value.status_code == 403
        assert expected_detail in exc_info.value.detail


class TestParseDatetimeString:
    """Test suite for parse_datetime_string function."""

    @pytest.mark.parametrize(
        ("value", "expect_none"),
        [
            pytest.param(None, True, id="none"),
            pytest.param("", True, id="empty"),
            pytest.param("2024-01-01T12:00:00Z", False, id="iso-z"),
            pytest.param("2024-01-01T12:00:00+00:00", False, id="iso-offset"),
        ],
    )
    def test_parse_datetime_string_valid(self, value: str | None, expect_none: bool) -> None:
        """Test parse_datetime_string handles None/empty and valid ISO 8601 strings."""
        result = parse_datetime_string(value, "test_field")
        if expect_none:
            assert result is None
        else:
            assert isinstance(result, datetime.datetime)
            assert (result.year, result.month, result.day) == (2024, 1, 1)

    def test_parse_datetime_string_invalid_format(self) -> None:
        """Test parse_datetime_string raises HTTP 400 on invalid format."""
        with pytest.raises(HTTPException) as exc_info:
            parse_datetime_string("invalid-datetime-format", "test_field")

        assert exc_info.value.status_code == 400
        assert "Invalid test_field format" in exc_info.value.detail
        assert "Expected ISO 8601 format" in exc_info.value.detail


@pytest.mark.parametrize(
    ("duration_ms", "expected"),
    [
        pytest.param(0, "0ms", id="zero"),
        pytest.param(500, "500ms", id="ms"),
        pytest.param(1000, "1s", id="exact-s"),
        pytest.param(5123, "5s123ms", id="s-and-ms"),
        pytest.param(60000, "1m", id="exact-m"),
        pytest.param(125000, "2m5s", id="m-and-s"),
        pytest.param(3600000, "1h", id="exact-h"),
        pytest.param(5700000, "1h35m", id="h-and-m"),
    ],
)
def test_format_duration(duration_ms: int, expected: str) -> None:
    """Test format_duration across ms, seconds, minutes, and hours."""
    assert format_duration(duration_ms) == expected


class TestLogWebhookSummary:
    """Test suite for log_webhook_summary function."""

    @pytest.mark.parametrize(
        ("step_mode", "success", "expected_tokens"),
        [
            pytest.param("completed", True, ["[SUCCESS]", "PR#42", "webhook_routing:completed(2s)"], id="completed"),
            pytest.param("incomplete", False, ["[FAILED]", "webhook_routing:started(incomplete)"], id="incomplete"),
            pytest.param("missing_status", True, ["bad_step:unknown(incomplete)"], id="missing-status"),
        ],
    )
    def test_log_webhook_summary_step_states(
        self,
        step_mode: str,
        success: bool,
        expected_tokens: list[str],
    ) -> None:
        """Test log_webhook_summary formats completed, incomplete, and malformed steps."""
        start_time = datetime.datetime(2024, 1, 15, 10, 0, 0, tzinfo=UTC)
        with patch("webhook_server.utils.context.datetime") as mock_dt:
            mock_dt.now.return_value = start_time
            ctx = WebhookContext(
                hook_id="test-hook",
                event_type="pull_request",
                repository="owner/repo",
                repository_full_name="owner/repo",
                pr_number=42 if step_mode == "completed" else None,
            )
            if step_mode == "completed":
                ctx.start_step("webhook_routing")
                mock_dt.now.return_value = start_time + timedelta(seconds=2)
                ctx.complete_step("webhook_routing")
            elif step_mode == "incomplete":
                ctx.start_step("webhook_routing")
            else:
                ctx.workflow_steps["bad_step"] = {"timestamp": start_time.isoformat()}

        ctx.completed_at = start_time + timedelta(seconds=5)
        ctx.success = success
        mock_logger = Mock()

        log_webhook_summary(ctx, mock_logger, "[TEST]")

        mock_logger.info.assert_called_once()
        log_message = mock_logger.info.call_args[0][0]
        for token in expected_tokens:
            assert token in log_message

    def test_log_webhook_summary_raises_when_not_completed(self) -> None:
        """Test log_webhook_summary raises ValueError when completed_at is None."""
        ctx = WebhookContext(
            hook_id="test-hook-4",
            event_type="push",
            repository="owner/repo",
            repository_full_name="owner/repo",
        )
        with pytest.raises(ValueError, match="Context completed_at is None"):
            log_webhook_summary(ctx, Mock(), "[TEST]")


class TestAllowlistAndIpGating:
    """Tests for GitHub/Cloudflare allowlist fetching and IP gating."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("fetcher", "payload", "expected"),
        [
            pytest.param(
                get_github_allowlist,
                {"hooks": ["192.30.252.0/22", "185.199.108.0/22"]},
                ["192.30.252.0/22", "185.199.108.0/22"],
                id="github",
            ),
            pytest.param(
                get_cloudflare_allowlist,
                {"result": {"ipv4_cidrs": ["103.21.244.0/22"], "ipv6_cidrs": ["2400:cb00::/32"]}},
                ["103.21.244.0/22", "2400:cb00::/32"],
                id="cloudflare",
            ),
        ],
    )
    async def test_fetch_allowlist_success(
        self,
        fetcher: Any,
        payload: dict[str, Any],
        expected: list[str],
    ) -> None:
        """Test GitHub and Cloudflare allowlist fetchers extract expected CIDRs."""
        mock_response = Mock()
        mock_response.json.return_value = payload
        mock_response.raise_for_status.return_value = None
        async_client = AsyncMock()
        async_client.get.return_value = mock_response

        assert await fetcher(async_client) == expected
        async_client.get.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fetcher", [get_github_allowlist, get_cloudflare_allowlist], ids=["github", "cloudflare"])
    @pytest.mark.parametrize(
        ("error_kind", "expected_exc"),
        [
            pytest.param("request", httpx.RequestError, id="request-error"),
            pytest.param("http", httpx.HTTPStatusError, id="http-status-error"),
            pytest.param("unexpected", RuntimeError, id="unexpected-error"),
        ],
    )
    async def test_fetch_allowlist_errors(
        self,
        fetcher: Any,
        error_kind: str,
        expected_exc: type[Exception],
    ) -> None:
        """Test allowlist fetchers propagate request, HTTP status, and unexpected errors."""
        async_client = AsyncMock()
        if error_kind == "request":
            async_client.get.side_effect = httpx.RequestError("Network error")
        elif error_kind == "http":
            req = httpx.Request("GET", "https://example.com/ips")
            resp = httpx.Response(500, request=req)
            mock_response = Mock()
            mock_response.raise_for_status.side_effect = httpx.HTTPStatusError("HTTP Error", request=req, response=resp)
            async_client.get.return_value = mock_response
        else:
            async_client.get.side_effect = RuntimeError("Unexpected error")

        with pytest.raises(expected_exc):
            await fetcher(async_client)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "allowed_ips",
        [
            pytest.param((ipaddress.ip_network("127.0.0.1/32"),), id="matching-cidr"),
            pytest.param((), id="empty-allowlist"),
        ],
    )
    async def test_gate_by_allowlist_ips_allowed(
        self,
        allowed_ips: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
    ) -> None:
        """Test gate_by_allowlist_ips allows matching IPs and passes through empty allowlists."""
        request = Mock()
        request.client = Mock(host="127.0.0.1")
        await gate_by_allowlist_ips(request, allowed_ips)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("client_host", "expected_msg"),
        [
            pytest.param("127.0.0.1", "not a valid ip in allowlist", id="forbidden-ip"),
            pytest.param(None, "Could not determine client IP address", id="missing-client"),
            pytest.param("not-an-ip", "Could not parse client IP address", id="invalid-ip"),
        ],
    )
    async def test_gate_by_allowlist_ips_rejected(self, client_host: str | None, expected_msg: str) -> None:
        """Test gate_by_allowlist_ips rejects forbidden, missing, and malformed client IPs."""
        request = Mock()
        request.client = None if client_host is None else Mock(host=client_host)
        allowed_ips = (ipaddress.ip_network("10.0.0.0/8"),)

        with pytest.raises(HTTPException) as exc_info:
            await gate_by_allowlist_ips(request, allowed_ips)
        assert expected_msg in exc_info.value.detail
