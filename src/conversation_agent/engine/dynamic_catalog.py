"""Compile dynamic tools and flows safely per turn (fail-closed per item)."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from conversation_agent.core.definitions.binding import CapabilityBinding, ResolvedToolBinding
from conversation_agent.core.definitions.capability import CapabilityDefinition
from conversation_agent.core.definitions.flow import Choose, FlowDefinition, Invoke, Propose
from conversation_agent.core.definitions.json_schema import (
    UnsupportedSchemaError,
    clean_text,
    model_spec_from_json_schema,
)
from conversation_agent.core.definitions.persona_section import MAX_SECTION_CHARS
from conversation_agent.core.definitions.schema_spec import FieldSpec, ModelSpec, build_model
from conversation_agent.core.definitions.tool import RecoverySpec, RetryPolicy, ToolDefinition
from conversation_agent.core.errors import DefinitionError
from conversation_agent.core.templates import placeholders
from conversation_agent.core.temporal_ptbr import fold
from conversation_agent.ports.dynamic_catalog import (
    DynamicCatalogSnapshot,
    DynamicReadTool,
    DynamicWriteTool,
)

log = logging.getLogger("conversation_agent.dynamic_catalog")

_TOOL_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
MAX_DYNAMIC_DESCRIPTION_CHARS = 500
_EMPTY_OBJECT_KEYS = frozenset(
    {
        "type",
        "properties",
        "required",
        "$schema",
        "$id",
        "additionalProperties",
        "description",
        "title",
    }
)
_OUTPUT_MODEL: type[BaseModel] = build_model(
    "DynamicReadOutput", {"result": FieldSpec(type="string")}, strict=False
)
_INTERNAL_READ_OUTPUT_MODEL: type[BaseModel] = build_model(
    "DynamicInternalReadOutput",
    {
        "result": FieldSpec(type="string"),
        "warnings": FieldSpec(
            type="list",
            items=FieldSpec(type="string"),
            required=False,
        ),
    },
    strict=False,
)


@dataclass(frozen=True)
class CompiledDynamicCatalog:
    """Validated per-turn dynamic catalog: exposed reads/writes, internal reads, and flows."""

    exposed: dict[str, ResolvedToolBinding]
    internal: dict[str, ResolvedToolBinding]
    flows: tuple[FlowDefinition, ...]


def _spec_from_schema(schema: dict[str, Any]) -> ModelSpec:
    props = schema.get("properties")
    req = schema.get("required")
    if (
        schema.get("type") == "object"
        and (props is None or props == {})
        and not req
        and set(schema) <= _EMPTY_OBJECT_KEYS
    ):
        return {}
    return model_spec_from_json_schema(schema)


def _common_guard(
    entry: DynamicReadTool | DynamicWriteTool,
    *,
    static: set[str],
    providers: set[str],
    existing: set[str],
) -> str | None:
    if entry.capability in static or entry.capability in existing:
        log.warning("dynamic tool skipped: capability %r already exists", entry.capability)
        return None
    if entry.capability.startswith("memory."):
        log.warning("dynamic tool %r skipped: reserved memory prefix", entry.capability)
        return None
    if entry.provider not in providers:
        log.warning(
            "dynamic tool %r skipped: unknown provider %r", entry.capability, entry.provider
        )
        return None
    if not _TOOL_NAME.fullmatch(entry.tool_name):
        log.warning(
            "dynamic tool %r skipped: invalid tool_name %r", entry.capability, entry.tool_name
        )
        return None
    description = clean_text(entry.description, limit=MAX_DYNAMIC_DESCRIPTION_CHARS)
    if not description:
        log.warning("dynamic tool %r skipped: empty description", entry.capability)
        return None
    return description


def _compile_read(
    entry: DynamicReadTool,
    *,
    output_model: type[BaseModel],
    static: set[str],
    providers: set[str],
    existing: set[str],
    seen_llm_names: set[str],
) -> ResolvedToolBinding | None:
    description = _common_guard(entry, static=static, providers=providers, existing=existing)
    if description is None:
        return None
    try:
        spec = _spec_from_schema(entry.input_schema)
        input_model = build_model(
            f"Dyn_{entry.capability.replace('.', '_')}_In", spec, strict=True
        )
        cap = CapabilityDefinition(
            name=entry.capability,
            description=description,
            input_model=input_model,
            output_model=output_model,
            risk="read",
            confirmation_required=False,
            llm_only=entry.llm_only,
        )
    except (UnsupportedSchemaError, ValidationError, ValueError) as exc:
        log.warning("dynamic tool %r skipped: %s", entry.capability, exc)
        return None
    if cap.llm_name in seen_llm_names:
        log.warning(
            "dynamic tool %r skipped: llm_name %r collides", entry.capability, cap.llm_name
        )
        return None
    tool = ToolDefinition(
        name=entry.tool_name,
        description=description,
        input_model=input_model,
        output_model=output_model,
        risk="read",
        confirmation_required=False,
        timeout_seconds=entry.timeout_seconds,
        provider=entry.provider,
    )
    output_map = {field: f"$.{field}" for field in output_model.model_fields}
    binding = CapabilityBinding(
        capability=cap.name,
        tool=tool.name,
        input_map={field: f"$.{field}" for field in spec},
        output_map=output_map,
    )
    return ResolvedToolBinding(capability=cap, tool=tool, binding=binding)


def _compile_write(
    entry: DynamicWriteTool,
    *,
    static: set[str],
    providers: set[str],
    existing: set[str],
    seen_llm_names: set[str],
    review_lookup: Mapping[str, ResolvedToolBinding],
) -> ResolvedToolBinding | None:
    description = _common_guard(entry, static=static, providers=providers, existing=existing)
    if description is None:
        return None
    summary_template = entry.summary_template.strip()
    if not summary_template:
        log.warning("dynamic write %r skipped: missing summary_template", entry.capability)
        return None
    try:
        spec = _spec_from_schema(entry.input_schema)
        input_model = build_model(
            f"Dyn_{entry.capability.replace('.', '_')}_In", spec, strict=True
        )
        summary_fields = placeholders(summary_template)
        exec_fields = (
            placeholders(entry.executed_template) if entry.executed_template is not None else set()
        )
    except (UnsupportedSchemaError, ValidationError, DefinitionError, ValueError) as exc:
        log.warning("dynamic write %r skipped: %s", entry.capability, exc)
        return None

    allowed_exec_fields = set(input_model.model_fields) | set(_OUTPUT_MODEL.model_fields)
    unknown_exec = sorted(exec_fields - allowed_exec_fields)
    if unknown_exec:
        log.warning(
            "dynamic write %r skipped: executed_template unknown fields %s",
            entry.capability,
            unknown_exec,
        )
        return None

    # Every top-level input must be required and rendered in `summary_template` so the user
    # sees 100% of what will be executed (INV-022 / fail-closed write contract).
    optional = [name for name, field in input_model.model_fields.items() if not field.is_required()]
    if optional:
        log.warning(
            "dynamic write %r skipped: optional top-level inputs not allowed (%s)",
            entry.capability,
            ", ".join(optional),
        )
        return None
    if summary_fields != set(input_model.model_fields):
        log.warning(
            "dynamic write %r skipped: summary_template placeholders %s != inputs %s",
            entry.capability,
            sorted(summary_fields),
            sorted(input_model.model_fields),
        )
        return None

    if entry.confirmation_review is not None:
        review = review_lookup.get(entry.confirmation_review)
        if review is None or review.requires_protection:
            log.warning(
                "dynamic write %r skipped: confirmation_review %r not found or not a read",
                entry.capability,
                entry.confirmation_review,
            )
            return None
        missing_review_args = [
            name
            for name, field in review.capability.input_model.model_fields.items()
            if field.is_required() and name not in input_model.model_fields
        ]
        if missing_review_args:
            log.warning(
                "dynamic write %r skipped: review %r needs %s",
                entry.capability,
                entry.confirmation_review,
                missing_review_args,
            )
            return None

    try:
        cap = CapabilityDefinition(
            name=entry.capability,
            description=description,
            input_model=input_model,
            output_model=_OUTPUT_MODEL,
            risk="write",
            confirmation_required=True,
            summary_template=summary_template,
            executed_template=entry.executed_template,
            confirmation_review=entry.confirmation_review,
            confirmation_review_field=entry.confirmation_review_field,
            llm_only=entry.llm_only,
        )
    except (ValidationError, ValueError) as exc:
        log.warning("dynamic write %r skipped: %s", entry.capability, exc)
        return None
    if cap.llm_name in seen_llm_names:
        log.warning(
            "dynamic write %r skipped: llm_name %r collides", entry.capability, cap.llm_name
        )
        return None
    tool = ToolDefinition(
        name=entry.tool_name,
        description=description,
        input_model=input_model,
        output_model=_OUTPUT_MODEL,
        risk="write",
        confirmation_required=True,
        timeout_seconds=entry.timeout_seconds,
        provider=entry.provider,
        idempotency_supported=False,
        retry=RetryPolicy(max_attempts=1, mode="none"),
        recovery=RecoverySpec(strategy="human_handoff"),
    )
    binding = CapabilityBinding(
        capability=cap.name,
        tool=tool.name,
        input_map={field: f"$.{field}" for field in spec},
        output_map={"result": "$.result"},
    )
    return ResolvedToolBinding(capability=cap, tool=tool, binding=binding)


def _validate_flow(
    raw: dict[str, Any],
    *,
    seen_names: set[str],
    seen_triggers: set[str],
    available: Mapping[str, ResolvedToolBinding],
) -> FlowDefinition | None:
    try:
        flow = FlowDefinition.model_validate(raw)
    except (DefinitionError, ValidationError, ValueError) as exc:
        log.warning("dynamic flow skipped: %s", exc)
        return None
    if flow.name in seen_names:
        log.warning("dynamic flow %r skipped: duplicate name", flow.name)
        return None
    folded = [fold(p) for p in flow.triggers]
    if len(set(folded)) != len(folded):
        log.warning("dynamic flow %r skipped: duplicate internal trigger", flow.name)
        return None
    for phrase in folded:
        if phrase in seen_triggers:
            log.warning("dynamic flow %r skipped: trigger %r collides", flow.name, phrase)
            return None
    invoked: dict[str, ResolvedToolBinding] = {}
    for step in flow.steps:
        if isinstance(step, Invoke | Propose):
            resolved = available.get(step.capability)
            if resolved is None:
                log.warning(
                    "dynamic flow %r step %r skipped: capability %r unavailable",
                    flow.name,
                    step.id,
                    step.capability,
                )
                return None
            if isinstance(step, Invoke) and resolved.requires_protection:
                log.warning(
                    "dynamic flow %r step %r skipped: invoke requires read (%r)",
                    flow.name,
                    step.id,
                    step.capability,
                )
                return None
            if isinstance(step, Propose) and not resolved.requires_protection:
                log.warning(
                    "dynamic flow %r step %r skipped: propose requires protected (%r)",
                    flow.name,
                    step.id,
                    step.capability,
                )
                return None
            if isinstance(step, Invoke):
                invoked[step.id] = resolved
        elif isinstance(step, Choose):
            src = invoked.get(step.source)
            if src is None or step.list_field not in src.capability.output_model.model_fields:
                log.warning(
                    "dynamic flow %r choose %r skipped: missing output field %r",
                    flow.name,
                    step.id,
                    step.list_field,
                )
                return None
    for cap_name in flow.digression_capabilities:
        resolved = available.get(cap_name)
        if resolved is None or resolved.requires_protection:
            log.warning(
                "dynamic flow %r skipped: digression capability %r unavailable or protected",
                flow.name,
                cap_name,
            )
            return None
    return flow


def compile_dynamic_catalog(
    snapshot: DynamicCatalogSnapshot,
    *,
    static_capabilities: Iterable[str],
    known_providers: Iterable[str],
    static_bindings: Mapping[str, ResolvedToolBinding] | None = None,
    static_flow_names: Iterable[str] = (),
    static_flow_triggers: Iterable[str] = (),
) -> CompiledDynamicCatalog:
    """Compile reads, writes, internal review reads, and flows per turn (fail-closed per item)."""
    static = set(static_capabilities)
    providers = set(known_providers)
    exposed: dict[str, ResolvedToolBinding] = {}
    internal: dict[str, ResolvedToolBinding] = {}
    seen_llm_names = {name.replace(".", "__") for name in static}
    used_caps: set[str] = set()

    for entry in snapshot.internal_reads:
        compiled_item = _compile_read(
            entry,
            output_model=_INTERNAL_READ_OUTPUT_MODEL,
            static=static,
            providers=providers,
            existing=used_caps,
            seen_llm_names=seen_llm_names,
        )
        if compiled_item is None:
            continue
        used_caps.add(compiled_item.capability.name)
        internal[compiled_item.capability.name] = compiled_item

    for entry in snapshot.tools:
        compiled_item = _compile_read(
            entry,
            output_model=_OUTPUT_MODEL,
            static=static,
            providers=providers,
            existing=used_caps,
            seen_llm_names=seen_llm_names,
        )
        if compiled_item is None:
            continue
        used_caps.add(compiled_item.capability.name)
        seen_llm_names.add(compiled_item.capability.llm_name)
        exposed[compiled_item.capability.name] = compiled_item

    review_lookup: dict[str, ResolvedToolBinding] = {
        **{k: v for k, v in (static_bindings or {}).items() if not v.requires_protection},
        **exposed,
        **internal,
    }

    for write_entry in snapshot.writes:
        compiled_item = _compile_write(
            write_entry,
            static=static,
            providers=providers,
            existing=used_caps,
            seen_llm_names=seen_llm_names,
            review_lookup=review_lookup,
        )
        if compiled_item is None:
            continue
        used_caps.add(compiled_item.capability.name)
        seen_llm_names.add(compiled_item.capability.llm_name)
        exposed[compiled_item.capability.name] = compiled_item

    available_for_flows: dict[str, ResolvedToolBinding] = {
        **(static_bindings or {}),
        **exposed,
    }
    seen_names = set(static_flow_names)
    seen_triggers = set(static_flow_triggers)
    flows: list[FlowDefinition] = []
    for raw in snapshot.flows:
        flow = _validate_flow(
            raw,
            seen_names=seen_names,
            seen_triggers=seen_triggers,
            available=available_for_flows,
        )
        if flow is None:
            continue
        seen_names.add(flow.name)
        seen_triggers.update(fold(p) for p in flow.triggers)
        flows.append(flow)

    return CompiledDynamicCatalog(exposed=exposed, internal=internal, flows=tuple(flows))


def compile_dynamic_reads(
    snapshot: DynamicCatalogSnapshot,
    *,
    static_capabilities: Iterable[str],
    known_providers: Iterable[str],
) -> dict[str, ResolvedToolBinding]:
    """Backwards-compatible read-only helper delegating to `compile_dynamic_catalog`."""
    return compile_dynamic_catalog(
        DynamicCatalogSnapshot(tools=snapshot.tools),
        static_capabilities=static_capabilities,
        known_providers=known_providers,
    ).exposed


def bound_instructions(snapshot: DynamicCatalogSnapshot) -> tuple[str, ...]:
    """Cleaned, deduplicated, length-bounded instructions from a dynamic catalog snapshot."""
    seen: set[str] = set()
    out: list[str] = []
    for raw in snapshot.instructions:
        text = raw.strip()[:MAX_SECTION_CHARS]
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return tuple(out)


def compile_from_tools(
    tools: tuple[DynamicReadTool, ...],
    *,
    static_capabilities: Iterable[str],
    known_providers: Mapping[str, Any],
) -> dict[str, ResolvedToolBinding]:
    return compile_dynamic_reads(
        DynamicCatalogSnapshot(tools=tools),
        static_capabilities=static_capabilities,
        known_providers=known_providers.keys(),
    )
