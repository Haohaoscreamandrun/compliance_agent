# cSpell:words genai
"""Typed Tool Registry with strict Pydantic schemas and tenant/permit permission sandboxing."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from google.genai import types
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.db.models import DEFAULT_COMPANY_ID, PUBLIC_DEMO_COMPANY_ID, PUBLIC_DEMO_REG_NO
from app.services.cascade_diff import validate_reg_no
from app.services.storage import validate_company_id
from app.services.telemetry import extract_safe_tool_metrics, get_tracer
from app.services.tools import CopilotToolset

DEFAULT_ALLOWED_TOOLS: frozenset[str] = frozenset(
    {
        "lookup_moa_registry",
        "get_baseline_documents",
        "search_official_letters",
        "run_compliance_diff",
    }
)


class ToolPermissionError(PermissionError):
    """Raised when a tool invocation violates the active sandbox policy."""


class ToolSchemaError(ValueError):
    """Raised when tool arguments fail strict Pydantic schema validation."""


class _RegNoInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    reg_no: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="Taiwan pesticide permit number e.g. 農藥進03225",
    )

    @field_validator("reg_no")
    @classmethod
    def _validate_and_normalize_reg_no(cls, value: str) -> str:
        return validate_reg_no(value)


class LookupMoaRegistryInput(_RegNoInput):
    """Input schema for `lookup_moa_registry`."""


class GetBaselineDocumentsInput(_RegNoInput):
    """Input schema for `get_baseline_documents`."""


class SearchOfficialLettersInput(_RegNoInput):
    """Input schema for `search_official_letters`."""

    common_name: str | None = Field(
        default=None,
        max_length=128,
        description="Optional Chinese common name",
    )


class RunComplianceDiffInput(_RegNoInput):
    """Input schema for `run_compliance_diff`."""


@dataclass(frozen=True)
class ToolSandboxPolicy:
    """Server-enforced sandbox boundary for all ToolRegistry invocations."""

    company_id: str = DEFAULT_COMPANY_ID
    allowed_reg_nos: frozenset[str] | None = None
    allowed_tools: frozenset[str] = DEFAULT_ALLOWED_TOOLS
    read_only: bool = True

    def __post_init__(self) -> None:
        safe_company = validate_company_id(self.company_id)
        object.__setattr__(self, "company_id", safe_company)
        object.__setattr__(self, "allowed_tools", frozenset(self.allowed_tools))

        normalized_regs: frozenset[str] | None = None
        if self.allowed_reg_nos is not None:
            normalized_regs = frozenset(validate_reg_no(r) for r in self.allowed_reg_nos)

        # Defense-in-depth: public_demo workspace can never query permits outside PUBLIC_DEMO_REG_NO.
        if safe_company == PUBLIC_DEMO_COMPANY_ID:
            if normalized_regs is None:
                normalized_regs = frozenset({PUBLIC_DEMO_REG_NO})
            elif any(r != PUBLIC_DEMO_REG_NO for r in normalized_regs):
                raise ToolPermissionError(
                    f"Public demo sandbox only permits '{PUBLIC_DEMO_REG_NO}', got {sorted(normalized_regs)}."
                )

        object.__setattr__(self, "allowed_reg_nos", normalized_regs)


@dataclass(frozen=True)
class ToolSpec:
    """Metadata, schema, safety annotations, and async handler for a single tool."""

    name: str
    description: str
    input_model: type[BaseModel]
    handler: Callable[[BaseModel], Awaitable[dict[str, Any]]]
    access_mode: Literal["read_only", "write"] = "read_only"
    open_world: bool = False


_JSON_TYPE_MAP: dict[str, types.Type] = {
    "string": types.Type.STRING,
    "integer": types.Type.INTEGER,
    "number": types.Type.NUMBER,
    "boolean": types.Type.BOOLEAN,
    "array": types.Type.ARRAY,
    "object": types.Type.OBJECT,
}


def _json_prop_to_gemini_schema(prop: dict[str, Any]) -> types.Schema:
    """Convert a Pydantic JSON Schema property dict into a Gemini `types.Schema`."""
    nullable = False
    resolved_type = prop.get("type")
    any_of = prop.get("anyOf")
    if resolved_type is None and isinstance(any_of, list):
        for branch in any_of:
            if not isinstance(branch, dict):
                continue
            branch_type = branch.get("type")
            if branch_type == "null":
                nullable = True
            elif isinstance(branch_type, str) and resolved_type is None:
                resolved_type = branch_type

    schema_type = _JSON_TYPE_MAP.get(str(resolved_type), types.Type.STRING)
    kwargs: dict[str, Any] = {"type": schema_type}
    if "description" in prop and isinstance(prop["description"], str):
        kwargs["description"] = prop["description"]
    if nullable:
        kwargs["nullable"] = True
    return types.Schema(**kwargs)


class ToolRegistry:
    """Single source of truth for tool discovery, schema validation, and permission enforcement."""

    def __init__(
        self,
        *,
        policy: ToolSandboxPolicy,
        specs: Sequence[ToolSpec],
        tracer: trace.Tracer | None = None,
    ) -> None:
        self.policy = policy
        self._specs: dict[str, ToolSpec] = {spec.name: spec for spec in specs}
        self._tracer = tracer

    def _is_permitted(self, spec: ToolSpec) -> bool:
        if spec.name not in self.policy.allowed_tools:
            return False
        if self.policy.read_only and spec.access_mode != "read_only":
            return False
        return True

    def list_specs(self) -> list[ToolSpec]:
        """Return only tools permitted by the active sandbox policy."""
        return [spec for spec in self._specs.values() if self._is_permitted(spec)]

    def to_gemini_declarations(self) -> list[types.FunctionDeclaration]:
        """Convert permitted tools into Gemini `FunctionDeclaration` schemas."""
        declarations: list[types.FunctionDeclaration] = []
        for spec in self.list_specs():
            raw_schema = spec.input_model.model_json_schema()
            raw_props = raw_schema.get("properties") or {}
            properties = {
                prop_name: _json_prop_to_gemini_schema(prop_def)
                for prop_name, prop_def in raw_props.items()
                if isinstance(prop_def, dict)
            }
            required = list(raw_schema.get("required") or [])
            declarations.append(
                types.FunctionDeclaration(
                    name=spec.name,
                    description=spec.description,
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties=properties,
                        required=required,
                    ),
                )
            )
        return declarations

    async def invoke(
        self,
        name: str,
        raw_args: dict[str, Any] | None = None,
        *,
        source: str = "direct",
    ) -> dict[str, Any]:
        """Validate policy, schema, and permit scope before dispatching a tool handler."""
        tracer = self._tracer or get_tracer()
        t0 = time.perf_counter()
        with tracer.start_as_current_span(f"tool.{name}") as span:
            span.set_attribute("gen_ai.operation.name", "execute_tool")
            span.set_attribute("gen_ai.tool.name", name)
            span.set_attribute("compliance.tenant.company_id", self.policy.company_id)
            span.set_attribute("compliance.tool.invocation_source", source)
            try:
                spec = self._specs.get(name)
                if spec is None or not self._is_permitted(spec):
                    raise ToolPermissionError(f"Unknown or disallowed tool: {name}")
                span.set_attribute("compliance.tool.access_mode", spec.access_mode)

                if raw_args is None:
                    args_dict: dict[str, Any] = {}
                elif isinstance(raw_args, dict):
                    args_dict = raw_args
                else:
                    raise ToolSchemaError(f"Tool arguments for '{name}' must be an object.")

                try:
                    validated = spec.input_model.model_validate(args_dict)
                except ValidationError as exc:
                    raise ToolSchemaError(str(exc)) from exc

                reg_no = getattr(validated, "reg_no", None)
                if reg_no is not None:
                    span.set_attribute("compliance.permit.reg_no", reg_no)
                    if (
                        self.policy.allowed_reg_nos is not None
                        and reg_no not in self.policy.allowed_reg_nos
                    ):
                        raise ToolPermissionError(f"Tool reg_no {reg_no!r} is outside sandbox scope.")

                result = await spec.handler(validated)
                span.set_attribute("compliance.tool.outcome", "ok")
                for key, val in extract_safe_tool_metrics(name, result).items():
                    span.set_attribute(key, val)
                return result
            except ToolPermissionError as exc:
                span.set_attribute("compliance.tool.outcome", "permission_denied")
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                raise
            except ToolSchemaError as exc:
                span.set_attribute("compliance.tool.outcome", "schema_error")
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                raise
            except Exception as exc:
                span.set_attribute("compliance.tool.outcome", "error")
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                raise
            finally:
                duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                span.set_attribute("compliance.tool.duration_ms", duration_ms)


def build_compliance_tool_registry(
    toolset: CopilotToolset,
    policy: ToolSandboxPolicy | None = None,
    *,
    tracer: trace.Tracer | None = None,
) -> ToolRegistry:
    """Register the 4 deterministic/SQL compliance tools against a tenant-scoped `CopilotToolset`."""
    toolset_company = validate_company_id(toolset.company_id)
    effective_policy = policy or ToolSandboxPolicy(company_id=toolset_company)
    if toolset_company != effective_policy.company_id:
        raise ToolPermissionError(
            f"Toolset company_id {toolset_company!r} does not match policy company_id {effective_policy.company_id!r}."
        )

    # Invoke methods dynamically on `toolset` so eval/test wrappers (e.g. `_wrap_toolset_tracking`) still observe calls.
    async def _lookup_moa(inp: BaseModel) -> dict[str, Any]:
        assert isinstance(inp, LookupMoaRegistryInput)
        return await toolset.lookup_moa_registry(inp.reg_no)

    async def _get_baseline(inp: BaseModel) -> dict[str, Any]:
        assert isinstance(inp, GetBaselineDocumentsInput)
        return await toolset.get_baseline_documents(inp.reg_no)

    async def _search_letters(inp: BaseModel) -> dict[str, Any]:
        assert isinstance(inp, SearchOfficialLettersInput)
        return await toolset.search_official_letters(inp.reg_no, inp.common_name)

    async def _run_diff(inp: BaseModel) -> dict[str, Any]:
        assert isinstance(inp, RunComplianceDiffInput)
        return await toolset.run_compliance_diff(inp.reg_no)

    specs = (
        ToolSpec(
            name="lookup_moa_registry",
            description="Fetch live Taiwan MOA EIR027 registry snapshot on-call.",
            input_model=LookupMoaRegistryInput,
            access_mode="read_only",
            open_world=True,
            handler=_lookup_moa,
        ),
        ToolSpec(
            name="get_baseline_documents",
            description="Load uploaded label, latest MSDS (by issued_version), and change certificate.",
            input_model=GetBaselineDocumentsInput,
            access_mode="read_only",
            open_world=False,
            handler=_get_baseline,
        ),
        ToolSpec(
            name="search_official_letters",
            description="Find uploaded official letters (公文) matching permit number or common name.",
            input_model=SearchOfficialLettersInput,
            access_mode="read_only",
            open_world=False,
            handler=_search_letters,
        ),
        ToolSpec(
            name="run_compliance_diff",
            description="Run deterministic cascade diff across all loaded sources.",
            input_model=RunComplianceDiffInput,
            access_mode="read_only",
            open_world=False,
            handler=_run_diff,
        ),
    )
    return ToolRegistry(policy=effective_policy, specs=specs, tracer=tracer)
