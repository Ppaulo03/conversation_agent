"""A tenant with no model (`LLMNotConfiguredError`): flows keep working by rules, everything else gets
one fixed reply instead of retries and the generic fallback."""

from __future__ import annotations

from typing import Any

from conftest import ApiHandle
from conversation_agent.core.errors import LLMNotConfiguredError
from conversation_agent.core.models.conversation import ConversationState, TurnOutcome
from conversation_agent.core.models.llm import LLMRequest, LLMResponse
from support.builders import IDENTITY, new_clock, new_journal
from vertical_slice.definitions import build_agent
from vertical_slice.wiring import build_engine

NO_MODEL = "Sem IA por aqui: só os atalhos."


class NoModel:
    def __init__(self) -> None:
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        raise LLMNotConfiguredError("no model is configured for this tenant")


class Chat:
    def __init__(self, api: ApiHandle, *, no_model_reply: str | None = NO_MODEL) -> None:
        self.llm = NoModel()
        self.state = ConversationState()
        self.n = 0
        agent = build_agent(flows=True).model_copy(update={"no_model_reply": no_model_reply})
        self.engine, _, _ = build_engine(
            self.llm,
            api_base_url=api.base_url,
            journal=new_journal(),
            clock=new_clock(),
            flows=True,
            agent=agent,
        )

    async def say(self, text: str) -> TurnOutcome:
        self.n += 1
        outcome = await self.engine.process_turn(IDENTITY, self.state, text, f"turn-{self.n}")
        self.state = outcome.state
        return outcome

    @property
    def flow(self) -> Any:
        return self.state.active_flow


async def test_a_flow_reaches_its_proposal_by_rules_with_no_model(api: ApiHandle) -> None:
    chat = Chat(api)
    out = await chat.say("Quero marcar um corte amanhã às 10h")
    assert len(out.proposed) == 1 and "Posso confirmar" in out.reply
    assert len(chat.llm.requests) == 0  # the rules understood it: the model was never asked


async def test_an_answer_the_rules_cannot_read_is_asked_again_not_failed(api: ApiHandle) -> None:
    chat = Chat(api)
    await chat.say("Quero agendar")
    out = await chat.say(
        "tanto faz, o que você achar"
    )  # the extractor would be asked: there is none
    assert chat.flow is not None and "Qual serviço" in out.reply
    assert len(chat.llm.requests) == 1  # one attempt (the extractor), answered by "no model"
    out = await chat.say("uma consulta")  # the flow goes on
    assert "Para qual dia" in out.reply


async def test_a_message_only_a_model_can_answer_gets_the_fixed_reply(api: ApiHandle) -> None:
    chat = Chat(api)
    out = await chat.say("me conta uma piada")
    assert out.reply == NO_MODEL and out.proposed == ()
    assert len(chat.llm.requests) == 1  # no retries


async def test_without_a_no_model_reply_the_fallback_reply_is_used(api: ApiHandle) -> None:
    chat = Chat(api, no_model_reply=None)
    out = await chat.say("me conta uma piada")
    assert out.reply == build_agent(flows=True).fallback_reply


def test_the_manifest_carries_no_model_reply_and_only_agents_that_set_it_change_digest() -> None:
    from conversation_agent.core.compiler import agent_digest, agent_document
    from conversation_agent.core.definitions.manifest import AgentManifest

    assert "no_model_reply" in AgentManifest.model_fields
    base = build_agent(flows=True)
    assert "no_model_reply" not in agent_document(base)
    assert agent_digest(base) != agent_digest(base.model_copy(update={"no_model_reply": NO_MODEL}))
