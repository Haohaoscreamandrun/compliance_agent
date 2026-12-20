"""Protocol round-trip tests for the Compliance Agent official MCP Server wrapper."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import anyio
import pytest
from mcp import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

from app.db.models import PUBLIC_DEMO_COMPANY_ID, PUBLIC_DEMO_REG_NO
from app.mcp_server import create_mcp_server, parse_mcp_args
from app.services.tool_registry import (
    DEFAULT_ALLOWED_TOOLS,
    ToolSandboxPolicy,
    build_compliance_tool_registry,
)
from app.services.tools import CopilotToolset


def _make_mock_toolset(company_id: str = "comp_a") -> CopilotToolset:
    toolset = CopilotToolset(
        session=AsyncMock(),
        http=AsyncMock(),
        moa_api_base_url="https://data.moa.gov.tw/Service/OpenData/FromM/PesticideData.aspx",
        company_id=company_id,
    )
    toolset.lookup_moa_registry = AsyncMock(  # type: ignore[method-assign]
        return_value={"found": True, "stale": False, "reg_no": "農藥進03225"}
    )
    toolset.get_baseline_documents = AsyncMock(  # type: ignore[method-assign]
        return_value={"reg_no": "農藥進03225", "label_doc_id": "lbl_1", "msds_doc_id": "msds_1", "cert_doc_id": None}
    )
    toolset.search_official_letters = AsyncMock(  # type: ignore[method-assign]
        return_value={"reg_no": "農藥進03225", "candidate_letter_doc_ids": ["let_1"]}
    )
    toolset.run_compliance_diff = AsyncMock(  # type: ignore[method-assign]
        return_value={"reg_no": "農藥進03225", "finding_count": 1, "findings": []}
    )
    return toolset


@asynccontextmanager
async def _connected_session(server: Any):
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        client_read, client_write = client_streams
        server_read, server_write = server_streams
        async with anyio.create_task_group() as tg:
            tg.start_soon(
                server.run,
                server_read,
                server_write,
                server.create_initialization_options(),
            )
            async with ClientSession(client_read, client_write) as session:
                yield session
            tg.cancel_scope.cancel()


@pytest.mark.asyncio
async def test_mcp_initialize_list_tools_and_call_all_four() -> None:
    toolset = _make_mock_toolset("comp_a")
    registry = build_compliance_tool_registry(toolset)
    server = create_mcp_server(registry)

    async with _connected_session(server) as session:
        init = await session.initialize()
        assert init.server_info.name == "compliance-agent-mcp"

        listed = await session.list_tools()
        assert {t.name for t in listed.tools} == DEFAULT_ALLOWED_TOOLS
        for tool in listed.tools:
            assert tool.input_schema.get("additionalProperties") is False
            assert tool.annotations is not None
            assert tool.annotations.read_only_hint is True
            assert tool.annotations.destructive_hint is False
            assert tool.annotations.idempotent_hint is True
            assert tool.annotations.open_world_hint is (tool.name == "lookup_moa_registry")

        for tool_name, args, expected_key in (
            ("lookup_moa_registry", {"reg_no": "農藥進字第03225號"}, "found"),
            ("get_baseline_documents", {"reg_no": "農藥進03225"}, "label_doc_id"),
            ("search_official_letters", {"reg_no": "農藥進03225", "common_name": "美氟綜"}, "candidate_letter_doc_ids"),
            ("run_compliance_diff", {"reg_no": "農藥進03225"}, "finding_count"),
        ):
            res = await session.call_tool(tool_name, args)
            assert res.is_error is False
            payload = json.loads(res.content[0].text)
            assert expected_key in payload


@pytest.mark.asyncio
async def test_mcp_enforces_sandbox_and_schema_errors_fail_closed() -> None:
    toolset = _make_mock_toolset("comp_a")
    restricted = build_compliance_tool_registry(
        toolset,
        ToolSandboxPolicy(
            company_id="comp_a",
            allowed_reg_nos=frozenset({"農藥進03225"}),
            allowed_tools=frozenset({"lookup_moa_registry"}),
        ),
    )
    server = create_mcp_server(restricted)

    async with _connected_session(server) as session:
        await session.initialize()
        listed = await session.list_tools()
        assert [t.name for t in listed.tools] == ["lookup_moa_registry"]

        # Disallowed tool
        denied = await session.call_tool("get_baseline_documents", {"reg_no": "農藥進03225"})
        assert denied.is_error is True
        err = json.loads(denied.content[0].text)
        assert err["error_type"] == "ToolPermissionError"
        assert "Traceback" not in denied.content[0].text

        # Extra unexpected field
        bad_schema = await session.call_tool("lookup_moa_registry", {"reg_no": "農藥進03225", "extra": 1})
        assert bad_schema.is_error is True
        assert json.loads(bad_schema.content[0].text)["error_type"] == "ToolSchemaError"

        # Invalid reg_no
        bad_reg = await session.call_tool("lookup_moa_registry", {"reg_no": "BAD"})
        assert bad_reg.is_error is True
        assert json.loads(bad_reg.content[0].text)["error_type"] == "ToolSchemaError"

        # Out-of-scope permit
        oob = await session.call_tool("lookup_moa_registry", {"reg_no": "農藥進99999"})
        assert oob.is_error is True
        assert json.loads(oob.content[0].text)["error_type"] == "ToolPermissionError"


@pytest.mark.asyncio
async def test_mcp_public_demo_locks_to_99001() -> None:
    toolset = _make_mock_toolset(PUBLIC_DEMO_COMPANY_ID)
    registry = build_compliance_tool_registry(toolset)
    server = create_mcp_server(registry)

    async with _connected_session(server) as session:
        await session.initialize()
        blocked = await session.call_tool("lookup_moa_registry", {"reg_no": "農藥進03225"})
        assert blocked.is_error is True
        assert json.loads(blocked.content[0].text)["error_type"] == "ToolPermissionError"

        allowed = await session.call_tool("lookup_moa_registry", {"reg_no": PUBLIC_DEMO_REG_NO})
        assert allowed.is_error is False


def test_parse_mcp_args_validation() -> None:
    args = parse_mcp_args(
        [
            "--company-id",
            "comp_a",
            "--allowed-reg-nos",
            "農藥進03225, 農藥進99001",
            "--allowed-tools",
            "lookup_moa_registry,run_compliance_diff",
        ]
    )
    assert args.company_id == "comp_a"
    assert args.allowed_reg_nos == frozenset({"農藥進03225", "農藥進99001"})
    assert args.allowed_tools == frozenset({"lookup_moa_registry", "run_compliance_diff"})

    with pytest.raises(ValueError, match="Invalid company_id"):
        parse_mcp_args(["--company-id", "../escape"])

    with pytest.raises(ValueError, match="Unknown tool"):
        parse_mcp_args(["--allowed-tools", "drop_database"])
