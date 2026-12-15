# Couchbase Lite System Test Harness (TDK)

System-level test harness for Couchbase Lite releases across all supported platforms. Drives per-platform test servers from a Python framework against Sync Gateway (SGW) and Couchbase Server (CBS).

## Architecture

```
┌──────────────────┐     ┌──────────────────┐     ┌──────────────────────────┐
│   Environment    │────▶│   Client (TDK)   │────▶│     Test Servers         │
│  CBS + SGW + ES  │     │ Python framework │     │ C │ .NET │ iOS │ JVM │ JS│
│  (AWS / Docker)  │     │ `cbltest` package│     │ (per-platform binaries)  │
└──────────────────┘     └────────┬─────────┘     └──────────────────────────┘
                                  │
                          ┌───────▼────────┐
                          │     Tests      │
                          │ functional/... │
                          └────────────────┘
```

## Directory Map

| Path             | Contents                                                                                  | Sub-doc                                     |
|------------------|-------------------------------------------------------------------------------------------|---------------------------------------------|
| `client/`        | `cbltest` Python framework, pytest plugins, request/response API                          | [client/AGENTS.md](client/AGENTS.md)        |
| `tests/`         | `functional/`, `multiplatform/` and `upgrade_sgw/` suites, stress tests in their `stress/` folders  | [tests/AGENTS.md](tests/AGENTS.md)          |
| `servers/`       | Per-platform test servers: `c/`, `dotnet/`, `ios/`, `jak/`, `javascript/`, `reactnative/` | [servers/AGENTS.md](servers/AGENTS.md)      |
| `environment/`   | `aws/` (Terraform + orchestrator), `local/`, `LogSlurp/`, `otel-collector/`               | [environment/AGENTS.md](environment/AGENTS.md) |
| `jenkins/`       | CI/CD pipelines: `functional/`, `main/`, `upg-sgw/`, `multiplatform/`                               | [jenkins/AGENTS.md](jenkins/AGENTS.md)      |
| `spec/`          | OpenAPI spec (`api/api.yaml`), test specs, dataset docs                                   | [spec/AGENTS.md](spec/AGENTS.md)            |
| `dataset/`       | Test datasets: cblite2 databases, SGW configs, blobs                                      | [dataset/AGENTS.md](dataset/AGENTS.md)      |

## Prerequisites

