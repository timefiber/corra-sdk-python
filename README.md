# Corra SDK for Python

The Corra SDK for Python (`corra`) lets your programs use **Corra Intelligence**, **Corra Data
Warehouse** and **Corra DBaaS**: one client per product, in the style of the AWS SDK for Python
(boto3). It handles Corra account access keys and tokens, retries, pagination, waiters and
large file uploads for you.

- Documentation: <https://docs.corra.timefiber.co/sdk-for-python/latest/developer-guide/index.html>
- API reference: <https://docs.corra.timefiber.co/sdk-for-python/latest/api-reference/>
- Python 3.10 to 3.14. One dependency: [httpx](https://www.python-httpx.org/). Sealed password
  delivery (Corra DBaaS) also needs [cryptography](https://cryptography.io/): the `crypto` extra.

```bash
python3 -m pip install --upgrade corra
python3 -m pip install --upgrade "corra[crypto]"   # with sealed password delivery
```

## Get started

1. In your Corra account, an organisation admin creates an **access key** (Corra home >
   Organisation > Access keys) with the roles the program needs, e.g. the Corra Data Warehouse
   role *File uploader* for a drop folder. Its secret is shown once.
2. Store it:

   ```bash
   corra configure          # asks for the access key ID, secret and region (ng = Nigeria)
   ```

3. Use it:

   ```python
   import corra

   dw = corra.client("datawarehouse")

   upload = dw.upload_file("exports/loans-2026-12-16.csv", folder="loans-daily")
   upload = dw.get_waiter("upload_loaded").wait(upload_id=upload.upload_id, max_wait_seconds=1800)
   print(upload.file_name, upload.load.status, upload.load.rows_loaded)
   ```

## Clients

| Product | Client | Operations |
|---|---|---|
| Corra Data Warehouse | `corra.client("datawarehouse")` | caller identity, drop folders, multipart uploads (+ `upload_file`), files, sources, marts, pipelines and pipeline runs (18) |
| Corra Intelligence | `corra.client("intelligence")` | caller identity, dashboards, chart data, Insights Agent, analyses, scheduled analyses, data sources, forecasts, segments (65) |
| Corra DBaaS | `corra.client("dbaas")` | caller identity, catalogue, projects, environments, databases, users (+ sealed password delivery), backups, restores, replicas, metrics, alerts, network, approvals (114) |

Every method is generated from the product's public OpenAPI contract and documented with its
parameters and answer; answers are typed objects you can read as attributes
(`upload.load.status`) or keys (`upload["load"]["status"]`); `to_dict()` gives plain JSON.

Every product answers `get_caller_identity()`: the access key, organisation, roles and
permissions the credentials stand for.

> **Availability.** Each contract marks every operation `available` or `planned`. A *planned*
> operation (today only Corra Intelligence `list_workspaces`) is in the SDK, so your code and
> types are ready, but calling it raises `corra.exceptions.OperationNotAvailableError` before
> anything is sent. To call it anyway (an environment where it is already enabled), set
> `Config(enable_planned_operations=True)` or `CORRA_ENABLE_PLANNED_OPERATIONS=true`.

## Credentials

The SDK uses the first complete access key it finds:

1. arguments in code: `corra.client("datawarehouse", access_key_id=..., secret_access_key=...)`
   (avoid outside tests);
2. environment variables `CORRA_ACCESS_KEY_ID` and `CORRA_SECRET_ACCESS_KEY`;
3. `~/.corra/credentials` (profile `CORRA_PROFILE`, else `default`):

   ```ini
   [default]
   corra_access_key_id = CAKEXAMPLE2EXAMPLE22
   corra_secret_access_key = <secret>
   ```

It exchanges the key at your region's Corra account token endpoint for a 15-minute bearer token
per product (OAuth 2.0 client credentials), caches it for the whole process and renews it before
it expires. The secret is never logged.

## Configuration

`~/.corra/config` (or `CORRA_CONFIG_FILE`) holds settings, never secrets:

```ini
[default]
region = ng

[profile uploads]
region = ng
max_attempts = 8
datawarehouse =
    read_timeout = 120
```

| Setting | Code (`corra.Config`) | Environment | Config file | Default |
|---|---|---|---|---|
| Region (Corra cell) | `region_name` | `CORRA_REGION` | `region` | required |
| Endpoint | `endpoint_url=` on the client | `CORRA_ENDPOINT_URL_<PRODUCT>` (`INTELLIGENCE`, `DATAWAREHOUSE`, `DBAAS`), `CORRA_ENDPOINT_URL` | `endpoint_url` | the product in the region |
| Token endpoint (Corra account) | `token_url` | `CORRA_ENDPOINT_URL_ACCOUNT` | n/a | the region's Corra account |
| Organisation (Corra DBaaS) | `organisation_id` | `CORRA_ORGANISATION_ID` | `organisation_id` | the access key's |
| Planned operations | `enable_planned_operations` | `CORRA_ENABLE_PLANNED_OPERATIONS` | `enable_planned_operations` | off |
| Retry mode | `retries={"mode": ...}` | `CORRA_RETRY_MODE` | `retry_mode` | `standard` |
| Attempts | `retries={"max_attempts": ...}` | `CORRA_MAX_ATTEMPTS` | `max_attempts` | 5 |
| Timeouts (s) | `connect_timeout`, `read_timeout` | `CORRA_CONNECT_TIMEOUT`, `CORRA_READ_TIMEOUT` | same | 10, 60 |
| CA bundle | `ca_bundle` | `CORRA_CA_BUNDLE` | `ca_bundle` | system |
| Proxy | `proxies={"https": ...}` | `HTTPS_PROXY`, `NO_PROXY` | | none |

```python
from corra.config import Config

config = Config(region_name="ng", retries={"mode": "adaptive", "max_attempts": 8}, read_timeout=120)
dw = corra.client("datawarehouse", config=config)
```

## Errors

```python
from corra.exceptions import ClientError, CorraError

try:
    dw.upload_file("exports/loans.csv", folder="loans-daily")
except dw.exceptions.FolderNotPermittedError:
    ...                                   # a class per error code
except ClientError as err:                # Corra refused the request
    print(err.code, err.message, err.details, err.request_id)
except CorraError:                        # no usable answer: credentials, network, local checks
    raise
```

Every code class also derives from a category, so `except corra.exceptions.ThrottlingError`,
`ResourceNotFoundError`, `AccessDeniedError`, `ValidationError`, `ConflictError`,
`AuthenticationError`, `PaymentRequiredError` and `ServiceUnavailableError` work across products.
The class names are the same in the Corra SDKs for Java and .NET (`...Exception` there). Corra
DBaaS answers RFC 9457 problems; their members are on the error too: `err.detail`, `err.errors`,
`err.retryable`, `err.retry_after_seconds`, `err.required_permission`. Quote `err.request_id` to
Timefiber support.

## Retries

Refused connections, `429` and `503` are always retried; `500`, `502`, `504` and read timeouts
only when the call is safe to repeat (`GET`/`HEAD`/`PUT`/`DELETE`, operations the contract marks
`x-corra-idempotent`, and calls carrying an `Idempotency-Key`). The wait is exponential back-off
with full jitter, `random(0, min(20, 0.5 * 2^n))` seconds, and at least what `Retry-After` (or a
problem's `retry_after_seconds`) says, up to 120 s (a longer wait raises the throttling error at
once); 5 attempts by default. Every operation that takes an `Idempotency-Key` gets one generated
per call and reused on each retry, so Corra performs it once (`409 IDEMPOTENCY_KEY_IN_USE` is
retried with the same key). `adaptive` mode also slows the client down when Corra throttles it.

## Response metadata and deprecations

```python
answer = ai.ask_insights_agent(message="Loan disbursements last month by branch?")
meta = answer.response_metadata
meta.request_id, meta.http_status, meta.idempotency_replayed
meta.rate_limit        # RateLimit(policy='access-key', limit=100, window_seconds=60, remaining=42, reset_seconds=17)
meta.deprecation       # DeprecationInfo(deprecation=..., sunset=..., link=...) or None
```

When Corra marks a call deprecated (`Deprecation`/`Sunset` headers, e.g. Corra DBaaS calls made
with a `cdb_` service-account key), the SDK warns once per client and operation with
`corra.CorraDeprecationWarning` (a `FutureWarning`, shown by default) and logs it on the
`corra.deprecation` logger.

## Paginators and waiters

```python
for page in dw.get_paginator("list_uploads").paginate(folder="loans-daily"):
    for upload in page.items:
        print(upload.file_name, upload.load.status)

db = corra.client("dbaas")
db.get_waiter("database_available").wait(database_id="...", max_wait_seconds=1800)
```

Waiters: Corra Data Warehouse `upload_loaded`, `upload_completed`, `pipeline_run_complete`;
Corra Intelligence `analysis_run_complete`, `discovery_run_complete`, `answer_insights_ready`,
`scheduled_analysis_run_complete`; Corra DBaaS (generated from its contract's `x-corra-waiters`,
with its poll interval and longest wait) `database_available`, `database_stopped`,
`replica_available`, `operation_completed`, `backup_completed`, `approval_decided`,
`approval_executed`. A failure state (for example a held or failed load) raises
`corra.exceptions.WaiterError`, whose `last_response` is the last answer.

## Sealed database passwords (Corra DBaaS)

```python
delivered = db.deliver_database_user_credential_password(
    database_id="...", username="reporting_ro", purpose="Nightly reporting job")
if delivered.approval_required:
    ...                                   # approve delivered.approval_id in Corra DBaaS, then ask again
else:
    my_secret_store.put("reporting_ro", delivered.password.get_secret_value())
```

The SDK makes a fresh P-256 key pair for the call, sends its public key, opens the JWE Corra seals
the password in (`ECDH-ES+A256KW`, `A256GCM`), checks its `corra_bind` and discards the private
key. The password is a `corra.sealed.SecretStr` (printed as `**********`). Each credential version
is delivered once (`SecretAlreadyRetrievedError` afterwards). Needs `pip install "corra[crypto]"`.

## Uploads

`dw.upload_file(path, folder)` sends 8 MiB parts in parallel (`TransferConfig(max_concurrency=4)`),
each with its SHA-256, retries a failed part on its own, completes the upload and checks Corra's
checksum. `callback=` receives bytes sent (for progress bars). On failure it aborts the upload, or
with `resume=True` keeps it open and the next call sends only the missing parts.

## The `corra` command

```bash
corra configure                                   # store an access key and region
corra dw upload loans-daily exports/loans.csv --wait
corra dw uploads list --folder loans-daily
corra datawarehouse get-upload --upload-id upl_01JF3Q8Y5N2W0R7T6V4X9Z1B3C
corra dbaas list-databases --limit 10             # any operation: corra <service> <operation> --param value
corra dw get-caller-identity
corra intelligence help                           # the operations of a service
```

## Logging

The SDK logs under the `corra` logger (`corra.http` per request, `corra.auth`, `corra.transfer`)
and adds no handlers. `corra.set_stream_logger("corra", logging.DEBUG)` prints to stderr.
Secrets and tokens are never logged.

## Development

```bash
uv venv && uv pip install -e ".[dev,docs]"    # dev includes cryptography (sealed delivery tests)
python scripts/build_models.py        # models-src/*.yaml -> corra/data/**  (service models)
python scripts/generate_clients.py    # corra/data/** -> corra/services/** (typed clients)
pytest -n 2                           # unit, contract and integration tests
make -C docs html PYTHON=../.venv/bin/python   # Sphinx API reference -> docs/_build/html
```

The contracts in `models-src/` are copies of each product's public OpenAPI file (see
`models-src/SOURCES.md`); never edit the generated `corra/data` or `corra/services` by hand.

## Releasing

See [RELEASING.md](RELEASING.md): bump the version, update the CHANGELOG, push a `vX.Y.Z` tag;
GitHub Actions builds, publishes to TestPyPI then PyPI (trusted publishing) and creates the
GitHub Release.

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
