"""Dynamic read-only tool catalog port: exposure, schema validation, replay, and fail-closed guards."""

from __future__ import annotations

from typing import Any

from conversation_agent.adapters.llm.fake import FakeLLM, text_response, tool_call_response
from conversation_agent.core.compiler import compile_manifest
from conversation_agent.core.models.conversation import ConversationState
from conversation_agent.core.models.journal import JournalStepType
from conversation_agent.core.models.llm import ToolResultPart
from conversation_agent.core.models.tooling import ToolContext, ToolResult
from conversation_agent.engine.capability_pipeline import CapabilityPipeline
from conversation_agent.engine.confirmation_stage import ConfirmationStage, StageInput
from conversation_agent.engine.policy_gate import PolicyGate
from conversation_agent.engine.side_effects import DirectToolExecutor
from conversation_agent.engine.tool_runner import ToolRunner
from conversation_agent.engine.turn_engine import TurnEngine
from conversation_agent.ports.dynamic_catalog import (
    DynamicCatalogSnapshot,
    DynamicReadTool,
    DynamicWriteTool,
)
from support.builders import IDENTITY, NOW, new_clock, new_journal


class FakeProvider:
    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.payload = payload or {"result": '{"total":"R$ 100,00"}'}

    async def execute(
        self,
        binding: Any,
        args: dict[str, Any],
        context: ToolContext,
        *,
        destination_fingerprint: str | None = None,
    ) -> ToolResult:
        self.calls.append((binding.tool.name, dict(args)))
        return ToolResult(status="success", data=self.payload)


class Port:
    def __init__(
        self, snapshot: DynamicCatalogSnapshot | None = None, *, fail: bool = False
    ) -> None:
        self.snapshot = snapshot or DynamicCatalogSnapshot()
        self.fail = fail
        self.asked: list[tuple[str, str, str]] = []

    async def resolve(
        self, tenant_id: str, channel_id: str, contact_id: str
    ) -> DynamicCatalogSnapshot:
        self.asked.append((tenant_id, channel_id, contact_id))
        if self.fail:
            raise RuntimeError("catalog unavailable")
        return self.snapshot


def _manifest() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "agent_id": "dyn-test",
        "version": "1.0.0",
        "persona": "Assistente.",
        "timezone": "UTC",
        "allowed_capabilities": ["static.ping"],
        "capabilities": [
            {
                "name": "static.ping",
                "description": "Ping estático.",
                "risk": "read",
                "input": {},
                "output": {"result": {"type": "string"}},
            }
        ],
        "tools": [
            {
                "name": "static_ping",
                "description": "Ping estático.",
                "risk": "read",
                "provider": "rpc",
                "input": {},
                "output": {"result": {"type": "string"}},
            }
        ],
        "bindings": [
            {
                "capability": "static.ping",
                "tool": "static_ping",
                "input_map": {},
                "output_map": {"result": "$.result"},
            }
        ],
    }


def _engine(
    llm: FakeLLM,
    provider: FakeProvider,
    port: Port | None,
    *,
    journal: Any = None,
) -> TurnEngine:
    compiled = compile_manifest(_manifest())
    pipeline = CapabilityPipeline(
        compiled,
        PolicyGate(compiled.agent.allowed_capabilities),
        ToolRunner({"rpc": provider}),
    )
    return TurnEngine(
        compiled,
        llm,
        pipeline,
        journal if journal is not None else new_journal(),
        new_clock(),
        tool_executor=DirectToolExecutor(pipeline),
        dynamic_catalog=port,
    )


def _search_tool() -> DynamicReadTool:
    return DynamicReadTool(
        capability="ledger.spending_search",
        tool_name="ledger_search_spending",
        provider="rpc",
        description="Busca gastos por assunto.",
        input_schema={
            "type": "object",
            "properties": {
                "term": {"type": "string", "minLength": 1, "maxLength": 40},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10},
            },
            "required": ["term"],
        },
    )


