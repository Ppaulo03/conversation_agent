"""PostgresSecretStore: per-tenant secrets encrypted at rest (envelope encryption, AES-256-GCM).

    value --AES-GCM(random data key)--> ciphertext        data key --AES-GCM(KEK vN)--> wrapped_key

The master keys (KEKs) live in a `KeyRing` the application builds from its own secret store (an
environment variable today, a KMS later); they never reach the database. Both layers authenticate
`(tenant_id, secret_ref)`, so a row moved to another tenant or name fails to decrypt instead of
leaking. A lost or removed KEK version makes its rows unreadable (`SecretUnreadableError`, which
callers treat as "no secret"); rotating is `KeyRing(current=N+1, ...)` plus `rewrap()` while the old
version stays in the ring. `delete_tenant` is crypto-shredding: the wrapped data keys go with
the rows.

It is a `SecretProvider` (`get`) and also writes (`put`, `delete`). Values are never logged and the
error messages carry no secret material.
"""

from __future__ import annotations

import base64
import os
from collections.abc import Mapping

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from conversation_agent.adapters.postgres.db import PostgresDatabase
from conversation_agent.core.errors import (
    ConversationAgentError,
    SecretNotFoundError,
    SecretUnreadableError,
)
from conversation_agent.core.models.connections import SecretValue

_NONCE = 12
_KEY_BYTES = 32
_AAD_TAG = b"conversation_agent/secret/v1"


class KeyRingError(ConversationAgentError):
    """The master keys are missing or malformed (the message never contains key material)."""


class KeyRing:
    """Versioned master keys: `current` encrypts, every version listed can still decrypt."""

    def __init__(self, keys: Mapping[int, bytes], current: int) -> None:
        if current not in keys:
            raise KeyRingError("the current key version is not in the key ring")
        if any(len(key) != _KEY_BYTES for key in keys.values()):
            raise KeyRingError(f"every master key must be {_KEY_BYTES} bytes")
        self._keys = dict(keys)
        self.current = current

    @classmethod
    def from_base64(cls, keys: Mapping[int, str], current: int) -> KeyRing:
        try:
            return cls({v: base64.b64decode(k, validate=True) for v, k in keys.items()}, current)
        except ValueError:
            raise KeyRingError("a master key is not valid base64") from None

    @classmethod
    def from_env(
        cls, environ: Mapping[str, str] | None = None, prefix: str = "SECRETS_KEK"
    ) -> KeyRing:
        """Keys from `<prefix>_V<n>` (base64, one per version); `<prefix>_CURRENT` picks the current
        version (default: the highest)."""
        env = environ if environ is not None else os.environ
        marker = f"{prefix}_V"
        keys = {
            int(name[len(marker) :]): value
            for name, value in env.items()
            if name.startswith(marker) and name[len(marker) :].isdigit() and value
        }
        if not keys:
            raise KeyRingError(f"set {prefix}_V<n> (base64, {_KEY_BYTES} bytes)")
        chosen = env.get(f"{prefix}_CURRENT")
        if chosen is not None and not chosen.isdigit():
            raise KeyRingError(f"{prefix}_CURRENT must be a version number")
        return cls.from_base64(keys, int(chosen) if chosen else max(keys))

    def key(self, version: int) -> bytes | None:
        return self._keys.get(version)

    @staticmethod
    def generate() -> str:
        """A new master key, base64, for the operator to store."""
        return base64.b64encode(os.urandom(_KEY_BYTES)).decode()


def _aad(tenant_id: str, secret_ref: str) -> bytes:
    # length-prefixed: ("a", "bc") and ("ab", "c") never collide
    parts = (_AAD_TAG, tenant_id.encode(), secret_ref.encode())
    return b"".join(len(p).to_bytes(4, "big") + p for p in parts)


def _seal(key: bytes, plaintext: bytes, aad: bytes) -> bytes:
    nonce = os.urandom(_NONCE)
    return nonce + AESGCM(key).encrypt(nonce, plaintext, aad)


def _open(key: bytes, sealed: bytes, aad: bytes) -> bytes:
    return AESGCM(key).decrypt(sealed[:_NONCE], sealed[_NONCE:], aad)


