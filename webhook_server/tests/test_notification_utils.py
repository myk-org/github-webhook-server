"""Tests for notification_utils module."""

import json
from unittest.mock import Mock, patch

import pytest
import requests

from webhook_server.utils.notification_utils import send_slack_message

WEBHOOK_URL = "https://hooks.slack.com/services/TEST/WEBHOOK/URL"  # pragma: allowlist secret


class TestSendSlackMessage:
    """Test suite for send_slack_message function."""

    @pytest.mark.parametrize(
        ("message", "log_prefix", "expected_log"),
        [
            pytest.param(
                "Test notification", "[TEST]", "[TEST] Sending message to slack: Test notification", id="with-prefix"
            ),
            pytest.param("Test message", "", " Sending message to slack: Test message", id="default-prefix"),
            pytest.param("", "", " Sending message to slack: ", id="empty-message"),
            pytest.param('Build failed! 🔥\nError: "timeout"\n\tDetails: \\n\\t', "[TEST]", None, id="special-chars"),
            pytest.param('{"key": "value", "nested": {"data": true}}', "[TEST]", None, id="json-chars"),
            pytest.param("Test 测试 тест ทดสอบ 🚀", "[TEST]", None, id="unicode"),
            pytest.param("A" * 10000, "[TEST]", None, id="long-message"),
        ],
    )
    @patch("webhook_server.utils.notification_utils.requests.post")
    def test_successful_message_send(
        self,
        mock_post: Mock,
        message: str,
        log_prefix: str,
        expected_log: str | None,
    ) -> None:
        """Test successful Slack message send with 200 response across payload variants."""
        mock_logger = Mock()
        mock_response = Mock(spec=requests.Response)
        mock_response.status_code = 200
        mock_post.return_value = mock_response

        kwargs = {"log_prefix": log_prefix} if log_prefix else {}
        send_slack_message(message=message, webhook_url=WEBHOOK_URL, logger=mock_logger, **kwargs)

        mock_post.assert_called_once()
        call_kwargs = mock_post.call_args.kwargs
        assert call_kwargs["timeout"] == 10
        assert call_kwargs["headers"] == {"Content-Type": "application/json"}
        assert json.loads(call_kwargs["data"]) == {"text": message}
        if expected_log is not None:
            mock_logger.info.assert_called_once_with(expected_log)
        else:
            mock_logger.info.assert_called_once()

    @pytest.mark.parametrize(
        ("status_code", "response_text", "webhook_url"),
        [
            pytest.param(400, "Invalid URL", "not-a-valid-url", id="400-bad-request"),
            pytest.param(401, "Unauthorized - Invalid token", WEBHOOK_URL, id="401-unauthorized"),
            pytest.param(404, "Not Found", WEBHOOK_URL, id="404-not-found"),
            pytest.param(500, "Internal Server Error", WEBHOOK_URL, id="500-server-error"),
        ],
    )
    @patch("webhook_server.utils.notification_utils.requests.post")
    def test_http_error_raises_value_error(
        self,
        mock_post: Mock,
        status_code: int,
        response_text: str,
        webhook_url: str,
    ) -> None:
        """Test non-200 Slack responses raise ValueError containing status and body."""
        mock_response = Mock(spec=requests.Response)
        mock_response.status_code = status_code
        mock_response.text = response_text
        mock_post.return_value = mock_response

        with pytest.raises(ValueError) as exc_info:
            send_slack_message(message="Test message", webhook_url=webhook_url, logger=Mock())

        assert f"Request to slack returned an error {status_code}" in str(exc_info.value)
        assert response_text in str(exc_info.value)

    @pytest.mark.parametrize(
        "exc_cls",
        [
            pytest.param(requests.exceptions.Timeout, id="timeout"),
            pytest.param(requests.exceptions.ConnectionError, id="connection-error"),
        ],
    )
    @patch("webhook_server.utils.notification_utils.requests.post")
    def test_request_exceptions_propagate(self, mock_post: Mock, exc_cls: type[Exception]) -> None:
        """Test transport errors from requests.post propagate to caller."""
        mock_post.side_effect = exc_cls("network error")

        with pytest.raises(exc_cls):
            send_slack_message(message="Test message", webhook_url=WEBHOOK_URL, logger=Mock())

        mock_post.assert_called_once()
