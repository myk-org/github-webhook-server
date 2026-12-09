"""Tests for webhook_server.libs.ai_cli module."""

from __future__ import annotations

from typing import Any

import pytest

from webhook_server.libs.ai_cli import get_ai_config


@pytest.mark.parametrize(
    ("config_value", "expected"),
    [
        pytest.param({"ai-provider": "claude", "ai-model": "sonnet"}, ("claude", "sonnet"), id="complete"),
        pytest.param(None, None, id="none"),
        pytest.param({}, None, id="empty"),
        pytest.param({"ai-provider": "claude"}, None, id="missing-model"),
        pytest.param({"ai-model": "sonnet"}, None, id="missing-provider"),
    ],
)
def test_get_ai_config(config_value: dict[str, Any] | None, expected: tuple[str, str] | None) -> None:
    assert get_ai_config(config_value) == expected
