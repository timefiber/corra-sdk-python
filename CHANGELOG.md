# Changelog

All notable changes to the Corra SDK for Python. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [1.0.0] - 2026-12-16

First release. (0.1.0 was a preview that was never published.) Supports Python 3.10 to 3.14
(3.9 reached end of life in October 2025).

### Changed (contract fixes before release, 2026-12-16)

- Corra Data Warehouse: a pipeline operation's `result` is typed (`PipelineOperationResult`:
  `run_id` for `get_pipeline_run`, `runtime_run_id`) and so is `error` (`code`, `message`).
- Corra Intelligence: `create_scheduled_analysis`, `update_scheduled_analysis` (needs `version`)
  and `preview_schedule` (needs `timezone`) take typed arguments; the recurrence is one of
  `HourlyRecurrence`, `DailyRecurrence`, `WeeklyRecurrence` (weekday 1-7), `MonthlyRecurrence`,
  `CustomRecurrence`.
- Corra DBaaS: `quote_price`, `plan_database`, `plan_restore` and `plan_backup_policy_change` are
  retried like reads (`x-corra-idempotent`).

### Added

- Use Corra from an AI agent (MCP), an optional add-on: `pip install "corra[mcp]"` (the official MCP
  Python SDK, `mcp` 2.x; nothing changes without it). `corra.mcp.warehouse_client()` connects a
  workload to the Corra Warehouse MCP over Streamable HTTP: RFC 9728 / RFC 8414 discovery of the
  token endpoint, OAuth client credentials with `private_key_jwt` (Ed25519, P-256, RSA) or a client
  certificate, the access token cached and renewed before it expires or after a `401`
  (single-flight), and one typed method per tool (`query_metric` waits for a long query's job).
  `corra.mcp.WarehouseAuth` is the `httpx2.Auth` for other MCP clients. Tool, resource and prompt
  names are generated from the server's catalogue (`models-src/corra-warehouse-mcp-tools-2026-12-16.json`,
  `scripts/generate_mcp_constants.py --check`). Token-endpoint and tool errors raise the SDK's
  families (`InvalidClientError`, `UnauthorizedClientError`, `BudgetReachedError` as a
  `ThrottlingError`, `MetricOutOfScopeError` as an `AccessDeniedError`, ...). Settings:
  `CORRA_MCP_WAREHOUSE_URL`, `_CLIENT_ID`, `_PRIVATE_KEY_FILE`, `_SIGNING_ALGORITHM`, `_SCOPE`,
  `_CLIENT_CERT_FILE`, `_CLIENT_CERT_KEY_FILE` (profile keys `mcp_warehouse_*`), as in the Corra
  SDKs for Java and .NET. Corra Capabilities MCP: `capabilities_server_url()` and
  `discover_capabilities()` (`CORRA_MCP_CAPABILITIES_URL`); it signs in a person with their
  consent, so the SDK offers no headless flow.
- Clients for all three Corra products, generated from their final public API contracts
  (2026-12-16): `corra.client("datawarehouse")` (18 operations), `corra.client("intelligence")`
  (65) and `corra.client("dbaas")` (114), with typed methods and response types (`py.typed`).
  Every product answers `get_caller_identity()`. Corra Intelligence's `/auth/me` is
  `get_current_principal()`.
- Availability from the contracts: every operation is callable except those marked *planned*
  (today only Corra Intelligence `list_workspaces`), which raise `OperationNotAvailableError`
  before sending anything unless `Config(enable_planned_operations=True)` /
  `CORRA_ENABLE_PLANNED_OPERATIONS=true`.
- Corra account access keys: credential chain (arguments, `CORRA_ACCESS_KEY_ID` /
  `CORRA_SECRET_ACCESS_KEY`, `~/.corra/credentials` + `~/.corra/config` profiles,
  `CORRA_PROFILE`), OAuth 2.0 client-credentials tokens per product, cached process-wide and
  renewed 60 seconds before expiry or after a `401` (single-flight, thread-safe). The token
  endpoint can be overridden with `CORRA_ENDPOINT_URL_ACCOUNT`; the Corra DBaaS organisation with
  `CORRA_ORGANISATION_ID` (config key `organisation_id`).
- Retries in `standard` and `adaptive` modes: full-jitter back-off `random(0, min(20, 0.5 * 2^n))`,
  `Retry-After` and `retry_after_seconds` honoured up to 120 s, retry quota, client-side rate
  limiting (adaptive). An `Idempotency-Key` per logical call on every operation that takes one,
  reused on retries (`409 IDEMPOTENCY_KEY_IN_USE` retried with the same key); operations marked
  `x-corra-idempotent` are retried like reads.
- Response metadata: request id, status, `idempotency_replayed` (`Idempotency-Replayed` or
  `Idempotent-Replayed`), `rate_limit` (IETF `RateLimit` / `RateLimit-Policy`), `deprecation`.
  `CorraDeprecationWarning` once per client and operation for calls Corra marks deprecated.
- Errors: `ClientError` with `code`, `message`, `details`, `request_id`, `http_status` and the
  RFC 9457 members (`detail`, `errors`, `retryable`, `retry_after_seconds`,
  `required_permission`); a class per error code (`client.exceptions.FolderNotPermittedError`)
  under eight categories, named exactly as in the Corra SDKs for Java and .NET.
- Paginators from each contract's `x-corra-pagination` (`max_results`/`next_token`,
  `limit`/`cursor`, `after_seq`) and waiters: Data Warehouse `upload_loaded`, `upload_completed`,
  `pipeline_run_complete`; Intelligence `analysis_run_complete`, `discovery_run_complete`,
  `answer_insights_ready`, `scheduled_analysis_run_complete`; DBaaS, generated from
  `x-corra-waiters`, `database_available`, `database_stopped`, `replica_available`,
  `operation_completed`, `backup_completed`, `approval_decided`, `approval_executed`.
- `dw.upload_file()` / `dw.upload_fileobj()`: 8 MiB parts in parallel, SHA-256 per part and
  for the file, composite checksum check, abort on failure or resume, progress callback.
- `db.deliver_database_user_credential_password()`: a database password sealed to a key pair made
  for the call (JWE `ECDH-ES+A256KW` / `A256GCM`, `corra_bind` checked), returned as a masked
  `SecretStr`. Needs the optional extra `corra[crypto]` (`cryptography`).
- The `corra` command: `corra configure`, `corra dw upload`, `corra dw uploads list` and every
  operation as `corra <service> <operation> --param value`.
- Logging under the `corra` logger with secrets redacted; `corra.set_stream_logger()`.

[Unreleased]: https://github.com/timefiber/corra-sdk-python/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/timefiber/corra-sdk-python/releases/tag/v1.0.0