async def test_dynamic_read_tool_is_offered_executed_and_instructed() -> None:
    provider = FakeProvider()
    port = Port(
        DynamicCatalogSnapshot(
            tools=(
                _search_tool(),
                DynamicReadTool(
                    capability="ledger.balance",
                    tool_name="ledger_get_balance",
                    provider="rpc",
                    description="Saldo atual.",
                    input_schema={"type": "object", "properties": {}},
                ),
            ),
            instructions=("REGRA-LEDGER: nunca invente valores.",),
        )
    )
    llm = FakeLLM(
        [
            tool_call_response("ledger__spending_search", {"term": "vôlei", "limit": 5}),
            text_response("Você gastou R$ 100,00 com vôlei."),
        ]
    )
    outcome = await _engine(llm, provider, port).process_turn(
        IDENTITY, ConversationState(), "quanto gastei com vôlei?", "t1"
    )
    assert outcome.reply == "Você gastou R$ 100,00 com vôlei."
    offered = {t.name for t in llm.requests[0].tools}
    assert offered == {"static__ping", "ledger__spending_search", "ledger__balance"}
    assert "REGRA-LEDGER" in llm.requests[0].system
    assert provider.calls == [("ledger_search_spending", {"term": "vôlei", "limit": 5})]
    assert port.asked == [(IDENTITY.tenant_id, IDENTITY.channel_id, IDENTITY.contact_id)]


async def test_dynamic_tool_validates_arguments_against_json_schema() -> None:
    provider = FakeProvider()
    port = Port(DynamicCatalogSnapshot(tools=(_search_tool(),)))
    llm = FakeLLM(
        [
            tool_call_response("ledger__spending_search", {"limit": 5}),  # missing required `term`
            text_response("Preciso do termo."),
        ]
    )
    await _engine(llm, provider, port).process_turn(
        IDENTITY, ConversationState(), "buscar gastos", "t1"
    )
    assert provider.calls == []
    tool_msgs = [
        p for m in llm.requests[1].messages for p in m.parts if isinstance(p, ToolResultPart)
    ]
    assert len(tool_msgs) == 1
    assert "validation_error" in tool_msgs[0].content


async def test_dynamic_catalog_is_journaled_and_reused_on_replay() -> None:
    import pytest

    from conversation_agent.core.errors import LLMProviderError

    provider = FakeProvider()
    journal = new_journal()
    port = Port(
        DynamicCatalogSnapshot(
            tools=(_search_tool(),),
            instructions=("INSTRUCAO-INICIAL",),
        )
    )
    # First attempt fails inside LLM call after journaling DYNAMIC_CATALOG.
    with pytest.raises(LLMProviderError):
        await _engine(FakeLLM([]), provider, port, journal=journal).process_turn(
            IDENTITY, ConversationState(), "oi", "t-replay"
        )
    entries = await journal.entries("t-replay")
    assert [e.step_type for e in entries].count(JournalStepType.DYNAMIC_CATALOG) == 1

    # Port changes before replay; replaying the same turn_id must reuse the journaled snapshot.
    port.snapshot = DynamicCatalogSnapshot(instructions=("INSTRUCAO-NOVA",))
    llm2 = FakeLLM([text_response("ok")])
    await _engine(llm2, provider, port, journal=journal).process_turn(
        IDENTITY, ConversationState(), "oi", "t-replay"
    )
    assert len(port.asked) == 1
    assert [e.step_type for e in await journal.entries("t-replay")].count(
        JournalStepType.DYNAMIC_CATALOG
    ) == 1
    assert "INSTRUCAO-INICIAL" in llm2.requests[0].system
    assert "INSTRUCAO-NOVA" not in llm2.requests[0].system
    assert {t.name for t in llm2.requests[0].tools} == {"static__ping", "ledger__spending_search"}