class PostgresSecretStore:
    def __init__(self, db: PostgresDatabase, keyring: KeyRing) -> None:
        self._db = db
        self._ring = keyring

    async def put(self, tenant_id: str, secret_ref: str, value: str) -> None:
        """Stores or replaces a secret under the current master key."""
        if not tenant_id or not secret_ref or not value:
            raise ValueError("tenant, reference and value are required")
        aad = _aad(tenant_id, secret_ref)
        data_key = os.urandom(_KEY_BYTES)
        master = self._ring.key(self._ring.current)
        assert master is not None  # guaranteed by KeyRing
        await self._db.pool.execute(
            "INSERT INTO tenant_secrets "
            "(tenant_id, secret_ref, ciphertext, wrapped_key, kek_version) "
            "VALUES ($1, $2, $3, $4, $5) ON CONFLICT (tenant_id, secret_ref) DO UPDATE SET "
            "ciphertext = EXCLUDED.ciphertext, wrapped_key = EXCLUDED.wrapped_key, "
            "kek_version = EXCLUDED.kek_version, updated_at = clock_timestamp()",
            tenant_id,
            secret_ref,
            _seal(data_key, value.encode(), aad),
            _seal(master, data_key, aad),
            self._ring.current,
        )

    async def get(self, tenant_id: str, secret_ref: str) -> SecretValue:
        row = await self._db.pool.fetchrow(
            "SELECT ciphertext, wrapped_key, kek_version FROM tenant_secrets "
            "WHERE tenant_id = $1 AND secret_ref = $2",
            tenant_id,
            secret_ref,
        )
        if row is None:
            raise SecretNotFoundError(f"secret {secret_ref!r} is not available for this tenant")
        master = self._ring.key(row["kek_version"])
        if master is None:
            raise SecretUnreadableError(f"secret {secret_ref!r} is not available for this tenant")
        aad = _aad(tenant_id, secret_ref)
        try:
            data_key = _open(master, bytes(row["wrapped_key"]), aad)
            return SecretValue(_open(data_key, bytes(row["ciphertext"]), aad).decode())
        except (InvalidTag, ValueError):
            raise SecretUnreadableError(
                f"secret {secret_ref!r} is not available for this tenant"
            ) from None

    async def exists(self, tenant_id: str, secret_ref: str) -> bool:
        return bool(
            await self._db.pool.fetchval(
                "SELECT 1 FROM tenant_secrets WHERE tenant_id = $1 AND secret_ref = $2",
                tenant_id,
                secret_ref,
            )
        )

    async def refs(self, tenant_id: str) -> list[str]:
        """The names a tenant has secrets under (never values)."""
        rows = await self._db.pool.fetch(
            "SELECT secret_ref FROM tenant_secrets WHERE tenant_id = $1 ORDER BY secret_ref",
            tenant_id,
        )
        return [r["secret_ref"] for r in rows]

    async def delete(self, tenant_id: str, secret_ref: str) -> bool:
        status = await self._db.pool.execute(
            "DELETE FROM tenant_secrets WHERE tenant_id = $1 AND secret_ref = $2",
            tenant_id,
            secret_ref,
        )
        return bool(status.endswith(" 1"))

    async def delete_tenant(self, tenant_id: str) -> int:
        """Crypto-shredding: the tenant's secrets and their wrapped data keys. Returns how many."""
        status = await self._db.pool.execute(
            "DELETE FROM tenant_secrets WHERE tenant_id = $1", tenant_id
        )
        return int(status.split()[-1])

    async def rewrap(self, *, batch: int = 100) -> int:
        """Moves up to `batch` rows from older master keys to the current one (the data keys and the
        values are not re-encrypted, only the wrapping). Returns how many; repeat until 0."""
        current = self._ring.key(self._ring.current)
        assert current is not None
        moved = 0
        async with self._db.pool.acquire() as conn, conn.transaction():
            rows = await conn.fetch(
                "SELECT tenant_id, secret_ref, wrapped_key, kek_version FROM tenant_secrets "
                "WHERE kek_version <> $1 ORDER BY tenant_id, secret_ref LIMIT $2 FOR UPDATE",
                self._ring.current,
                batch,
            )
            for row in rows:
                old = self._ring.key(row["kek_version"])
                if old is None:
                    continue  # unreadable (version not in the ring): left alone
                aad = _aad(row["tenant_id"], row["secret_ref"])
                try:
                    data_key = _open(old, bytes(row["wrapped_key"]), aad)
                except InvalidTag:
                    continue
                await conn.execute(
                    "UPDATE tenant_secrets SET wrapped_key = $3, kek_version = $4 "
                    "WHERE tenant_id = $1 AND secret_ref = $2",
                    row["tenant_id"],
                    row["secret_ref"],
                    _seal(current, data_key, aad),
                    self._ring.current,
                )
                moved += 1
        return moved

    async def versions_in_use(self) -> dict[int, int]:
        """How many secrets each master key version wraps (retire a version when it reaches 0)."""
        rows = await self._db.pool.fetch(
            "SELECT kek_version, count(*) AS n FROM tenant_secrets GROUP BY kek_version"
        )
        return {r["kek_version"]: r["n"] for r in rows}
