"""PostgresSecretStore: envelope encryption per tenant, bound to (tenant, reference)."""

import pytest

from conversation_agent.adapters.postgres.db import PostgresDatabase
from conversation_agent.adapters.postgres.secrets import KeyRing, KeyRingError, PostgresSecretStore
from conversation_agent.core.errors import SecretNotFoundError, SecretUnreadableError

K1, K2 = b"1" * 32, b"2" * 32
VALUE = "sk-live-0123456789"


def store(db: PostgresDatabase, *versions: int, current: int | None = None) -> PostgresSecretStore:
    keys = {1: K1, 2: K2}
    ring = KeyRing({v: keys[v] for v in versions or (1,)}, current or (versions or (1,))[-1])
    return PostgresSecretStore(db, ring)


async def test_a_secret_round_trips_and_is_not_stored_in_clear(db: PostgresDatabase) -> None:
    s = store(db)
    await s.put("acct-a", "llm_key", VALUE)
    assert (await s.get("acct-a", "llm_key")).reveal() == VALUE
    row = await db.pool.fetchrow("SELECT * FROM tenant_secrets")
    assert row is not None
    assert VALUE.encode() not in bytes(row["ciphertext"]) + bytes(row["wrapped_key"])
    assert await s.exists("acct-a", "llm_key") and await s.refs("acct-a") == ["llm_key"]


async def test_each_tenant_only_reads_its_own(db: PostgresDatabase) -> None:
    s = store(db)
    await s.put("acct-a", "llm_key", VALUE)
    with pytest.raises(SecretNotFoundError):
        await s.get("acct-b", "llm_key")
    with pytest.raises(SecretNotFoundError):
        await s.get("acct-a", "other")


async def test_a_row_moved_to_another_tenant_or_name_does_not_decrypt(db: PostgresDatabase) -> None:
    s = store(db)
    await s.put("acct-a", "llm_key", VALUE)
    await db.pool.execute(
        "INSERT INTO tenant_secrets (tenant_id, secret_ref, ciphertext, wrapped_key, kek_version) "
        "SELECT 'acct-b', secret_ref, ciphertext, wrapped_key, kek_version FROM tenant_secrets"
    )
    await db.pool.execute(
        "INSERT INTO tenant_secrets (tenant_id, secret_ref, ciphertext, wrapped_key, kek_version) "
        "SELECT tenant_id, 'jev_api_key', ciphertext, wrapped_key, kek_version "
        "FROM tenant_secrets WHERE tenant_id = 'acct-a'"
    )
    with pytest.raises(SecretUnreadableError) as moved:
        await s.get("acct-b", "llm_key")
    with pytest.raises(SecretUnreadableError):
        await s.get("acct-a", "jev_api_key")
    assert VALUE not in str(moved.value)
    assert (await s.get("acct-a", "llm_key")).reveal() == VALUE  # the original is untouched


async def test_a_tampered_row_is_unreadable_not_wrong(db: PostgresDatabase) -> None:
    s = store(db)
    await s.put("acct-a", "llm_key", VALUE)
    await db.pool.execute(
        "UPDATE tenant_secrets SET ciphertext = set_byte(ciphertext, 20, get_byte(ciphertext, 20) # 1)"
    )
    with pytest.raises(SecretUnreadableError):
        await s.get("acct-a", "llm_key")


async def test_rotation_reads_old_rows_then_rewraps_them(db: PostgresDatabase) -> None:
    await store(db, 1).put("acct-a", "llm_key", VALUE)
    rotated = store(db, 1, 2, current=2)
    assert (
        await rotated.get("acct-a", "llm_key")
    ).reveal() == VALUE  # version 1 is still in the ring
    await rotated.put("acct-b", "llm_key", "other")
    assert await rotated.versions_in_use() == {1: 1, 2: 1}
    assert await rotated.rewrap() == 1 and await rotated.rewrap() == 0
    assert await rotated.versions_in_use() == {2: 2}
    retired = store(db, 2)  # version 1 is gone from the ring: nothing needed it any more
    assert (await retired.get("acct-a", "llm_key")).reveal() == VALUE


async def test_a_version_missing_from_the_ring_is_unreadable_and_not_rewrapped(
    db: PostgresDatabase,
) -> None:
    await store(db, 1).put("acct-a", "llm_key", VALUE)
    only_new = store(db, 2)
    with pytest.raises(SecretUnreadableError):
        await only_new.get("acct-a", "llm_key")
    assert await only_new.rewrap() == 0


async def test_replace_delete_and_crypto_shredding(db: PostgresDatabase) -> None:
    s = store(db)
    await s.put("acct-a", "llm_key", "old")
    await s.put("acct-a", "llm_key", VALUE)  # replaced, not duplicated
    await s.put("acct-a", "jev_api_key", "jev")
    await s.put("acct-b", "llm_key", "b-key")
    assert (await s.get("acct-a", "llm_key")).reveal() == VALUE
    assert await s.delete("acct-a", "jev_api_key") and not await s.delete("acct-a", "jev_api_key")
    assert await s.delete_tenant("acct-a") == 1
    assert await s.refs("acct-a") == []
    assert (await s.get("acct-b", "llm_key")).reveal() == "b-key"  # another tenant untouched
    assert (
        await db.pool.fetchval("SELECT count(*) FROM tenant_secrets WHERE tenant_id = 'acct-a'")
        == 0
    )


def test_the_key_ring_validates_its_keys() -> None:
    good = KeyRing.generate()
    ring = KeyRing.from_env({"SECRETS_KEK_V1": good, "SECRETS_KEK_V2": KeyRing.generate()})
    assert ring.current == 2 and ring.key(1) is not None  # default: the highest version
    assert (
        KeyRing.from_env(
            {"SECRETS_KEK_V1": good, "SECRETS_KEK_V2": good, "SECRETS_KEK_CURRENT": "1"}
        ).current
        == 1
    )
    for env in ({}, {"SECRETS_KEK_V1": "not base64!"}, {"SECRETS_KEK_V1": "c2hvcnQ="}):
        with pytest.raises(KeyRingError) as bad:
            KeyRing.from_env(env)
        assert "c2hvcnQ" not in str(bad.value)
    with pytest.raises(KeyRingError):
        KeyRing({1: K1}, current=2)
