"""A model per tenant: the client (provider, model, key) is looked up by the tenant of the turn.

`TenantRoutedLLM` is an `LLMProvider` that reads the tenant the runtime binds around every model
call (`current()["tenant_id"]`) and sends the call to that tenant's client. `Runtime.build` takes
one `llm`; pass this one (wrapped by `MeteredLLMProvider`) when each tenant brings its own key.

Rules it keeps, because the coordinator only handles `LLMProviderError` (any other exception leaves
the turn open without ever counting an attempt or sending the fallback reply):

- every failure leaves as `LLMProviderError`: `LLMNotConfiguredError` when the tenant has no model
  or its key cannot be read, plain `LLMProviderError` for anything unexpected (only the exception
  type goes in the message, never a value that could carry a key);
- no tenant bound, or no configuration for it: the call is refused. It never falls back to another
  tenant's client or to a default one.

`SecretBackedLLMFactory` builds the clients from per-tenant settings and the tenant's secret.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from conversation_agent.app.llm_factory import LLMConfig, build_llm, close_llm
from conversation_agent.core.errors import (
    LLMNotConfiguredError,
    LLMProviderError,
    SecretNotFoundError,
)
from conversation_agent.core.models.llm import LLMRequest, LLMResponse
from conversation_agent.core.observability import current
from conversation_agent.ports.llm import LLMProvider
from conversation_agent.ports.secrets import SecretProvider

log = logging.getLogger(__name__)

# Builds the client of one tenant; None when the tenant has no model configured.
TenantLLMFactory = Callable[[str], Awaitable[LLMProvider | None]]


class TenantRoutedLLM:
    """Clients are built on first use and cached per tenant. `invalidate(tenant_id)` drops one after
    its key or model changed (the next call builds a new client); `aclose()` closes them all."""

    def __init__(self, factory: TenantLLMFactory) -> None:
        self._factory = factory
        self._clients: dict[str, LLMProvider] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def complete(self, request: LLMRequest) -> LLMResponse:
        tenant_id = current().get("tenant_id")
        if not tenant_id:
            raise LLMNotConfiguredError("no tenant is bound to this model call")
        client = await self._client(tenant_id)
        try:
            return await client.complete(request)
        except (LLMProviderError, asyncio.CancelledError):
            raise
        except Exception as exc:
            log.error("llm.tenant_call_failed", extra={"fields": {"error": type(exc).__name__}})
            raise LLMProviderError(f"model call failed ({type(exc).__name__})") from None

    async def _client(self, tenant_id: str) -> LLMProvider:
        cached = self._clients.get(tenant_id)
        if cached is not None:
            return cached
        lock = self._locks.setdefault(tenant_id, asyncio.Lock())
        async with lock:  # one build per tenant, however many turns arrive together
            cached = self._clients.get(tenant_id)
            if cached is not None:
                return cached
            try:
                client = await self._factory(tenant_id)
            except LLMProviderError:
                raise
            except Exception as exc:
                log.error(
                    "llm.tenant_client_failed", extra={"fields": {"error": type(exc).__name__}}
                )
                raise LLMNotConfiguredError(
                    f"could not build the model client ({type(exc).__name__})"
                ) from None
            if client is None:
                raise LLMNotConfiguredError("no model is configured for this tenant")
            self._clients[tenant_id] = client
            return client

    async def invalidate(self, tenant_id: str) -> None:
        """Forget the tenant's client and close it. A call already using it may finish or fail as a
        model call; the next one builds a new client from the current settings."""
        client = self._clients.pop(tenant_id, None)
        if client is not None:
            await close_llm(client)

    async def aclose(self) -> None:
        clients, self._clients = list(self._clients.values()), {}
        for client in clients:
            await close_llm(client)


@dataclass(frozen=True)
class TenantLLMSettings:
    """What a tenant chose. The key is not here: `secret_ref` names it in the `SecretProvider`."""

    provider: str
    model: str
    secret_ref: str
    base_url: str | None = None
    fallback: TenantLLMSettings | None = None


class SecretBackedLLMFactory:
    """`TenantLLMFactory` from `settings(tenant_id)` (None: not configured) and its secrets."""

    def __init__(
        self,
        settings: Callable[[str], Awaitable[TenantLLMSettings | None]],
        secrets: SecretProvider,
    ) -> None:
        self._settings = settings
        self._secrets = secrets

    async def __call__(self, tenant_id: str) -> LLMProvider | None:
        chosen = await self._settings(tenant_id)
        if chosen is None:
            return None
        primary = await self._config(tenant_id, chosen)
        fallback = await self._config(tenant_id, chosen.fallback) if chosen.fallback else None
        return build_llm(primary, fallback=fallback)

    async def _config(self, tenant_id: str, chosen: TenantLLMSettings) -> LLMConfig:
        try:
            key = await self._secrets.get(tenant_id, chosen.secret_ref)
        except SecretNotFoundError:
            raise LLMNotConfiguredError("the model key of this tenant is not available") from None
        return LLMConfig(chosen.provider, key.reveal(), chosen.model, chosen.base_url)
