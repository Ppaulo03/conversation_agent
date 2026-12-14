"""Dynamic tool catalog port (resolved per turn).

Lets an application expose read/write tools and flows discovered at runtime (for example from a
live module handshake) without duplicating their schemas in the static agent manifest. Every
dynamic write is forced to require explicit runtime-owned confirmation.
"""

from __future__ import annotations

from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field


class DynamicReadTool(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    capability: str
    tool_name: str
    provider: str
    description: str
    input_schema: dict[str, Any]
    timeout_seconds: float = Field(default=5.0, gt=0)
    llm_only: bool = False


class DynamicWriteTool(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    capability: str
    tool_name: str
    provider: str
    description: str
    input_schema: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )
    summary_template: str
    executed_template: str | None = None
    confirmation_review: str | None = None
    confirmation_review_field: str = "warnings"
    timeout_seconds: float = Field(default=15.0, gt=0)
    llm_only: bool = False


class DynamicCatalogSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tools: tuple[DynamicReadTool, ...] = ()
    writes: tuple[DynamicWriteTool, ...] = ()
    internal_reads: tuple[DynamicReadTool, ...] = ()
    flows: tuple[dict[str, Any], ...] = ()
    instructions: tuple[str, ...] = ()


class DynamicToolCatalog(Protocol):
    async def resolve(
        self, tenant_id: str, channel_id: str, contact_id: str
    ) -> DynamicCatalogSnapshot:
        """Dynamic tools, flows, and domain instructions available to this contact in this turn."""
        ...
