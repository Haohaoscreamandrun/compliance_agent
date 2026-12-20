# cSpell:words httpx sqlalchemy
"""Official Model Context Protocol (MCP) Server wrapping the sandboxed ToolRegistry."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections.abc import Sequence
from typing import Any

import httpx
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.lowlevel.server import ServerRequestContext
from mcp.server.stdio import stdio_server
from sqlalchemy import select

from app.config import Settings
from app.db.models import DEFAULT_COMPANY_ID, EntityAlias
from app.db.session import build_async_engine, build_session_factory
from app.services.storage import validate_company_id
from app.services.tool_registry import (
    DEFAULT_ALLOWED_TOOLS,
    ToolPermissionError,
    ToolRegistry,
    ToolSandboxPolicy,
    ToolSchemaError,
    build_compliance_tool_registry,
)
from app.services.tools import CopilotToolset


def _error_result(exc: Exception) -> types.CallToolResult:
    payload = json.dumps(
        {"error": str(exc), "error_type": type(exc).__name__},
        ensure_ascii=False,
    )
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=payload)],
        is_error=True,
    )


def create_mcp_server(
    registry: ToolRegistry,
    *,
    name: str = "compliance-agent-mcp",
) -> Server[Any]:
    """Build an official MCP low-level Server backed directly by `ToolRegistry`."""

    async def _on_list_tools(
        _ctx: ServerRequestContext[Any],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        tools: list[types.Tool] = []
        for spec in registry.list_specs():
            tools.append(
                types.Tool(
                    name=spec.name,
                    description=spec.description,
                    input_schema=spec.input_model.model_json_schema(),
                    annotations=types.ToolAnnotations(
                        read_only_hint=(spec.access_mode == "read_only"),
                        destructive_hint=False,
                        idempotent_hint=True,
                        open_world_hint=spec.open_world,
                    ),
                )
            )
        return types.ListToolsResult(tools=tools)

    async def _on_call_tool(
        _ctx: ServerRequestContext[Any],
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        try:
            result = await registry.invoke(
                params.name,
                dict(params.arguments) if isinstance(params.arguments, dict) else params.arguments,
                source="mcp",
            )
        except (ToolPermissionError, ToolSchemaError) as exc:
            return _error_result(exc)

        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
            is_error=False,
        )

    return Server(
        name,
        on_list_tools=_on_list_tools,
        on_call_tool=_on_call_tool,
    )


def _split_csv(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def parse_mcp_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse and validate CLI flags for the standalone stdio MCP server."""
    parser = argparse.ArgumentParser(
        description="Run the Compliance Agent MCP server over stdio.",
    )
    parser.add_argument(
        "--company-id",
        default=os.environ.get("MCP_COMPANY_ID", DEFAULT_COMPANY_ID),
        help="Tenant company_id pinned server-side for this MCP session.",
    )
    parser.add_argument(
        "--allowed-reg-nos",
        default=None,
        help="Optional comma-separated permit allowlist (e.g. 農藥進03225,農藥進99001).",
    )
    parser.add_argument(
        "--allowed-tools",
        default=None,
        help="Optional comma-separated subset of permitted compliance tools.",
    )
    args = parser.parse_args(argv)
    args.company_id = validate_company_id(args.company_id)

    reg_list = _split_csv(args.allowed_reg_nos)
    args.allowed_reg_nos = frozenset(reg_list) if reg_list else None

    tool_list = _split_csv(args.allowed_tools)
    if tool_list:
        unknown = sorted(set(tool_list) - DEFAULT_ALLOWED_TOOLS)
        if unknown:
            raise ValueError(f"Unknown tool(s) in --allowed-tools: {unknown}")
        args.allowed_tools = frozenset(tool_list)
    else:
        args.allowed_tools = DEFAULT_ALLOWED_TOOLS

    return args


async def run_stdio_server(args: argparse.Namespace) -> None:
    """Boot a tenant-scoped MCP server over stdio using PostgreSQL and MOA HTTP client."""
    settings = Settings()
    policy = ToolSandboxPolicy(
        company_id=args.company_id,
        allowed_reg_nos=args.allowed_reg_nos,
        allowed_tools=args.allowed_tools,
        read_only=True,
    )
    engine = build_async_engine(settings)
    try:
        session_factory = build_session_factory(engine)
        async with (
            session_factory() as session,
            httpx.AsyncClient(timeout=settings.moa_http_timeout_seconds) as http_client,
        ):
            alias_res = await session.execute(
                select(EntityAlias.zh_name, EntityAlias.en_name).where(
                    EntityAlias.company_id == policy.company_id,
                    EntityAlias.confirmed.is_(True),
                )
            )
            confirmed_aliases = {(str(r[0]), str(r[1])) for r in alias_res.all()}
            toolset = CopilotToolset(
                session=session,
                http=http_client,
                moa_api_base_url=settings.moa_api_base_url,
                confirmed_aliases=confirmed_aliases,
                company_id=policy.company_id,
            )
            registry = build_compliance_tool_registry(toolset, policy)
            server = create_mcp_server(registry)
            async with stdio_server() as (read_stream, write_stream):
                await server.run(
                    read_stream,
                    write_stream,
                    server.create_initialization_options(),
                )
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_mcp_args(argv)
    asyncio.run(run_stdio_server(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
