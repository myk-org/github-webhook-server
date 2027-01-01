"""Tests for webhook server configuration JSON schema and Config validation."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import jsonschema  # type: ignore[import-untyped]
import pytest
import yaml

from webhook_server.libs.config import Config

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = REPO_ROOT / "webhook_server" / "config" / "schema.yaml"
EXAMPLE_CONFIG_PATH = REPO_ROOT / "examples" / "config.yaml"


def _load_schema() -> dict[str, Any]:
    with open(SCHEMA_PATH, encoding="utf-8") as fh:
        data: dict[str, Any] = yaml.safe_load(fh)
        return data


class TestConfigSchema:
    """Test suite for schema.yaml JSON Schema validation and Config runtime checks."""

    @pytest.fixture
    def schema(self) -> dict[str, Any]:
        return _load_schema()

    @pytest.fixture
    def schema_validator(self, schema: dict[str, Any]) -> jsonschema.Draft7Validator:
        return jsonschema.Draft7Validator(schema)

    @pytest.fixture
    def valid_minimal_config(self) -> dict[str, Any]:
        return {
            "github-app-id": 123456,
            "github-tokens": ["token1"],
            "webhook-ip": "http://localhost:5000",
            "repositories": {"test-repo": {"name": "org/test-repo"}},
        }

    @pytest.fixture
    def valid_full_config(self) -> dict[str, Any]:
        return {
            "log-level": "DEBUG",
            "log-file": "webhook.log",
            "github-app-id": 123456,
            "github-tokens": ["token1", "token2"],
            "webhook-ip": "http://localhost:5000",
            "ip-bind": "0.0.0.0",
            "port": 8080,
            "max-workers": 20,
            "max-concurrent-checks": 20,
            "webhook-secret": "secret123",  # pragma: allowlist secret
            "verify-github-ips": True,
            "verify-cloudflare-ips": False,
            "disable-ssl-warnings": True,
            "docker": {"username": "dockeruser", "password": "dockerpass"},  # pragma: allowlist secret
            "default-status-checks": ["WIP", "build"],
            "auto-verified-and-merged-users": ["bot[bot]"],
            "cherry-pick-assign-to-pr-author": True,
            "skip-checks-if-only-changed": {"tox": ["**/*.md"]},
            "allow-merge-command": True,
            "merge-command-method": "rebase",
            "welcome-extra-info": "Please review guidelines.",
            "labels": {
                "enabled-labels": ["verified", "hold", "wip", "size"],
                "colors": {"hold": "red", "verified": "green"},
            },
            "branch-protection": {
                "strict": True,
                "require_code_owner_reviews": True,
                "dismiss_stale_reviews": False,
                "required_approving_review_count": 2,
                "required_linear_history": True,
                "required_conversation_resolution": True,
            },
            "ai-features": {
                "ai-provider": "claude",
                "ai-model": "sonnet",
                "resolve-cherry-pick-conflicts-with-ai": {"enabled": True, "timeout-minutes": 10},
            },
            "test-oracle": {
                "ai-provider": "claude",
                "ai-model": "sonnet",
                "timeout-minutes": 15,
                "raw-prompt": "Always prioritize security tests.",
            },
            "repositories": {
                "test-repo": {
                    "name": "org/test-repo",
                    "log-level": "INFO",
                    "log-file": "test-repo.log",
                    "slack-webhook-url": "https://hooks.slack.com/test",
                    "verified-job": True,
                    "pypi": {"token": "pypi-token"},
                    "events": ["push", "pull_request"],
                    "tox": {"main": "all", "dev": ["test1", "test2"], "args": "-p -x"},
                    "tox-python-version": "3.11",
                    "pre-commit": True,
                    "protected-branches": {"main": {"include-runs": ["test1"], "exclude-runs": ["test2"]}, "dev": []},
                    "container": {
                        "username": "reguser",
                        "password": "regpass",  # pragma: allowlist secret
                        "repository": "registry.com/repo",
                        "tag": "latest",
                        "release": True,
                        "build-args": ["ARG1=val1"],
                        "args": ["--no-cache"],
                    },
                    "auto-verified-and-merged-users": ["user1"],
                    "github-tokens": ["repo-token"],
                    "branch-protection": {"strict": False, "required_approving_review_count": 1},
                    "set-auto-merge-prs": ["main"],
                    "can-be-merged-required-labels": ["ready"],
                    "allow-commands-on-draft-prs": ["wip", "hold"],
                    "conventional-title": "feat,fix,docs",
                    "minimum-lgtm": 2,
                    "welcome-extra-info": "Repo-specific welcome info.",
                    "skip-checks-if-only-changed": {"build-container": ["docs/**"], "lint": ["**/*.md", "LICENSE"]},
                    "custom-check-runs": [
                        {"name": "lint", "command": "uv tool run ruff check"},
                        {"name": "security-scan", "command": "uv tool run bandit -r .", "mandatory": False},
                    ],
                }
            },
        }

    def test_valid_configs_and_example_pass_schema(
        self,
        schema_validator: jsonschema.Draft7Validator,
        valid_minimal_config: dict[str, Any],
        valid_full_config: dict[str, Any],
    ) -> None:
        """Minimal, full, and examples/config.yaml all validate against schema.yaml."""
        schema_validator.validate(valid_minimal_config)
        schema_validator.validate(valid_full_config)
        with open(EXAMPLE_CONFIG_PATH, encoding="utf-8") as fh:
            example_config = yaml.safe_load(fh)
        schema_validator.validate(example_config)

    def test_schema_structural_contracts(self, schema: dict[str, Any]) -> None:
        """Verify critical schema definitions and defaults in schema.yaml."""
        global_props = schema["properties"]
        repo_props = schema["properties"]["repositories"]["additionalProperties"]["properties"]

        assert "tox-args" not in repo_props, "tox-args must NOT be a standalone property"
        assert repo_props["tox"]["properties"]["args"]["type"] == "string"
        assert repo_props["default-status-checks"]["type"] == "array"
        assert repo_props["default-status-checks"]["items"]["type"] == "string"

        assert schema["$defs"]["welcome-extra-info"]["type"] == "string"
        assert schema["$defs"]["welcome-extra-info"]["maxLength"] == 10240
        assert global_props["max-concurrent-checks"]["type"] == "integer"
        assert global_props["max-concurrent-checks"]["minimum"] == 1
        assert global_props["max-concurrent-checks"]["default"] == 20
        assert "max-concurrent-checks" not in repo_props
        for props in (global_props, repo_props):
            assert props["welcome-extra-info"]["$ref"] == "#/$defs/welcome-extra-info"
            assert props["allow-merge-command"]["type"] == "boolean"
            assert props["allow-merge-command"]["default"] is False
            assert props["merge-command-method"]["enum"] == ["squash", "merge", "rebase"]
            assert props["merge-command-method"]["default"] == "squash"

    @pytest.mark.parametrize("section", ["ai-features", "test-oracle"])
    @pytest.mark.parametrize("level", ["global", "repository"])
    @pytest.mark.parametrize("provider", ["claude", "gemini", "google-vertex", "EnMaaS"])
    def test_ai_provider_accepts_non_empty_strings(
        self,
        valid_minimal_config: dict[str, Any],
        schema_validator: jsonschema.Draft7Validator,
        section: str,
        level: str,
        provider: str,
    ) -> None:
        """ai-features and test-oracle accept arbitrary non-empty ai-provider strings at both levels."""
        cfg = deepcopy(valid_minimal_config)
        target = cfg if level == "global" else cfg["repositories"]["test-repo"]
        target[section] = {"ai-provider": provider, "ai-model": "test-model"}
        schema_validator.validate(cfg)

    @pytest.mark.parametrize(
        ("mutator", "expected_validator", "expected_path", "error_match"),
        [
            pytest.param(
                lambda c: c.update({"log-level": "VERBOSE"}), "enum", ["log-level"], "VERBOSE", id="invalid-log-level"
            ),
            pytest.param(
                lambda c: c.update({"skip-checks-if-only-changed": {"tox": "**/*.md"}}),
                "type",
                ["skip-checks-if-only-changed", "tox"],
                "array",
                id="skip-checks-not-a-list",
            ),
            pytest.param(
                lambda c: c.update({"skip-checks-if-only-changed": {"can-be-merged": ["**/*.md"]}}),
                "not",
                ["skip-checks-if-only-changed"],
                "can-be-merged",
                id="skip-checks-protected-check",
            ),
            pytest.param(
                lambda c: c.update({"max-concurrent-checks": 0}),
                "minimum",
                ["max-concurrent-checks"],
                "minimum",
                id="max-concurrent-checks-zero",
            ),
            pytest.param(
                lambda c: c.update({"max-concurrent-checks": -2}),
                "minimum",
                ["max-concurrent-checks"],
                "minimum",
                id="max-concurrent-checks-negative",
            ),
            pytest.param(
                lambda c: c.update({"max-concurrent-checks": "4"}),
                "type",
                ["max-concurrent-checks"],
                "integer",
                id="max-concurrent-checks-string",
            ),
            pytest.param(
                lambda c: c.update({"merge-command-method": "fast-forward"}),
                "enum",
                ["merge-command-method"],
                "fast-forward",
                id="bad-merge",
            ),
            pytest.param(
                lambda c: c.update({"welcome-extra-info": "x" * 10241}),
                "maxLength",
                ["welcome-extra-info"],
                "too long",
                id="welcome-extra-info-too-long",
            ),
            pytest.param(
                lambda c: c["repositories"]["test-repo"].update({"tox": {"args": ["-p", "-x"]}}),
                "type",
                ["repositories", "test-repo", "tox", "args"],
                "string",
                id="tox-args-array-rejected",
            ),
            pytest.param(
                lambda c: c.update({"ai-features": {"ai-provider": "", "ai-model": "m"}}),
                "minLength",
                ["ai-features", "ai-provider"],
                "",
                id="global-ai-provider-empty",
            ),
            pytest.param(
                lambda c: c["repositories"]["test-repo"].update({"ai-features": {"ai-provider": 123, "ai-model": "m"}}),
                "type",
                ["repositories", "test-repo", "ai-features", "ai-provider"],
                "string",
                id="repo-ai-provider-int",
            ),
            pytest.param(
                lambda c: c.update({"test-oracle": {"ai-provider": "", "ai-model": "m"}}),
                "minLength",
                ["test-oracle", "ai-provider"],
                "",
                id="global-oracle-provider-empty",
            ),
            pytest.param(
                lambda c: c["repositories"]["test-repo"].update({"test-oracle": {"ai-provider": 123, "ai-model": "m"}}),
                "type",
                ["repositories", "test-repo", "test-oracle", "ai-provider"],
                "string",
                id="repo-oracle-provider-int",
            ),
            pytest.param(
                lambda c: c.update({
                    "test-oracle": {"server-url": "http://localhost:8000", "ai-provider": "claude", "ai-model": "m"}
                }),
                "additionalProperties",
                ["test-oracle"],
                "server-url",
                id="global-oracle-rejects-server-url",
            ),
            pytest.param(
                lambda c: c["repositories"]["test-repo"].update({
                    "test-oracle": {"server-url": "http://localhost:8000", "ai-provider": "claude", "ai-model": "m"}
                }),
                "additionalProperties",
                ["repositories", "test-repo", "test-oracle"],
                "server-url",
                id="repo-oracle-rejects-server-url",
            ),
            pytest.param(
                lambda c: c.update({"test-oracle": {"ai-provider": "claude", "ai-model": "m", "timeout-minutes": 0}}),
                "minimum",
                ["test-oracle", "timeout-minutes"],
                "minimum",
                id="global-oracle-timeout-zero",
            ),
            pytest.param(
                lambda c: c["repositories"]["test-repo"].update({
                    "test-oracle": {"ai-provider": "claude", "ai-model": "m", "timeout-minutes": 0}
                }),
                "minimum",
                ["repositories", "test-repo", "test-oracle", "timeout-minutes"],
                "minimum",
                id="repo-oracle-timeout-zero",
            ),
        ],
    )
    def test_schema_rejects_invalid_configs(
        self,
        valid_minimal_config: dict[str, Any],
        schema_validator: jsonschema.Draft7Validator,
        mutator: Any,
        expected_validator: str,
        expected_path: list[str],
        error_match: str,
    ) -> None:
        """Schema validation rejects invalid types, enums, bounds, and disallowed properties on exact fields."""
        cfg = deepcopy(valid_minimal_config)
        mutator(cfg)
        with pytest.raises(jsonschema.ValidationError) as exc_info:
            schema_validator.validate(cfg)
        assert exc_info.value.validator == expected_validator
        assert list(exc_info.value.path) == expected_path
        if error_match:
            assert error_match in str(exc_info.value)

    @pytest.mark.parametrize("level", ["global", "repository"])
    def test_labels_invalid_category_rejected(
        self,
        tmp_path: Path,
        valid_minimal_config: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        level: str,
    ) -> None:
        """Config rejects invalid label categories at both global and repository levels."""
        cfg = deepcopy(valid_minimal_config)
        target = cfg if level == "global" else cfg["repositories"]["test-repo"]
        target["labels"] = {"enabled-labels": ["invalid-category"]}
        (tmp_path / "config.yaml").write_text(yaml.dump(cfg), encoding="utf-8")
        monkeypatch.setenv("WEBHOOK_SERVER_DATA_DIR", str(tmp_path))

        with pytest.raises(ValueError, match=r"Invalid label categories in enabled-labels"):
            Config()

    def test_labels_empty_and_valid_categories_accepted(
        self,
        tmp_path: Path,
        valid_minimal_config: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Config accepts empty and valid enabled-labels arrays at both levels."""
        cfg = deepcopy(valid_minimal_config)
        cfg["labels"] = {"enabled-labels": []}
        cfg["repositories"]["test-repo"]["labels"] = {"enabled-labels": ["verified", "size"]}
        (tmp_path / "config.yaml").write_text(yaml.dump(cfg), encoding="utf-8")
        monkeypatch.setenv("WEBHOOK_SERVER_DATA_DIR", str(tmp_path))

        loaded = Config()
        assert loaded.root_data["labels"]["enabled-labels"] == []
        assert loaded.root_data["repositories"]["test-repo"]["labels"]["enabled-labels"] == ["verified", "size"]

    @pytest.mark.parametrize(
        ("content", "expected_exc"),
        [
            pytest.param("{}", ValueError, id="empty-config"),
            pytest.param("invalid: yaml: content: [unclosed", yaml.YAMLError, id="malformed-yaml"),
        ],
    )
    def test_config_rejects_empty_and_malformed_yaml(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        content: str,
        expected_exc: type[Exception],
    ) -> None:
        """Config raises ValueError on empty config and YAMLError on invalid YAML."""
        (tmp_path / "config.yaml").write_text(content, encoding="utf-8")
        monkeypatch.setenv("WEBHOOK_SERVER_DATA_DIR", str(tmp_path))

        with pytest.raises(expected_exc):
            Config()

    @pytest.mark.parametrize(
        ("value", "should_fail"),
        [
            pytest.param(1, False, id="valid-one"),
            pytest.param(4, False, id="valid-four"),
            pytest.param(0, True, id="zero"),
            pytest.param(-1, True, id="negative"),
            pytest.param("2", True, id="string"),
            pytest.param(True, True, id="bool"),
        ],
    )
    def test_config_validates_max_concurrent_checks(
        self,
        tmp_path: Path,
        valid_minimal_config: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        value: Any,
        should_fail: bool,
    ) -> None:
        """Config rejects non-integer, boolean, or < 1 values for max-concurrent-checks."""
        cfg = deepcopy(valid_minimal_config)
        cfg["max-concurrent-checks"] = value
        (tmp_path / "config.yaml").write_text(yaml.dump(cfg), encoding="utf-8")
        monkeypatch.setenv("WEBHOOK_SERVER_DATA_DIR", str(tmp_path))

        if should_fail:
            with pytest.raises(ValueError, match="Invalid max-concurrent-checks"):
                Config()
        else:
            loaded = Config()
            assert loaded.root_data["max-concurrent-checks"] == value