- Python 3.13+
- `uv` ([docs](https://docs.astral.sh/uv/))
- Git LFS (install **before** cloning — the repo carries binary datasets via LFS)
- .NET SDK matching `servers/dotnet/global.json` (only needed for `servers/dotnet/` work). If `dotnet` on `PATH` doesn't satisfy the pinned version, also check `$HOME/.dotnetX/dotnet` (or platform equivalent), where `X` is the major version from `global.json`'s `sdk.version` (e.g. `.dotnet10` for `10.0.200`) — a common location for a dotnet-install.sh/.ps1-managed side-by-side SDK install.

## Setup

```bash
bash scripts/setup-hooks.sh   # installs uv (if missing), syncs deps, installs git hooks
```

## Core Commands

Run from repo root unless noted.

```bash
# Install deps
uv sync

# Lint & format
uv run ruff check .
uv run ruff format .

# Type check
uv run --group lint ty check

# Pre-commit suite
uvx pre-commit run --all-files

# Framework tests (used in CI)
uv run -- pytest --config client/tests/empty_config.json client/tests

# Smoke tests
cd client/smoke_tests && uv run pytest -x -v --config config_in.json

# Test suites
cd tests/functional  && uv run pytest -x -v --config config.json
cd tests/functional  && uv run pytest -x -v --config config.json --stress   # only the stress/ tests
cd tests/upgrade_sgw && uv run pytest -x -v --config config.json

# AWS environment (requires `aws sso login`)
cd environment/aws && uv run python start_backend.py --topology topology_setup/topology.json
cd environment/aws && uv run python stop_backend.py  --topology topology_setup/topology.json

# Local environment (no Docker/AWS): test server + Sync Gateway
uv run environment/local/start_local.py --server rosmar --git-tag main
```

## Python Workspace

`uv` workspace with two members:
- Root `pyproject.toml` — top-level project, depends on `cbltest`
- `client/pyproject.toml` — the `cbltest` package (hatchling build)

Dependency groups in root:
- `dev` — `pytest-repeat` + `pytest-randomly` for flake hunting, installed by default. The root `addopts = "-p no:randomly"` keeps `tests/` runs in file order (`client/tests` shuffles); see [tests/AGENTS.md](tests/AGENTS.md)
- `lint` — `ty`, `ruff`, type stubs (use `uv run --group lint …`)
- `dotnet-build` — empty on purpose: `dotnetenv` is a default dependency, but the prebuild Jenkinsfile passes `--group dotnet-build` to release branches that still need the group

AWS orchestrator scripts run from the root workspace — there is **no** separate `orchestrator` group.

## Coding Standards

- **Python 3.13+** — modern syntax (`X | Y`, not `Union`/`Optional`) is enforced by ruff `UP` rules and `pyupgrade --py313-plus` in pre-commit.
- **Async everywhere** — test and framework I/O use `aiohttp` + `pytest-asyncio`.
- **Formatting / linting** — `ruff` (with `I` import sorting) and `ruff-format`.
- **Type checking** — `ty` (config in `[tool.ty.environment]`).
- **Request/response versioning** — API v1 and v2 live in `client/src/cbltest/v1/` and `v2/`. Register via `@register_request(TestServerRequestType.X, version=N)` and `@register_body(...)`. `version.py::available_api_version()` is the source of truth.
- **Reuse shared utilities** — `environment/aws/common/*`, `jenkins/pipelines/shared/*`. Don't reinvent file transfer, Docker ops, or Terraform parsing.

## Test Conventions

- Test files: `test_<feature>.py`; functions: `async def test_<…>(...)`.
- Use the `cblpytest` fixture (auto-injected by `cbltest.plugins.cblpytest_fixture`).
- Use the `dataset_path` fixture (defined per-suite in `conftest.py`).
- Topology markers: `@pytest.mark.min_test_servers(N)`, `@pytest.mark.min_sync_gateways(N)`, etc. `N` is always 1 or more: omit the marker instead of declaring `0`, because pipelines select tests with `-m min_<resource>`, which matches any count.
- Stress tests (long-running stress, soak and chaos) go in the suite's `stress/` folder. A run skips them unless it passes `--stress`, which runs only them (`cbltest.plugins.stress_filter`).
- Behavior marker: `@pytest.mark.upg_sgw` (SGW upgrade scenarios). Greenboard files a run under its product under test, the one prerelease build it ran, not by marker.
- All tests auto-clean via the autouse `cluster_cleanup` fixture (`cbltest.plugins.cluster_cleanup`).
- `cblpytest.edge_servers` holds `EdgeServerManager` objects: state changes live there, and every `EdgeServer` REST client comes from one. `configure_dataset(...)`, `start_server(...)` and `get_admin_client()` return a client the manager closes at teardown; `get_user_client(...)` and `get_anonymous_client()` yield one that closes with the `async with`. `cluster_cleanup` resets the Edge Servers before each test marked `min_edge_servers`, and before any other test for each Edge Server changed since its last reset, so a test that uses Edge Server must carry the marker.

## Config Files (Generated — Do Not Hand-Edit)

- Test config: `tests/{functional,multiplatform,upgrade_sgw}/config.json` (schema: `https://packages.couchbase.com/couchbase-lite/testserver.schema.json`)
- Topology: `environment/aws/topology_setup/*.json` (schema: `topology_schema.json`)

## Branching

`main` and `release/X.Y` split authority (full rationale: [docs/adr/0001-main-and-release-branch-strategy.md](docs/adr/0001-main-and-release-branch-strategy.md)):

- **Tests always come from `main`.** Never run or consult a `release/X.Y` branch's `tests/` — it is a stale byproduct of the branch point, never executed by CI, and misleading.
- **Test-server source is version-specific.** Each `release/X.Y` freezes test-server code at the last state compatible with the Couchbase Lite `X.Y` SDK line (breaking API changes across versions make a single-branch/conditional approach impossible — the JVM server has no preprocessor at all). The prebuild pipeline picks the branch from `CBL_VERSION`, falling back to `main` when no release branch exists.
- **Propagation is forward-only.** Fixes land on `main`, then cherry-pick back to release branches. Release branches never merge into `main`.

## Git Hooks

`.pre-commit-config.yaml` enforces on every commit:
- **Syntax / style**: ruff (lint + import sort), ruff-format, pyupgrade, ty
- **TypeScript** (`servers/javascript/` only): `npm run precommit` installs dependencies, formats with Biome, then runs `tsc` and `eslint`.
- **Merge safety**: check-merge-conflict, check-executables-have-shebangs, check-shebang-scripts-are-executable

`scripts/setup-hooks.sh` additionally installs `detect-secrets` and generates `.secrets.baseline` for **manual** scans. It is not wired into pre-commit — run `detect-secrets scan --baseline .secrets.baseline` manually before pushing changes that touch credentials, hostnames, or generated configs.

## Recurring Patterns (Know Before Editing)

1. **Jenkins per-platform `setup_test.py`** — most files under `jenkins/pipelines/functional/{platform}/` (and `upg-sgw`) are thin click wrappers calling `setup_test(...)` from `jenkins/pipelines/shared/`, differing only in `platform_name`, `topology_file`, and `config_file`. Exceptions: `functional/es` and `multiplatform` don't use the shared wrapper — they call `environment.aws.start_backend.script_entry` directly.
2. **`conftest.py` `dataset_path` fixtures** — four near-identical copies in `tests/functional/`, `tests/multiplatform/`, `tests/upgrade_sgw/`, `client/smoke_tests/` differing only in relative depth to `dataset/sg/`.
3. **Server build scripts** — the `download_cbl.sh` → `build_*.sh` → package chain applies to the `c` and `ios` platforms; `dotnet` only has `build_cli.sh`/`.ps1`, `jak` builds via Gradle, `javascript` via `npm`, and `reactnative` via `npm`, then Gradle (Android) or CocoaPods and Xcode (iOS).
4. **AWS setup scripts** — every `environment/aws/*_setup/setup_*.py` follows: SSH via `paramiko` → SFTP upload → `remote_exec` → start service (Docker / systemd).
5. **Bucket cleanup mode** — `--bucketpool` picks how `cluster_cleanup` empties a Couchbase Server bucket between tests, through `CouchbaseServer.clean_bucket()`. `purge` (the default) empties the bucket in place with `purge_bucket()`, which runs the downloaded [`bucketpool`](https://github.com/couchbaselabs/bucketpool) tool, and keeps its collections and indexes, so `BucketPool` (`client/src/cbltest/api/couchbaseserver.py`) caps the cluster at 10 buckets and evicts the least recently used one. `delete` drops the bucket instead. There is no pool in `delete` mode, because nothing survives to reuse.

## CI/CD

- `.github/workflows/pre-commit.yml` — runs the full `pre-commit` hook suite (`ruff`, `ruff-format`, `pyupgrade`, `ty`, `yamlfmt`, `taplo`, `shfmt`, editorconfig) against all files on every push/PR.
- `.github/workflows/python_verify.yml` — runs `client/tests` on Python changes.
- `.github/workflows/openapi.yml` — Redocly lint + yamllint on `spec/api/` changes; posts PR preview link.
- `jenkins/pipelines/prebuild/` — builds test-server artifacts.
- `jenkins/pipelines/functional/{platform}/` — per-platform CI runs, triggered by `jenkins/pipelines/main/cbl/` (Jenkins jobs `functional-e2e-<platform>`).

## Validation Before Completion

For every code change provide evidence from applicable validators:

1. Lint/format: `uv run ruff check .` and `uv run ruff format .`
2. Types: `uv run --group lint ty check`
3. Hooks: `uvx pre-commit run --all-files`
4. Tests scoped to the changed area:
   - `client/` → `client/tests` and/or `client/smoke_tests`
   - `tests/functional`, `tests/multiplatform` or `tests/upgrade_sgw` → targeted pytest with `--config` (add `--stress` for `stress/` tests)
   - `environment/` → `uv run -- python -m pytest --config client/tests/empty_config.json environment/tests`, and run the touched script with `--help` and dry-run-safe checks

If full integration tests are not runnable locally, state exactly what was run and what remains.

## Security & Sensitive Paths

- **Never commit**: secrets, keys, tokens, certificates, or Terraform state.
- Treat as sensitive: `.secrets.baseline`, `environment/aws/temp.pem`, `environment/aws/terraform.tfstate*`, generated configs containing hostnames/credentials.
- Avoid logging credentials or signed URLs in test output and fixtures.

## Markdown Discipline

Markdown files in this repo serve a narrow purpose. **Do not** create new markdown files to document code changes (e.g. `ENHANCEMENT_SUMMARY.md`, `IMPLEMENTATION_GUIDE.md`). Code changes belong in code; PR descriptions explain motivation.

Markdown files that belong in the repo:
- `AGENTS.md` — single source of truth per directory (this file and its peers); `CLAUDE.md` is a one-line import of the same content for Claude Code's auto-loading.
- `README.md` — getting-started guides.
- `spec/**/*.md` — API supplements, test specifications, dataset docs.

## Supporting Agent Context

- [docs/architecture.agents.md](docs/architecture.agents.md) — runtime boundaries and end-to-end flow
- [docs/agent-context/repo-inventory.md](docs/agent-context/repo-inventory.md) — tools, directories, configs
- [docs/agent-context/build-test-matrix.md](docs/agent-context/build-test-matrix.md) — copy-pasteable validation commands
- [docs/agent-context/domain-glossary.md](docs/agent-context/domain-glossary.md) — system terms and acronyms
- [docs/agent-context/troubleshooting.md](docs/agent-context/troubleshooting.md) — common setup/CI/test failures
