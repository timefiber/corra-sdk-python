"""The Warehouse MCP names and typed methods are generated from the copied catalogue, and stay so."""
from __future__ import annotations

import hashlib
import importlib.util
import inspect
import json
import re
from pathlib import Path

from corra.mcp import warehouse_contract
from corra.mcp.warehouse import WarehouseMcpClient

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = ROOT / "models-src" / "corra-warehouse-mcp-tools-2026-12-16.json"


def generator():
    spec = importlib.util.spec_from_file_location("generate_mcp_constants", ROOT / "scripts" / "generate_mcp_constants.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_generated_module_is_current():
    raw = CONTRACT.read_bytes()
    expected = generator().render(json.loads(raw), hashlib.sha256(raw).hexdigest())
    assert (ROOT / "corra" / "mcp" / "warehouse_contract.py").read_text() == expected, \
        "run python scripts/generate_mcp_constants.py"


def test_contract_copy_matches_the_sources_table():
    digest = hashlib.sha256(CONTRACT.read_bytes()).hexdigest()
    row = next(line for line in (ROOT / "models-src" / "SOURCES.md").read_text().splitlines()
               if line.startswith(f"| {CONTRACT.name} "))
    assert re.findall(r"\b[0-9a-f]{64}\b", row) == [digest] and warehouse_contract.CONTRACT_SHA256 == digest


def test_every_tool_resource_and_prompt_has_its_name_and_method():
    contract = json.loads(CONTRACT.read_text())
    tools = {getattr(warehouse_contract.Tool, n) for n in dir(warehouse_contract.Tool) if n.isupper()}
    assert tools == {t["name"] for t in contract["tools"]}
    resources = {getattr(warehouse_contract.Resource, n) for n in dir(warehouse_contract.Resource) if n.isupper()}
    assert resources == {r["uri"] for r in contract["resources"]}
    assert warehouse_contract.ResourceTemplate.METRIC == contract["resource_templates"][0]["uriTemplate"]
    assert set(warehouse_contract.PROMPT_ARGUMENTS) == {p["name"] for p in contract["prompts"]}
    for tool in contract["tools"]:
        method = getattr(WarehouseMcpClient, tool["name"])
        params = {name for name, p in inspect.signature(method).parameters.items()
                  if p.kind is inspect.Parameter.KEYWORD_ONLY} - {"wait", "max_wait_seconds"}
        assert params == set(tool["inputSchema"].get("properties", {})), tool["name"]
        required = {name for name, p in inspect.signature(method).parameters.items()
                    if p.kind is inspect.Parameter.KEYWORD_ONLY and p.default is inspect.Parameter.empty}
        assert required == set(tool["inputSchema"].get("required", [])), tool["name"]
