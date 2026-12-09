"""Tests for webhook_server.libs.config module."""

from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
import yaml
from github.GithubException import UnknownObjectException

from webhook_server.libs.config import Config


class TestConfig:
    """Test suite for Config class."""

    @pytest.fixture
    def valid_config_data(self) -> dict[str, Any]:
        """Valid configuration data for testing."""
        return {
            "github-app-id": 123456,
            "github-tokens": ["token1"],
            "webhook-ip": "http://localhost:5000",
            "repositories": {"test-repo": {"name": "org/test-repo"}},
        }

    @pytest.fixture
    def temp_config_dir(
        self,
        tmp_path: Path,
        valid_config_data: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> Path:
        """Create a temporary config directory and point WEBHOOK_SERVER_DATA_DIR to it."""
        (tmp_path / "config.yaml").write_text(yaml.dump(valid_config_data), encoding="utf-8")
        monkeypatch.setenv("WEBHOOK_SERVER_DATA_DIR", str(tmp_path))
        return tmp_path

    def test_init_defaults_and_custom_params(self, temp_config_dir: Path) -> None:
        """Test Config initialization with default and custom logger/repository."""
        default_cfg = Config()
        assert default_cfg.logger is not None
        assert default_cfg.data_dir == str(temp_config_dir)
        assert default_cfg.config_path == str(temp_config_dir / "config.yaml")
        assert default_cfg.repository is None

        mock_logger = Mock()
        custom_cfg = Config(logger=mock_logger, repository="test-repo")
        assert custom_cfg.logger == mock_logger
        assert custom_cfg.repository == "test-repo"

    def test_init_missing_config_file_raises(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test Config raises FileNotFoundError when config.yaml is absent."""
        monkeypatch.setenv("WEBHOOK_SERVER_DATA_DIR", str(tmp_path))
        with pytest.raises(FileNotFoundError, match="Config file .* not found"):
            Config()

    def test_init_missing_repositories_key_raises(self, temp_config_dir: Path) -> None:
        """Test Config raises ValueError when repositories key is missing."""
        (temp_config_dir / "config.yaml").write_text(
            yaml.dump({
                "github-app-id": 123456,
                "github-tokens": ["token1"],
                "webhook-ip": "http://localhost:5000",
            }),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="does not have `repositories`"):
            Config()

    def test_root_data_valid_and_empty(self, temp_config_dir: Path) -> None:
        """Test root_data returns parsed dict for valid config and empty dict for empty file."""
        config = Config()
        assert config.root_data["github-app-id"] == 123456
        assert config.root_data["webhook-ip"] == "http://localhost:5000"
        assert "repositories" in config.root_data

        (temp_config_dir / "config.yaml").write_text("", encoding="utf-8")
        bare = Config.__new__(Config)
        bare.config_path = str(temp_config_dir / "config.yaml")
        bare.logger = Mock()
        assert bare.root_data == {}

    def test_root_data_corrupted_yaml_raises(self, temp_config_dir: Path) -> None:
        """Test root_data raises yaml.YAMLError on corrupted YAML."""
        (temp_config_dir / "config.yaml").write_text("invalid: yaml: content: [", encoding="utf-8")
        bare = Config.__new__(Config)
        bare.config_path = str(temp_config_dir / "config.yaml")
        bare.logger = Mock()
        with pytest.raises(yaml.YAMLError):
            _ = bare.root_data

    @pytest.mark.parametrize(
        ("repository", "expected"),
        [
            pytest.param("test-repo", {"name": "org/test-repo"}, id="existing-repo"),
            pytest.param(None, {}, id="no-repo"),
            pytest.param("nonexistent-repo", {}, id="unknown-repo"),
        ],
    )
    def test_repository_data(
        self,
        temp_config_dir: Path,
        repository: str | None,
        expected: dict[str, Any],
    ) -> None:
        """Test repository_data returns repo dict or empty dict when absent/unspecified."""
        assert Config(repository=repository).repository_data == expected

    @pytest.mark.parametrize("as_list", [False, True], ids=["single-file", "list-result"])
    def test_repository_local_data_fetches_file(self, temp_config_dir: Path, as_list: bool) -> None:
        """Test repository_local_data parses single ContentFile or list result from get_contents."""
        mock_repo = Mock()
        mock_config_file = Mock()
        mock_config_file.decoded_content = yaml.dump({"local-setting": "value"}).encode()
        mock_repo.get_contents.return_value = [mock_config_file] if as_list else mock_config_file

        mock_github_api = Mock()
        mock_github_api.get_repo.return_value = mock_repo

        result = Config(repository="test-repo").repository_local_data(mock_github_api, "org/test-repo")

        assert result == {"local-setting": "value"}
        mock_github_api.get_repo.assert_called_once_with("org/test-repo")
        mock_repo.get_contents.assert_called_once_with(".github-webhook-server.yaml")

    def test_repository_local_data_reuses_supplied_repository(self, temp_config_dir: Path) -> None:
        """A pre-fetched repository must not be re-fetched via github_api.get_repo."""
        mock_repo = Mock()
        mock_config_file = Mock()
        mock_config_file.decoded_content = yaml.dump({"local-setting": "value"}).encode()
        mock_repo.get_contents.return_value = mock_config_file

        mock_github_api = Mock()
        result = Config(repository="test-repo").repository_local_data(
            mock_github_api, "org/test-repo", repository=mock_repo
        )

        assert result == {"local-setting": "value"}
        mock_github_api.get_repo.assert_not_called()
        mock_repo.get_contents.assert_called_once_with(".github-webhook-server.yaml")

    @pytest.mark.parametrize(
        "side_effect",
        [
            pytest.param(UnknownObjectException(404, "Not found"), id="404-not-found"),
            pytest.param(Exception("API Error"), id="generic-error"),
        ],
    )
    def test_repository_local_data_handles_errors(self, temp_config_dir: Path, side_effect: Exception) -> None:
        """Test repository_local_data returns {} on missing file or API error when raise_on_error=False."""
        mock_repo = Mock()
        mock_repo.get_contents.side_effect = side_effect
        mock_github_api = Mock()
        mock_github_api.get_repo.return_value = mock_repo

        result = Config(repository="test-repo").repository_local_data(mock_github_api, "org/test-repo")
        assert result == {}

    def test_repository_local_data_raise_on_error_propagates_non_404(self, temp_config_dir: Path) -> None:
        """Test repository_local_data re-raises transient errors when raise_on_error=True."""
        mock_github_api = Mock()
        mock_github_api.get_repo.side_effect = RuntimeError("rate limit")

        with pytest.raises(RuntimeError, match="rate limit"):
            Config(repository="test-repo").repository_local_data(mock_github_api, "org/test-repo", raise_on_error=True)

    @pytest.mark.parametrize(
        ("repository", "full_name"),
        [
            pytest.param(None, "", id="no-repo-and-empty-name"),
            pytest.param("test-repo", "", id="empty-full-name"),
        ],
    )
    def test_repository_local_data_missing_identifiers_returns_empty(
        self,
        temp_config_dir: Path,
        repository: str | None,
        full_name: str,
    ) -> None:
        """Test repository_local_data returns {} when repository or full_name is missing."""
        assert Config(repository=repository).repository_local_data(Mock(), full_name) == {}

    @pytest.mark.parametrize(
        ("repository", "key", "return_on_none", "extra_dict", "expected"),
        [
            pytest.param(None, "test-key", None, {"test-key": "extra-value"}, "extra-value", id="from-extra-dict"),
            pytest.param(None, "test-key", "default", {"test-key": None}, "default", id="extra-dict-none-fallback"),
            pytest.param("test-repo", "name", None, None, "org/test-repo", id="from-repo-data"),
            pytest.param(None, "github-app-id", None, None, 123456, id="from-root-data"),
            pytest.param(None, "nonexistent-key", "default", None, "default", id="missing-with-default"),
            pytest.param(None, "nonexistent-key", None, None, None, id="missing-no-default"),
        ],
    )
    def test_get_value_lookup_and_defaults(
        self,
        temp_config_dir: Path,
        repository: str | None,
        key: str,
        return_on_none: Any,
        extra_dict: dict[str, Any] | None,
        expected: Any,
    ) -> None:
        """Test get_value resolves across extra_dict, repository_data, root_data, and return_on_none."""
        config = Config(repository=repository)
        assert config.get_value(key, return_on_none=return_on_none, extra_dict=extra_dict) == expected

    def test_get_value_priority_and_explicit_none_in_config(self, temp_config_dir: Path) -> None:
        """Test priority order (extra_dict > repository_data > root_data) and explicit None fallback."""
        (temp_config_dir / "config.yaml").write_text(
            yaml.dump({
                "github-app-id": 123456,
                "github-tokens": ["token1"],
                "webhook-ip": "http://localhost:5000",
                "test-key": "root-value",
                "repositories": {
                    "test-repo": {"name": "org/test-repo", "test-key": "repo-value", "nullable-key": None}
                },
            }),
            encoding="utf-8",
        )

        config = Config(repository="test-repo")
        assert config.get_value("test-key", extra_dict={"test-key": "extra-value"}) == "extra-value"
        assert config.get_value("test-key") == "repo-value"
        assert config.get_value("nullable-key", return_on_none="default") == "default"

    def test_repository_local_data_invalid_yaml_raises(self, temp_config_dir: Path) -> None:
        """Test repository_local_data propagates yaml.YAMLError on malformed repo config."""
        mock_repo = Mock()
        mock_config_file = Mock()
        mock_config_file.decoded_content = b"invalid: yaml: ["
        mock_repo.get_contents.return_value = mock_config_file
        mock_github_api = Mock()
        mock_github_api.get_repo.return_value = mock_repo

        with patch.object(Config, "_apply_masking"), pytest.raises(yaml.YAMLError):
            Config(repository="test-repo").repository_local_data(mock_github_api, "org/test-repo")
