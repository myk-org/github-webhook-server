"""Tests for log sanitization and secret redaction in helpers module."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from webhook_server.utils.helpers import (
    _redact_secrets,
    _sanitize_log_value,
    _truncate_output,
    run_command,
    strip_ansi_codes,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param("test\nvalue\nwith\nnewlines", "test value with newlines", id="newlines"),
        pytest.param("test\rvalue\r\nwith\rreturns", "test value  with returns", id="carriage-returns"),
        pytest.param("test\tvalue\twith\ttabs", "test\tvalue\twith\ttabs", id="tabs-preserved"),
        pytest.param("test\x00value\x01with\x02control", "test\x00value\x01with\x02control", id="control-chars"),
        pytest.param("value[with]brackets", r"value\[with\]brackets", id="brackets"),
        pytest.param("normal] [task_id=injected", r"normal\] \[task_id=injected", id="bracket-injection"),
        pytest.param("normal\n[ERROR] Fake log entry", r"normal \[ERROR\] Fake log entry", id="newline-injection"),
        pytest.param("", "", id="empty"),
        pytest.param("clean_task_id_123", "clean_task_id_123", id="clean"),
    ],
)
def test_sanitize_log_value(raw: str, expected: str) -> None:
    """Test _sanitize_log_value strips CR/LF and escapes brackets."""
    assert _sanitize_log_value(raw) == expected


@pytest.mark.parametrize(
    ("text", "secrets", "kwargs", "expected"),
    [
        pytest.param("Password is secret123", ["secret123"], {}, "Password is ***REDACTED***", id="single"),
        pytest.param(
            "Token: abc123 Password: xyz789",
            ["abc123", "xyz789"],
            {},
            "Token: ***REDACTED*** Password: ***REDACTED***",
            id="multiple",
        ),
        pytest.param("No secrets here", None, {}, "No secrets here", id="none-secrets"),
        pytest.param("No secrets here", ["secret123"], {}, "No secrets here", id="no-match"),
        pytest.param(
            "Password: test[123].*",
            ["test[123].*"],
            {},
            "Password: ***REDACTED***",
            id="regex-special-chars",
        ),
        pytest.param("Token: ABC123", ["abc123"], {"case_insensitive": False}, "Token: ABC123", id="case-sensitive"),
        pytest.param(
            "Token: ABC123",
            ["abc123"],
            {"case_insensitive": True},
            "Token: ***REDACTED***",
            id="case-insensitive",
        ),
        pytest.param(
            "Secret: abcdef",
            ["abc", "abcdef"],
            {},
            "Secret: ***REDACTED***",
            id="longest-first-no-substring-leak",
        ),
        pytest.param("No secrets", ["", "  ", "secret"], {}, "No ***REDACTED***s", id="empty-entries-filtered"),
        pytest.param("No secrets", ["", "  "], {}, "No secrets", id="only-empty-entries"),
        pytest.param(
            "Token: secret123 Password: abc456",
            ["secret123", "abc456"],
            {"mask_sensitive": False},
            "Token: secret123 Password: abc456",
            id="mask-sensitive-false",
        ),
        pytest.param(
            "Token: secret123",
            ["secret123"],
            {"mask_sensitive": True},
            "Token: ***REDACTED***",
            id="mask-sensitive-true",
        ),
    ],
)
def test_redact_secrets(
    text: str,
    secrets: list[str] | None,
    kwargs: dict[str, Any],
    expected: str,
) -> None:
    """Test _redact_secrets across sensitivity, regex escaping, ordering, and mask_sensitive flags."""
    assert _redact_secrets(text, secrets, **kwargs) == expected


@pytest.mark.parametrize(
    ("text", "max_length", "expected_truncated"),
    [
        pytest.param("A" * 1000, 500, True, id="long-text"),
        pytest.param("A" * 200, 100, True, id="custom-max-length"),
        pytest.param("Short text", 500, False, id="short-text"),
        pytest.param("A" * 500, 500, False, id="exact-length"),
        pytest.param("", 500, False, id="empty"),
    ],
)
def test_truncate_output(text: str, max_length: int, expected_truncated: bool) -> None:
    """Test _truncate_output truncates only text exceeding max_length."""
    result = _truncate_output(text, max_length=max_length)
    if expected_truncated:
        assert len(result) < len(text)
        assert f"... [truncated {len(text) - max_length} chars]" in result
    else:
        assert result == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("\x1b[31mRed text\x1b[0m", "Red text", id="color"),
        pytest.param("\x1b[1mBold text\x1b[0m", "Bold text", id="bold"),
        pytest.param("\x1b[1m\x1b[32mBold green\x1b[0m", "Bold green", id="multiple"),
        pytest.param("\x1b[2J\x1b[HClear screen", "Clear screen", id="cursor-movement"),
        pytest.param(
            "Start \x1b[31mred\x1b[0m middle \x1b[32mgreen\x1b[0m end", "Start red middle green end", id="mixed"
        ),
        pytest.param("Plain text", "Plain text", id="plain"),
        pytest.param("", "", id="empty"),
        pytest.param("Text with [brackets] and (parentheses)", "Text with [brackets] and (parentheses)", id="non-ansi"),
    ],
)
def test_strip_ansi_codes(text: str, expected: str) -> None:
    """Test strip_ansi_codes removes ANSI escapes without altering plain punctuation."""
    result = strip_ansi_codes(text)
    assert result == expected
    assert "\x1b" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mask_sensitive", "secret"),
    [
        pytest.param(False, "ghp_test123", id="mask-disabled"),  # pragma: allowlist secret
        pytest.param(True, "ghp_test456", id="mask-enabled"),  # pragma: allowlist secret
    ],
)
async def test_run_command_mask_sensitive(mask_sensitive: bool, secret: str) -> None:
    """Test run_command keeps returned stdout unredacted while masking debug logs per mask_sensitive."""
    with patch("webhook_server.utils.helpers.get_logger_with_params") as mock_get_logger:
        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        success, stdout, _ = await run_command(
            command=f"echo 'token: {secret}'",
            log_prefix="test",
            redact_secrets=[secret],
            mask_sensitive=mask_sensitive,
        )

        assert success is True
        assert secret in stdout
        debug_calls = [str(call) for call in mock_logger.debug.call_args_list]
        if mask_sensitive:
            assert any("***REDACTED***" in call for call in debug_calls)
            assert not any(secret in call for call in debug_calls)
        else:
            assert any(secret in call for call in debug_calls)
