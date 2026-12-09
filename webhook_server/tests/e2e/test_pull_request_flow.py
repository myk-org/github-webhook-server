"""End-to-end tests for pull request creation workflow.

This module contains E2E tests that verify the webhook server correctly processes PRs.
Tests ONLY verify webhook server behavior - setup/teardown handled by fixtures.
"""

import subprocess

import pytest
from simple_logger.logger import get_logger

from webhook_server.tests.e2e.helpers import (
    FAILING_CHECK_RUNS,
    PASSING_CHECK_RUNS,
    QUEUED_CHECK_RUNS,
    get_check_runs,
    get_pr_labels,
    get_repo_issues,
    wait_for_check_runs,
    wait_for_labels,
)

logger = get_logger(name="e2e-test-pr-flow")

EXPECTED_LABELS = ["size/M", "branch-main"]


@pytest.mark.e2e
class TestPullRequestFlow:
    """Verify webhook server behavior when a PR is created (shared PR fixture)."""

    def test_labels_added(self, e2e_server: None, pr_for_tests: str, test_repository_name: str) -> None:
        """Verify webhook server adds expected labels to PR."""
        logger.info(f"Waiting for webhook server to add labels to PR #{pr_for_tests}...")
        wait_for_labels(pr_for_tests, test_repository_name, expected_labels=EXPECTED_LABELS, timeout=120)
        labels = get_pr_labels(pr_for_tests, test_repository_name)

        for expected_label in EXPECTED_LABELS:
            assert expected_label in labels, (
                f"Expected label '{expected_label}' not found on PR #{pr_for_tests}. Found labels: {labels}"
            )

        logger.info(f"Labels verified: {EXPECTED_LABELS} found on PR")

    @pytest.mark.parametrize(
        ("expected_checks", "expected_status", "expected_conclusion", "should_wait"),
        [
            pytest.param(PASSING_CHECK_RUNS, "completed", "success", True, id="passing"),
            pytest.param(FAILING_CHECK_RUNS, "completed", "failure", True, id="failing"),
            pytest.param(QUEUED_CHECK_RUNS, "queued", None, False, id="queued"),
        ],
    )
    def test_check_runs(
        self,
        e2e_server: None,
        pr_for_tests: str,
        test_repository_name: str,
        expected_checks: list[str],
        expected_status: str,
        expected_conclusion: str | None,
        should_wait: bool,
    ) -> None:
        """Verify webhook server creates passing, failing, and queued check runs."""
        if should_wait:
            wait_for_check_runs(pr_for_tests, test_repository_name, expected_checks=expected_checks, timeout=120)

        check_runs = get_check_runs(pr_for_tests, test_repository_name)
        check_run_map = {run["name"]: run for run in check_runs}

        for check_name in expected_checks:
            assert check_name in check_run_map, f"Expected check run '{check_name}' not found on PR #{pr_for_tests}"
            check_run = check_run_map[check_name]
            status = check_run.get("status", "")
            assert status == expected_status, (
                f"Check run '{check_name}' has status '{status}', expected '{expected_status}'"
            )
            if expected_conclusion is not None:
                conclusion = check_run.get("conclusion", "")
                assert conclusion == expected_conclusion, (
                    f"Check run '{check_name}' completed with conclusion '{conclusion}', "
                    f"expected '{expected_conclusion}'"
                )

    def test_issue_created(self, e2e_server: None, pr_for_tests: str, test_repository_name: str) -> None:
        """Verify webhook server creates an issue for the PR."""
        logger.info(f"Verifying issue was created for PR #{pr_for_tests}...")
        for issue in get_repo_issues(test_repository_name):
            if issue["body"] == f"[Auto generated]\nNumber: [#{pr_for_tests}]":
                logger.info(f"Issue created for PR {pr_for_tests} found")
                return

        pytest.fail(f"Expected at least one issue to be created for PR #{pr_for_tests}, but found none")

    def test_welcome_message(self, e2e_server: None, pr_for_tests: str, test_repository_name: str) -> None:
        """Verify webhook server posts a welcome message to the PR."""
        welcome_msg_identifier = "Report bugs in [Issues](https://github.com/myakove/github-webhook-server/issues)"

        logger.info(f"Verifying welcome message on PR #{pr_for_tests}...")
        result = subprocess.run(
            ["gh", "api", f"repos/{test_repository_name}/issues/{pr_for_tests}/comments", "--jq", ".[].body"],
            capture_output=True,
            text=True,
            check=True,
        )

        assert welcome_msg_identifier in result.stdout, (
            f"Expected welcome message with identifier '{welcome_msg_identifier}' in PR #{pr_for_tests} comments, "
            f"but not found. Comments: {result.stdout[:500]}"
        )

        logger.info("Welcome message verified")
