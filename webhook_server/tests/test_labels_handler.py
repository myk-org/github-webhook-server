"""Tests for LabelsHandler."""

from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from github.GithubException import GithubException, UnknownObjectException
from github.PullRequest import PullRequest

from webhook_server.libs.handlers.labels_handler import LabelsHandler
from webhook_server.utils.constants import (
    ADD_STR,
    APPROVE_STR,
    AUTOMERGE_LABEL_STR,
    BRANCH_LABEL_PREFIX,
    CHERRY_PICK_LABEL_PREFIX,
    CHERRY_PICKED_LABEL,
    DELETE_STR,
    HOLD_LABEL_STR,
    LGTM_STR,
    SIZE_LABEL_PREFIX,
    STATIC_LABELS_DICT,
    VERIFIED_LABEL_STR,
    WIP_STR,
)


@pytest.fixture(autouse=True)
def patch_to_thread() -> Generator[None]:
    """Run asyncio.to_thread inline to avoid spawning worker threads for PyGithub mocks."""

    async def _inline(func: Any, *args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    with patch("asyncio.to_thread", side_effect=_inline):
        yield


@pytest.fixture
def mock_github_webhook() -> Mock:
    webhook = Mock()
    webhook.repository = Mock()
    webhook.log_prefix = "[TEST]"
    webhook.logger = Mock()
    webhook.config.get_value.return_value = None
    webhook.ctx = None
    webhook.enabled_labels = None
    webhook.label_colors = {}
    webhook.hook_data = {}
    return webhook


@pytest.fixture
def mock_owners_handler() -> Mock:
    handler = Mock()
    handler.all_pull_request_approvers = ["approver1", "approver2"]
    handler.root_approvers = ["root-approver"]
    return handler


@pytest.fixture
def labels_handler(mock_github_webhook: Mock, mock_owners_handler: Mock) -> LabelsHandler:
    return LabelsHandler(github_webhook=mock_github_webhook, owners_file_handler=mock_owners_handler)


@pytest.fixture
def mock_pull_request() -> Mock:
    pr = Mock(spec=PullRequest)
    pr.number = 123
    return pr


class TestLabelsHandler:
    """Test suite for label management, size calculation, colors, and enabled-label filtering."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("additions", "deletions", "expected_size"),
        [
            (0, 0, "XS"),
            (19, 0, "XS"),
            (20, 0, "S"),
            (49, 0, "S"),
            (50, 0, "M"),
            (99, 0, "M"),
            (100, 0, "L"),
            (299, 0, "L"),
            (300, 0, "XL"),
            (499, 0, "XL"),
            (500, 0, "XXL"),
            (600, 400, "XXL"),
        ],
    )
    async def test_get_size_static_defaults(
        self, labels_handler: LabelsHandler, additions: int, deletions: int, expected_size: str
    ) -> None:
        pull_request = Mock(spec=PullRequest)
        pull_request.additions = additions
        pull_request.deletions = deletions
        assert await labels_handler.get_size(pull_request=pull_request) == f"{SIZE_LABEL_PREFIX}{expected_size}"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("custom_config", "cases"),
        [
            (
                {
                    "Tiny": {"threshold": 10, "color": "lightgray"},
                    "Small": {"threshold": 50, "color": "green"},
                    "Large": {"threshold": 200, "color": "red"},
                },
                [(5, 0, "size/Tiny"), (15, 0, "size/Small"), (75, 0, "size/Large"), (250, 0, "size/Large")],
            ),
            (
                {"Large": {"threshold": 100, "color": "red"}},
                [(50, 0, "size/Large"), (150, 0, "size/Large")],
            ),
            (
                {
                    "S": {"threshold": 100, "color": "green"},
                    "M": {"threshold": 300, "color": "orange"},
                    "XXL": {"threshold": float("inf"), "color": "red"},
                },
                [(50, 0, "size/S"), (150, 0, "size/M"), (400, 0, "size/XXL"), (10000, 5000, "size/XXL")],
            ),
        ],
    )
    async def test_get_size_custom_thresholds(
        self,
        mock_github_webhook: Mock,
        custom_config: dict[str, Any],
        cases: list[tuple[int, int, str]],
    ) -> None:
        mock_github_webhook.config.get_value.return_value = custom_config
        handler = LabelsHandler(github_webhook=mock_github_webhook, owners_file_handler=Mock())
        for additions, deletions, expected in cases:
            pr = Mock(spec=PullRequest)
            pr.additions = additions
            pr.deletions = deletions
            assert await handler.get_size(pull_request=pr) == expected

    @pytest.mark.parametrize(
        ("custom_config", "expected"),
        [
            (
                None,
                [
                    (20, "XS", "ededed"),
                    (50, "S", "0E8A16"),
                    (100, "M", "F09C74"),
                    (300, "L", "F5621C"),
                    (500, "XL", "D93F0B"),
                    (float("inf"), "XXL", "B60205"),
                ],
            ),
            (
                ["not-a-dict"],
                [
                    (20, "XS", "ededed"),
                    (50, "S", "0E8A16"),
                    (100, "M", "F09C74"),
                    (300, "L", "F5621C"),
                    (500, "XL", "D93F0B"),
                    (float("inf"), "XXL", "B60205"),
                ],
            ),
            (
                {
                    "Large": {"threshold": 300, "color": "red"},
                    "Small": {"threshold": 50, "color": "green"},
                    "Medium": {"threshold": 150, "color": "orange"},
                },
                [(50, "Small", "008000"), (150, "Medium", "ffa500"), (300, "Large", "ff0000")],
            ),
            (
                {
                    "Small": {"threshold": 100},
                    "BadColor": {"threshold": 200, "color": "invalidcolor"},
                    "Large": {"threshold": 500, "color": "red"},
                },
                [(100, "Small", "d3d3d3"), (200, "BadColor", "d3d3d3"), (500, "Large", "ff0000")],
            ),
            (
                {
                    "XS": {"threshold": 20, "color": "lightgray"},
                    "XXL": {"threshold": "inf", "color": "red"},
                    "M": {"threshold": 300, "color": "orange"},
                    "BadEntry": "not-a-dict",
                    "Zero": {"threshold": 0, "color": "green"},
                },
                [(20, "XS", "d3d3d3"), (300, "M", "ffa500"), (float("inf"), "XXL", "ff0000")],
            ),
            (
                {"Bad": {"threshold": -5, "color": "red"}},
                [
                    (20, "XS", "ededed"),
                    (50, "S", "0E8A16"),
                    (100, "M", "F09C74"),
                    (300, "L", "F5621C"),
                    (500, "XL", "D93F0B"),
                    (float("inf"), "XXL", "B60205"),
                ],
            ),
        ],
    )
    def test_get_custom_pr_size_thresholds(
        self, mock_github_webhook: Mock, custom_config: Any, expected: list[tuple[int | float, str, str]]
    ) -> None:
        mock_github_webhook.config.get_value.return_value = custom_config
        handler = LabelsHandler(github_webhook=mock_github_webhook, owners_file_handler=Mock())
        assert handler._get_custom_pr_size_thresholds() == expected

    @pytest.mark.parametrize(
        ("label_colors", "size_cfg", "label", "expected"),
        [
            ({"hold": "blue"}, None, "hold", "0000ff"),
            ({"approved-": "purple"}, None, "approved-username", "800080"),
            ({"hold": "notacolor"}, None, "hold", "d3d3d3"),
            ("not-a-dict", None, "hold", "B60205"),
            ({}, None, "hold", "B60205"),
            (
                {},
                {"Small": {"threshold": 100, "color": "green"}, "XXL": {"threshold": float("inf"), "color": "red"}},
                "size/Small",
                "008000",
            ),
            (
                {},
                {"Small": {"threshold": 100, "color": "green"}, "XXL": {"threshold": float("inf"), "color": "red"}},
                "size/XXL",
                "ff0000",
            ),
            ({}, {"Small": {"threshold": 100, "color": "green"}}, "size/XL", "D93F0B"),
            ({}, None, "size/XS", "ededed"),
            ({}, None, "approved-user1", "0E8A16"),
            ({}, None, "lgtm-user2", "DCED6F"),
            ({}, None, "unknown-label", "D4C5F9"),
        ],
    )
    def test_get_label_color(
        self,
        mock_github_webhook: Mock,
        label_colors: Any,
        size_cfg: dict[str, Any] | None,
        label: str,
        expected: str,
    ) -> None:
        mock_github_webhook.label_colors = label_colors
        mock_github_webhook.config.get_value.return_value = size_cfg
        handler = LabelsHandler(github_webhook=mock_github_webhook, owners_file_handler=Mock())
        assert handler._get_label_color(label) == expected

    @pytest.mark.parametrize(
        ("enabled_labels", "label", "expected"),
        [
            (None, VERIFIED_LABEL_STR, True),
            (None, f"{SIZE_LABEL_PREFIX}M", True),
            (set(), "approved-user1", True),
            (set(), "lgtm-user2", True),
            (set(), "changes-requested-user3", True),
            (set(), "commented-user4", True),
            (set(), LGTM_STR, True),
            (set(), APPROVE_STR, True),
            (set(), VERIFIED_LABEL_STR, False),
            (set(), HOLD_LABEL_STR, False),
            (set(), WIP_STR, False),
            (set(), f"{SIZE_LABEL_PREFIX}M", False),
            (set(), f"{BRANCH_LABEL_PREFIX}main", False),
            ({"verified", "hold", "size"}, VERIFIED_LABEL_STR, True),
            ({"verified", "hold", "size"}, f"{SIZE_LABEL_PREFIX}CustomName", True),
            ({"verified", "hold", "size"}, WIP_STR, False),
            ({"verified", "hold", "size"}, "needs-rebase", False),
            ({"branch"}, f"{BRANCH_LABEL_PREFIX}main", True),
            ({"branch"}, VERIFIED_LABEL_STR, False),
            ({"cherry-pick"}, f"{CHERRY_PICK_LABEL_PREFIX}v1.0", True),
            ({"cherry-pick"}, CHERRY_PICKED_LABEL, True),
            ({"cherry-pick"}, VERIFIED_LABEL_STR, False),
            ({AUTOMERGE_LABEL_STR}, AUTOMERGE_LABEL_STR, True),
            ({AUTOMERGE_LABEL_STR}, VERIFIED_LABEL_STR, False),
            ({"verified"}, "custom-label", True),
        ],
    )
    def test_is_label_enabled(
        self, labels_handler: LabelsHandler, enabled_labels: set[str] | None, label: str, expected: bool
    ) -> None:
        labels_handler.github_webhook.enabled_labels = enabled_labels
        assert labels_handler.is_label_enabled(label) is expected

    @pytest.mark.parametrize(
        ("labels", "expect_hold", "expect_wip"),
        [
            ([WIP_STR, HOLD_LABEL_STR, "other"], True, True),
            ([HOLD_LABEL_STR, "other"], True, False),
            ([WIP_STR, "other"], False, True),
            (["other1", "other2"], False, False),
        ],
    )
    def test_wip_or_hold_labels_exists(
        self, labels_handler: LabelsHandler, labels: list[str], expect_hold: bool, expect_wip: bool
    ) -> None:
        result = labels_handler.wip_or_hold_labels_exists(labels)
        assert ("Hold label exists." in result) is expect_hold
        assert ("WIP label exists." in result) is expect_wip
        if not expect_hold and not expect_wip:
            assert result == ""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("label", "enabled_labels", "already_exists"),
        [
            ("a" * 50, None, False),
            ("hold", {"size"}, False),
            ("existing-label", None, True),
        ],
    )
    async def test_add_label_skips(
        self,
        labels_handler: LabelsHandler,
        mock_pull_request: Mock,
        label: str,
        enabled_labels: set[str] | None,
        already_exists: bool,
    ) -> None:
        labels_handler.github_webhook.enabled_labels = enabled_labels
        with patch.object(
            labels_handler, "label_exists_in_pull_request", new_callable=AsyncMock, return_value=already_exists
        ):
            assert await labels_handler._add_label(mock_pull_request, label) is False
            mock_pull_request.add_to_labels.assert_not_called()

    @pytest.mark.asyncio
    async def test_add_label_edits_existing_repo_label(
        self, labels_handler: LabelsHandler, mock_pull_request: Mock
    ) -> None:
        static_label = next(iter(STATIC_LABELS_DICT.keys()))
        mock_label = Mock()
        mock_label.name = static_label
        labels_handler.repository.get_label = Mock(return_value=mock_label)

        with (
            patch("webhook_server.libs.handlers.labels_handler.TimeoutWatch") as mock_timeout,
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch.object(
                labels_handler, "label_exists_in_pull_request", new_callable=AsyncMock, side_effect=[False, True]
            ) as mock_exists,
        ):
            mock_timeout.return_value.remaining_time.side_effect = [10, 0]
            assert await labels_handler._add_label(mock_pull_request, static_label) is True
            labels_handler.repository.get_label.assert_called_once_with(static_label)
            mock_label.edit.assert_called_once()
            mock_pull_request.add_to_labels.assert_called_once_with(static_label)
            assert mock_exists.await_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("get_side_effect", "create_side_effect", "update_color", "expect_create", "expect_edit", "expect_exc"),
        [
            pytest.param(None, None, False, False, False, None, id="existing-no-update"),
            pytest.param(None, None, True, False, True, None, id="existing-update-color"),
            pytest.param(
                UnknownObjectException(404, "Not found"), None, False, True, False, None, id="creates-missing"
            ),
            pytest.param(
                UnknownObjectException(404, "Not found"),
                GithubException(
                    422,
                    {
                        "message": "Validation Failed",
                        "errors": [{"resource": "Label", "code": "already_exists", "field": "name"}],
                    },
                ),
                False,
                True,
                False,
                None,
                id="concurrent-already-exists",
            ),
            pytest.param(
                [UnknownObjectException(404, "Not found"), "existing_label"],
                GithubException(
                    422,
                    {
                        "message": "Validation Failed",
                        "errors": [{"resource": "Label", "code": "already_exists", "field": "name"}],
                    },
                ),
                True,
                True,
                True,
                None,
                id="concurrent-already-exists-updates-color",
            ),
            pytest.param(
                UnknownObjectException(404, "Not found"),
                GithubException(
                    422,
                    {"message": "Validation Failed", "errors": [{"resource": "Label", "code": "invalid"}]},
                ),
                False,
                True,
                False,
                GithubException,
                id="422-other-error-raises",
            ),
            pytest.param(
                UnknownObjectException(404, "Not found"),
                GithubException(403, {"message": "Forbidden"}),
                False,
                True,
                False,
                GithubException,
                id="403-raises",
            ),
        ],
    )
    async def test_ensure_repository_label(
        self,
        labels_handler: LabelsHandler,
        get_side_effect: Any,
        create_side_effect: Exception | None,
        update_color: bool,
        expect_create: bool,
        expect_edit: bool,
        expect_exc: type[Exception] | None,
    ) -> None:
        mock_label = Mock()
        mock_label.name = "CherryPicked-from-v5.0"
        if isinstance(get_side_effect, list):
            resolved = [mock_label if item == "existing_label" else item for item in get_side_effect]
            labels_handler.repository.get_label = Mock(side_effect=resolved)
        elif get_side_effect:
            labels_handler.repository.get_label = Mock(side_effect=get_side_effect)
        else:
            labels_handler.repository.get_label = Mock(return_value=mock_label)
        labels_handler.repository.create_label = Mock(side_effect=create_side_effect)

        if expect_exc:
            with pytest.raises(expect_exc):
                await labels_handler.ensure_repository_label("CherryPicked-from-v5.0", update_color=update_color)
        else:
            await labels_handler.ensure_repository_label("CherryPicked-from-v5.0", update_color=update_color)

        expected_get_calls = len(get_side_effect) if isinstance(get_side_effect, list) else 1
        assert labels_handler.repository.get_label.call_count == expected_get_calls
        labels_handler.repository.get_label.assert_called_with("CherryPicked-from-v5.0")
        assert labels_handler.repository.create_label.called is expect_create
        if expect_create:
            labels_handler.repository.create_label.assert_called_once_with(
                name="CherryPicked-from-v5.0",
                color="D4C5F9",
            )
        assert mock_label.edit.called is expect_edit
        if expect_edit:
            mock_label.edit.assert_called_once_with(name="CherryPicked-from-v5.0", color="D4C5F9")

    @pytest.mark.asyncio
    async def test_add_label_creates_missing_repo_label_and_propagates_errors(
        self, labels_handler: LabelsHandler, mock_pull_request: Mock
    ) -> None:
        labels_handler.repository.get_label = Mock(side_effect=UnknownObjectException(404, "Not found"))
        labels_handler.repository.create_label = Mock()

        with (
            patch.object(labels_handler, "label_exists_in_pull_request", new_callable=AsyncMock, return_value=False),
            patch.object(labels_handler, "wait_for_label", new_callable=AsyncMock, return_value=True) as mock_wait,
        ):
            assert await labels_handler._add_label(mock_pull_request, "dynamic-label") is True
            labels_handler.repository.create_label.assert_called_once()
            mock_pull_request.add_to_labels.assert_called_once_with("dynamic-label")
            mock_wait.assert_awaited_once_with(pull_request=mock_pull_request, label="dynamic-label", exists=True)

        # Propagates create_label error (fail-fast)
        labels_handler.repository.create_label = Mock(side_effect=RuntimeError("Create failed"))
        with (
            patch.object(labels_handler, "label_exists_in_pull_request", new_callable=AsyncMock, return_value=False),
            pytest.raises(RuntimeError, match="Create failed"),
        ):
            await labels_handler._add_label(mock_pull_request, "dynamic-label")

        # Propagates wait_for_label error (fail-fast)
        labels_handler.repository.get_label = Mock(return_value=Mock(name="lbl"))
        with (
            patch.object(labels_handler, "label_exists_in_pull_request", new_callable=AsyncMock, return_value=False),
            patch.object(
                labels_handler, "wait_for_label", new_callable=AsyncMock, side_effect=RuntimeError("Wait failed")
            ),
            pytest.raises(RuntimeError, match="Wait failed"),
        ):
            await labels_handler._add_label(mock_pull_request, "dynamic-label")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("exists", "remove_exc", "wait_return", "wait_exc", "expected", "expect_remove_call"),
        [
            (True, None, True, None, True, True),
            (False, None, True, None, False, False),
            (True, RuntimeError("Remove error"), True, None, False, True),
            (True, None, False, None, False, True),
            (True, None, True, RuntimeError("Wait error"), False, True),
        ],
    )
    async def test_remove_label(
        self,
        labels_handler: LabelsHandler,
        mock_pull_request: Mock,
        exists: bool,
        remove_exc: Exception | None,
        wait_return: bool,
        wait_exc: Exception | None,
        expected: bool,
        expect_remove_call: bool,
    ) -> None:
        if remove_exc:
            mock_pull_request.remove_from_labels.side_effect = remove_exc
        if exists and remove_exc is None and wait_exc is None:
            # Drive the real wait_for_label polling loop for both success and timeout paths
            exists_sequence = [True, False] if wait_return else [True, True]
            with (
                patch("webhook_server.libs.handlers.labels_handler.TimeoutWatch") as mock_timeout,
                patch("asyncio.sleep", new_callable=AsyncMock),
                patch.object(
                    labels_handler,
                    "label_exists_in_pull_request",
                    new_callable=AsyncMock,
                    side_effect=exists_sequence,
                ) as mock_exists,
            ):
                mock_timeout.return_value.remaining_time.side_effect = [10, 0]
                assert await labels_handler._remove_label(mock_pull_request, "test-label") is expected
                assert mock_exists.await_count == 2
                mock_pull_request.remove_from_labels.assert_called_once_with("test-label")
            return

        wait_mock = AsyncMock(side_effect=wait_exc) if wait_exc else AsyncMock(return_value=wait_return)
        with (
            patch.object(labels_handler, "label_exists_in_pull_request", new_callable=AsyncMock, return_value=exists),
            patch.object(labels_handler, "wait_for_label", wait_mock),
        ):
            assert await labels_handler._remove_label(mock_pull_request, "test-label") is expected
            if expect_remove_call:
                mock_pull_request.remove_from_labels.assert_called_once_with("test-label")
                if remove_exc is None:
                    wait_mock.assert_awaited_once_with(pull_request=mock_pull_request, label="test-label", exists=False)
            else:
                mock_pull_request.remove_from_labels.assert_not_called()

    @pytest.mark.asyncio
    async def test_wait_for_label(self, labels_handler: LabelsHandler, mock_pull_request: Mock) -> None:
        with (
            patch("webhook_server.libs.handlers.labels_handler.TimeoutWatch") as mock_timeout,
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            mock_timeout.return_value.remaining_time.side_effect = [10, 10, 0]
            with patch.object(
                labels_handler, "label_exists_in_pull_request", new_callable=AsyncMock, side_effect=[False, True]
            ):
                assert await labels_handler.wait_for_label(mock_pull_request, "test-label", exists=True) is True

            # Timeout returns False
            mock_timeout.return_value.remaining_time.side_effect = [10, 0]
            with patch.object(
                labels_handler, "label_exists_in_pull_request", new_callable=AsyncMock, return_value=False
            ):
                assert await labels_handler.wait_for_label(mock_pull_request, "test-label", exists=True) is False

            # Exception propagates
            mock_timeout.return_value.remaining_time.side_effect = [10, 0]
            with (
                patch.object(
                    labels_handler,
                    "label_exists_in_pull_request",
                    new_callable=AsyncMock,
                    side_effect=RuntimeError("Check failed"),
                ),
                pytest.raises(RuntimeError, match="Check failed"),
            ):
                await labels_handler.wait_for_label(mock_pull_request, "test-label", exists=True)

    @pytest.mark.asyncio
    async def test_pull_request_labels_names_and_exists(
        self, labels_handler: LabelsHandler, mock_pull_request: Mock
    ) -> None:
        lbl = Mock()
        lbl.name = "bug"
        mock_pull_request.get_labels.return_value = [lbl]
        assert await labels_handler.label_exists_in_pull_request(mock_pull_request, "bug") is True
        assert await labels_handler.label_exists_in_pull_request(mock_pull_request, "missing") is False

        with (
            patch.object(
                labels_handler,
                "pull_request_labels_names",
                new_callable=AsyncMock,
                side_effect=RuntimeError("API error"),
            ),
            pytest.raises(RuntimeError, match="API error"),
        ):
            await labels_handler.label_exists_in_pull_request(mock_pull_request, "bug")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("additions", "deletions", "existing_labels", "expect_removed", "expect_added"),
        [
            (100, 50, [f"{SIZE_LABEL_PREFIX}M", "other"], f"{SIZE_LABEL_PREFIX}M", f"{SIZE_LABEL_PREFIX}L"),
            (50, 25, ["bug", "enhancement"], None, f"{SIZE_LABEL_PREFIX}M"),
            (50, 25, [f"{SIZE_LABEL_PREFIX}M"], None, None),
        ],
    )
    async def test_add_size_label(
        self,
        labels_handler: LabelsHandler,
        mock_pull_request: Mock,
        additions: int,
        deletions: int,
        existing_labels: list[str],
        expect_removed: str | None,
        expect_added: str | None,
    ) -> None:
        mock_pull_request.additions = additions
        mock_pull_request.deletions = deletions
        label_mocks = []
        for name in existing_labels:
            m = Mock()
            m.name = name
            label_mocks.append(m)
        mock_pull_request.get_labels.return_value = label_mocks

        with (
            patch.object(labels_handler, "_remove_label", new_callable=AsyncMock) as mock_remove,
            patch.object(labels_handler, "_add_label", new_callable=AsyncMock) as mock_add,
        ):
            await labels_handler.add_size_label(pull_request=mock_pull_request)
            if expect_removed:
                mock_remove.assert_awaited_once_with(pull_request=mock_pull_request, label=expect_removed)
            else:
                mock_remove.assert_not_awaited()
            if expect_added:
                mock_add.assert_awaited_once_with(pull_request=mock_pull_request, label=expect_added)
            else:
                mock_add.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_add_size_label_empty_or_remove_error(
        self, labels_handler: LabelsHandler, mock_pull_request: Mock
    ) -> None:
        with (
            patch.object(labels_handler, "get_size", new_callable=AsyncMock, return_value=""),
            patch.object(labels_handler, "_add_label", new_callable=AsyncMock) as mock_add,
        ):
            await labels_handler.add_size_label(mock_pull_request)
            mock_add.assert_not_awaited()

        mock_pull_request.additions = 10
        mock_pull_request.deletions = 5
        with (
            patch.object(
                labels_handler,
                "pull_request_labels_names",
                new_callable=AsyncMock,
                return_value=[f"{SIZE_LABEL_PREFIX}L"],
            ),
            patch.object(
                labels_handler, "_remove_label", new_callable=AsyncMock, side_effect=RuntimeError("Remove failed")
            ),
            pytest.raises(RuntimeError, match="Remove failed"),
        ):
            await labels_handler.add_size_label(mock_pull_request)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("label", "remove", "expected_target"),
        [
            (LGTM_STR, False, "manage"),
            (LGTM_STR, True, "manage"),
            (APPROVE_STR, False, "manage"),
            (APPROVE_STR, True, "manage"),
            ("enhancement", False, "add"),
            ("enhancement", True, "remove"),
        ],
    )
    async def test_label_by_user_comment(
        self,
        labels_handler: LabelsHandler,
        mock_pull_request: Mock,
        label: str,
        remove: bool,
        expected_target: str,
    ) -> None:
        with (
            patch.object(labels_handler, "manage_reviewed_by_label", new_callable=AsyncMock) as mock_manage,
            patch.object(labels_handler, "_add_label", new_callable=AsyncMock) as mock_add,
            patch.object(labels_handler, "_remove_label", new_callable=AsyncMock) as mock_remove,
        ):
            await labels_handler.label_by_user_comment(
                pull_request=mock_pull_request, user_requested_label=label, remove=remove, reviewed_user="test-user"
            )
            if expected_target == "manage":
                mock_manage.assert_awaited_once_with(
                    pull_request=mock_pull_request,
                    review_state=label,
                    action=DELETE_STR if remove else ADD_STR,
                    reviewed_user="test-user",
                )
            elif expected_target == "add":
                mock_add.assert_awaited_once_with(pull_request=mock_pull_request, label=label)
            else:
                mock_remove.assert_awaited_once_with(pull_request=mock_pull_request, label=label)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("review_state", "action", "reviewed_user", "expect_add", "expect_remove"),
        [
            (APPROVE_STR, ADD_STR, "approver1", True, True),
            (APPROVE_STR, ADD_STR, "root-approver", True, True),
            (APPROVE_STR, ADD_STR, "not-approver", False, False),
            (APPROVE_STR, DELETE_STR, "approver1", False, True),
            (LGTM_STR, ADD_STR, "pr-owner", False, False),
            (LGTM_STR, ADD_STR, "other-user", True, True),
            (LGTM_STR, DELETE_STR, "other-user", False, True),
            ("changes_requested", ADD_STR, "reviewer1", True, True),
            ("commented", ADD_STR, "reviewer1", True, True),
            ("unsupported", ADD_STR, "reviewer1", False, False),
        ],
    )
    async def test_manage_reviewed_by_label(
        self,
        labels_handler: LabelsHandler,
        mock_pull_request: Mock,
        review_state: str,
        action: str,
        reviewed_user: str,
        expect_add: bool,
        expect_remove: bool,
    ) -> None:
        labels_handler.hook_data = {
            "issue": {"user": {"login": "pr-owner"}},
            "pull_request": {"user": {"login": "pr-owner"}},
        }
        with (
            patch.object(labels_handler, "_add_label", new_callable=AsyncMock) as mock_add,
            patch.object(labels_handler, "_remove_label", new_callable=AsyncMock) as mock_remove,
        ):
            await labels_handler.manage_reviewed_by_label(
                pull_request=mock_pull_request,
                review_state=review_state,
                action=action,
                reviewed_user=reviewed_user,
            )
            assert mock_add.called is expect_add
            assert mock_remove.called is expect_remove
