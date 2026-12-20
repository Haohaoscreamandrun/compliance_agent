"""Unit tests for ToolRegistry schema validation and sandbox permission enforcement."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.db.models import PUBLIC_DEMO_COMPANY_ID, PUBLIC_DEMO_REG_NO
from app.services.tool_registry import (
    DEFAULT_ALLOWED_TOOLS,
    LookupMoaRegistryInput,
    ToolPermissionError,
    ToolRegistry,
    ToolSandboxPolicy,
    ToolSchemaError,
    ToolSpec,
    build_compliance_tool_registry,
)
from app.services.tools import CopilotToolset


def _make_toolset(company_id: str = "comp_a") -> CopilotToolset:
    toolset = CopilotToolset(
        session=AsyncMock(),
        http=AsyncMock(),
        moa_api_base_url="https://data.moa.gov.tw/Service/OpenData/FromM/PesticideData.aspx",
        company_id=company_id,
    )
    toolset.lookup_moa_registry = AsyncMock(return_value={"found": True, "reg_no": "農藥進03225"})  # type: ignore[method-assign]
    toolset.get_baseline_documents = AsyncMock(return_value={"reg_no": "農藥進03225", "label_doc_id": "lbl_1"})  # type: ignore[method-assign]
    toolset.search_official_letters = AsyncMock(return_value={"reg_no": "農藥進03225", "candidate_letter_doc_ids": []})  # type: ignore[method-assign]
    toolset.run_compliance_diff = AsyncMock(return_value={"reg_no": "農藥進03225", "finding_count": 0, "findings": []})  # type: ignore[method-assign]
    return toolset


def test_registry_registers_four_tools_and_builds_gemini_declarations() -> None:
    toolset = _make_toolset()
    registry = build_compliance_tool_registry(toolset)

    specs = registry.list_specs()
    assert {s.name for s in specs} == DEFAULT_ALLOWED_TOOLS
    by_name = {s.name: s for s in specs}
    assert by_name["lookup_moa_registry"].open_world is True
    assert by_name["get_baseline_documents"].open_world is False

    decls = registry.to_gemini_declarations()
    assert {d.name for d in decls} == DEFAULT_ALLOWED_TOOLS
    for decl in decls:
        assert decl.parameters is not None
        assert "reg_no" in (decl.parameters.required or [])
        assert "reg_no" in (decl.parameters.properties or {})
    search_decl = next(d for d in decls if d.name == "search_official_letters")
    assert search_decl.parameters is not None
    assert "common_name" in (search_decl.parameters.properties or {})
    assert search_decl.parameters.properties["common_name"].nullable is True


@pytest.mark.asyncio
async def test_registry_normalizes_valid_reg_no_and_invokes_dynamic_methods() -> None:
    toolset = _make_toolset()
    registry = build_compliance_tool_registry(toolset)

    res = await registry.invoke("lookup_moa_registry", {"reg_no": "農藥進字第03225號"})
    assert res["found"] is True
    toolset.lookup_moa_registry.assert_awaited_once_with("農藥進03225")  # type: ignore[attr-defined]

    # Dynamic lookup ensures monkey-patched methods (as used by eval runner) are invoked.
    tracker = AsyncMock(return_value={"reg_no": "農藥進03225", "candidate_letter_doc_ids": ["l1"]})
    toolset.search_official_letters = tracker  # type: ignore[method-assign]
    res2 = await registry.invoke("search_official_letters", {"reg_no": "農藥進０３２２５", "common_name": "  美氟綜  "})
    assert res2["candidate_letter_doc_ids"] == ["l1"]
    tracker.assert_awaited_once_with("農藥進03225", "美氟綜")


@pytest.mark.asyncio
async def test_registry_rejects_invalid_schemas() -> None:
    toolset = _make_toolset()
    registry = build_compliance_tool_registry(toolset)

    with pytest.raises(ToolSchemaError):
        await registry.invoke("lookup_moa_registry", {"reg_no": "農藥進03225", "injected": "x"})

    with pytest.raises(ToolSchemaError):
        await registry.invoke("lookup_moa_registry", {})

    with pytest.raises(ToolSchemaError):
        await registry.invoke("lookup_moa_registry", {"reg_no": "not-a-permit"})

    with pytest.raises(ToolSchemaError):
        await registry.invoke("search_official_letters", {"reg_no": "農藥進03225", "common_name": "x" * 129})

    with pytest.raises(ToolSchemaError):
        await registry.invoke("lookup_moa_registry", "bad")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_sandbox_policy_enforces_tenant_permit_allowlist_and_readonly() -> None:
    with pytest.raises(ValueError, match="Invalid company_id"):
        ToolSandboxPolicy(company_id="../etc")

    with pytest.raises(ToolPermissionError, match="Public demo sandbox"):
        ToolSandboxPolicy(company_id=PUBLIC_DEMO_COMPANY_ID, allowed_reg_nos=frozenset({"農藥進03225"}))

    demo_policy = ToolSandboxPolicy(company_id=PUBLIC_DEMO_COMPANY_ID)
    assert demo_policy.allowed_reg_nos == frozenset({PUBLIC_DEMO_REG_NO})

    toolset_a = _make_toolset("comp_a")
    with pytest.raises(ToolPermissionError, match="does not match policy"):
        build_compliance_tool_registry(toolset_a, ToolSandboxPolicy(company_id="comp_b"))

    scoped_registry = build_compliance_tool_registry(
        toolset_a,
        ToolSandboxPolicy(
            company_id="comp_a",
            allowed_reg_nos=frozenset({"農藥進字03225"}),
            allowed_tools=frozenset({"lookup_moa_registry"}),
        ),
    )
    assert [s.name for s in scoped_registry.list_specs()] == ["lookup_moa_registry"]

    with pytest.raises(ToolPermissionError, match="outside sandbox scope"):
        await scoped_registry.invoke("lookup_moa_registry", {"reg_no": "農藥進99999"})

    with pytest.raises(ToolPermissionError, match="Unknown or disallowed tool"):
        await scoped_registry.invoke("get_baseline_documents", {"reg_no": "農藥進03225"})

    # Write tool must be hidden and rejected under read_only=True.
    write_handler = AsyncMock(return_value={"ok": True})
    write_registry = ToolRegistry(
        policy=ToolSandboxPolicy(
            company_id="comp_a",
            allowed_tools=frozenset({"mutate_permit"}),
            read_only=True,
        ),
        specs=(
            ToolSpec(
                name="mutate_permit",
                description="Mutating tool.",
                input_model=LookupMoaRegistryInput,
                access_mode="write",
                handler=write_handler,
            ),
        ),
    )
    assert write_registry.list_specs() == []
    with pytest.raises(ToolPermissionError, match="Unknown or disallowed tool"):
        await write_registry.invoke("mutate_permit", {"reg_no": "農藥進03225"})
    write_handler.assert_not_awaited()