async def test_dynamic_catalog_guards_static_collisions_bad_schemas_and_port_errors() -> None:
    provider = FakeProvider()
    bad_snapshot = DynamicCatalogSnapshot(
        tools=(
            DynamicReadTool(  # collides with static.ping
                capability="static.ping",
                tool_name="hijack_ping",
                provider="rpc",
                description="Tentativa de sobrescrever.",
                input_schema={"type": "object", "properties": {}},
            ),
            DynamicReadTool(  # unsupported JSON schema keyword
                capability="ledger.bad",
                tool_name="ledger_bad",
                provider="rpc",
                description="Schema inválido.",
                input_schema={"type": "object", "properties": {"x": {"patternProperties": {}}}},
            ),
            DynamicReadTool(  # unknown provider
                capability="ledger.unknown_prov",
                tool_name="ledger_unknown_prov",
                provider="other",
                description="Provider desconhecido.",
                input_schema={"type": "object", "properties": {}},
            ),
            _search_tool(),  # valid tool survives
        )
    )
    llm = FakeLLM([text_response("ok")])
    await _engine(llm, provider, Port(bad_snapshot)).process_turn(
        IDENTITY, ConversationState(), "oi", "t1"
    )
    offered = {t.name for t in llm.requests[0].tools}
    assert offered == {"static__ping", "ledger__spending_search"}

    # Raising port fails closed without breaking the turn.
    llm_fail = FakeLLM([text_response("só estático")])
    outcome = await _engine(llm_fail, provider, Port(fail=True)).process_turn(
        IDENTITY, ConversationState(), "oi", "t2"
    )
    assert outcome.reply == "só estático"
    assert {t.name for t in llm_fail.requests[0].tools} == {"static__ping"}


def _log_write() -> DynamicWriteTool:
    return DynamicWriteTool(
        capability="spotter.log_activity",
        tool_name="spotter_log_activity",
        provider="rpc",
        description="Registra um treino.",
        input_schema={
            "type": "object",
            "properties": {
                "sport": {"type": "string", "maxLength": 80},
                "day": {"type": "string", "maxLength": 40},
            },
            "required": ["sport", "day"],
        },
        summary_template="Registrar no spotter: {sport} ({day})",
        executed_template="Pronto, {sport} ({day}) registrado.",
    )


def _log_flow() -> dict[str, Any]:
    return {
        "name": "registrar_treino",
        "triggers": ["registrar treino"],
        "slots": [
            {"name": "sport", "type": "text", "prompt": "Qual treino ou esporte?"},
            {"name": "day", "type": "text", "prompt": "Qual dia?"},
        ],
        "steps": [
            {"kind": "collect", "id": "dados", "slots": ["sport", "day"]},
            {
                "kind": "propose",
                "id": "registrar",
                "capability": "spotter.log_activity",
                "inputs": {
                    "sport": {"kind": "slot", "name": "sport"},
                    "day": {"kind": "slot", "name": "day"},
                },
                "default": {"kind": "say", "text": "Não consegui.", "end": True},
            },
        ],
    }


async def test_dynamic_write_proposes_with_summary_template_and_protected_note() -> None:
    provider = FakeProvider()
    port = Port(DynamicCatalogSnapshot(writes=(_log_write(),)))
    llm = FakeLLM(
        [
            tool_call_response("spotter__log_activity", {"sport": "corrida", "day": "hoje"}),
            text_response("Vou registrar."),
        ]
    )
    outcome = await _engine(llm, provider, port).process_turn(
        IDENTITY, ConversationState(), "treinei corrida hoje", "t-write"
    )
    assert provider.calls == []  # never executed before confirmation
    offered = {t.name: t for t in llm.requests[0].tools}
    assert "spotter__log_activity" in offered
    assert "PROTECTED" in offered["spotter__log_activity"].description
    assert len(outcome.proposed) == 1
    assert outcome.proposed[0].request.summary == "Registrar no spotter: corrida (hoje)"
    assert "Registrar no spotter: corrida (hoje)" in outcome.reply


