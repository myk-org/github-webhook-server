# AGENTS.md

## Commands
- Setup: `uv sync && source .venv/bin/activate`
- Dev server: `uv run entrypoint.py`
- Prod server: `WEBHOOK_SERVER_DATA_DIR=/path/to/data uv run entrypoint.py`
- Test: `uv run --group tests pytest -n auto`
- Test + coverage: `uv run --group tests pytest -n auto --cov=webhook_server`
- Schema tests: `uv run pytest webhook_server/tests/test_config_schema.py -v`
- Lint + static checks: `uvx prek run --all-files` (covers ruff, ruff-format, mypy, flake8, gitleaks, detect-secrets, eslint, pi-docsite-check — the only supported way to run them)
- CI gate: `uvx tox` (runs the `unittests` and `unused-code` environments — this is what CI actually runs; `uvx` needs no install. Plain `tox` works if you have it globally)
- Full verify: `uvx prek run --all-files && uvx tox`
- Docs: edit `docs/*.md` only — never build or commit the site in a PR (see [Documentation](#documentation))

## Definition of Done
A task is complete when ALL pass:
1. `uvx prek run --all-files` exits 0 — the only lint/type/static gate
2. `uvx tox` exits 0 — **this is the gate CI runs**, and it is not covered by anything else below. It runs `unittests` (pytest over `webhook_server/tests` and `scripts`) plus `unused-code`, which fails on dead code. Passing `prek` and pytest does NOT imply tox passes: dead code is invisible to both.
3. All imports at top of file, complete type hints on all functions

> **Why tox is separate:** `unused-code` has no local equivalent in `prek` or a bare `pytest` run. Code that is never called — a leftover function, an unused import — passes every other check and fails here. Do not treat a green `prek` + `pytest` as ready to push.

## When Blocked
- Tests fail after 3 attempts → stop, report failing test with full output
- PyGithub rate limit → switch token (multi-token failover is built in)
- Missing config key → check `webhook_server/config/schema.yaml` before asking
- Merge conflicts → stop, show conflicting files
- 🚫 Never delete files to fix errors, force push, skip tests, or commit secrets

## Project
FastAPI-based GitHub webhook server automating repository management and PR workflows.
Handlers in `webhook_server/libs/handlers/` process events; config via YAML with schema validation.
See `docs/` for architecture and configuration reference docs.

- Stack: Python 3.14, FastAPI, PyGithub, gql, aiohttp
- Internal APIs — no backward compat; only `config.yaml`, `.github-webhook-server.yaml`, `.github-webhook-server-welcome-message.md`, and webhook payloads are stable
- Config: `webhook_server/libs/config.py` (schema: `webhook_server/config/schema.yaml`)
- GitHub API: `webhook_server/libs/github_api.py` — PyGithub REST v3, multi-token failover
- Log viewer: `webhook_server/web/log_viewer.py` — WebSocket streaming
- Sidecar: `sidecar-helper/` — Node.js pi-sidecar bridge for AI features (see `entrypoint.sh`)

## Documentation
`docs/**/*.md` and `docs/nav.json` are the **only** tracked files under `docs/`. Everything else there — `docs/*.html`, `docs/assets/**`, `docs/.nojekyll`, `docs/llms.txt`, `docs/llms-full.txt`, `docs/search-index.json` — is build output: gitignored, and built and deployed to Pages by `.github/workflows/docs.yml` after merge. Never edit it by hand.

### The docs rule

**Decide whether the change needs docs, edit `docs/<slug>.md` if it does, and stop there.** Anything user-visible does: new/renamed/removed config keys or events, changed defaults or log output, new CLI flags, changed API responses, new behaviour operators must know about. A refactor with no observable difference does not.

**Validate with `uvx pi-docsite@latest --check --docs-dir docs`, and never commit generated build output.** `--check` validates every `docs/*.md` file and `docs/nav.json` in memory without writing files. Local pre-commit (`pi-docsite-check` in `.pre-commit-config.yaml`) runs it on `docs/*.md` and `docs/*.json`, and `.github/workflows/docs-guard.yml` runs both the generated-docs diff guard (deletions are allowed) and `pi-docsite --check` on every PR. The build is global — `search-index.json` and `llms-full.txt` are computed from every page — so a committed build makes any two docs PRs conflict in bytes they never authored. The `docs.yml` Action builds from source after merge.

**A branch cut before the migration still carries the removed files.** Its next sync with main conflicts on `docs/*.html`, `docs/assets/**`, `docs/llms*.txt`, `docs/search-index.json`. Resolve those by deleting them (`git rm -r <path>`) — never by regenerating: regenerating re-creates the conflict you are resolving, and the guard then fails the PR for adding a generated path.

- Local preview only (output is gitignored, so nothing lands in a commit): `uvx pi-docsite@latest --docs-dir docs --tagline "Keep GitHub pull requests moving with automated checks, approvals, labels, cherry-picks, and release workflows."` then serve `docs/` over HTTP (e.g. `uv run python -m http.server -d docs 8000`). Open the `.html` over HTTP, not `file://` — the sidebar and search need it. Delete the output afterwards (`git clean -fdX docs/`) so a later `git status` stays honest.
- `.github/workflows/docs.yml` always runs `uvx pi-docsite@latest` (unpinned) so Pages builds automatically pick up the latest `pi-docsite` release. Never pin a `pi-docsite` version in workflows, docs, or configs.
- `--project-name` and `--repo-url` are derived from the git remote — only the tagline needs repeating. Nothing is vendored and no docs build dependency is committed.

Markdown rules that the renderer depends on:
- Every file starts with exactly one H1 — it becomes the page title and the sidebar label
- Every file has balanced ``` fences and every fenced code block declares a language tag (e.g. `bash`, `yaml`, `text`). Run `uvx pi-docsite@latest --check` to validate.
- Use `| tables |` for tabular data; tables inside a code fence render as raw text
- Cross-link other pages by slug: `[label](other-page.html)`

Adding a new page: create `docs/<slug>.md` with one H1, then add its slug to `docs/nav.json` — array order is display order. A page missing from `nav.json` is still built, but lands under a fallback group named `More` and the build prints a note naming it.

## When Writing Code

### PyGithub: Always Use `github_api_call()` (blocks event loop otherwise)
```python
from webhook_server.utils.github_retry import github_api_call

# ✅ CORRECT — async, with retry for HTTP 500/502/503/504
await github_api_call(pr.create_issue_comment, "Comment", logger=self.logger, log_prefix=self.log_prefix)
is_draft = await github_api_call(lambda: pr.draft, logger=self.logger, log_prefix=self.log_prefix)
commits = await github_api_call(lambda: list(pr.get_commits()), logger=self.logger, log_prefix=self.log_prefix)

# ❌ WRONG — blocks event loop, no retry
pr.create_issue_comment("Comment")
```
1. Method call → `github_api_call(obj.method, args)`
2. Property (not from webhook payload) → `github_api_call(lambda: obj.prop)`
3. PaginatedList → `github_api_call(lambda: list(...))`
4. Webhook payload attribute (`.number`, `.title`, `.body`) → safe, no wrapping
5. Unsure → wrap it

### Anti-Defensive Programming: Fail-Fast
```python
# ❌ WRONG — config is required, ALWAYS provided
if self.config:
    value = self.config.get_value("key")

# ✅ CORRECT — fail-fast; KeyError = legitimate bug
value = self.config.get_value("key")
```
- Do not return fake defaults (`""`, `0`, `None`, `[]`, `{}`) to hide missing data — raise instead
- Defensive checks OK only for: `__del__`, `Type | None` params, lazy init, external libs
- Guarantees: `repository_data` always set before handlers; webhook `user.node_id`/`sender` always exist

### Patterns
- Logging: `get_logger_with_params(repository_name=, log_file_name=)` — use `logger.exception()` for tracebacks
- Config: `Config(repository="org/repo").get_value("key", default)`
- Collaborator data: nothing pre-fetched — use `OwnersFileHandler.get_all_repository_collaborators()` (REST via `github_api_call`). `Config.repository_data` is YAML config only, never GitHub data
- Context tracking: `get_context()` → `start_step()` / `complete_step()` / `fail_step()` (see `app.py`)
- Always re-raise `asyncio.CancelledError`
- All imports at top — no in-function imports (`TYPE_CHECKING` conditional imports are OK)

## When Adding a Handler
1. Create `webhook_server/libs/handlers/<name>.py` — implement `__init__(self, github_webhook, ...)` + `process_event(event_data)`
2. Add tests in `webhook_server/tests/test_<name>_handler.py`
3. Register in `app.py`
4. Run: `uv run --group tests pytest -n auto --cov=webhook_server`

## When Updating Config
1. Edit `webhook_server/config/schema.yaml`
2. Run: `uv run pytest webhook_server/tests/test_config_schema.py -v`
3. Update `examples/config.yaml`

## When Bumping the Sidecar

`@myk-org/pi-sidecar` (npm) and `pi-sidecar-client` (PyPI) are released together and share one version number.

- **Bump both in the same change** — `sidecar-helper/package.json` and `pyproject.toml` — and regenerate both lockfiles. A half-applied bump leaves two runtimes disagreeing with nothing reporting the error.
- **Never pin either with an exact version.** Use a range (`>=X.Y.Z`). An exact pin never moves, so no upstream fix can ever reach it — a repo pinned at `4.6.2` stayed exposed to five CVEs that a range would have picked up.
- **Delete `package-lock.json` before reinstalling** — `rm -f package-lock.json && rm -rf node_modules && npm install`. Do not just re-run `npm install`: npm preserves existing lock entries that still satisfy their ranges, so the lock reports the new sidecar version at the top while the pre-bump tree survives underneath. That result reads like a successful bump and scans clean of nothing. A stale tree looks *more* trustworthy than an obviously stale pin.
- **Verify the resolved tree, not the version string.** `npm ls adm-zip sharp` for `invalid`/`extraneous`, and confirm every copy in the lock is at or above the fixed version. The dependency declaration can be correct while the installed artifact is not — pi-sidecar 4.6.4 fixed its `package.json` but kept shipping a root-level `npm-shrinkwrap.json` that overrode it.
- **Verify against the packed artifact, not the workspace:** `npm pack @myk-org/pi-sidecar@X.Y.Z` and confirm the expected file set. A local workspace symlinks the package, so a broken published tarball never shows up locally.

## When Testing
- Mock PyGithub: patch `asyncio.to_thread` since `github_api_call` delegates to it
- Test tokens: `TEST_GITHUB_TOKEN = "ghp_test1234..."  # pragma: allowlist secret`
- Tests location: `webhook_server/tests/`

### Test Hygiene (Avoid Bloat)
- Use `@pytest.mark.parametrize` / table-driven tests instead of separate `def test_*` pileups per input permutation or review finding
- No test theater: no inline re-implementations of production helpers, mock-return echoes, flaky wall-clock/RSS benchmarks, or dead uncollected files
- Extend the owning module's existing test file instead of creating per-PR micro-files or duplicating fixtures
- Test observable behavior and state transitions, not exact log wording, comment prose, or HTML/CSS cosmetics
- No `.read_text()` / `inspect.getsource()` grepping of docs, prompts, or source text — exercise runtime code
- Test public contracts rather than private helpers or stdlib tautologies already covered through public APIs

## Security
- **NEVER expose log viewer (`/logs/*`) to public internet** — endpoints are unauthenticated; deploy on trusted networks only
- Tokens: env vars or secret management, never committed — use `mask-sensitive-data` schema option
- AI conflict resolution prompts include user-controlled commit messages — mitigated by restricting AI to read-only git tools + file edit/write + scoped git rm (no bash, no recursive delete)

## Boundaries
- ✅ Always: run full verify before committing, type hints on all functions, wrap PyGithub in `github_api_call()`
- ⚠️ Ask first: adding dependencies, modifying `entrypoint.sh`, changing schema structure
- 🚫 Never: commit tokens/secrets, use `python`/`pip` directly (use `uv`), pin the sidecar to an exact version, bump one sidecar package without the other
