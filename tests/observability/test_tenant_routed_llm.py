"""TenantRoutedLLM: one model client per tenant, chosen by the tenant the runtime binds."""

import asyncio

import pytest

from conversation_agent.adapters.llm.fake import FakeLLM, text_response
from conversation_agent.adapters.secrets.providers import InMemorySecretProvider
from conversation_agent.app.tenant_llm import (
    SecretBackedLLMFactory,
    TenantLLMSettings,
    TenantRoutedLLM,
)
from conversation_agent.core.errors import LLMNotConfiguredError, LLMProviderError
from conversation_agent.core.models.llm import LLMRequest
from conversation_agent.core.observability import bind


def request() -> LLMRequest:
    return LLMRequest(system="s", messages=(), request_id="req-1")


class Closing(FakeLLM):
    closed = False

    async def aclose(self) -> None:
        self.closed = True


def router(clients: dict[str, object], built: list[str] | None = None) -> TenantRoutedLLM:
    async def factory(tenant_id: str):
        if built is not None:
            built.append(tenant_id)
        return clients.get(tenant_id)

    return TenantRoutedLLM(factory)


async def test_each_tenant_gets_its_own_client_and_clients_are_cached() -> None:
    a = Closing([text_response("de A")] * 2)
    b = Closing([text_response("de B")])
    built: list[str] = []
    llm = router({"a": a, "b": b}, built)
    with bind(tenant_id="a"):
        assert (await llm.complete(request())).text == "de A"
        await llm.complete(request())
    with bind(tenant_id="b"):
        assert (await llm.complete(request())).text == "de B"
    assert built == ["a", "b"]  # one build per tenant


async def test_concurrent_first_calls_build_the_client_once() -> None:
    built: list[str] = []

    async def factory(tenant_id: str):
        built.append(tenant_id)
        await asyncio.sleep(0.01)
        return FakeLLM([text_response("ok")] * 5)

    llm = TenantRoutedLLM(factory)

    async def call() -> None:
        with bind(tenant_id="a"):
            await llm.complete(request())

    await asyncio.gather(*(call() for _ in range(5)))
    assert built == ["a"]


async def test_no_tenant_or_no_configuration_never_borrows_another_client() -> None:
    llm = router({"a": FakeLLM([text_response("de A")])})
    with pytest.raises(LLMNotConfiguredError):
        await llm.complete(request())  # no tenant bound
    with bind(tenant_id="b"), pytest.raises(LLMNotConfiguredError):
        await llm.complete(request())  # b has nothing; a's client is not used


async def test_every_failure_leaves_as_a_provider_error_without_values() -> None:
    class Broken:
        async def complete(self, request: LLMRequest):
            raise ValueError("sk-secret-value")

    async def explodes(tenant_id: str):
        raise KeyError("sk-secret-value")

    with bind(tenant_id="a"):
        with pytest.raises(LLMProviderError) as call:
            await router({"a": Broken()}).complete(request())
        with pytest.raises(LLMNotConfiguredError) as build:
            await TenantRoutedLLM(explodes).complete(request())
    assert "sk-secret-value" not in str(call.value) and "ValueError" in str(call.value)
    assert "sk-secret-value" not in str(build.value) and "KeyError" in str(build.value)


async def test_a_typed_error_passes_through_untouched() -> None:
    class Limited:
        async def complete(self, request: LLMRequest):
            raise LLMProviderError("429", retryable=True)

    with bind(tenant_id="a"), pytest.raises(LLMProviderError) as raised:
        await router({"a": Limited()}).complete(request())
    assert raised.value.retryable is True


async def test_invalidate_closes_the_client_and_the_next_call_rebuilds() -> None:
    first, second = Closing([text_response("antiga")]), Closing([text_response("nova")])
    clients = {"a": first}
    llm = router(clients)
    with bind(tenant_id="a"):
        assert (await llm.complete(request())).text == "antiga"
        clients["a"] = second  # the tenant changed its key
        await llm.invalidate("a")
        assert first.closed
        assert (await llm.complete(request())).text == "nova"
    await llm.aclose()
    assert second.closed


async def test_secret_backed_factory_builds_from_settings_and_the_tenants_own_secret() -> None:
    settings = {
        "a": TenantLLMSettings("groq", "m", "llm_key"),
        "c": TenantLLMSettings("groq", "m", "llm_key"),
    }

    async def lookup(tenant_id: str):
        return settings.get(tenant_id)

    factory = SecretBackedLLMFactory(lookup, InMemorySecretProvider({("a", "llm_key"): "key-a"}))
    assert await factory("a") is not None
    assert await factory("nobody") is None  # not configured
    with pytest.raises(LLMNotConfiguredError):
        await factory("c")  # configured, but its key is not there: never a's key
    bad = SecretBackedLLMFactory(
        lambda _: _async(TenantLLMSettings("openai_compat", "m", "llm_key")),
        InMemorySecretProvider({("a", "llm_key"): "key-a"}),
    )
    with bind(tenant_id="a"), pytest.raises(LLMNotConfiguredError):
        await TenantRoutedLLM(bad).complete(
            request()
        )  # openai_compat without a base_url: refused, typed


async def _async(value):
    return value
