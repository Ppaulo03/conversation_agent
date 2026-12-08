"""Capability = stable semantic contract consumed by Flow/LLM (DESIGN §4)."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

Risk = Literal["read", "write", "irreversible"]
RISK_ORDER: dict[Risk, int] = {"read": 0, "write": 1, "irreversible": 2}

# `domain.action[.sub]`: lower-case segments joined by single dots. Segments cannot contain
# "__", which makes `name.replace(".", "__")` (the LLM-facing name) injective: two distinct
# capability names can never collide on the same tool name.
_CAPABILITY_NAME = re.compile(
    r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*(?:\.[a-z][a-z0-9]*(?:_[a-z0-9]+)*)+$"
)


class CapabilityDefinition(BaseModel):
    """Input/output are typed Pydantic models: the Flow/LLM only ever sees these schemas,
    never the schema of the concrete external API."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    name: str
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    risk: Risk = "read"
    confirmation_required: bool = False
    # Human-readable one-liner for confirmation prompts, formatted with the (validated) args,
    # e.g. "Book {service_id} at {start_at}". Absent -> a generic summary is generated.
    summary_template: str | None = None
    # Said to the contact when the confirmed action SUCCEEDED, with no model involved: the words
    # cannot contradict what happened. `{name}` is an input argument or an output field (the
    # output wins); datetimes are shown in the agent's timezone. Absent -> the model composes it.
    executed_template: str | None = None
    # Capabilities that must not have run EARLIER IN THE SAME TURN before this one: the runtime
    # denies the call, so the model has to answer the person first and call this one in a later
    # turn (e.g. a plan review whose findings the person must hear before the plan is saved).
    separate_turn_from: tuple[str, ...] = ()
    # Name of a READ capability the runtime runs on the proposed arguments when this protected
    # capability is proposed, so what it finds (the strings in its `confirmation_review_field`
    # output) is shown with the confirmation question, whatever the model said. The review's
    # input fields must all exist in this capability's input.
    confirmation_review: str | None = None
    confirmation_review_field: str = "warnings"
    # The capability only makes sense when a model is in the loop (it needs free text understood or
    # composed). The framework does not act on it: an application that can also serve a contact
    # WITHOUT a model (menus, commands) reads it to leave these out there and to say why.
    llm_only: bool = False

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        if not _CAPABILITY_NAME.fullmatch(value):
            raise ValueError(
                f"invalid capability name {value!r}: expected dotted lower_snake segments "
                "such as 'domain.action' (no '__', no leading/trailing '_')"
            )
        return value

    @property
    def llm_name(self) -> str:
        """Name exposed to the LLM (providers reject dots). Injective by construction."""
        return self.name.replace(".", "__")
