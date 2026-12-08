-- Per-tenant secrets (model keys, API keys), encrypted at rest with envelope encryption: each value has
-- its own data key (AES-256-GCM), wrapped by a versioned master key (KEK) that never reaches the database.
-- Both ciphertexts are bound to (tenant_id, secret_ref) as authenticated data, so a row copied to another
-- tenant or name does not decrypt. Deleting a tenant's rows destroys its wrapped data keys: crypto-shredding.
CREATE TABLE tenant_secrets (
    tenant_id   text        NOT NULL,
    secret_ref  text        NOT NULL,
    ciphertext  bytea       NOT NULL,  -- nonce || AES-GCM(data key, value)
    wrapped_key bytea       NOT NULL,  -- nonce || AES-GCM(KEK, data key)
    kek_version integer     NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, secret_ref)
);
CREATE INDEX tenant_secrets_by_kek ON tenant_secrets (kek_version);
