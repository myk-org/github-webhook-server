"""Tests for comment_utils module."""

import pytest

from webhook_server.utils.comment_utils import comment_with_details


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("Summary", "Details go here"),
        ("", "Some content"),
        ("Empty Details", ""),
        ("Build Failed! ⚠️ `fn()`", "Line 1\n    Indented\n**Bold** & <em>HTML</em>\n测试 🎉"),
        ("Outer", "<details>\n<summary>Nested</summary>\nInner\n</details>"),
    ],
)
def test_comment_with_details(title: str, body: str) -> None:
    """Test comment_with_details formats summary and body inside a <details> block."""
    result = comment_with_details(title, body)
    assert result == f"\n<details>\n<summary>{title}</summary>\n    {body}\n</details>\n    "