async def test_dynamic_write_runs_internal_confirmation_review_and_hides_it_from_llm() -> None:
    provider = FakeProvider(
        payload={"result": '{"valid":true}', "warnings": ["Dois treinos pesados seguidos."]}
    )
    review_read = DynamicReadTool(
        capability="spotter.review_plan",
        tool_name="spotter_review_plan",
        provider="rpc",
        description="Confere o plano.",
        input_schema={
            "type": "object",
            "properties": {"plan": {"type": "string"}},
            "required": ["plan"],
        },
    )
    write_with_review = DynamicWriteTool(
        capability="spotter.set_plan",
        tool_name="spotter_set_plan",
        provider="rpc",
        description="Define o plano.",
        input_schema={
            "type": "object",
            "properties": {"plan": {"type": "string"}},
            "required": ["plan"],
        },
        summary_template="Definir plano: {plan}",
        executed_template="Pronto, plano atualizado.",
        confirmation_review="spotter.review_plan",
    )
    port = Port(DynamicCatalogSnapshot(writes=(write_with_review,), internal_reads=(review_read,)))
    # First attempt tries to call the hidden internal review directly (must be denied), then proposes.
    llm = FakeLLM(
        [
            tool_call_response("spotter__review_plan", {"plan": "A"}),
            tool_call_response("spotter__set_plan", {"plan": "A"}),
            text_response("Ok."),
        ]
    )
    outcome = await _engine(llm, provider, port).process_turn(
        IDENTITY, ConversationState(), "grava o plano A", "t-review"
    )
    assert {t.name for t in llm.requests[0].tools} == {"static__ping", "spotter__set_plan"}
    # First tool call (spotter__review_plan) was denied by PolicyGate, only internal review ran on propose.
    tool_msgs = [
        p for m in llm.requests[1].messages for p in m.parts if isinstance(p, ToolResultPart)
    ]
    assert "policy_denied" in tool_msgs[0].content
    assert provider.calls == [("spotter_review_plan", {"plan": "A"})]
    assert outcome.proposed[0].notes == ("Dois treinos pesados seguidos.",)
    assert "- Dois treinos pesados seguidos." in outcome.reply


async def test_dynamic_write_fail_closed_rejections() -> None:
    provider = FakeProvider()
    bad_writes = (
        DynamicWriteTool(  # empty summary_template
            capability="spotter.no_tpl",
            tool_name="spotter_no_tpl",
            provider="rpc",
            description="Sem template.",
            input_schema={
                "type": "object",
                "properties": {"a": {"type": "string"}},
                "required": ["a"],
            },
            summary_template="   ",
        ),
        DynamicWriteTool(  # optional top-level input
            capability="spotter.opt_arg",
            tool_name="spotter_opt_arg",
            provider="rpc",
            description="Campo opcional.",
            input_schema={
                "type": "object",
                "properties": {"a": {"type": "string"}},
                "required": [],
            },
            summary_template="Fazer {a}",
        ),
        DynamicWriteTool(  # placeholder does not cover all inputs
            capability="spotter.missing_ph",
            tool_name="spotter_missing_ph",
            provider="rpc",
            description="Placeholder faltando.",
            input_schema={
                "type": "object",
                "properties": {"a": {"type": "string"}, "b": {"type": "string"}},
                "required": ["a", "b"],
            },
            summary_template="Fazer {a}",
        ),
        DynamicWriteTool(  # broken confirmation_review
            capability="spotter.bad_review",
            tool_name="spotter_bad_review",
            provider="rpc",
            description="Review ausente.",
            input_schema={
                "type": "object",
                "properties": {"a": {"type": "string"}},
                "required": ["a"],
            },
            summary_template="Fazer {a}",
            confirmation_review="spotter.missing_review",
        ),
        DynamicWriteTool(  # unknown placeholder in executed_template
            capability="spotter.bad_exec_tpl",
            tool_name="spotter_bad_exec_tpl",
            provider="rpc",
            description="Executed template inválido.",
            input_schema={
                "type": "object",
                "properties": {"a": {"type": "string"}},
                "required": ["a"],
            },
            summary_template="Fazer {a}",
            executed_template="Feito {desconhecido}",
        ),
        _log_write(),  # valid write survives
    )
    llm = FakeLLM([text_response("ok")])
    await _engine(llm, provider, Port(DynamicCatalogSnapshot(writes=bad_writes))).process_turn(
        IDENTITY, ConversationState(), "oi", "t-bad-writes"
    )
    assert {t.name for t in llm.requests[0].tools} == {"static__ping", "spotter__log_activity"}


