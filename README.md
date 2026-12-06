# ODIN API

OdinAPI was rewritten 2023 to run in AWS, using ECS Fargate, S3, and posgresql hosted on Chalmers.

## Preparing the development environment

### Python environment

Python dependencies are managed with **uv** and declared in `pyproject.toml`.

Create and populate a virtual environment with development dependencies:

```bash
uv sync
```

## Running tests locally

To run all tests, this requires correct AWS credentials, and running mongodb and postgresql docker containers.

```bash
AWS_PROFILE=odin uv run pytest
```

There are some markers defined for tests:
- `aws`: tests that require access to AWS S3
- `slow`: tests that are slow to run (e.g., integration tests)
- `system`: tests that require the full system to be running.

to run only unittests:

```bash
uv run pytest -m "not (slow or system or aws)"
```

## Linting

```bash
uv run ruff check
```

## Type checking
```bash
uv run ty check
```

## Running the API

```bash
uv run flask --app odinapi.api:run run
```

## S3 Level 1 API

The public Level 1 service uses the Flask factory `odinapi.migration.public_api:create_app`. It serves the existing v4/v5 paths from a pinned archive and calendar snapshot. In export mode, responses identify their release and report pending scientific validation. The separate migration service continues to report validation progress.

The deployed 6 December 2026 application was packaged from [API revision 53811e6](https://github.com/Odin-SMR/odin-api/commit/53811e600373b6b048e2a0a75b736f04d45f7390). The [public reader infrastructure](https://github.com/Odin-SMR/odin-infrastructure/blob/main/public-l1-reader.yaml) owns service configuration and routing.

Run the archive tests with their local Parquet fixtures.

```bash
uv sync --frozen
uv run pytest tests/pilot tests/migration
```
