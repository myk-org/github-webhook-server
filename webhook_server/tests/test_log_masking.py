"""Security tests for log masking.

Pins the no-leak invariant across both masking layers:
1. Exact-match redaction for secrets loaded from config.
2. Broad keyword patterns as the backstop for unknown/rotated credentials.
"""

from __future__ import annotations

import io
import logging
import os
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
import yaml

from webhook_server.libs.config import Config
from webhook_server.libs.log_parser import LogParser
from webhook_server.utils import masking
from webhook_server.utils.context import clear_context, create_context
from webhook_server.utils.helpers import log_rate_limit
from webhook_server.utils.masking import (
    DEFAULT_MASKING_PATTERNS,
    SecretRedactionFilter,
    apply_masking,
    attach_masking,
    config_secret_values,
)
from webhook_server.utils.structured_logger import StructuredLogWriter

# Real-shaped fabricated secrets assembled from parts so no contiguous token literal sits in source.
GITHUB_TOKEN = "ghp_" + "A1b2C3d4E5f6" + "G7h8I9j0K1l2"  # pragma: allowlist secret
OAUTH_TOKEN = "gho_" + "A1b2C3d4E5f6" + "G7h8I9j0K1l2"  # pragma: allowlist secret
SERVER_TOKEN = "ghs_" + "A1b2C3d4E5f6" + "G7h8I9j0K1l2"  # pragma: allowlist secret
FINE_GRAINED_TOKEN = "github_pat_" + "11ABCDEFG" + "0abcdefghijklmnopqrstuvwxyz0123456789"  # pragma: allowlist secret
PYPI_TOKEN = "pypi-" + "AgEIcHlwaS5vcmc"  # pragma: allowlist secret
AWS_ACCESS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"  # pragma: allowlist secret
PASSWORD = "hunter2" + "correcthorse"  # pragma: allowlist secret
PEM_KEY = "-----BEGIN " + "RSA PRIVATE " + "KEY-----"
SLACK_WEBHOOK_URL = "https://hooks.slack.com/" + "services/T000/B000/XXXXXXXX"  # pragma: allowlist secret

SECRETS: list[str] = [
    GITHUB_TOKEN,
    OAUTH_TOKEN,
    SERVER_TOKEN,
    FINE_GRAINED_TOKEN,
    PYPI_TOKEN,
    AWS_ACCESS_KEY,
    PASSWORD,
    PEM_KEY,
    SLACK_WEBHOOK_URL,
]

ASSIGNMENTS: list[str] = [
    "password={secret}",
    "password: {secret}",
    "password {secret}",
    "--password {secret}",
    "token={secret}",
    "token: {secret}",
    "token {secret}",
    "GITHUB_TOKEN={secret}",
    "github_token={secret}",
    "login={secret}",
    "login: {secret}",
    "username: {secret}",
    "secret: {secret}",
    "api_key={secret}",
    "apikey={secret}",
    "private_key: {secret}",
    "webhook_secret={secret}",
    "pypi: {secret}",
    "--username {secret}",
    "-u {secret}",
    "-p {secret}",
    "--creds {secret}",
    "container_repository_password={secret}",
    "slack-webhook-url: {secret}",
    "webhook_url={secret}",
    "github-app-id={secret}",
]


def _make_capture_logger(name: str) -> tuple[logging.Logger, io.StringIO]:
    """Build an isolated INFO-level logger capturing formatted output into a StringIO buffer."""
    stream = io.StringIO()
    logger = logging.getLogger(name)
    logger.handlers.clear()
    logger.filters.clear()
    logger.propagate = False
    logger.setLevel(logging.INFO)
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    return logger, stream


def _write_config(tmp_path: Path, body: str) -> str:
    path = tmp_path / "config.yaml"
    path.write_text(body, encoding="utf-8")
    return str(path)


