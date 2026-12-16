# Security

## Reporting a vulnerability

Please report security issues in the Corra SDK for Python, or in Corra itself, privately: either
through GitHub's private vulnerability reporting on this repository (Security > Report a
vulnerability) or through <https://timefiber.co/contact?subject=security>. Do not open a public
issue. Include the SDK version
(`python -c "import corra; print(corra.__version__)"`), what you found and how to reproduce it.
We acknowledge reports within two working days and keep you informed until it is fixed.

## Supported versions

| Version | Supported |
|---|---|
| 1.0.x (latest) | Yes |
| < 1.0 | No (never published) |

## Verifying a release

Every release is built and published by GitHub Actions (`.github/workflows/release.yml`) through
PyPI trusted publishing: no long-lived upload token exists. Each file carries a PEP 740
attestation on PyPI and a GitHub build provenance attestation:

```bash
gh attestation verify corra-1.0.0-py3-none-any.whl --repo timefiber/corra-sdk-python
```

## How the SDK protects your credentials

- The secret access key is sent only to the Corra account token endpoint of your region, over
  HTTPS, about once every 15 minutes; calls to the products carry a short-lived bearer token.
- Certificate checks cannot be turned off. Plain `http://` endpoints are refused except to
  `localhost` (for tests). A corporate CA can be added with `ca_bundle` / `CORRA_CA_BUNDLE`.
- Secrets, tokens and `Authorization` headers are never logged; every SDK logger redacts them as
  a second line of defence. Access key IDs are logged shortened (`CAKQ…5C7H`).
- `corra configure` writes `~/.corra/credentials` with mode `0600` in a `0700` directory; the
  SDK warns when the credentials file can be read by other users.
- `repr()` of a `Credentials` object never shows the secret, and it refuses to be pickled.
- Resume checkpoints (`~/.corra/cache/uploads`) hold upload ids and part checksums, never file
  contents or credentials.
