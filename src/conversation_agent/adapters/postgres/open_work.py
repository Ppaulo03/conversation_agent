"""Does a conversation have work open: a flow in progress or a confirmation waiting for its yes/no?

A host that serves a turn with no model (ADR-034) must tell a message that STARTS something
from one that ANSWERS the form or confirmation the contact was just shown; only the Runtime can
read an answer. This is the question, asked of the durable state, so a host never reads the tables
itself. Read-only; part of the stable API (`Runtime.has_open_work`).
"""

from __future__ import annotations

from conversation_agent.adapters.postgres.db import PostgresDatabase


class PostgresOpenWork:
    def __init__(self, db: PostgresDatabase) -> None:
        self._db = db

    async def exists(self, tenant_id: str, conversation_id: str) -> bool:
        return bool(
            await self._db.pool.fetchval(
                "SELECT EXISTS (SELECT 1 FROM conversation_states WHERE tenant_id = $1 "
                "AND conversation_id = $2 "
                "AND jsonb_array_length(COALESCE(state_json -> 'flows', '[]'::jsonb)) > 0) "
                "OR EXISTS (SELECT 1 FROM pending_actions WHERE tenant_id = $1 "
                "AND conversation_id = $2 AND status = 'PENDING_CONFIRMATION')",
                tenant_id,
                conversation_id,
            )
        )