class _FileConfig:
    """Config stub backed by a real YAML file so _config_fingerprint() runs against real stat metadata."""

    def __init__(self, config_path: str, repository: str = "") -> None:
        self.config_path = config_path
        self.repository = repository

    def get_value(self, value: str, return_on_none: Any = None, extra_dict: Any = None) -> Any:
        with open(self.config_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        for key in (f"repositories.{self.repository}.{value}" if self.repository else "", value):
            node: Any = data
            for part in key.split("."):
                if not isinstance(node, dict):
                    node = None
                    break
                node = node.get(part)
            if node is not None:
                return node
        return return_on_none


class TestNoSecretSurvivesMasking:
    @pytest.mark.parametrize("assignment", ASSIGNMENTS)
    def test_keyword_assignment_never_leaks(self, assignment: str) -> None:
        """No secret shape may survive any keyword form through apply_masking."""
        for secret in SECRETS:
            line = assignment.format(secret=secret)
            out = apply_masking(line, mask_sensitive=True, secrets=[], patterns=DEFAULT_MASKING_PATTERNS)
            assert secret not in out, f"{secret[:12]}... leaked from {line!r} -> {out!r}"

    @pytest.mark.parametrize("template", ["raw value {secret}", "{secret}", "trailing {secret} words", "a {secret}"])
    def test_config_secret_is_masked_without_any_keyword(self, template: str) -> None:
        """Exact-match redaction masks known secrets anywhere in a line."""
        for secret in SECRETS:
            line = template.format(secret=secret)
            out = apply_masking(line, mask_sensitive=True, secrets=SECRETS, patterns=DEFAULT_MASKING_PATTERNS)
            assert secret not in out, f"config secret leaked: {line!r} -> {out!r}"

    def test_unknown_value_without_keyword_is_documented_gap(self) -> None:
        """Pins the real boundary of keyword-only masking when secrets list is empty."""
        out = apply_masking(
            f"some value {GITHUB_TOKEN} trailing",
            mask_sensitive=True,
            secrets=[],
            patterns=DEFAULT_MASKING_PATTERNS,
        )
        assert GITHUB_TOKEN in out

    def test_no_empty_pattern(self) -> None:
        """An empty pattern would match everywhere and corrupt every log line."""
        assert "" not in DEFAULT_MASKING_PATTERNS
        assert all(p.strip() for p in DEFAULT_MASKING_PATTERNS)


class TestOurLogLinesSurviveMasking:
    """Operational token-selection log lines must not be mangled by the filter."""

    @pytest.mark.parametrize(
        "line",
        [
            "API spend: deadlock1bot 3 API calls (initial: 4999, remaining: 4996, reset in 3595s)",
            "[deadlock1bot] API rate limit: 4873 of 5000",
            "Get API and tokens for repository myk-org/for-testing-only [1a2b3c4d-5678]",
            "API user myakove-bot selected with highest rate limit: 4624",
            "[SUCCESS] Webhook completed [check_run, hook 42, tokens:4 (deadlock1bot)]",
        ],
    )
    def test_operational_lines_are_untouched(self, line: str) -> None:
        out = apply_masking(line, mask_sensitive=True, secrets=SECRETS, patterns=DEFAULT_MASKING_PATTERNS)
        assert out == line, f"our own log line got masked: {line!r} -> {out!r}"


class TestMaskSensitiveDataAndDeliveryPrefix:
    def test_log_rate_limit_prepends_delivery_prefix(self) -> None:
        """The prefix carries the delivery id so interleaved webhooks can be told apart."""
        logger = Mock(spec=logging.Logger)
        with patch("webhook_server.utils.helpers.get_logger_with_params", return_value=logger):
            log_rate_limit(remaining=100, limit=5000, api_user="bob", log_prefix="Get API [abc-123]")
        messages: list[Any] = [c.args[0] for c in logger.debug.call_args_list + logger.warning.call_args_list]
        assert messages, "log_rate_limit emitted nothing"
        assert any("abc-123" in m and "bob" in m for m in messages), messages

    def test_mask_sensitive_flag_controls_apply_masking(self) -> None:
        """mask_sensitive=False returns line byte-for-byte untouched; True masks secrets and keywords."""
        line = f"token: {GITHUB_TOKEN} login: alice password: {PASSWORD}"
        assert apply_masking(line, mask_sensitive=False, secrets=[GITHUB_TOKEN]) == line

        masked = apply_masking(line, mask_sensitive=True, secrets=[GITHUB_TOKEN])
        assert GITHUB_TOKEN not in masked
        assert PASSWORD not in masked
        assert "*****" in masked


class TestRealLoggerEmissionMasking:
    """Masking tests exercising real logger emission (not bare factory checks)."""

    @pytest.mark.parametrize("mask_sensitive", [True, False])
    def test_lazy_percent_args_via_attach_masking(self, mask_sensitive: bool) -> None:
        """Secrets in lazy %-args are masked when enabled, preserved when disabled, and never drop records."""
        logger, stream = _make_capture_logger(f"leak-probe-args-{mask_sensitive}")
        attach_masking(logger, mask_sensitive=mask_sensitive, secrets=[GITHUB_TOKEN])

        logger.info("%s: token", GITHUB_TOKEN)
        logger.info("using %s", GITHUB_TOKEN)

        output = stream.getvalue()
        assert output.strip(), "logging dropped the record"
        if mask_sensitive:
            assert GITHUB_TOKEN not in output
        else:
            assert GITHUB_TOKEN in output

    def test_component_loggers_emit_masked_output(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Config, LogParser, and StructuredLogWriter attach masking so emitted records redact secrets."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            f"github-tokens:\n  - {GITHUB_TOKEN}\n"
            f"mask-sensitive-data: true\n"
            f"repositories:\n  test-repo:\n    name: org/test-repo\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("WEBHOOK_SERVER_DATA_DIR", str(tmp_path))

        cfg = Config(repository="test-repo")
        parser = LogParser()
        writer = StructuredLogWriter(config=cfg)

        for label, component_logger, msg in (
            ("config", cfg.logger, f"leaked {GITHUB_TOKEN}"),
            ("log_parser", parser.logger, f"token: {GITHUB_TOKEN}"),
            ("structured_logger", writer.logger, f"leaked {GITHUB_TOKEN}"),
        ):
            stream = io.StringIO()
            handler = logging.StreamHandler(stream)
            handler.setFormatter(logging.Formatter("%(message)s"))
            original_handlers = list(component_logger.handlers)
            original_level = component_logger.level
            try:
                component_logger.handlers = [handler]
                component_logger.setLevel(logging.INFO)
                component_logger.info(msg)
            finally:
                component_logger.handlers = original_handlers
                component_logger.setLevel(original_level)

            output = stream.getvalue()
            assert output.strip(), f"{label} logger emitted nothing"
            assert GITHUB_TOKEN not in output, f"{label} logger leaked secret: {output!r}"

    def test_attach_masking_filter_lifecycle_and_refresh(self) -> None:
        """attach_masking attaches once, preserves filter on disable, and refreshes secrets on real emission."""
        fresh_logger, _ = _make_capture_logger(f"attach-disabled-{id(self)}")
        attach_masking(fresh_logger, mask_sensitive=False, secrets=[GITHUB_TOKEN])
        assert not any(isinstance(f, SecretRedactionFilter) for f in fresh_logger.filters)

        logger, stream = _make_capture_logger(f"attach-lifecycle-{id(self)}")
        attach_masking(logger, mask_sensitive=True, secrets=["stale-secret-value"])
        attach_masking(logger, mask_sensitive=False, secrets=[])
        assert any(isinstance(f, SecretRedactionFilter) for f in logger.filters)

        attach_masking(logger, mask_sensitive=True, secrets=[GITHUB_TOKEN])
        attach_masking(logger, mask_sensitive=True, secrets=[GITHUB_TOKEN])
        assert sum(isinstance(f, SecretRedactionFilter) for f in logger.filters) == 1

        logger.info("raw value %s here", GITHUB_TOKEN)
        output = stream.getvalue()
        assert output.strip(), "nothing was logged"
        assert GITHUB_TOKEN not in output

    @pytest.mark.parametrize(
        ("repository", "attach_with", "expect_exposed"),
        [
            ("off", "off", True),
            ("masked-repo", "on", False),
        ],
    )
    def test_per_repository_masking_isolation(self, repository: str, attach_with: str, expect_exposed: bool) -> None:
        """A repo disabling masking unmasks its own records without unmasking neighbouring repos."""
        logger, stream = _make_capture_logger(f"per-repo-{attach_with}-{repository}")
        attach_masking(logger, mask_sensitive=attach_with != "off", secrets=[GITHUB_TOKEN], repository=attach_with)
        if attach_with != "off":
            attach_masking(logger, mask_sensitive=False, secrets=[GITHUB_TOKEN], repository="other-repo")

        try:
            create_context(
                hook_id="h1",
                event_type="check_run",
                repository=repository,
                repository_full_name=f"org/{repository}",
            )
            logger.info("value %s", GITHUB_TOKEN)
        finally:
            clear_context()

        output = stream.getvalue()
        assert output.strip(), "nothing was logged"
        if expect_exposed:
            assert GITHUB_TOKEN in output
        else:
            assert GITHUB_TOKEN not in output


class TestConfigSecretValuesAndCache:
    """Repository-scoped secret harvesting and file-fingerprinted cache invalidation."""

    class _FakeConfig:
        def __init__(self, values: dict[str, Any]) -> None:
            self._values = values
            self.config_path = "/nonexistent/config.yaml"

        def get_value(self, value: str, return_on_none: Any = None, extra_dict: Any = None) -> Any:
            return self._values.get(value, return_on_none)

    def test_collects_global_and_repo_secrets_and_skips_short_values(self) -> None:
        """Harvests global and mapping-based per-repository tokens while skipping short values."""
        cfg = self._FakeConfig({
            "github-tokens": [GITHUB_TOKEN],
            "repositories": {"org/repo": {"github-tokens": [PYPI_TOKEN]}},
        })
        collected = config_secret_values(cfg)
        assert GITHUB_TOKEN in collected
        assert PYPI_TOKEN in collected

        short_cfg = self._FakeConfig({"github-tokens": ["abc"], "repositories": {}})
        assert config_secret_values(short_cfg) == []

    def test_cache_hits_on_unchanged_file_and_invalidates_on_change(self, tmp_path: Path) -> None:
        """Cache reuses parsed secrets for unchanged file and invalidates when mtime/content changes."""
        masking._SECRET_VALUES_CACHE.clear()
        cfg = _FileConfig(_write_config(tmp_path, f"github-tokens:\n  - {GITHUB_TOKEN}\n"))

        first = config_secret_values(cfg)
        second = config_secret_values(cfg)
        assert first == second == [GITHUB_TOKEN]
        assert len(masking._SECRET_VALUES_CACHE) == 1

        os.utime(cfg.config_path, (0, 0))
        _write_config(tmp_path, f"github-tokens:\n  - {OAUTH_TOKEN}\n")
        assert config_secret_values(cfg) == [OAUTH_TOKEN]

    def test_cache_isolates_different_repositories(self, tmp_path: Path) -> None:
        """Cache key includes repository so per-repo overrides never bleed across repositories."""
        masking._SECRET_VALUES_CACHE.clear()
        path = _write_config(
            tmp_path,
            f"github-tokens:\n  - {GITHUB_TOKEN}\n"
            f"repositories:\n"
            f"  one:\n    github-tokens:\n      - {PYPI_TOKEN}\n"
            f"  two:\n    github-tokens:\n      - {AWS_ACCESS_KEY}\n",
        )

        root_values = config_secret_values(_FileConfig(path, repository=""))
        one_values = config_secret_values(_FileConfig(path, repository="one"))
        two_values = config_secret_values(_FileConfig(path, repository="two"))

        assert GITHUB_TOKEN in root_values
        assert PYPI_TOKEN in one_values
        assert GITHUB_TOKEN not in one_values
        assert AWS_ACCESS_KEY in two_values
