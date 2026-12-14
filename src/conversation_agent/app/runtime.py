"""The durable runtime, assembled once: PostgreSQL stores + the workers that drive them.

`Runtime.build(...)` is the composition root every deployment (and the `serve` command) uses: the
turn coordinator with the ledger executor and confirmation stage, the outbox worker, the timers
(proactive messages, reconciliation wake-ups) and the invocation reconciler. What varies per
deployment is passed in: the database, the compiled agent, the LLM, the tool providers and the
channel's sender. `tick()` does one round of work; `run()` repeats it until told to stop.

Coordination time (leases, claims, backoff) is the database's clock; the application clock only
carries conversational time (INV-032).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import timedelta
from typing import Any

from conversation_agent.adapters.clock import SystemClock
from conversation_agent.adapters.faults import NoFaults
from conversation_agent.adapters.postgres.contact_memory import PostgresContactMemory
from conversation_agent.adapters.postgres.coordination import CoordinationTime
from conversation_agent.adapters.postgres.db import PostgresDatabase
from conversation_agent.adapters.postgres.inbox import PostgresInboxStore
from conversation_agent.adapters.postgres.lease import PostgresLeaseStore
from conversation_agent.adapters.postgres.ledger import PostgresToolInvocationStore
from conversation_agent.adapters.postgres.open_work import PostgresOpenWork
from conversation_agent.adapters.postgres.outbox import PostgresOutboxStore
from conversation_agent.adapters.postgres.scheduler import PostgresScheduler
from conversation_agent.adapters.postgres.uow import PostgresTurnJournal, PostgresUnitOfWorkFactory
from conversation_agent.adapters.tool_selection.factory import tool_selector_for
from conversation_agent.adapters.tools.guard import GuardedTransport
from conversation_agent.core.compiler import CompiledAgent
from conversation_agent.core.models.delivery import DeliveryPolicy
from conversation_agent.core.models.runtime import FenceToken, InboundEvent
from conversation_agent.engine.capability_pipeline import CapabilityPipeline
from conversation_agent.engine.confirmation_stage import ConfirmationStage
from conversation_agent.engine.outbox_reconciler import OutboxReconciler
from conversation_agent.engine.outbox_worker import OutboxWorker
from conversation_agent.engine.policy_gate import PolicyGate
from conversation_agent.engine.proactive import PROACTIVE_EVENT, ProactiveEventHandler
from conversation_agent.engine.reconciliation import RECONCILE_EVENT, ReconciliationWorker
from conversation_agent.engine.scheduler_worker import SchedulerWorker
from conversation_agent.engine.side_effects import LedgerToolExecutor
from conversation_agent.engine.tool_runner import ToolRunner
from conversation_agent.engine.tool_selection import SelectionMonitor
from conversation_agent.engine.turn_coordinator import TurnCoordinator
from conversation_agent.engine.turn_engine import TurnEngine
from conversation_agent.ports.capability_availability import CapabilityAvailability
from conversation_agent.ports.channel_lookup import MessageLookup
from conversation_agent.ports.clock import Clock
from conversation_agent.ports.contact_memory import ContactMemory
from conversation_agent.ports.dynamic_catalog import DynamicToolCatalog
from conversation_agent.ports.journal import TurnJournal
from conversation_agent.ports.llm import LLMProvider
from conversation_agent.ports.llm_budget import LLMCallGate
from conversation_agent.ports.metrics import ToolMetrics
from conversation_agent.ports.sender import MessageSender
from conversation_agent.ports.tool_provider import ToolProvider
from conversation_agent.ports.transcriber import Transcriber

log = logging.getLogger("conversation_agent.runtime")

DEFAULT_LEASE_TTL = timedelta(seconds=30)


class Runtime:
    def __init__(
        self,
        *,
        coordinator: TurnCoordinator,
        outbox_worker: OutboxWorker,
        scheduler_worker: SchedulerWorker,
        reconciler: ReconciliationWorker,
        inbox: PostgresInboxStore,
        owner: str,
        outbox_reconciler: OutboxReconciler,
        scope: str | None = None,
        open_work: PostgresOpenWork | None = None,
    ) -> None:
        self.scope = scope
        self._open_work = open_work
        self.outbox_reconciler = outbox_reconciler
        self.coordinator = coordinator
        self.outbox_worker = outbox_worker
        self.scheduler_worker = scheduler_worker
        self.reconciler = reconciler
        self.inbox = inbox
        self.owner = owner

    @classmethod
    def build(
        cls,
        *,
        db: PostgresDatabase,
        compiled: CompiledAgent,
        llm: LLMProvider,
        providers: Mapping[str, ToolProvider],
        sender: MessageSender,
        clock: Clock | None = None,
        owner: str | None = None,
        scope: str | None = None,
        policy: PolicyGate | None = None,
        transcriber: Transcriber | None = None,
        delivery_policy: DeliveryPolicy,
        lookup: MessageLookup | None = None,
        outbox_poll_after: timedelta = timedelta(seconds=30),
        lease_ttl: timedelta = DEFAULT_LEASE_TTL,
        debounce: timedelta = timedelta(0),
        debounce_max_wait: timedelta = timedelta(seconds=10),
        restart_on_new_message: bool = False,
        llm_gate: LLMCallGate | None = None,
        tool_selection_guard: GuardedTransport | None = None,
        tool_metrics: ToolMetrics | None = None,
        contact_memory: ContactMemory | None = None,
        capability_availability: CapabilityAvailability | None = None,
        dynamic_catalog: DynamicToolCatalog | None = None,
        **coordinator_options: Any,
    ) -> Runtime:
        """Everything a deployment needs, wired the way the reliability tests prove correct.
        `scope` says which conversations this runtime handles (default: the agent's id): several
        runtimes can share one database, each claiming only the turns and the outbox messages of
        its own conversations. The `delivery_policy` is mandatory (ADR-023): it states how long the
        channel remembers an idempotency key and bounds every resend, and it must hold for every
        delivery this runtime handles (several channels with different guarantees: use a
        conservative policy or separate runtimes). `retry_horizon == 0` means: never send the same
        delivery again. Sends whose outcome the channel did not settle (queued, unknown) are
        settled by `lookup` (default: the sender, when it satisfies `MessageLookup`) or by status
        the channel pushes through `OutboxStore.apply_channel_status`; the channel must offer at
        least one of the two. `lease_ttl` is how long a conversation lease and every
        worker claim lasts without renewal: a worker that dies is recovered after that long (a turn
        renews its lease every `heartbeat_interval_seconds`, default a third of the TTL up to 10 s,
        and the TTL must be more than twice the heartbeat). `coordinator_options` go to the
        TurnCoordinator.
        `capability_availability` (ADR-033) narrows the agent's capabilities for each contact: a
        capability it names is hidden from the model, its persona sections are left out and the
        PolicyGate refuses it. Without it every contact gets the whole allowlist.
        Messages sent in pieces: by default a turn opens as soon as a message is seen and takes
        everything that is ready. `debounce` makes it wait until the contact has been quiet that
        long (at most `debounce_max_wait` after the first waiting message); `restart_on_new_message`
        makes a turn in progress stop at its next safe point when more arrives, and reopen with
        everything together.
        """
        scope = scope or compiled.agent_id
        heartbeat = float(
            coordinator_options.pop(
                "heartbeat_interval_seconds", min(10.0, lease_ttl.total_seconds() / 3)
            )
        )
        if heartbeat <= 0 or lease_ttl.total_seconds() <= 2 * heartbeat:
            raise ValueError(
                "lease_ttl must be more than twice heartbeat_interval_seconds, or a lease could "
                "expire in the middle of a turn that is still running"
            )
        if lookup is None and isinstance(sender, MessageLookup):
            lookup = sender
        agent = compiled.agent
        clock = clock or SystemClock(agent.timezone)
        owner = owner or f"worker-{uuid.uuid4().hex[:8]}"
        coordination = CoordinationTime(db)
        faults = NoFaults()
        inbox = PostgresInboxStore(db, clock, restart_on_new_message=restart_on_new_message)
        leases = PostgresLeaseStore(db, clock, coordination)
        uows = PostgresUnitOfWorkFactory(db, clock, coordination)
        ledger = PostgresToolInvocationStore(db, clock, coordination)
        outbox = PostgresOutboxStore(db, clock, coordination=coordination)
        scheduler = PostgresScheduler(db, clock, coordination)
        pipeline = CapabilityPipeline(
            compiled, policy or PolicyGate(agent.allowed_capabilities), ToolRunner(providers)
        )

        if agent.memory is not None and contact_memory is None:
            contact_memory = PostgresContactMemory(db)  # shared by every worker, like the rest
        selector = tool_selector_for(agent, guard=tool_selection_guard, metrics=tool_metrics)
        selection_monitor = None
        if agent.tool_selection is not None and agent.tool_selection.enabled:
            selection_monitor = SelectionMonitor(  # shared: an engine lives for one turn only
                agent.agent_id, agent.version, coordinator_options.get("metrics")
            )

        def journal_factory(fence: FenceToken) -> TurnJournal:
            return PostgresTurnJournal(uows, db, fence)

        def engine_factory(fence: FenceToken, journal: TurnJournal) -> TurnEngine:
            executor = LedgerToolExecutor(
                pipeline=pipeline,
                uows=uows,
                ledger=ledger,
                fence=fence,
                faults=faults,
                clock=clock,
                owner=owner,
            )
            engine = TurnEngine(
                compiled,
                llm,
                pipeline,
                journal,
                clock,
                tool_executor=executor,
                transcriber=transcriber,
                llm_gate=llm_gate,
                tenant_id=fence.tenant_id if llm_gate is not None else None,
                tool_selector=selector,
                selection_monitor=selection_monitor,
                contact_memory=contact_memory if agent.memory is not None else None,
                capability_availability=capability_availability,
                dynamic_catalog=dynamic_catalog,
            )
            engine.attach_confirmation(
                ConfirmationStage(
                    agent=compiled,
                    pipeline=pipeline,
                    uows=uows,
                    executor=executor,
                    fence=fence,
                    faults=faults,
                    host=engine,
                    skew_tolerance=timedelta(seconds=2),
                )
            )
            return engine

        async def wake(_: Any) -> None:  # a due timer lifts the backoff of the invocation
            return None

        return cls(
            coordinator=TurnCoordinator(
                owner=owner,
                leases=leases,
                uows=uows,
                inbox=inbox,
                journal_factory=journal_factory,
                engine_factory=engine_factory,
                clock=clock,
                coordination=coordination,
                faults=faults,
                lease_ttl=lease_ttl,
                heartbeat_interval_seconds=heartbeat,
                scope=scope,
                debounce=debounce,
                debounce_max_wait=debounce_max_wait,
                **coordinator_options,
            ),
            outbox_worker=OutboxWorker(
                outbox,
                sender,
                faults,
                owner=owner,
                claim_ttl=lease_ttl,
                policy=delivery_policy,
                coordination=coordination,
                scope=scope,
            ),
            scheduler_worker=SchedulerWorker(
                scheduler,
                {RECONCILE_EVENT: wake, PROACTIVE_EVENT: ProactiveEventHandler(inbox, clock)},
                owner=owner,
                claim_ttl=lease_ttl,
            ),
            reconciler=ReconciliationWorker(
                ledger=ledger,
                pipeline=pipeline,
                scheduler=scheduler,
                faults=faults,
                coordination=coordination,
                owner=owner,
            ),
            inbox=inbox,
            owner=owner,
            scope=scope,
            open_work=PostgresOpenWork(db),
            outbox_reconciler=OutboxReconciler(
                outbox,
                lookup,
                coordination,
                delivery_policy,
                owner=owner,
                claim_ttl=lease_ttl,
                poll_after=outbox_poll_after,
                scope=scope,
            ),
        )

    async def receive(self, event: InboundEvent) -> bool:
        """Persist an inbound event (the conversation is created on first contact, in this
        runtime's scope unless the event names one). The caller has already authenticated the
        delivery and derived the event's identity: this is not an authentication boundary.

        True: a new logical event was persisted. False: it already existed (a duplicate delivery,
        no new state): acknowledge it as a success. `ConversationIdentityConflictError`
        (`conversation_agent.core.errors`): a new event reuses a conversation identity with another
        channel, contact or scope; permanent, nothing was stored. Pydantic `ValidationError` is
        raised earlier, when the event is built. Any other persistence/infrastructure
        exception: durable acceptance was not confirmed, so do not acknowledge a transport that
        can redeliver; redeliver the SAME event with the SAME `event_id` (if the earlier attempt
        committed, the duplicate returns False; if not, it is persisted normally)."""
        if event.scope is None and self.scope is not None:
            event = event.model_copy(update={"scope": self.scope})
        return await self.inbox.insert_if_absent(event)

    async def has_open_work(self, tenant_id: str, conversation_id: str) -> bool:
        """True when the conversation has a flow in progress or a confirmation waiting for its
        yes/no: the next message from the contact is then an ANSWER only the runtime can read. A
        host that serves a turn with no model (ADR-034) uses it to tell an answer from a new
        request. Read-only; raises if the database does, so the host picks its own fallback."""
        if self._open_work is None:
            raise RuntimeError("this Runtime was not built with Runtime.build: no open-work lookup")
        return await self._open_work.exists(tenant_id, conversation_id)

    async def tick(self) -> int:
        """One round: turns, then deliveries, then timers and reconciliation. A stage that fails
        is logged and the others still run; the work it left is retried on the next round."""
        done = 0
        stages: list[Callable[[], Awaitable[object]]] = [
            self.coordinator.run_once,
            self.outbox_worker.run_once,
            self.scheduler_worker.run_once,
            self.reconciler.run_once,
        ]
        stages.append(self.outbox_reconciler.run_once)
        for stage in stages:
            try:
                result = await stage()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("runtime stage failed: %s", getattr(stage, "__qualname__", stage))
                continue
            done += result if isinstance(result, int) else len(result)  # type: ignore[arg-type]
        return done

    async def drain(
        self, *, quiet_rounds: int = 2, wait: timedelta = timedelta(seconds=30)
    ) -> None:
        """Run rounds until `quiet_rounds` in a row find nothing to do AND no event is left waiting
        (a debounce window may be holding one): what a script or a piped session needs before it
        exits. `wait` bounds how long it keeps waiting for such events."""
        quiet = 0
        deadline = time.monotonic() + wait.total_seconds()
        while True:
            if await self.tick() > 0:
                quiet = 0
                continue
            quiet += 1
            if quiet >= quiet_rounds and (
                await self.inbox.waiting(self.scope) == 0 or time.monotonic() > deadline
            ):
                return
            await asyncio.sleep(0.05)

    async def run(self, stop: asyncio.Event, *, poll_interval: float = 0.5) -> None:
        """Poll until `stop` is set; sleeps only when a round found nothing to do."""
        while not stop.is_set():
            if await self.tick() == 0:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=poll_interval)
