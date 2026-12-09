"""Tests for payload-only webhook skipping.

Skipping may only ever read *delivery-local* facts, never mutable repository state.
"""

from typing import Any

import pytest

from webhook_server.utils.webhook_skip import (
    DELIVERY_LOCAL_CHECK_RUN_FIELDS,
    DELIVERY_LOCAL_FIELDS,
    payload_skip_reason,
)


@pytest.mark.parametrize(
    ("event", "payload", "should_skip", "reason_substring"),
    [
        ("ping", {}, True, "ping"),
        ("status", {"state": "pending"}, True, "status"),
        ("status", {"state": "success"}, False, None),
        ("status", {"state": "failure"}, False, None),
        ("status", {"state": "error"}, False, None),
        ("check_run", {"action": "created", "check_run": {}}, True, "check_run"),
        ("check_run", {"action": "rerequested", "check_run": {}}, True, "check_run"),
        ("check_run", {"action": "completed", "check_run": {"name": "tox", "conclusion": "success"}}, False, None),
        (
            "check_run",
            {"action": "completed", "check_run": {"name": "can-be-merged", "conclusion": "failure"}},
            True,
            "check_run",
        ),
        (
            "check_run",
            {"action": "completed", "check_run": {"name": "can-be-merged", "conclusion": "success"}},
            False,
            None,
        ),
        (
            "check_run",
            {
                "action": "completed",
                "check_run": {"name": "can-be-merged", "conclusion": "success", "external_id": "manual-merge"},
            },
            True,
            "manual-merge",
        ),
        ("push", {"deleted": True}, True, "deletion"),
        ("push", {"deleted": False, "ref": "refs/heads/main"}, True, "branch push"),
        ("push", {"deleted": False, "ref": "refs/tags/v1.0.0"}, False, None),
        ("pull_request_review_thread", {"action": "created"}, True, "pull_request_review_thread"),
        ("pull_request_review_thread", {"action": "resolved"}, False, None),
        ("pull_request_review_thread", {"action": "unresolved"}, False, None),
        ("pull_request", {"action": "opened"}, False, None),
        ("issue_comment", {"action": "created"}, False, None),
        ("check_run_suite", {}, False, None),
    ],
)
def test_payload_skip_reason(
    event: str, payload: dict[str, Any], should_skip: bool, reason_substring: str | None
) -> None:
    """Verify skip/process decisions and that every skip returns an explainable reason."""
    reason = payload_skip_reason(event, payload)
    if should_skip:
        assert reason
        assert reason_substring is not None and reason_substring in reason
    else:
        assert reason is None


def test_delivery_local_only_invariant() -> None:
    """Stripping or mutating repository-state fields must never change skip decisions."""
    assert {"action", "state", "ref", "deleted", "check_run"} <= DELIVERY_LOCAL_FIELDS
    assert DELIVERY_LOCAL_CHECK_RUN_FIELDS == {"name", "conclusion", "external_id"}

    full: dict[str, Any] = {
        "action": "completed",
        "state": "success",
        "ref": "refs/tags/v9",
        "deleted": False,
        "check_run": {"name": "tox", "conclusion": "success"},
        "labels": ["verified", "can-be-merged"],
        "draft": False,
        "mergeable": True,
        "merged": False,
        "requested_reviewers": ["rnetser"],
        "head": {"sha": "deadbeef", "ref": "feature"},
        "base": {"ref": "main"},
        "repository": {"name": "r", "full_name": "o/r", "private": False},
        "pull_request": {"number": 1},
    }
    stripped = {k: v for k, v in full.items() if k in DELIVERY_LOCAL_FIELDS}
    assert "labels" not in stripped

    for event in (
        "ping",
        "status",
        "check_run",
        "push",
        "pull_request",
        "issue_comment",
        "pull_request_review_thread",
    ):
        assert payload_skip_reason(event, full) == payload_skip_reason(event, stripped)

    mutated = dict(stripped, labels=["can-be-merged"], draft=True, mergeable=False, head={"sha": "0" * 40})
    assert payload_skip_reason("check_run", mutated) is None