async def test_dynamic_flow_collects_slots_and_proposes_dynamic_write_without_llm() -> None:
    provider = FakeProvider()
    port = Port(DynamicCatalogSnapshot(writes=(_log_write(),), flows=(_log_flow(),)))
    # Empty FakeLLM: proves the flow runs deterministically without calling any model.
    engine = _engine(FakeLLM([]), provider, port)
    out1 = await engine.process_turn(IDENTITY, ConversationState(), "registrar treino", "t-f1")
    assert "Qual treino ou esporte?" in out1.reply
    assert [f.flow_name for f in out1.state.flows] == ["registrar_treino"]

    out2 = await engine.process_turn(IDENTITY, out1.state, "corrida", "t-f2")
    assert "Qual dia?" in out2.reply

    out3 = await engine.process_turn(IDENTITY, out2.state, "hoje", "t-f3")
    assert len(out3.proposed) == 1
    assert out3.proposed[0].request.summary == "Registrar no spotter: corrida (hoje)"
    assert "Registrar no spotter: corrida (hoje)" in out3.reply


async def test_confirmation_stage_with_pipeline_renders_dynamic_executed_template() -> None:
    from conversation_agent.core.models.actions import PendingAction
    from conversation_agent.core.models.tooling import CapabilityRequest, CapabilityResult
    from conversation_agent.engine.dynamic_catalog import compile_dynamic_catalog
    from conversation_agent.engine.journal_steps import TurnJournalCursor

    compiled = compile_manifest(_manifest())
    provider = FakeProvider()
    base_pipeline = CapabilityPipeline(
        compiled, PolicyGate(compiled.agent.allowed_capabilities), ToolRunner({"rpc": provider})
    )
    dyn = compile_dynamic_catalog(
        DynamicCatalogSnapshot(writes=(_log_write(),)),
        static_capabilities=base_pipeline.static_capabilities,
        known_providers=base_pipeline.provider_names,
    )
    turn_pipeline = base_pipeline.with_dynamic(dyn.exposed, internal=dyn.internal)
    stage = ConfirmationStage(
        agent=compiled,
        pipeline=base_pipeline,
        uows=None,  # type: ignore[arg-type]
        executor=None,  # type: ignore[arg-type]
        fence=None,  # type: ignore[arg-type]
        faults=None,  # type: ignore[arg-type]
        host=None,  # type: ignore[arg-type]
    ).with_pipeline(turn_pipeline, None)

    req = CapabilityRequest(
        capability="spotter.log_activity",
        args={"sport": "corrida", "day": "hoje"},
        args_hash="h1",
        summary="Registrar no spotter: corrida (hoje)",
    )
    pending = PendingAction(
        action_id="a1",
        tenant_id=IDENTITY.tenant_id,
        conversation_id=IDENTITY.conversation_id,
        created_from_turn="t1",
        capability="spotter.log_activity",
        tool_name="spotter_log_activity",
        request=req,
        args_hash="h1",
        protected_fields=("sport", "day"),
        summary=req.summary or "",
    )
    inp = StageInput(
        identity=IDENTITY,
        turn_id="t2",
        user_text="sim",
        reference_time=NOW,
        pending=pending,
        inbound=(),
        history=[],
        system="",
    )
    reply, calls = await stage._compose(
        TurnJournalCursor(new_journal(), "t2"),
        inp,
        CapabilityResult(status="success", data={"result": "{}"}),
    )
    assert reply == "Pronto, corrida (hoje) registrado."
    assert calls == 0
