# Contributing

Thank you for helping improve the Corra SDK for Python.

- **Security issues**: never in a public issue; see [SECURITY.md](SECURITY.md).
- **Bugs and requests**: open an issue with the SDK version (`corra --version`), Python version,
  what you ran and the request id from the error (never your secret access key).
- **Pull requests**: small and focused, with a test. Generated code (`corra/data`,
  `corra/services`, `corra/mcp/warehouse_contract.py`) comes from the contracts in `models-src/`;
  change the generators or the contracts, never the generated files.

```bash
uv venv && uv pip install -e ".[dev,docs]"
python scripts/build_models.py --check && python scripts/generate_clients.py --check
python scripts/generate_mcp_constants.py --check
ruff check corra scripts tests && mypy
pytest -n 2
```

Contributions are accepted under the Apache License 2.0 (see [LICENSE](LICENSE)).
