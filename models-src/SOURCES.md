# Contract sources

The SDK's service models are built from these copies of each Corra product's public OpenAPI 3.1
contract (`python scripts/build_models.py`). Each contract changes only additively within its
date; a new date is a new file. To update: copy the new file here, rebuild the models and the
clients, run the tests, add a CHANGELOG entry.

| File | Product | Repository, branch, commit | SHA-256 |
|---|---|---|---|
| corra-datawarehouse-2026-12-16.yaml | Corra Data Warehouse (18 operations) | tf-corra-warehouse cfbf67b `public-api/openapi/` | ced6396c090cfd086802dc1dab19cbc5546db6e11e5f5ca5ef3c86f28275efca |
| corra-intelligence-2026-12-16.yaml | Corra Intelligence (65 operations) | tf-corra-api c72b4433 `public-api/openapi/` | 7d218a0a32c02cd94246a360ef5bcf98107bc861b5eaa3719a58bd5f623ff214 |
| corra-dbaas-2026-12-16.yaml | Corra DBaaS (114 operations, contract 1.0.0-alpha.33) | tf-corra-dbaas-api cea4500 `public-api/openapi/` | fe43e8fcaa2436d90951980fee9570b417391fcd64fe5fe48cbdf0d78db05a31 |
| corra-warehouse-mcp-tools-2026-12-16.json | Corra Warehouse MCP catalogue (7 tools, 2 resources, 1 resource template, 2 prompts; protocol 2026-07-28) | tf-corra-warehouse-mcp develop 7698b09 `contracts/mcp-tools.json` | 239f185d5fafa2e57e046aa2a98a1371f1307b48547f587611853e97b0d56264 |

These are the final contracts of 2026-12-16 the three Corra SDKs (Python, Java, .NET) are generated
from. `tests/fixtures/error-names.json` is the canonical per-code exception name table shared by the
three SDKs (made from these contracts); a test checks the generated classes equal it.

The Warehouse MCP catalogue is not an OpenAPI contract: `python scripts/generate_mcp_constants.py` makes
`corra/mcp/warehouse_contract.py` (tool, resource and prompt names and one typed method per tool) from it, and
`--check` (CI) fails when the generated module is stale.
