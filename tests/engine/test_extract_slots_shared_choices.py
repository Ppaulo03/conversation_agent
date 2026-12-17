"""Choice slots that take the same answer (conversation_agent#43): only the asked one is filled."""

from __future__ import annotations

from datetime import date

from conversation_agent.core.definitions.flow import Collect, FlowDefinition, SlotDefinition
from conversation_agent.engine.flow_understanding import extract_slots

TODAY = date(2026, 12, 17)
DAYS = {"mon": ("segunda",), "sat": ("sabado",), "sun": ("domingo",)}
KINDS = {"run": ("corrida",), "swim": ("natacao",)}


def _flow(*slots: SlotDefinition) -> FlowDefinition:
    return FlowDefinition(
        name="move",
        slots=slots,
        steps=(Collect(id="c", slots=tuple(s.name for s in slots)),),
    )


def _enum(name: str, choices: dict[str, tuple[str, ...]]) -> SlotDefinition:
    return SlotDefinition(name=name, type="enum", prompt=f"{name}?", choices=choices)


SAME = _flow(_enum("day", DAYS), _enum("to_day", DAYS))
DISTINCT = _flow(_enum("day", DAYS), _enum("kind", KINDS))


def test_an_answer_fills_only_the_slot_being_asked() -> None:
    assert extract_slots(SAME, "sábado", TODAY, "day") == {"day": "sat"}
    assert extract_slots(SAME, "domingo", TODAY, "to_day") == {"to_day": "sun"}


def test_with_nothing_asked_an_ambiguous_choice_fills_nothing() -> None:
    assert extract_slots(SAME, "sábado", TODAY, None) == {}


def test_a_choice_slot_that_is_not_asked_is_left_alone() -> None:
    other = _flow(_enum("day", DAYS), _enum("to_day", DAYS), _enum("kind", KINDS))
    assert extract_slots(other, "sábado", TODAY, "kind") == {}


def test_choice_slots_with_different_options_still_fill_together() -> None:
    assert extract_slots(DISTINCT, "corrida no sábado", TODAY, "day") == {
        "day": "sat",
        "kind": "run",
    }
    assert extract_slots(DISTINCT, "corrida no sábado", TODAY, None) == {
        "day": "sat",
        "kind": "run",
    }
