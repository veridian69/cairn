-- The PostgreSQL catalogue baseline: SQLite schema 13 in its final shape,
-- written by hand from the thirteen SQLite migrations, not a replay of them.
--
-- Types by rule: TEXT is text COLLATE "C", INTEGER is bigint, BLOB is
-- bytea, and the seven columns that hold caller text which may contain
-- U+0000 are bytea although TEXT in SQLite. AUTOINCREMENT is GENERATED
-- ALWAYS AS IDENTITY.
--
-- Foreign keys keep SQLite's timing. A key SQLite declares DEFERRABLE
-- INITIALLY DEFERRED stays so. An immediate key that takes part in a cycle
-- (here each references its own table) is DEFERRABLE INITIALLY IMMEDIATE,
-- so that only a historical load defers it. Every other key is NOT
-- DEFERRABLE.
--
-- Tables come in an order that lets every key be declared with its table:
-- a referenced unique index is created before the first key that needs it.
--
-- CHECK constraints (plan slice 3, Task A3) keep SQLite's names; the 57
-- unnamed ones are named ck_<table>_<column>, or ck_<table>_state_form and
-- ck_memory_disagreements_distinct_facts for the cross-column ones. Each is
-- translated as a whole expression and held to tests/catalogue/
-- test_pg_checks.py, which runs the same rows on both backends:
--
-- * GLOB becomes an anchored regex: ? is ., a class stays a class, and
--   x NOT GLOB '*[^K]*' is x !~ '^.*[^K].*$'. Text columns are COLLATE "C",
--   so classes and ranges are by code point, as in SQLite.
-- * length() of TEXT is char_length(); length() of a BLOB and
--   length(CAST(x AS BLOB)) are octet_length(), of the bytea or of the
--   UTF-8 text. On the seven caller-text columns that are bytea here,
--   SQLite measured the UTF-8 bytes of the text, which octet_length() of
--   the bytea measures too.
-- * substr(x, -1, 1), the last character in SQLite, is right(x, 1).
-- * typeof(x) = 'blob' is dropped: it holds for every value of a STRICT
--   BLOB column, and a bytea column admits nothing else either.
-- * LIKE is ILIKE: SQLite's LIKE folds ASCII case only, and so does ILIKE
--   under collation "C".
-- * json_valid() is cairn.json_valid(), below. x = json(x) is "no JSON
--   whitespace outside strings", which is what SQLite's minifying json()
--   removes from valid JSON.
-- * Where PostgreSQL does not promise the order of AND, a CASE guards an
--   argument that would raise instead of returning false.
-- * No BETWEEN: x BETWEEN a AND b is written x >= a AND x <= b. The parser
--   turns a BETWEEN into an AND of its own, which pg_get_constraintdef
--   prints in parentheses inside the surrounding AND; read back from that
--   text, as pg_restore reads a dump, the two ANDs merge into one, so the
--   definition digest of a restored database differed from the pin.
--
-- Triggers (Task A4) are at the end of the file, after the tables they
-- guard.

CREATE SCHEMA cairn;
CREATE SCHEMA cairn_index;

-- SQLite's json_valid(X) with its default flags: RFC 8259 text nested at
-- most 1000 deep (SQLite's JSON_MAX_DEPTH). IS JSON alone accepts 1001
-- and, far deeper, fails with 54001 instead of returning false, so the
-- depth is counted first and IS JSON runs only within it. Strings are
-- removed before counting, which is exact for valid JSON and harmless for
-- the rest, which IS JSON refuses anyway. Both json_valid functions fix
-- search_path to pg_catalog, pg_temp, so a temporary type named text or
-- bytea cannot stand in for the real one, and standard_conforming_strings
-- on, so their literals mean the same in every session.
CREATE FUNCTION cairn.json_valid(document text) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE
SET search_path = pg_catalog, pg_temp
SET standard_conforming_strings = on
AS $$
DECLARE
    bracket text;
    depth integer := 0;
BEGIN
    -- With at most 1000 opening brackets anywhere, no nesting is deeper.
    IF length(document) - length(translate(document, '[{', '')) > 1000 THEN
        FOREACH bracket IN ARRAY string_to_array(
            regexp_replace(
                regexp_replace(document, '"(?:[^"\\]|\\.)*"', '', 'g'),
                '[^][{}]', '', 'g'
            ),
            NULL
        ) LOOP
            IF bracket IN ('[', '{') THEN
                depth := depth + 1;
                IF depth > 1000 THEN
                    RETURN false;
                END IF;
            ELSE
                depth := depth - 1;
            END IF;
        END LOOP;
    END IF;
    RETURN document IS JSON;
END
$$;

-- SQLite's json_valid(CAST(X AS TEXT)) on a BLOB, with two recorded
-- differences. SQLite's JSON parser reads the text up to its first NUL
-- byte and ignores the rest; this refuses a raw NUL byte anywhere, because
-- the application reads the payload as a whole (the escape \u0000 inside a
-- JSON string is not a NUL byte and stays valid). And the payload must be
-- UTF-8: SQLite does not check the encoding inside a JSON string and
-- PostgreSQL refuses invalid UTF-8 there, by ruling of 26 November 2026.
CREATE FUNCTION cairn.json_valid(document bytea) RETURNS boolean
LANGUAGE plpgsql STABLE STRICT PARALLEL SAFE
SET search_path = pg_catalog, pg_temp
SET standard_conforming_strings = on
AS $$
DECLARE
    decoded text;
BEGIN
    IF position(decode('00', 'hex') IN document) > 0 THEN
        RETURN false;
    END IF;
    BEGIN
        decoded := convert_from(document, 'UTF8');
    EXCEPTION WHEN character_not_in_repertoire THEN
        RETURN false;
    END;
    RETURN cairn.json_valid(decoded);
END
$$;

-- StoreConnection.octets on PostgreSQL: one expression for a text and a
-- bytea column alike. The runner refuses a server whose encoding is not
-- UTF8, so the octets of a text value are its UTF-8 bytes.
CREATE FUNCTION cairn.octets(content text) RETURNS bytea
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
SET search_path = pg_catalog, pg_temp
RETURN convert_to(content, 'UTF8');

CREATE FUNCTION cairn.octets(content bytea) RETURNS bytea
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
SET search_path = pg_catalog, pg_temp
RETURN content;

-- 0001 ---------------------------------------------------------------------

CREATE TABLE cairn.catalogue_metadata (
    singleton bigint NOT NULL PRIMARY KEY,
    format text COLLATE "C" NOT NULL,
    instance_id text COLLATE "C" NOT NULL,
    created_at text COLLATE "C" NOT NULL,
    CONSTRAINT ck_catalogue_metadata_singleton CHECK (singleton = 1),
    CONSTRAINT ck_catalogue_metadata_format CHECK (format = 'cairn.catalogue/v1'),
    CONSTRAINT ck_catalogue_metadata_instance_id CHECK (
        char_length(instance_id) = 36
        AND instance_id ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
        AND instance_id !~ '^.*[^0-9a-f-].*$'
    ),
    CONSTRAINT ck_catalogue_metadata_created_at CHECK (
        char_length(created_at) = 27
        AND created_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
        AND created_at !~ '^.*[^0-9TZ:.-].*$'
    )
);

CREATE TABLE cairn.schema_migrations (
    version bigint NOT NULL PRIMARY KEY,
    name text COLLATE "C" NOT NULL,
    sql_sha256 bytea NOT NULL,
    applied_at text COLLATE "C" NOT NULL,
    CONSTRAINT ck_schema_migrations_version CHECK (version > 0),
    CONSTRAINT ck_schema_migrations_name CHECK (
        char_length(name) >= 1 AND char_length(name) <= 63
        AND substr(name, 1, 1) ~ '^[a-z]$'
        AND right(name, 1) ~ '^[a-z0-9]$'
        AND name !~ '^.*[^a-z0-9_].*$'
    ),
    CONSTRAINT ck_schema_migrations_digest CHECK (octet_length(sql_sha256) = 32),
    CONSTRAINT ck_schema_migrations_applied_at CHECK (
        char_length(applied_at) = 27
        AND applied_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
        AND applied_at !~ '^.*[^0-9TZ:.-].*$'
    )
);

CREATE UNIQUE INDEX uq_schema_migrations_name ON cairn.schema_migrations (name);

CREATE TABLE cairn.realms (
    realm_id text COLLATE "C" NOT NULL PRIMARY KEY,
    created_at text COLLATE "C" NOT NULL,
    CONSTRAINT ck_realms_realm_id CHECK (
        char_length(realm_id) >= 1 AND char_length(realm_id) <= 63
        AND substr(realm_id, 1, 1) ~ '^[a-z]$'
        AND right(realm_id, 1) ~ '^[a-z0-9]$'
        AND realm_id !~ '^.*[^a-z0-9-].*$'
    ),
    CONSTRAINT ck_realms_created_at CHECK (
        char_length(created_at) = 27
        AND created_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
        AND created_at !~ '^.*[^0-9TZ:.-].*$'
    )
);

CREATE TABLE cairn.audit_heads (
    chain_kind text COLLATE "C" NOT NULL,
    chain_identity text COLLATE "C" NOT NULL,
    last_sequence bigint NOT NULL,
    last_hash bytea NOT NULL,
    CONSTRAINT pk_audit_heads PRIMARY KEY (chain_kind, chain_identity),
    CONSTRAINT ck_audit_heads_chain_kind CHECK (chain_kind IN ('instance', 'realm')),
    CONSTRAINT ck_audit_heads_chain_identity CHECK (
        (
            chain_kind = 'instance'
            AND char_length(chain_identity) = 36
            AND chain_identity ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
            AND chain_identity !~ '^.*[^0-9a-f-].*$'
        ) OR (
            chain_kind = 'realm'
            AND char_length(chain_identity) >= 1 AND char_length(chain_identity) <= 63
            AND substr(chain_identity, 1, 1) ~ '^[a-z]$'
            AND right(chain_identity, 1) ~ '^[a-z0-9]$'
            AND chain_identity !~ '^.*[^a-z0-9-].*$'
        )
    ),
    CONSTRAINT ck_audit_heads_last_sequence CHECK (last_sequence >= 0),
    CONSTRAINT ck_audit_heads_last_hash CHECK (octet_length(last_hash) = 32)
);

CREATE TABLE cairn.audit_events (
    chain_kind text COLLATE "C" NOT NULL,
    chain_identity text COLLATE "C" NOT NULL,
    sequence bigint NOT NULL,
    event_id text COLLATE "C" NOT NULL,
    recorded_at text COLLATE "C" NOT NULL,
    previous_hash bytea NOT NULL,
    event_hash bytea NOT NULL,
    action_kind text COLLATE "C" NOT NULL,
    action_code text COLLATE "C" NOT NULL,
    outcome text COLLATE "C" NOT NULL,
    reason_code text COLLATE "C" NOT NULL,
    canonical_event bytea NOT NULL,
    CONSTRAINT pk_audit_events PRIMARY KEY (chain_kind, chain_identity, sequence),
    CONSTRAINT ck_audit_events_chain_kind CHECK (chain_kind IN ('instance', 'realm')),
    CONSTRAINT ck_audit_events_chain_identity CHECK (
        (
            chain_kind = 'instance'
            AND char_length(chain_identity) = 36
            AND chain_identity ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
            AND chain_identity !~ '^.*[^0-9a-f-].*$'
        ) OR (
            chain_kind = 'realm'
            AND char_length(chain_identity) >= 1 AND char_length(chain_identity) <= 63
            AND substr(chain_identity, 1, 1) ~ '^[a-z]$'
            AND right(chain_identity, 1) ~ '^[a-z0-9]$'
            AND chain_identity !~ '^.*[^a-z0-9-].*$'
        )
    ),
    CONSTRAINT ck_audit_events_sequence CHECK (sequence > 0),
    CONSTRAINT ck_audit_events_event_id CHECK (
        char_length(event_id) = 36
        AND event_id ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
        AND event_id !~ '^.*[^0-9a-f-].*$'
    ),
    CONSTRAINT ck_audit_events_recorded_at CHECK (
        char_length(recorded_at) = 27
        AND recorded_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
        AND recorded_at !~ '^.*[^0-9TZ:.-].*$'
    ),
    CONSTRAINT ck_audit_events_previous_hash CHECK (octet_length(previous_hash) = 32),
    CONSTRAINT ck_audit_events_event_hash CHECK (octet_length(event_hash) = 32),
    CONSTRAINT ck_audit_events_action_kind CHECK (
        action_kind IN ('data', 'administration', 'system')
    ),
    CONSTRAINT ck_audit_events_action_code CHECK (
        char_length(action_code) >= 1 AND char_length(action_code) <= 63
        AND substr(action_code, 1, 1) ~ '^[a-z]$'
        AND right(action_code, 1) ~ '^[a-z0-9]$'
        AND action_code !~ '^.*[^a-z0-9-].*$'
    ),
    CONSTRAINT ck_audit_events_outcome CHECK (outcome IN ('allow', 'deny', 'error')),
    CONSTRAINT ck_audit_events_reason_code CHECK (
        char_length(reason_code) >= 1 AND char_length(reason_code) <= 63
        AND substr(reason_code, 1, 1) ~ '^[a-z]$'
        AND right(reason_code, 1) ~ '^[a-z0-9]$'
        AND reason_code !~ '^.*[^a-z0-9_].*$'
    ),
    CONSTRAINT ck_audit_events_canonical_event CHECK (octet_length(canonical_event) > 0)
);

CREATE UNIQUE INDEX uq_audit_events_event_id ON cairn.audit_events (event_id);

CREATE INDEX ix_audit_events_recorded_at
ON cairn.audit_events (recorded_at, chain_kind, chain_identity, sequence);

CREATE TABLE cairn.audit_scope_index (
    chain_kind text COLLATE "C" NOT NULL,
    chain_identity text COLLATE "C" NOT NULL,
    sequence bigint NOT NULL,
    role text COLLATE "C" NOT NULL,
    ordinal bigint NOT NULL,
    segment_kind text COLLATE "C",
    segment_id text COLLATE "C",
    CONSTRAINT pk_audit_scope_index PRIMARY KEY (
        chain_kind, chain_identity, sequence, role, ordinal
    ),
    CONSTRAINT fk_audit_scope_index_event FOREIGN KEY (
        chain_kind, chain_identity, sequence
    ) REFERENCES cairn.audit_events (chain_kind, chain_identity, sequence),
    CONSTRAINT ck_audit_scope_index_role CHECK (
        role IN ('source', 'requested', 'target')
    ),
    CONSTRAINT ck_audit_scope_index_ordinal CHECK (ordinal >= -1 AND ordinal <= 15),
    CONSTRAINT ck_audit_scope_index_root_or_segment CHECK (
        (ordinal = -1 AND segment_kind IS NULL AND segment_id IS NULL) OR (
            ordinal >= 0 AND ordinal <= 15
            AND segment_kind IS NOT NULL
            AND segment_id IS NOT NULL
        )
    ),
    CONSTRAINT ck_audit_scope_index_segment_kind CHECK (
        segment_kind IS NULL OR (
            char_length(segment_kind) >= 1 AND char_length(segment_kind) <= 63
            AND substr(segment_kind, 1, 1) ~ '^[a-z]$'
            AND right(segment_kind, 1) ~ '^[a-z0-9]$'
            AND segment_kind !~ '^.*[^a-z0-9-].*$'
        )
    ),
    CONSTRAINT ck_audit_scope_index_segment_id CHECK (
        segment_id IS NULL OR (
            char_length(segment_id) >= 1 AND char_length(segment_id) <= 255
            AND substr(segment_id, 1, 1) ~ '^[A-Za-z0-9]$'
            AND segment_id !~ '^.*[^A-Za-z0-9._~:/@+%-].*$'
        )
    )
);

CREATE INDEX ix_audit_scope_index_lookup
ON cairn.audit_scope_index (
    role, ordinal, segment_kind, segment_id, chain_kind, chain_identity, sequence
);

-- 0002 ---------------------------------------------------------------------

CREATE TABLE cairn.principals (
    principal_id text COLLATE "C" NOT NULL PRIMARY KEY,
    kind text COLLATE "C" NOT NULL,
    label text COLLATE "C" NOT NULL,
    created_at text COLLATE "C" NOT NULL,
    CONSTRAINT ck_principals_principal_id CHECK (
        char_length(principal_id) = 36
        AND principal_id ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
        AND principal_id !~ '^.*[^0-9a-f-].*$'
    ),
    CONSTRAINT ck_principals_kind CHECK (kind IN ('human', 'workload')),
    CONSTRAINT ck_principals_label CHECK (
        char_length(label) >= 1 AND char_length(label) <= 63
        AND substr(label, 1, 1) ~ '^[a-z]$'
        AND right(label, 1) ~ '^[a-z0-9]$'
        AND label !~ '^.*[^a-z0-9-].*$'
    ),
    CONSTRAINT ck_principals_created_at CHECK (
        char_length(created_at) = 27
        AND created_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
        AND created_at !~ '^.*[^0-9TZ:.-].*$'
    )
);

CREATE UNIQUE INDEX uq_principals_label ON cairn.principals (label);

CREATE TABLE cairn.credentials (
    credential_id text COLLATE "C" NOT NULL PRIMARY KEY,
    principal_id text COLLATE "C" NOT NULL,
    verifier bytea NOT NULL,
    created_at text COLLATE "C" NOT NULL,
    expires_at text COLLATE "C",
    CONSTRAINT fk_credentials_principal FOREIGN KEY (principal_id)
        REFERENCES cairn.principals (principal_id),
    CONSTRAINT ck_credentials_credential_id CHECK (
        char_length(credential_id) = 36
        AND credential_id ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
        AND credential_id !~ '^.*[^0-9a-f-].*$'
    ),
    CONSTRAINT ck_credentials_verifier CHECK (octet_length(verifier) = 32),
    CONSTRAINT ck_credentials_created_at CHECK (
        char_length(created_at) = 27
        AND created_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
        AND created_at !~ '^.*[^0-9TZ:.-].*$'
    ),
    CONSTRAINT ck_credentials_expires_at CHECK (
        expires_at IS NULL OR (
            char_length(expires_at) = 27
            AND expires_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
            AND expires_at !~ '^.*[^0-9TZ:.-].*$'
        )
    )
);

CREATE TABLE cairn.grants (
    grant_id text COLLATE "C" NOT NULL PRIMARY KEY,
    principal_id text COLLATE "C" NOT NULL,
    realm_id text COLLATE "C" NOT NULL,
    scope_segments text COLLATE "C" NOT NULL,
    operations text COLLATE "C" NOT NULL,
    read_clearance text COLLATE "C" NOT NULL,
    write_classifications text COLLATE "C" NOT NULL,
    delegable_operations text COLLATE "C",
    issued_by text COLLATE "C",
    expires_at text COLLATE "C",
    created_at text COLLATE "C" NOT NULL,
    CONSTRAINT fk_grants_principal FOREIGN KEY (principal_id)
        REFERENCES cairn.principals (principal_id),
    CONSTRAINT fk_grants_realm FOREIGN KEY (realm_id)
        REFERENCES cairn.realms (realm_id),
    CONSTRAINT fk_grants_issued_by FOREIGN KEY (issued_by)
        REFERENCES cairn.principals (principal_id),
    CONSTRAINT ck_grants_grant_id CHECK (
        char_length(grant_id) = 36
        AND grant_id ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
        AND grant_id !~ '^.*[^0-9a-f-].*$'
    ),
    CONSTRAINT ck_grants_scope_segments CHECK (
        CASE
            WHEN NOT cairn.json_valid(scope_segments) THEN false
            WHEN scope_segments IS NOT JSON ARRAY THEN false
            ELSE json_array_length(scope_segments::json) <= 16
        END
    ),
    CONSTRAINT ck_grants_operations CHECK (
        CASE
            WHEN cairn.json_valid(operations) THEN operations IS JSON ARRAY
            ELSE false
        END
    ),
    CONSTRAINT ck_grants_read_clearance CHECK (
        read_clearance IN ('public', 'internal', 'restricted')
    ),
    CONSTRAINT ck_grants_write_classifications CHECK (
        CASE
            WHEN cairn.json_valid(write_classifications) THEN write_classifications IS JSON ARRAY
            ELSE false
        END
    ),
    CONSTRAINT ck_grants_delegable_operations_shape CHECK (
        delegable_operations IS NULL OR (
            CASE
                WHEN cairn.json_valid(delegable_operations) THEN delegable_operations IS JSON ARRAY
                ELSE false
            END
        )
    ),
    CONSTRAINT ck_grants_delegable_operations_presence CHECK (
        (delegable_operations IS NULL)
        = (operations NOT ILIKE '%"grant-manage"%')
    ),
    CONSTRAINT ck_grants_delegable_operations_no_grant_manage CHECK (
        delegable_operations IS NULL
        OR delegable_operations NOT ILIKE '%"grant-manage"%'
    ),
    CONSTRAINT ck_grants_expires_at CHECK (
        expires_at IS NULL OR (
            char_length(expires_at) = 27
            AND expires_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
            AND expires_at !~ '^.*[^0-9TZ:.-].*$'
        )
    ),
    CONSTRAINT ck_grants_created_at CHECK (
        char_length(created_at) = 27
        AND created_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
        AND created_at !~ '^.*[^0-9TZ:.-].*$'
    )
);

CREATE TABLE cairn.credential_revocations (
    credential_id text COLLATE "C" NOT NULL PRIMARY KEY,
    revoked_at text COLLATE "C" NOT NULL,
    revoked_by text COLLATE "C",
    reason_code text COLLATE "C" NOT NULL,
    CONSTRAINT fk_credential_revocations_credential FOREIGN KEY (credential_id)
        REFERENCES cairn.credentials (credential_id),
    CONSTRAINT fk_credential_revocations_revoked_by FOREIGN KEY (revoked_by)
        REFERENCES cairn.principals (principal_id),
    CONSTRAINT ck_credential_revocations_revoked_at CHECK (
        char_length(revoked_at) = 27
        AND revoked_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
        AND revoked_at !~ '^.*[^0-9TZ:.-].*$'
    ),
    CONSTRAINT ck_credential_revocations_reason_code CHECK (
        char_length(reason_code) >= 1 AND char_length(reason_code) <= 63
        AND substr(reason_code, 1, 1) ~ '^[a-z]$'
        AND right(reason_code, 1) ~ '^[a-z0-9]$'
        AND reason_code !~ '^.*[^a-z0-9_].*$'
    )
);

CREATE TABLE cairn.grant_revocations (
    grant_id text COLLATE "C" NOT NULL PRIMARY KEY,
    revoked_at text COLLATE "C" NOT NULL,
    revoked_by text COLLATE "C",
    reason_code text COLLATE "C" NOT NULL,
    CONSTRAINT fk_grant_revocations_grant FOREIGN KEY (grant_id)
        REFERENCES cairn.grants (grant_id),
    CONSTRAINT fk_grant_revocations_revoked_by FOREIGN KEY (revoked_by)
        REFERENCES cairn.principals (principal_id),
    CONSTRAINT ck_grant_revocations_revoked_at CHECK (
        char_length(revoked_at) = 27
        AND revoked_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
        AND revoked_at !~ '^.*[^0-9TZ:.-].*$'
    ),
    CONSTRAINT ck_grant_revocations_reason_code CHECK (
        char_length(reason_code) >= 1 AND char_length(reason_code) <= 63
        AND substr(reason_code, 1, 1) ~ '^[a-z]$'
        AND right(reason_code, 1) ~ '^[a-z0-9]$'
        AND reason_code !~ '^.*[^a-z0-9_].*$'
    )
);

-- 0003 ---------------------------------------------------------------------

CREATE TABLE cairn.assertions (
    assertion_id text COLLATE "C" NOT NULL PRIMARY KEY,
    realm_id text COLLATE "C" NOT NULL,
    scope_segments text COLLATE "C" NOT NULL,
    classification text COLLATE "C" NOT NULL,
    source_type text COLLATE "C" NOT NULL,
    principal_id text COLLATE "C" NOT NULL,
    observed_at text COLLATE "C",
    metadata text COLLATE "C",
    recorded_at text COLLATE "C" NOT NULL,
    CONSTRAINT fk_assertions_realm FOREIGN KEY (realm_id)
        REFERENCES cairn.realms (realm_id),
    CONSTRAINT fk_assertions_principal FOREIGN KEY (principal_id)
        REFERENCES cairn.principals (principal_id),
    CONSTRAINT ck_assertions_assertion_id CHECK (
        char_length(assertion_id) = 36
        AND assertion_id ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
        AND assertion_id !~ '^.*[^0-9a-f-].*$'
    ),
    CONSTRAINT ck_assertions_scope_segments CHECK (
        CASE
            WHEN NOT cairn.json_valid(scope_segments) THEN false
            WHEN scope_segments IS NOT JSON ARRAY THEN false
            ELSE json_array_length(scope_segments::json) <= 16
                AND regexp_replace(scope_segments, '"(?:[^"\\]|\\.)*"', '', 'g') !~ '[ \t\n\r]'
        END
    ),
    CONSTRAINT ck_assertions_classification CHECK (
        classification IN ('public', 'internal', 'restricted')
    ),
    CONSTRAINT ck_assertions_source_type CHECK (
        source_type IN ('agent-claim', 'verified-check', 'human')
    ),
    CONSTRAINT ck_assertions_observed_at CHECK (
        observed_at IS NULL OR (
            char_length(observed_at) = 27
            AND observed_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
            AND observed_at !~ '^.*[^0-9TZ:.-].*$'
        )
    ),
    CONSTRAINT ck_assertions_metadata CHECK (
        metadata IS NULL OR (
            cairn.json_valid(metadata)
            AND octet_length(metadata) <= 65536
        )
    ),
    CONSTRAINT ck_assertions_recorded_at CHECK (
        char_length(recorded_at) = 27
        AND recorded_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
        AND recorded_at !~ '^.*[^0-9TZ:.-].*$'
    )
);

-- Before facts, which references it; SQLite declares it after.
CREATE TABLE cairn.evidence_records (
    evidence_id text COLLATE "C" NOT NULL PRIMARY KEY,
    realm_id text COLLATE "C" NOT NULL,
    scope_segments text COLLATE "C" NOT NULL,
    classification text COLLATE "C" NOT NULL,
    payload_digest bytea NOT NULL,
    assertion_id text COLLATE "C",
    payload_length bigint,
    external_uri text COLLATE "C",
    recorded_at text COLLATE "C" NOT NULL,
    CONSTRAINT fk_evidence_records_realm FOREIGN KEY (realm_id)
        REFERENCES cairn.realms (realm_id),
    CONSTRAINT fk_evidence_records_assertion FOREIGN KEY (assertion_id)
        REFERENCES cairn.assertions (assertion_id),
    CONSTRAINT ck_evidence_records_evidence_id CHECK (
        char_length(evidence_id) = 36
        AND evidence_id ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
        AND evidence_id !~ '^.*[^0-9a-f-].*$'
    ),
    CONSTRAINT ck_evidence_records_scope_segments CHECK (
        CASE
            WHEN NOT cairn.json_valid(scope_segments) THEN false
            WHEN scope_segments IS NOT JSON ARRAY THEN false
            ELSE json_array_length(scope_segments::json) <= 16
                AND regexp_replace(scope_segments, '"(?:[^"\\]|\\.)*"', '', 'g') !~ '[ \t\n\r]'
        END
    ),
    CONSTRAINT ck_evidence_records_classification CHECK (
        classification IN ('public', 'internal', 'restricted')
    ),
    CONSTRAINT ck_evidence_records_payload_digest CHECK (
        octet_length(payload_digest) = 32
    ),
    CONSTRAINT ck_evidence_records_payload_length CHECK (
        payload_length IS NULL OR payload_length >= 1 AND payload_length <= 1048576
    ),
    CONSTRAINT ck_evidence_records_external_uri CHECK (
        external_uri IS NULL OR (
            octet_length(external_uri) >= 1 AND octet_length(external_uri) <= 2048
            AND external_uri !~ '^.*[^!-~].*$'
            AND strpos(external_uri, ':') > 1
            AND substr(external_uri, 1, 1) ~ '^[A-Za-z]$'
            AND left(external_uri, strpos(external_uri, ':') - 1) !~ '^.*[^A-Za-z0-9+.-].*$'
        )
    ),
    CONSTRAINT ck_evidence_records_custody_form CHECK (
        (
            assertion_id IS NOT NULL
            AND payload_length IS NOT NULL
            AND external_uri IS NULL
        ) OR (
            assertion_id IS NULL
            AND payload_length IS NULL
            AND external_uri IS NOT NULL
        )
    ),
    CONSTRAINT ck_evidence_records_recorded_at CHECK (
        char_length(recorded_at) = 27
        AND recorded_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
        AND recorded_at !~ '^.*[^0-9TZ:.-].*$'
    )
);

CREATE INDEX ix_evidence_records_assertion ON cairn.evidence_records (assertion_id);

CREATE TABLE cairn.facts (
    fact_id text COLLATE "C" NOT NULL PRIMARY KEY,
    realm_id text COLLATE "C" NOT NULL,
    scope_segments text COLLATE "C" NOT NULL,
    body bytea NOT NULL,
    trust text COLLATE "C" NOT NULL,
    classification text COLLATE "C" NOT NULL,
    assertion_id text COLLATE "C",
    derived_from text COLLATE "C",
    promoted_by text COLLATE "C",
    evidence_id text COLLATE "C",
    valid_from text COLLATE "C",
    valid_to text COLLATE "C",
    recorded_at text COLLATE "C" NOT NULL,
    CONSTRAINT fk_facts_realm FOREIGN KEY (realm_id)
        REFERENCES cairn.realms (realm_id),
    CONSTRAINT fk_facts_assertion FOREIGN KEY (assertion_id)
        REFERENCES cairn.assertions (assertion_id),
    -- A key from facts to facts: a cycle.
    CONSTRAINT fk_facts_derived_from FOREIGN KEY (derived_from)
        REFERENCES cairn.facts (fact_id) DEFERRABLE INITIALLY IMMEDIATE,
    CONSTRAINT fk_facts_promoted_by FOREIGN KEY (promoted_by)
        REFERENCES cairn.principals (principal_id),
    CONSTRAINT fk_facts_evidence FOREIGN KEY (evidence_id)
        REFERENCES cairn.evidence_records (evidence_id),
    CONSTRAINT ck_facts_fact_id CHECK (
        char_length(fact_id) = 36
        AND fact_id ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
        AND fact_id !~ '^.*[^0-9a-f-].*$'
    ),
    CONSTRAINT ck_facts_scope_segments CHECK (
        CASE
            WHEN NOT cairn.json_valid(scope_segments) THEN false
            WHEN scope_segments IS NOT JSON ARRAY THEN false
            ELSE json_array_length(scope_segments::json) <= 16
                AND regexp_replace(scope_segments, '"(?:[^"\\]|\\.)*"', '', 'g') !~ '[ \t\n\r]'
        END
    ),
    CONSTRAINT ck_facts_body CHECK (octet_length(body) >= 1 AND octet_length(body) <= 65536),
    CONSTRAINT ck_facts_trust CHECK (
        trust IN ('candidate', 'validated', 'failed-approach')
    ),
    CONSTRAINT ck_facts_classification CHECK (
        classification IN ('public', 'internal', 'restricted')
    ),
    CONSTRAINT ck_facts_provenance_form CHECK (
        (
            assertion_id IS NOT NULL
            AND derived_from IS NULL
            AND promoted_by IS NULL
            AND evidence_id IS NULL
        ) OR (
            assertion_id IS NULL
            AND derived_from IS NOT NULL
            AND promoted_by IS NOT NULL
            AND evidence_id IS NOT NULL
        )
    ),
    CONSTRAINT ck_facts_valid_from CHECK (
        valid_from IS NULL OR (
            char_length(valid_from) = 27
            AND valid_from ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
            AND valid_from !~ '^.*[^0-9TZ:.-].*$'
        )
    ),
    CONSTRAINT ck_facts_valid_to CHECK (
        valid_to IS NULL OR (
            char_length(valid_to) = 27
            AND valid_to ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
            AND valid_to !~ '^.*[^0-9TZ:.-].*$'
        )
    ),
    CONSTRAINT ck_facts_validity_order CHECK (
        valid_from IS NULL OR valid_to IS NULL OR valid_from < valid_to
    ),
    CONSTRAINT ck_facts_recorded_at CHECK (
        char_length(recorded_at) = 27
        AND recorded_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
        AND recorded_at !~ '^.*[^0-9TZ:.-].*$'
    )
);

CREATE INDEX ix_facts_assertion ON cairn.facts (assertion_id);

CREATE INDEX ix_facts_derived_from ON cairn.facts (derived_from);

CREATE TABLE cairn.fact_invalidations (
    fact_id text COLLATE "C" NOT NULL PRIMARY KEY,
    invalidated_at text COLLATE "C" NOT NULL,
    principal_id text COLLATE "C" NOT NULL,
    superseded_by text COLLATE "C",
    reason bytea NOT NULL,
    CONSTRAINT fk_fact_invalidations_fact FOREIGN KEY (fact_id)
        REFERENCES cairn.facts (fact_id),
    CONSTRAINT fk_fact_invalidations_principal FOREIGN KEY (principal_id)
        REFERENCES cairn.principals (principal_id),
    CONSTRAINT fk_fact_invalidations_superseded_by FOREIGN KEY (superseded_by)
        REFERENCES cairn.facts (fact_id),
    CONSTRAINT ck_fact_invalidations_invalidated_at CHECK (
        char_length(invalidated_at) = 27
        AND invalidated_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
        AND invalidated_at !~ '^.*[^0-9TZ:.-].*$'
    ),
    CONSTRAINT ck_fact_invalidations_reason CHECK (
        octet_length(reason) >= 1 AND octet_length(reason) <= 4096
    )
);

CREATE TABLE cairn.evidence_outbox (
    work_id text COLLATE "C" NOT NULL PRIMARY KEY,
    kind text COLLATE "C" NOT NULL,
    evidence_id text COLLATE "C" NOT NULL,
    mutation_id text COLLATE "C" NOT NULL,
    payload bytea NOT NULL,
    created_at text COLLATE "C" NOT NULL,
    attempts bigint NOT NULL,
    last_attempt_at text COLLATE "C",
    last_failure_code text COLLATE "C",
    CONSTRAINT fk_evidence_outbox_evidence FOREIGN KEY (evidence_id)
        REFERENCES cairn.evidence_records (evidence_id),
    CONSTRAINT ck_evidence_outbox_work_id CHECK (
        char_length(work_id) = 36
        AND work_id ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
        AND work_id !~ '^.*[^0-9a-f-].*$'
    ),
    CONSTRAINT ck_evidence_outbox_kind CHECK (kind IN ('store-payload')),
    CONSTRAINT ck_evidence_outbox_mutation_id CHECK (
        char_length(mutation_id) = 36
        AND mutation_id ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
        AND mutation_id !~ '^.*[^0-9a-f-].*$'
    ),
    CONSTRAINT ck_evidence_outbox_payload CHECK (
        octet_length(payload) >= 1 AND octet_length(payload) <= 1048576
    ),
    CONSTRAINT ck_evidence_outbox_created_at CHECK (
        char_length(created_at) = 27
        AND created_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
        AND created_at !~ '^.*[^0-9TZ:.-].*$'
    ),
    CONSTRAINT ck_evidence_outbox_attempts CHECK (attempts >= 0),
    CONSTRAINT ck_evidence_outbox_last_attempt_at CHECK (
        last_attempt_at IS NULL OR (
            char_length(last_attempt_at) = 27
            AND last_attempt_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
            AND last_attempt_at !~ '^.*[^0-9TZ:.-].*$'
        )
    ),
    CONSTRAINT ck_evidence_outbox_last_failure_code CHECK (
        last_failure_code IS NULL OR (
            char_length(last_failure_code) >= 1 AND char_length(last_failure_code) <= 63
            AND substr(last_failure_code, 1, 1) ~ '^[a-z]$'
            AND right(last_failure_code, 1) ~ '^[a-z0-9]$'
            AND last_failure_code !~ '^.*[^a-z0-9_].*$'
        )
    )
);

CREATE INDEX ix_evidence_outbox_created ON cairn.evidence_outbox (created_at);

-- 0004 and 0005 ------------------------------------------------------------

CREATE TABLE cairn.projection_outbox (
    sequence bigint GENERATED ALWAYS AS IDENTITY NOT NULL PRIMARY KEY,
    work_id text COLLATE "C" NOT NULL UNIQUE,
    kind text COLLATE "C" NOT NULL,
    fact_id text COLLATE "C" NOT NULL,
    mutation_id text COLLATE "C",
    created_at text COLLATE "C" NOT NULL,
    attempts bigint NOT NULL,
    last_attempt_at text COLLATE "C",
    last_failure_code text COLLATE "C",
    CONSTRAINT fk_projection_outbox_fact FOREIGN KEY (fact_id)
        REFERENCES cairn.facts (fact_id),
    CONSTRAINT ck_projection_outbox_work_id CHECK (
        char_length(work_id) = 36
        AND work_id ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
        AND work_id !~ '^.*[^0-9a-f-].*$'
    ),
    CONSTRAINT ck_projection_outbox_kind CHECK (
        kind IN ('fact-ingested', 'fact-promoted', 'fact-invalidated', 'fact-rebuild')
    ),
    CONSTRAINT ck_projection_outbox_mutation_id CHECK (
        (kind = 'fact-rebuild' AND mutation_id IS NULL) OR (
            kind <> 'fact-rebuild'
            AND mutation_id IS NOT NULL
            AND char_length(mutation_id) = 36
            AND mutation_id ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
            AND mutation_id !~ '^.*[^0-9a-f-].*$'
        )
    ),
    CONSTRAINT ck_projection_outbox_created_at CHECK (
        char_length(created_at) = 27
        AND created_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
        AND created_at !~ '^.*[^0-9TZ:.-].*$'
    ),
    CONSTRAINT ck_projection_outbox_attempts CHECK (attempts >= 0),
    CONSTRAINT ck_projection_outbox_last_attempt_at CHECK (
        last_attempt_at IS NULL OR (
            char_length(last_attempt_at) = 27
            AND last_attempt_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
            AND last_attempt_at !~ '^.*[^0-9TZ:.-].*$'
        )
    ),
    CONSTRAINT ck_projection_outbox_last_failure_code CHECK (
        last_failure_code IS NULL OR (
            char_length(last_failure_code) >= 1 AND char_length(last_failure_code) <= 63
            AND substr(last_failure_code, 1, 1) ~ '^[a-z]$'
            AND right(last_failure_code, 1) ~ '^[a-z0-9]$'
            AND last_failure_code !~ '^.*[^a-z0-9_].*$'
        )
    )
);

CREATE INDEX ix_projection_outbox_created ON cairn.projection_outbox (created_at);

-- 0006 ---------------------------------------------------------------------

CREATE TABLE cairn.idempotency_records (
    principal_id text COLLATE "C" NOT NULL,
    operation text COLLATE "C" NOT NULL,
    idempotency_key text COLLATE "C" NOT NULL,
    command_digest bytea NOT NULL,
    result_schema text COLLATE "C" NOT NULL,
    result_bytes bytea NOT NULL,
    result_digest bytea NOT NULL,
    mutation_id text COLLATE "C" NOT NULL,
    original_event_id text COLLATE "C" NOT NULL,
    created_at text COLLATE "C" NOT NULL,
    CONSTRAINT pk_idempotency_records PRIMARY KEY (
        principal_id, operation, idempotency_key
    ),
    CONSTRAINT fk_idempotency_records_event FOREIGN KEY (original_event_id)
        REFERENCES cairn.audit_events (event_id),
    CONSTRAINT ck_idempotency_records_principal_id CHECK (
        char_length(principal_id) = 36
        AND principal_id ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
        AND principal_id !~ '^.*[^0-9a-f-].*$'
    ),
    CONSTRAINT ck_idempotency_records_operation CHECK (
        char_length(operation) >= 1 AND char_length(operation) <= 63
        AND substr(operation, 1, 1) ~ '^[a-z]$'
        AND right(operation, 1) ~ '^[a-z0-9]$'
        AND operation !~ '^.*[^a-z0-9-].*$'
    ),
    CONSTRAINT ck_idempotency_records_key CHECK (
        char_length(idempotency_key) = 36
        AND idempotency_key ~ '^.{8}-.{4}-.{4}-[89ab].{3}-.{12}$'
        AND idempotency_key !~ '^.*[^0-9a-f-].*$'
    ),
    CONSTRAINT ck_idempotency_records_command_digest CHECK (
        octet_length(command_digest) = 32
    ),
    CONSTRAINT ck_idempotency_records_result_schema CHECK (
        char_length(result_schema) >= 1 AND char_length(result_schema) <= 127
        AND substr(result_schema, 1, 1) ~ '^[a-z]$'
        AND result_schema !~ '^.*[^a-z0-9._/-].*$'
    ),
    CONSTRAINT ck_idempotency_records_result_bytes CHECK (
        octet_length(result_bytes) > 0
    ),
    CONSTRAINT ck_idempotency_records_result_digest CHECK (
        octet_length(result_digest) = 32
    ),
    CONSTRAINT ck_idempotency_records_mutation_id CHECK (
        char_length(mutation_id) = 36
        AND mutation_id ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
        AND mutation_id !~ '^.*[^0-9a-f-].*$'
    ),
    CONSTRAINT ck_idempotency_records_original_event_id CHECK (
        char_length(original_event_id) = 36
        AND original_event_id ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
        AND original_event_id !~ '^.*[^0-9a-f-].*$'
    ),
    CONSTRAINT ck_idempotency_records_created_at CHECK (
        char_length(created_at) = 27
        AND created_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
        AND created_at !~ '^.*[^0-9TZ:.-].*$'
    )
);

CREATE UNIQUE INDEX uq_idempotency_records_mutation_id
ON cairn.idempotency_records (mutation_id);

-- 0007 ---------------------------------------------------------------------

CREATE TABLE cairn.projection_extraction_cache (
    cache_key text COLLATE "C" NOT NULL,
    fact_id text COLLATE "C" NOT NULL,
    payload text COLLATE "C" NOT NULL,
    created_at text COLLATE "C" NOT NULL,
    PRIMARY KEY (cache_key, fact_id)
);

CREATE TABLE cairn.projection_embedding_cache (
    cache_key text COLLATE "C" NOT NULL PRIMARY KEY,
    payload text COLLATE "C" NOT NULL,
    created_at text COLLATE "C" NOT NULL
);

-- 0008 ---------------------------------------------------------------------

CREATE TABLE cairn.memory_disagreements (
    relationship_id text COLLATE "C" PRIMARY KEY NOT NULL,
    realm_id text COLLATE "C" NOT NULL REFERENCES cairn.realms (realm_id),
    scope_segments text COLLATE "C" NOT NULL,
    left_fact_id text COLLATE "C" NOT NULL REFERENCES cairn.facts (fact_id),
    right_fact_id text COLLATE "C" NOT NULL REFERENCES cairn.facts (fact_id),
    classification text COLLATE "C" NOT NULL,
    principal_id text COLLATE "C" NOT NULL
        REFERENCES cairn.principals (principal_id),
    reason bytea NOT NULL,
    recorded_at text COLLATE "C" NOT NULL,
    mutation_id text COLLATE "C" NOT NULL,
    CONSTRAINT ck_memory_disagreements_scope_segments CHECK (
        CASE
            WHEN cairn.json_valid(scope_segments) THEN scope_segments IS JSON ARRAY
            ELSE false
        END
    ),
    CONSTRAINT ck_memory_disagreements_classification CHECK (
        classification IN ('public', 'internal', 'restricted')
    ),
    CONSTRAINT ck_memory_disagreements_reason CHECK (
        octet_length(reason) >= 1 AND octet_length(reason) <= 4096
    ),
    CONSTRAINT ck_memory_disagreements_recorded_at CHECK (char_length(recorded_at) = 27),
    CONSTRAINT ck_memory_disagreements_distinct_facts CHECK (
        left_fact_id <> right_fact_id
    ),
    CONSTRAINT ck_memory_disagreements_relationship_id CHECK (
        char_length(relationship_id) = 36
        AND relationship_id ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
        AND relationship_id !~ '^.*[^0-9a-f-].*$'
    )
);

CREATE INDEX memory_disagreements_left ON cairn.memory_disagreements (left_fact_id);

CREATE INDEX memory_disagreements_right
ON cairn.memory_disagreements (right_fact_id);

CREATE TABLE cairn.memory_resolutions (
    relationship_id text COLLATE "C" PRIMARY KEY NOT NULL,
    disagreement_id text COLLATE "C" NOT NULL
        REFERENCES cairn.memory_disagreements (relationship_id),
    evidence_id text COLLATE "C" NOT NULL
        REFERENCES cairn.evidence_records (evidence_id),
    selected_fact_id text COLLATE "C" REFERENCES cairn.facts (fact_id),
    classification text COLLATE "C" NOT NULL,
    principal_id text COLLATE "C" NOT NULL
        REFERENCES cairn.principals (principal_id),
    reason bytea NOT NULL,
    recorded_at text COLLATE "C" NOT NULL,
    mutation_id text COLLATE "C" NOT NULL,
    CONSTRAINT ck_memory_resolutions_classification CHECK (
        classification IN ('public', 'internal', 'restricted')
    ),
    CONSTRAINT ck_memory_resolutions_reason CHECK (
        octet_length(reason) >= 1 AND octet_length(reason) <= 4096
    ),
    CONSTRAINT ck_memory_resolutions_recorded_at CHECK (char_length(recorded_at) = 27),
    CONSTRAINT ck_memory_resolutions_relationship_id CHECK (
        char_length(relationship_id) = 36
        AND relationship_id ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
        AND relationship_id !~ '^.*[^0-9a-f-].*$'
    )
);

CREATE INDEX memory_resolutions_disagreement
ON cairn.memory_resolutions (disagreement_id);

-- 0009 ---------------------------------------------------------------------

CREATE TABLE cairn.memory_session_operations (
    mutation_id text COLLATE "C" PRIMARY KEY NOT NULL
        REFERENCES cairn.idempotency_records (mutation_id)
        DEFERRABLE INITIALLY DEFERRED,
    principal_id text COLLATE "C" NOT NULL
        REFERENCES cairn.principals (principal_id),
    operation text COLLATE "C" NOT NULL,
    idempotency_key text COLLATE "C" NOT NULL,
    command_digest bytea NOT NULL,
    recorded_at text COLLATE "C" NOT NULL,
    FOREIGN KEY (principal_id, operation, idempotency_key)
        REFERENCES cairn.idempotency_records (
            principal_id, operation, idempotency_key
        )
        DEFERRABLE INITIALLY DEFERRED,
    CONSTRAINT ck_memory_session_operations_mutation_id CHECK (
        char_length(mutation_id) = 36
    ),
    CONSTRAINT ck_memory_session_operations_operation CHECK (
        operation IN ('session-open', 'session-begin', 'session-prepare', 'session-abandon', 'session-issue-visit', 'session-acknowledge-visit')
    ),
    CONSTRAINT ck_memory_session_operations_idempotency_key CHECK (
        char_length(idempotency_key) = 36
    ),
    CONSTRAINT ck_memory_session_operations_command_digest CHECK (
        octet_length(command_digest) = 32
    ),
    CONSTRAINT ck_memory_session_operations_recorded_at CHECK (
        char_length(recorded_at) = 27
    )
);

CREATE TABLE cairn.memory_sessions (
    session_id text COLLATE "C" PRIMARY KEY NOT NULL,
    instance_id text COLLATE "C" NOT NULL,
    principal_id text COLLATE "C" NOT NULL
        REFERENCES cairn.principals (principal_id),
    realm_id text COLLATE "C" NOT NULL REFERENCES cairn.realms (realm_id),
    scope_segments text COLLATE "C" NOT NULL,
    classification text COLLATE "C" NOT NULL,
    mutation_id text COLLATE "C" NOT NULL UNIQUE
        REFERENCES cairn.memory_session_operations (mutation_id),
    CONSTRAINT ck_memory_sessions_session_id CHECK (char_length(session_id) = 36),
    CONSTRAINT ck_memory_sessions_instance_id CHECK (char_length(instance_id) = 36),
    CONSTRAINT ck_memory_sessions_scope_segments CHECK (
        CASE
            WHEN cairn.json_valid(scope_segments) THEN scope_segments IS JSON ARRAY
            ELSE false
        END
    ),
    CONSTRAINT ck_memory_sessions_classification CHECK (
        classification IN ('public', 'internal', 'restricted')
    )
);

CREATE TABLE cairn.memory_session_turns (
    session_id text COLLATE "C" NOT NULL
        REFERENCES cairn.memory_sessions (session_id),
    turn_id text COLLATE "C" NOT NULL,
    attempt_id text COLLATE "C" NOT NULL,
    replaces_turn_id text COLLATE "C",
    mutation_id text COLLATE "C" NOT NULL UNIQUE
        REFERENCES cairn.memory_session_operations (mutation_id),
    PRIMARY KEY (session_id, turn_id),
    UNIQUE (session_id, attempt_id),
    UNIQUE (session_id, replaces_turn_id),
    -- A key from turns to turns: a cycle.
    FOREIGN KEY (session_id, replaces_turn_id)
        REFERENCES cairn.memory_session_turns (session_id, turn_id)
        DEFERRABLE INITIALLY IMMEDIATE,
    CONSTRAINT ck_memory_session_turns_turn_id CHECK (char_length(turn_id) = 36),
    CONSTRAINT ck_memory_session_turns_attempt_id CHECK (char_length(attempt_id) = 36),
    CONSTRAINT ck_memory_session_turns_replaces_turn_id CHECK (
        replaces_turn_id IS NULL OR replaces_turn_id <> turn_id
    )
);

CREATE TABLE cairn.memory_session_preparations (
    session_id text COLLATE "C" NOT NULL,
    turn_id text COLLATE "C" NOT NULL,
    payload bytea NOT NULL,
    payload_digest bytea NOT NULL,
    mutation_id text COLLATE "C" NOT NULL UNIQUE
        REFERENCES cairn.memory_session_operations (mutation_id),
    PRIMARY KEY (session_id, turn_id),
    FOREIGN KEY (session_id, turn_id)
        REFERENCES cairn.memory_session_turns (session_id, turn_id),
    CONSTRAINT ck_memory_session_preparations_payload CHECK (
        octet_length(payload) >= 1 AND octet_length(payload) <= 73728
        AND cairn.json_valid(payload)
    ),
    CONSTRAINT ck_memory_session_preparations_payload_digest CHECK (
        octet_length(payload_digest) = 32
    )
);

CREATE TABLE cairn.memory_session_abandonments (
    session_id text COLLATE "C" NOT NULL,
    turn_id text COLLATE "C" NOT NULL,
    reason bytea NOT NULL,
    mutation_id text COLLATE "C" NOT NULL UNIQUE
        REFERENCES cairn.memory_session_operations (mutation_id),
    PRIMARY KEY (session_id, turn_id),
    FOREIGN KEY (session_id, turn_id)
        REFERENCES cairn.memory_session_turns (session_id, turn_id),
    CONSTRAINT ck_memory_session_abandonments_reason CHECK (
        octet_length(reason) >= 1 AND octet_length(reason) <= 4096
    )
);

CREATE TABLE cairn.memory_session_visits (
    session_id text COLLATE "C" NOT NULL
        REFERENCES cairn.memory_sessions (session_id),
    visit_id text COLLATE "C" NOT NULL,
    watermark bigint NOT NULL,
    issued_at text COLLATE "C" NOT NULL,
    mutation_id text COLLATE "C" NOT NULL UNIQUE
        REFERENCES cairn.memory_session_operations (mutation_id),
    PRIMARY KEY (session_id, visit_id),
    UNIQUE (session_id, watermark),
    CONSTRAINT ck_memory_session_visits_visit_id CHECK (char_length(visit_id) = 36),
    CONSTRAINT ck_memory_session_visits_watermark CHECK (watermark > 0),
    CONSTRAINT ck_memory_session_visits_issued_at CHECK (char_length(issued_at) = 27)
);

CREATE TABLE cairn.memory_session_acknowledgements (
    session_id text COLLATE "C" NOT NULL,
    visit_id text COLLATE "C" NOT NULL,
    mutation_id text COLLATE "C" PRIMARY KEY NOT NULL
        REFERENCES cairn.memory_session_operations (mutation_id),
    FOREIGN KEY (session_id, visit_id)
        REFERENCES cairn.memory_session_visits (session_id, visit_id)
);

CREATE INDEX memory_session_acknowledgements_session
ON cairn.memory_session_acknowledgements (session_id);

-- 0010 ---------------------------------------------------------------------

CREATE UNIQUE INDEX memory_session_preparation_binding
ON cairn.memory_session_preparations (
    session_id, turn_id, mutation_id, payload_digest
);

CREATE TABLE cairn.memory_session_terminals (
    session_id text COLLATE "C" NOT NULL,
    turn_id text COLLATE "C" NOT NULL,
    preparation_mutation_id text COLLATE "C" NOT NULL UNIQUE
        REFERENCES cairn.memory_session_preparations (mutation_id),
    preparation_digest bytea NOT NULL,
    state text COLLATE "C" NOT NULL,
    mutation_id text COLLATE "C" NOT NULL UNIQUE
        REFERENCES cairn.idempotency_records (mutation_id)
        DEFERRABLE INITIALLY DEFERRED,
    principal_id text COLLATE "C" NOT NULL
        REFERENCES cairn.principals (principal_id),
    operation text COLLATE "C" NOT NULL,
    idempotency_key text COLLATE "C" NOT NULL,
    command_digest bytea NOT NULL,
    recorded_at text COLLATE "C" NOT NULL,
    result bytea NOT NULL,
    custody_mutation_id text COLLATE "C" UNIQUE
        REFERENCES cairn.idempotency_records (mutation_id),
    custody_event_id text COLLATE "C" UNIQUE
        REFERENCES cairn.audit_events (event_id),
    custody_assertion_id text COLLATE "C" UNIQUE
        REFERENCES cairn.assertions (assertion_id),
    PRIMARY KEY (session_id, turn_id),
    FOREIGN KEY (session_id, turn_id)
        REFERENCES cairn.memory_session_preparations (session_id, turn_id),
    FOREIGN KEY (session_id, turn_id, preparation_mutation_id, preparation_digest)
        REFERENCES cairn.memory_session_preparations (
            session_id, turn_id, mutation_id, payload_digest
        ),
    FOREIGN KEY (principal_id, operation, idempotency_key)
        REFERENCES cairn.idempotency_records (
            principal_id, operation, idempotency_key
        )
        DEFERRABLE INITIALLY DEFERRED,
    CONSTRAINT ck_memory_session_terminals_preparation_digest CHECK (
        octet_length(preparation_digest) = 32
    ),
    CONSTRAINT ck_memory_session_terminals_state CHECK (
        state IN ('committed', 'skipped')
    ),
    CONSTRAINT ck_memory_session_terminals_operation CHECK (
        operation = 'session-commit'
    ),
    CONSTRAINT ck_memory_session_terminals_idempotency_key CHECK (
        char_length(idempotency_key) = 36
    ),
    CONSTRAINT ck_memory_session_terminals_command_digest CHECK (
        octet_length(command_digest) = 32
    ),
    CONSTRAINT ck_memory_session_terminals_recorded_at CHECK (
        char_length(recorded_at) = 27
    ),
    CONSTRAINT ck_memory_session_terminals_result CHECK (cairn.json_valid(result)),
    CONSTRAINT ck_memory_session_terminals_state_form CHECK (
        (
            state = 'skipped'
            AND custody_mutation_id IS NULL
            AND custody_event_id IS NULL
            AND custody_assertion_id IS NULL
        ) OR (
            state = 'committed'
            AND custody_mutation_id IS NOT NULL
            AND custody_event_id IS NOT NULL
            AND custody_assertion_id IS NOT NULL
        )
    )
);

-- 0011 ---------------------------------------------------------------------

CREATE TABLE cairn.memory_session_commit_claims (
    principal_id text COLLATE "C" NOT NULL
        REFERENCES cairn.principals (principal_id),
    operation text COLLATE "C" NOT NULL,
    idempotency_key text COLLATE "C" NOT NULL,
    command_digest bytea NOT NULL,
    session_id text COLLATE "C" NOT NULL,
    turn_id text COLLATE "C" NOT NULL,
    preparation_mutation_id text COLLATE "C" NOT NULL,
    preparation_digest bytea NOT NULL,
    mutation_id text COLLATE "C" NOT NULL UNIQUE
        REFERENCES cairn.idempotency_records (mutation_id)
        DEFERRABLE INITIALLY DEFERRED,
    PRIMARY KEY (principal_id, idempotency_key),
    FOREIGN KEY (principal_id, operation, idempotency_key)
        REFERENCES cairn.idempotency_records (
            principal_id, operation, idempotency_key
        )
        DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY (session_id, turn_id, preparation_mutation_id, preparation_digest)
        REFERENCES cairn.memory_session_preparations (
            session_id, turn_id, mutation_id, payload_digest
        ),
    CONSTRAINT ck_memory_session_commit_claims_operation CHECK (
        operation = 'session-commit-claim'
    ),
    CONSTRAINT ck_memory_session_commit_claims_idempotency_key CHECK (
        char_length(idempotency_key) = 36
    ),
    CONSTRAINT ck_memory_session_commit_claims_command_digest CHECK (
        octet_length(command_digest) = 32
    ),
    CONSTRAINT ck_memory_session_commit_claims_preparation_digest CHECK (
        octet_length(preparation_digest) = 32
    )
);

-- 0012 ---------------------------------------------------------------------

CREATE TABLE cairn.memory_proposals (
    proposal_id text COLLATE "C" PRIMARY KEY NOT NULL,
    source_fact_id text COLLATE "C" NOT NULL REFERENCES cairn.facts (fact_id),
    realm_id text COLLATE "C" NOT NULL REFERENCES cairn.realms (realm_id),
    scope_segments text COLLATE "C" NOT NULL,
    target_segments text COLLATE "C" NOT NULL,
    classification text COLLATE "C" NOT NULL,
    reason bytea NOT NULL,
    principal_id text COLLATE "C" NOT NULL
        REFERENCES cairn.principals (principal_id),
    operation text COLLATE "C" NOT NULL,
    idempotency_key text COLLATE "C" NOT NULL,
    command_digest bytea NOT NULL,
    mutation_id text COLLATE "C" NOT NULL UNIQUE
        REFERENCES cairn.idempotency_records (mutation_id)
        DEFERRABLE INITIALLY DEFERRED,
    recorded_at text COLLATE "C" NOT NULL,
    FOREIGN KEY (principal_id, operation, idempotency_key)
        REFERENCES cairn.idempotency_records (
            principal_id, operation, idempotency_key
        )
        DEFERRABLE INITIALLY DEFERRED,
    CONSTRAINT ck_memory_proposals_proposal_id CHECK (char_length(proposal_id) = 36),
    CONSTRAINT ck_memory_proposals_scope_segments CHECK (
        CASE
            WHEN cairn.json_valid(scope_segments) THEN scope_segments IS JSON ARRAY
            ELSE false
        END
    ),
    CONSTRAINT ck_memory_proposals_target_segments CHECK (
        CASE
            WHEN cairn.json_valid(target_segments) THEN target_segments IS JSON ARRAY
            ELSE false
        END
    ),
    CONSTRAINT ck_memory_proposals_classification CHECK (
        classification IN ('public', 'internal', 'restricted')
    ),
    CONSTRAINT ck_memory_proposals_reason CHECK (
        octet_length(reason) >= 1 AND octet_length(reason) <= 4096
    ),
    CONSTRAINT ck_memory_proposals_operation CHECK (operation = 'memory-propose'),
    CONSTRAINT ck_memory_proposals_idempotency_key CHECK (
        char_length(idempotency_key) = 36
    ),
    CONSTRAINT ck_memory_proposals_command_digest CHECK (
        octet_length(command_digest) = 32
    ),
    CONSTRAINT ck_memory_proposals_recorded_at CHECK (char_length(recorded_at) = 27)
);

-- SQLite's memory_proposals_source keys on scope_segments itself. No CHECK
-- bounds that column, and a valid scope of 16 segments of 255 characters,
-- about 4 KiB of poorly compressible JSON, exceeds a B-tree entry (about
-- 2.7 KiB): 54000. So PostgreSQL keys on hashtextextended(scope_segments, 0),
-- an immutable bigint digest computed without OpenSSL, so it also works on a
-- server whose OpenSSL runs in FIPS mode, where md5() can raise. The index is
-- not unique and digests collide: any query using the digest must still
-- compare scope_segments itself. A query that compares scope_segments alone
-- still uses the realm_id prefix and filters the scope on the heap; one that
-- also states hashtextextended(scope_segments, 0) = hashtextextended($n, 0)
-- can use all four columns as SQLite's does, then compares the scope itself.
CREATE INDEX memory_proposals_source
ON cairn.memory_proposals (
    realm_id, hashtextextended(scope_segments, 0), classification, proposal_id
);

CREATE TABLE cairn.memory_proposal_decisions (
    proposal_id text COLLATE "C" PRIMARY KEY NOT NULL
        REFERENCES cairn.memory_proposals (proposal_id),
    state text COLLATE "C" NOT NULL,
    principal_id text COLLATE "C" NOT NULL
        REFERENCES cairn.principals (principal_id),
    operation text COLLATE "C" NOT NULL,
    idempotency_key text COLLATE "C" NOT NULL,
    command_digest bytea NOT NULL,
    mutation_id text COLLATE "C" NOT NULL UNIQUE
        REFERENCES cairn.idempotency_records (mutation_id)
        DEFERRABLE INITIALLY DEFERRED,
    recorded_at text COLLATE "C" NOT NULL,
    reason bytea,
    evidence_id text COLLATE "C" REFERENCES cairn.evidence_records (evidence_id),
    promoted_fact_id text COLLATE "C" UNIQUE REFERENCES cairn.facts (fact_id),
    target_classification text COLLATE "C",
    FOREIGN KEY (principal_id, operation, idempotency_key)
        REFERENCES cairn.idempotency_records (
            principal_id, operation, idempotency_key
        )
        DEFERRABLE INITIALLY DEFERRED,
    CONSTRAINT ck_memory_proposal_decisions_state CHECK (
        state IN ('accepted', 'rejected')
    ),
    CONSTRAINT ck_memory_proposal_decisions_operation CHECK (
        operation IN ('memory-proposal-accept', 'memory-proposal-reject')
    ),
    CONSTRAINT ck_memory_proposal_decisions_idempotency_key CHECK (
        char_length(idempotency_key) = 36
    ),
    CONSTRAINT ck_memory_proposal_decisions_command_digest CHECK (
        octet_length(command_digest) = 32
    ),
    CONSTRAINT ck_memory_proposal_decisions_recorded_at CHECK (
        char_length(recorded_at) = 27
    ),
    CONSTRAINT ck_memory_proposal_decisions_reason CHECK (
        reason IS NULL OR octet_length(reason) >= 1 AND octet_length(reason) <= 4096
    ),
    CONSTRAINT ck_memory_proposal_decisions_target_classification CHECK (
        target_classification IS NULL OR target_classification IN ('public', 'internal', 'restricted')
    ),
    CONSTRAINT ck_memory_proposal_decisions_state_form CHECK (
        (
            state = 'accepted'
            AND operation = 'memory-proposal-accept'
            AND reason IS NULL
            AND evidence_id IS NOT NULL
            AND promoted_fact_id IS NOT NULL
            AND target_classification IS NOT NULL
        ) OR (
            state = 'rejected'
            AND operation = 'memory-proposal-reject'
            AND reason IS NOT NULL
            AND evidence_id IS NULL
            AND promoted_fact_id IS NULL
            AND target_classification IS NULL
        )
    )
);

-- 0013 ---------------------------------------------------------------------

CREATE INDEX ix_projection_outbox_fact_kind ON cairn.projection_outbox (fact_id, kind);

CREATE INDEX ix_facts_recorded_fact ON cairn.facts (recorded_at, fact_id);

CREATE INDEX ix_fact_invalidations_superseded_fact ON cairn.fact_invalidations (superseded_by, fact_id);

-- PostgreSQL only ------------------------------------------------------------

-- SQLite's application_id, and nothing else: the instance identifier and
-- the creation time stay in catalogue_metadata (ruled 26 November 2026).
CREATE TABLE cairn.store_marker (
    singleton bigint NOT NULL,
    marker bigint NOT NULL,
    CONSTRAINT pk_store_marker PRIMARY KEY (singleton),
    CONSTRAINT ck_store_marker_singleton CHECK (singleton = 1),
    CONSTRAINT ck_store_marker_marker CHECK (marker = 0x43414952)
);

INSERT INTO cairn.store_marker (singleton, marker) VALUES (1, 0x43414952);

-- The write gate: every write transaction locks this row. It holds the
-- owner's run identifier and epoch, which pg_lease publishes into it.
-- Before the first publication no run owns the store: epoch 0 and no run
-- identifier.
CREATE TABLE cairn.instance_gate (
    singleton bigint NOT NULL,
    epoch bigint NOT NULL,
    run_id text COLLATE "C",
    CONSTRAINT pk_instance_gate PRIMARY KEY (singleton),
    CONSTRAINT ck_instance_gate_singleton CHECK (singleton = 1),
    CONSTRAINT ck_instance_gate_epoch CHECK (epoch >= 0)
);

INSERT INTO cairn.instance_gate (singleton, epoch, run_id) VALUES (1, 0, NULL);

-- The target's activation receipt. Provisioning writes it with the first
-- catalogue_metadata row; restore writes it after verifying the load.
CREATE TABLE cairn.store_activation (
    singleton bigint NOT NULL,
    run_id text COLLATE "C" NOT NULL,
    archive_sha256 bytea,
    created_at text COLLATE "C" NOT NULL,
    CONSTRAINT pk_store_activation PRIMARY KEY (singleton),
    CONSTRAINT ck_store_activation_singleton CHECK (singleton = 1),
    CONSTRAINT ck_store_activation_run_id CHECK (
        char_length(run_id) = 36
        AND run_id ~ '^.{8}-.{4}-4.{3}-[89ab].{3}-.{12}$'
        AND run_id !~ '^.*[^0-9a-f-].*$'
    ),
    CONSTRAINT ck_store_activation_archive CHECK (octet_length(archive_sha256) = 32),
    CONSTRAINT ck_store_activation_created_at CHECK (
        char_length(created_at) = 27
        AND created_at ~ '^.{4}-.{2}-.{2}T.{2}:.{2}:.{2}\..{6}Z$'
        AND created_at !~ '^.*[^0-9TZ:.-].*$'
    )
);

-- The Attic's exact payloads: one row per delivered evidence payload, never
-- changed once written. The foreign key makes a payload without its record
-- impossible, and the identifier's shape is the key's. No CHECK repeats
-- it: a CHECK's refusal prints the failing row, payload included, in its
-- DETAIL (issue #395, accepted as it stands by the owner's ruling of 29
-- November 2026). The two CHECKs kept bound the payload and the digest, and
-- the adapter checks both before it inserts. The application role
-- inserts without naming id, so it needs no privilege on the identity
-- sequence.
CREATE TABLE cairn.attic_payloads (
    id bigint GENERATED ALWAYS AS IDENTITY NOT NULL PRIMARY KEY,
    evidence_id text COLLATE "C" NOT NULL UNIQUE,
    payload bytea NOT NULL,
    digest bytea NOT NULL,
    CONSTRAINT fk_attic_payloads_evidence FOREIGN KEY (evidence_id)
        REFERENCES cairn.evidence_records (evidence_id),
    CONSTRAINT ck_attic_payloads_payload CHECK (
        octet_length(payload) >= 1 AND octet_length(payload) <= 1048576
    ),
    CONSTRAINT ck_attic_payloads_digest CHECK (octet_length(digest) = 32)
);

-- A fact's descriptors (recall v2, slice S2): the search keys its writer
-- supplied with it on the memory surface's remember, as one canonical JSON
-- object (subject, questions, identifiers), written in the fact's own
-- transaction and never changed. The writer is the fact's assertion
-- principal, so there is no principal column. No identity column and no
-- CHECK: a CHECK's refusal prints the failing row, descriptor included, in
-- its DETAIL (issue #395), so the authority bounds the value (2 to 2048
-- bytes, the contract's shape) before it inserts and the verifier checks
-- every row. Search keys, not claims: they never alter the body.
CREATE TABLE cairn.fact_descriptors (
    fact_id text COLLATE "C" NOT NULL PRIMARY KEY,
    descriptor bytea NOT NULL,
    recorded_at text COLLATE "C" NOT NULL,
    CONSTRAINT fk_fact_descriptors_fact FOREIGN KEY (fact_id)
        REFERENCES cairn.facts (fact_id)
);

-- Derived descriptors (recall v2, slice S6, which writes them): search keys
-- an authorised operator pass derived for an existing fact, one row per
-- fact and recipe, with the principal that ran the pass. Kept in schema
-- cairn, not cairn_index, so that a backup carries them and a restore does
-- not spend another model pass. Insert-only, no CHECK, as above.
CREATE TABLE cairn.fact_derived_descriptors (
    fact_id text COLLATE "C" NOT NULL,
    recipe text COLLATE "C" NOT NULL,
    principal_id text COLLATE "C" NOT NULL,
    descriptor bytea NOT NULL,
    recorded_at text COLLATE "C" NOT NULL,
    CONSTRAINT pk_fact_derived_descriptors PRIMARY KEY (fact_id, recipe),
    CONSTRAINT fk_fact_derived_descriptors_fact FOREIGN KEY (fact_id)
        REFERENCES cairn.facts (fact_id),
    CONSTRAINT fk_fact_derived_descriptors_principal FOREIGN KEY (principal_id)
        REFERENCES cairn.principals (principal_id)
);

-- The Attic's search vectors (slice 5; table and grants: design note 3,
-- decisions 17 and 18): at most one row per stored payload, keyed by the
-- payload row's id. The repair batch writes each row after custody
-- commits, in a transaction of its own, with the id read from
-- cairn.attic_payloads (design note 5); a payload with no row here is one
-- whose vector is still to be built. The immediate foreign key makes a
-- vector without its payload impossible; an orphan, which only an offline
-- change can leave, fails the verifier's engine check as foreign_key_failed.
-- A NULL vector is a payload left unindexed on purpose (its text cannot be
-- represented). No trigger and no CHECK: a key's refusal prints the key
-- alone. The GIN index takes each vector at once (fastupdate off). The
-- application role may read and insert, never update, delete or truncate.
CREATE TABLE cairn_index.attic_search (
    payload_id bigint NOT NULL PRIMARY KEY,
    vector tsvector,
    CONSTRAINT fk_attic_search_payload FOREIGN KEY (payload_id)
        REFERENCES cairn.attic_payloads (id)
);

CREATE INDEX ix_attic_search_vector ON cairn_index.attic_search
    USING gin (vector) WITH (fastupdate = off);

-- The semantic index's vectors (slice 6, design note 1, decisions 1 to 3):
-- per fact, one state row with the pooled vector, and one row per chunk,
-- with the active recipe's width. STORAGE MAIN prefers inline storage
-- and permits wider vectors to move out of line. vector is
-- pgvector's type, unqualified: the runner resolves it in the extension's
-- own schema for these two statements and fact_question's alone. Replacement deletes a fact's
-- chunks, then its state, then inserts both, so neither key cascades, and a
-- chunk without its state, or state without its fact, is impossible. Exact
-- scans only: no index beyond the two primary keys. No trigger, default or
-- CHECK on the state; the chunk's ordinal is never negative. The
-- application role may read, insert and delete, never update or truncate.
CREATE TABLE cairn_index.fact_state (
    fact_id text COLLATE "C" NOT NULL PRIMARY KEY,
    identity text COLLATE "C" NOT NULL,
    space text COLLATE "C" NOT NULL,
    fingerprint text COLLATE "C" NOT NULL,
    slot_count bigint NOT NULL,
    pooled vector STORAGE MAIN NOT NULL,
    CONSTRAINT fk_fact_state_fact FOREIGN KEY (fact_id)
        REFERENCES cairn.facts (fact_id)
);

CREATE TABLE cairn_index.fact_chunk (
    fact_id text COLLATE "C" NOT NULL,
    ordinal bigint NOT NULL,
    embedding vector STORAGE MAIN NOT NULL,
    CONSTRAINT pk_fact_chunk PRIMARY KEY (fact_id, ordinal),
    CONSTRAINT fk_fact_chunk_state FOREIGN KEY (fact_id)
        REFERENCES cairn_index.fact_state (fact_id),
    CONSTRAINT ck_fact_chunk_ordinal CHECK (ordinal >= 0)
);

-- Question vectors (recall v2): one row per question a fact's descriptor
-- gave, per source ('author' for the writer's own questions; a derived
-- recipe's name later), at its position in that source's list, with the
-- active recipe's width. identity covers the space and the question
-- recipe, and fingerprint the recipe, source and questions; both are apart
-- from fact_state's, and the key is to the fact, not to its state row, so
-- that switching question vectors on or off, or a new question recipe,
-- never re-embeds a body. A fact's rows are written only once its body
-- rows are whole, and replaced by a delete and an insert in one
-- transaction. Exact per-fact scans only: no index beyond the primary key.
-- The ordinal is never negative. The application role may read, insert
-- and delete, never update or truncate.
CREATE TABLE cairn_index.fact_question (
    fact_id text COLLATE "C" NOT NULL,
    source text COLLATE "C" NOT NULL,
    ordinal bigint NOT NULL,
    space text COLLATE "C" NOT NULL,
    identity text COLLATE "C" NOT NULL,
    fingerprint text COLLATE "C" NOT NULL,
    embedding vector STORAGE MAIN NOT NULL,
    CONSTRAINT pk_fact_question PRIMARY KEY (fact_id, source, ordinal),
    CONSTRAINT fk_fact_question_fact FOREIGN KEY (fact_id)
        REFERENCES cairn.facts (fact_id),
    CONSTRAINT ck_fact_question_ordinal CHECK (ordinal >= 0)
);

-- The embedding drift check's references and its record (configured
-- compatible provider only). embedding_reference: the vectors the provider
-- gave the fixed public canary texts when the space was first started with
-- no indexed vector, one row per canary (its position, and the SHA-256 of
-- its text) and side, each vector its float64 components in network byte
-- order. embedding_drift: per space, a 'pending' row written before a
-- mismatch's confirming round and deleted when that round matches, and a
-- 'confirmed' row once drift is confirmed, each with the time, the lowest
-- cosine and its canary. The state is in the key because the application
-- role cannot update a row: a pending row becomes confirmed by a delete and
-- an insert in one transaction. Both tables are of the index: a backup
-- carries neither, and only rebuild-index deletes another space's rows.
-- No key to the vector tables, no trigger, default or CHECK; the index
-- validates what it reads. The application role may read, insert and
-- delete, never update or truncate.
CREATE TABLE cairn_index.embedding_reference (
    space text COLLATE "C" NOT NULL,
    side text COLLATE "C" NOT NULL,
    canary bigint NOT NULL,
    canary_sha256 text COLLATE "C" NOT NULL,
    vector bytea NOT NULL,
    taken_at text COLLATE "C" NOT NULL,
    CONSTRAINT pk_embedding_reference PRIMARY KEY (space, side, canary)
);

CREATE TABLE cairn_index.embedding_drift (
    space text COLLATE "C" NOT NULL,
    state text COLLATE "C" NOT NULL,
    detected_at text COLLATE "C" NOT NULL,
    similarity double precision NOT NULL,
    canary bigint NOT NULL,
    CONSTRAINT pk_embedding_drift PRIMARY KEY (space, state)
);

-- Delivery counts the outbox entries of one evidence identity for every row
-- it delivers, under the writer gate; without this the count scans the
-- pending queue each time. Not unique: a duplicate entry is what the count
-- exists to find.
CREATE INDEX ix_evidence_outbox_evidence ON cairn.evidence_outbox (evidence_id);

-- Triggers (plan slice 3, Task A4) ---------------------------------------------
--
-- SQLite schema 13's 62 triggers, under their SQLite names, each raising
-- SQLSTATE 23Q01 with the SQLite RAISE(ABORT, ...) message as the primary
-- message. The message is the trigger's one argument, so pg_trigger holds
-- it and manifest.json lists it, with its timing. All are BEFORE ... FOR
-- EACH ROW, as in SQLite, except trg_grants_workload_expiry, which is
-- AFTER INSERT ... FOR EACH ROW (below); none names UPDATE OF columns,
-- because none does in SQLite.
--
-- * Immutability: every UPDATE or DELETE is refused by cairn.refuse().
-- * Identity freezes: cairn.refuse() under SQLite's own WHEN clause, with
--   IS NOT written IS DISTINCT FROM; the other columns stay free.
-- * Insert guards: one function each, because each condition queries
--   another table, which a PostgreSQL WHEN clause cannot. A part of
--   SQLite's WHEN that needs no query stays in the trigger's WHEN.
--
-- PostgreSQL adds two kinds. Every table that refuses DELETE also refuses
-- TRUNCATE, which bypasses row triggers, through a statement-level trigger
-- named <delete trigger>_no_truncate in place of _no_delete, with the
-- DELETE trigger's message. instance_gate's row is never deleted or
-- truncated away: immutable_instance_gate. Its epoch and run identifier
-- change only as a publication of ownership changes them:
-- instance_gate_ownership.
-- store_marker's row is never updated, deleted or truncated away:
-- immutable_store_marker. Nor is store_activation's:
-- immutable_store_activation. Nor is a row of attic_payloads:
-- immutable_attic_payload. Nor a row of fact_descriptors or
-- fact_derived_descriptors: immutable_fact_descriptor and
-- immutable_fact_derived_descriptor.
--
-- Every function is SECURITY INVOKER with search_path fixed to pg_catalog,
-- pg_temp, so pg_temp is searched last rather than first, and qualifies
-- every relation. That narrows what the caller's session can change; it
-- does not cover every setting a body could depend on (the json_valid
-- bodies also fix standard_conforming_strings). An insert guard reads as
-- the role doing the DML, which therefore needs SELECT on the table the
-- guard reads.

CREATE FUNCTION cairn.refuse() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION USING
        ERRCODE = '23Q01',
        MESSAGE = TG_ARGV[0],
        SCHEMA = TG_TABLE_SCHEMA,
        TABLE = TG_TABLE_NAME;
END;
$$;

-- instance_gate_ownership: ownership moves one step at a time. An UPDATE
-- leaves the epoch and the run identifier as they are, or raises the
-- epoch by exactly one and records a different run identifier, a
-- canonical UUID. IS NOT TRUE, so that a NULL anywhere refuses. A
-- function and not a WHEN clause: the condition compares and matches.
CREATE FUNCTION cairn.instance_gate_ownership() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER
SET search_path = pg_catalog, pg_temp
SET standard_conforming_strings = on
AS $$
BEGIN
    IF (
        (NEW.epoch = OLD.epoch AND NEW.run_id IS NOT DISTINCT FROM OLD.run_id)
        OR (
            NEW.epoch = OLD.epoch + 1
            AND NEW.run_id IS DISTINCT FROM OLD.run_id
            AND NEW.run_id ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
        )
    ) IS NOT TRUE THEN
        RAISE EXCEPTION USING
            ERRCODE = '23Q01',
            MESSAGE = TG_ARGV[0],
            SCHEMA = TG_TABLE_SCHEMA,
            TABLE = TG_TABLE_NAME;
    END IF;
    RETURN NEW;
END;
$$;

-- trg_grants_workload_expiry: WHEN NEW.expires_at IS NULL, refused when the
-- principal is a workload. A missing principal gives NULL, which SQLite's
-- RAISE ... WHERE does not raise on. As a BEFORE trigger this passed a
-- principal inserted later in the same statement, by a data-modifying CTE
-- the main INSERT does not read, and the key, checked at the end of the
-- statement, then found it: a workload grant without expiry was stored.
-- So it fires AFTER INSERT, at the end of the statement, when every row
-- of the statement is visible. The foreign key's internal trigger sorts
-- before it by name, so a principal still missing then is refused by the
-- key (23503), as in SQLite. The other guards stay BEFORE: each sees the
-- rows its statement inserted before its row, and refuses whichever of a
-- pair arrives second, or a row whose required row is not yet there.
CREATE FUNCTION cairn.trg_grants_workload_expiry() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF (
        SELECT p.kind FROM cairn.principals p
        WHERE p.principal_id = NEW.principal_id
    ) = 'workload' THEN
        RAISE EXCEPTION USING
            ERRCODE = '23Q01',
            MESSAGE = TG_ARGV[0],
            SCHEMA = TG_TABLE_SCHEMA,
            TABLE = TG_TABLE_NAME;
    END IF;
    RETURN NULL;
END;
$$;

CREATE FUNCTION cairn.memory_session_abandon_started() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM cairn.memory_session_preparations p
        WHERE p.session_id = NEW.session_id AND p.turn_id = NEW.turn_id
    ) THEN
        RAISE EXCEPTION USING
            ERRCODE = '23Q01',
            MESSAGE = TG_ARGV[0],
            SCHEMA = TG_TABLE_SCHEMA,
            TABLE = TG_TABLE_NAME;
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION cairn.memory_session_prepare_started() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM cairn.memory_session_abandonments a
        WHERE a.session_id = NEW.session_id AND a.turn_id = NEW.turn_id
    ) THEN
        RAISE EXCEPTION USING
            ERRCODE = '23Q01',
            MESSAGE = TG_ARGV[0],
            SCHEMA = TG_TABLE_SCHEMA,
            TABLE = TG_TABLE_NAME;
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION cairn.memory_session_terminal_claim() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM cairn.memory_session_commit_claims c
        WHERE c.principal_id = NEW.principal_id
          AND c.idempotency_key = NEW.idempotency_key
          AND c.command_digest = NEW.command_digest
          AND c.session_id = NEW.session_id
          AND c.turn_id = NEW.turn_id
          AND c.preparation_mutation_id = NEW.preparation_mutation_id
          AND c.preparation_digest = NEW.preparation_digest
    ) THEN
        RAISE EXCEPTION USING
            ERRCODE = '23Q01',
            MESSAGE = TG_ARGV[0],
            SCHEMA = TG_TABLE_SCHEMA,
            TABLE = TG_TABLE_NAME;
    END IF;
    RETURN NEW;
END;
$$;

-- memory_session_replace_abandoned: WHEN NEW.replaces_turn_id IS NOT NULL,
-- refused unless that turn was abandoned.
CREATE FUNCTION cairn.memory_session_replace_abandoned() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM cairn.memory_session_abandonments a
        WHERE a.session_id = NEW.session_id AND a.turn_id = NEW.replaces_turn_id
    ) THEN
        RAISE EXCEPTION USING
            ERRCODE = '23Q01',
            MESSAGE = TG_ARGV[0],
            SCHEMA = TG_TABLE_SCHEMA,
            TABLE = TG_TABLE_NAME;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_assertions_no_delete BEFORE DELETE ON cairn.assertions
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_assertion');
CREATE TRIGGER trg_assertions_no_update BEFORE UPDATE ON cairn.assertions
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_assertion');
CREATE TRIGGER trg_assertions_no_truncate BEFORE TRUNCATE ON cairn.assertions
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_assertion');

CREATE TRIGGER trg_audit_events_no_delete BEFORE DELETE ON cairn.audit_events
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_audit_event');
CREATE TRIGGER trg_audit_events_no_update BEFORE UPDATE ON cairn.audit_events
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_audit_event');
CREATE TRIGGER trg_audit_events_no_truncate BEFORE TRUNCATE ON cairn.audit_events
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_audit_event');

CREATE TRIGGER trg_audit_heads_no_delete BEFORE DELETE ON cairn.audit_heads
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_audit_head_identity');
CREATE TRIGGER trg_audit_heads_no_truncate BEFORE TRUNCATE ON cairn.audit_heads
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_audit_head_identity');

CREATE TRIGGER trg_catalogue_metadata_no_delete BEFORE DELETE ON cairn.catalogue_metadata
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_catalogue_metadata');
CREATE TRIGGER trg_catalogue_metadata_no_update BEFORE UPDATE ON cairn.catalogue_metadata
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_catalogue_metadata');
CREATE TRIGGER trg_catalogue_metadata_no_truncate BEFORE TRUNCATE ON cairn.catalogue_metadata
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_catalogue_metadata');

CREATE TRIGGER trg_credential_revocations_no_delete BEFORE DELETE ON cairn.credential_revocations
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_credential_revocation');
CREATE TRIGGER trg_credential_revocations_no_update BEFORE UPDATE ON cairn.credential_revocations
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_credential_revocation');
CREATE TRIGGER trg_credential_revocations_no_truncate BEFORE TRUNCATE ON cairn.credential_revocations
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_credential_revocation');

CREATE TRIGGER trg_credentials_no_delete BEFORE DELETE ON cairn.credentials
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_credential');
CREATE TRIGGER trg_credentials_no_update BEFORE UPDATE ON cairn.credentials
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_credential');
CREATE TRIGGER trg_credentials_no_truncate BEFORE TRUNCATE ON cairn.credentials
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_credential');

CREATE TRIGGER trg_evidence_outbox_identity_frozen BEFORE UPDATE ON cairn.evidence_outbox
    FOR EACH ROW WHEN (
        NEW.work_id IS DISTINCT FROM OLD.work_id
        OR NEW.kind IS DISTINCT FROM OLD.kind
        OR NEW.evidence_id IS DISTINCT FROM OLD.evidence_id
        OR NEW.mutation_id IS DISTINCT FROM OLD.mutation_id
        OR NEW.payload IS DISTINCT FROM OLD.payload
        OR NEW.created_at IS DISTINCT FROM OLD.created_at
    ) EXECUTE FUNCTION cairn.refuse('evidence_outbox_identity_frozen');

CREATE TRIGGER trg_evidence_records_no_delete BEFORE DELETE ON cairn.evidence_records
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_evidence_record');
CREATE TRIGGER trg_evidence_records_no_update BEFORE UPDATE ON cairn.evidence_records
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_evidence_record');
CREATE TRIGGER trg_evidence_records_no_truncate BEFORE TRUNCATE ON cairn.evidence_records
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_evidence_record');

CREATE TRIGGER trg_fact_invalidations_no_delete BEFORE DELETE ON cairn.fact_invalidations
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_fact_invalidation');
CREATE TRIGGER trg_fact_invalidations_no_update BEFORE UPDATE ON cairn.fact_invalidations
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_fact_invalidation');
CREATE TRIGGER trg_fact_invalidations_no_truncate BEFORE TRUNCATE ON cairn.fact_invalidations
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_fact_invalidation');

CREATE TRIGGER trg_facts_no_delete BEFORE DELETE ON cairn.facts
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_fact');
CREATE TRIGGER trg_facts_no_update BEFORE UPDATE ON cairn.facts
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_fact');
CREATE TRIGGER trg_facts_no_truncate BEFORE TRUNCATE ON cairn.facts
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_fact');

CREATE TRIGGER trg_grant_revocations_no_delete BEFORE DELETE ON cairn.grant_revocations
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_grant_revocation');
CREATE TRIGGER trg_grant_revocations_no_update BEFORE UPDATE ON cairn.grant_revocations
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_grant_revocation');
CREATE TRIGGER trg_grant_revocations_no_truncate BEFORE TRUNCATE ON cairn.grant_revocations
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_grant_revocation');

CREATE TRIGGER trg_grants_no_delete BEFORE DELETE ON cairn.grants
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_grant');
CREATE TRIGGER trg_grants_no_update BEFORE UPDATE ON cairn.grants
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_grant');
CREATE TRIGGER trg_grants_no_truncate BEFORE TRUNCATE ON cairn.grants
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_grant');
CREATE TRIGGER trg_grants_workload_expiry AFTER INSERT ON cairn.grants
    FOR EACH ROW WHEN (NEW.expires_at IS NULL)
    EXECUTE FUNCTION cairn.trg_grants_workload_expiry('workload_grant_requires_expiry');

CREATE TRIGGER trg_idempotency_records_no_delete BEFORE DELETE ON cairn.idempotency_records
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_idempotency_record');
CREATE TRIGGER trg_idempotency_records_no_update BEFORE UPDATE ON cairn.idempotency_records
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_idempotency_record');
CREATE TRIGGER trg_idempotency_records_no_truncate BEFORE TRUNCATE ON cairn.idempotency_records
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_idempotency_record');

CREATE TRIGGER memory_disagreements_no_delete BEFORE DELETE ON cairn.memory_disagreements
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_memory_relationship');
CREATE TRIGGER memory_disagreements_no_update BEFORE UPDATE ON cairn.memory_disagreements
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_memory_relationship');
CREATE TRIGGER memory_disagreements_no_truncate BEFORE TRUNCATE ON cairn.memory_disagreements
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_memory_relationship');

CREATE TRIGGER memory_proposal_decisions_no_delete BEFORE DELETE ON cairn.memory_proposal_decisions
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_proposal_record');
CREATE TRIGGER memory_proposal_decisions_no_update BEFORE UPDATE ON cairn.memory_proposal_decisions
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_proposal_record');
CREATE TRIGGER memory_proposal_decisions_no_truncate BEFORE TRUNCATE ON cairn.memory_proposal_decisions
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_proposal_record');

CREATE TRIGGER memory_proposals_no_delete BEFORE DELETE ON cairn.memory_proposals
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_proposal_record');
CREATE TRIGGER memory_proposals_no_update BEFORE UPDATE ON cairn.memory_proposals
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_proposal_record');
CREATE TRIGGER memory_proposals_no_truncate BEFORE TRUNCATE ON cairn.memory_proposals
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_proposal_record');

CREATE TRIGGER memory_resolutions_no_delete BEFORE DELETE ON cairn.memory_resolutions
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_memory_relationship');
CREATE TRIGGER memory_resolutions_no_update BEFORE UPDATE ON cairn.memory_resolutions
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_memory_relationship');
CREATE TRIGGER memory_resolutions_no_truncate BEFORE TRUNCATE ON cairn.memory_resolutions
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_memory_relationship');

CREATE TRIGGER memory_session_abandon_started BEFORE INSERT ON cairn.memory_session_abandonments
    FOR EACH ROW EXECUTE FUNCTION cairn.memory_session_abandon_started('session_not_started');
CREATE TRIGGER memory_session_abandonments_no_delete BEFORE DELETE ON cairn.memory_session_abandonments
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_session_abandonments_no_update BEFORE UPDATE ON cairn.memory_session_abandonments
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_session_abandonments_no_truncate BEFORE TRUNCATE ON cairn.memory_session_abandonments
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_session_record');

CREATE TRIGGER memory_session_acknowledgements_no_delete BEFORE DELETE ON cairn.memory_session_acknowledgements
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_session_acknowledgements_no_update BEFORE UPDATE ON cairn.memory_session_acknowledgements
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_session_acknowledgements_no_truncate BEFORE TRUNCATE ON cairn.memory_session_acknowledgements
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_session_record');

CREATE TRIGGER memory_session_commit_claims_no_delete BEFORE DELETE ON cairn.memory_session_commit_claims
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_session_commit_claims_no_update BEFORE UPDATE ON cairn.memory_session_commit_claims
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_session_commit_claims_no_truncate BEFORE TRUNCATE ON cairn.memory_session_commit_claims
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_session_record');

CREATE TRIGGER memory_session_operations_no_delete BEFORE DELETE ON cairn.memory_session_operations
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_session_operations_no_update BEFORE UPDATE ON cairn.memory_session_operations
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_session_operations_no_truncate BEFORE TRUNCATE ON cairn.memory_session_operations
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_session_record');

CREATE TRIGGER memory_session_preparations_no_delete BEFORE DELETE ON cairn.memory_session_preparations
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_session_preparations_no_update BEFORE UPDATE ON cairn.memory_session_preparations
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_session_preparations_no_truncate BEFORE TRUNCATE ON cairn.memory_session_preparations
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_session_prepare_started BEFORE INSERT ON cairn.memory_session_preparations
    FOR EACH ROW EXECUTE FUNCTION cairn.memory_session_prepare_started('session_not_started');

CREATE TRIGGER memory_session_terminal_claim BEFORE INSERT ON cairn.memory_session_terminals
    FOR EACH ROW EXECUTE FUNCTION cairn.memory_session_terminal_claim('session_commit_claim_required');
CREATE TRIGGER memory_session_terminals_no_delete BEFORE DELETE ON cairn.memory_session_terminals
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_session_terminals_no_update BEFORE UPDATE ON cairn.memory_session_terminals
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_session_terminals_no_truncate BEFORE TRUNCATE ON cairn.memory_session_terminals
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_session_record');

CREATE TRIGGER memory_session_replace_abandoned BEFORE INSERT ON cairn.memory_session_turns
    FOR EACH ROW WHEN (NEW.replaces_turn_id IS NOT NULL)
    EXECUTE FUNCTION cairn.memory_session_replace_abandoned('session_not_abandoned');
CREATE TRIGGER memory_session_turns_no_delete BEFORE DELETE ON cairn.memory_session_turns
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_session_turns_no_update BEFORE UPDATE ON cairn.memory_session_turns
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_session_turns_no_truncate BEFORE TRUNCATE ON cairn.memory_session_turns
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_session_record');

CREATE TRIGGER memory_session_visits_no_delete BEFORE DELETE ON cairn.memory_session_visits
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_session_visits_no_update BEFORE UPDATE ON cairn.memory_session_visits
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_session_visits_no_truncate BEFORE TRUNCATE ON cairn.memory_session_visits
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_session_record');

CREATE TRIGGER memory_sessions_no_delete BEFORE DELETE ON cairn.memory_sessions
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_sessions_no_update BEFORE UPDATE ON cairn.memory_sessions
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_session_record');
CREATE TRIGGER memory_sessions_no_truncate BEFORE TRUNCATE ON cairn.memory_sessions
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_session_record');

CREATE TRIGGER trg_principals_no_delete BEFORE DELETE ON cairn.principals
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_principal');
CREATE TRIGGER trg_principals_no_update BEFORE UPDATE ON cairn.principals
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_principal');
CREATE TRIGGER trg_principals_no_truncate BEFORE TRUNCATE ON cairn.principals
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_principal');

CREATE TRIGGER trg_projection_outbox_identity_frozen BEFORE UPDATE ON cairn.projection_outbox
    FOR EACH ROW WHEN (
        NEW.sequence IS DISTINCT FROM OLD.sequence
        OR NEW.work_id IS DISTINCT FROM OLD.work_id
        OR NEW.kind IS DISTINCT FROM OLD.kind
        OR NEW.fact_id IS DISTINCT FROM OLD.fact_id
        OR NEW.mutation_id IS DISTINCT FROM OLD.mutation_id
        OR NEW.created_at IS DISTINCT FROM OLD.created_at
    ) EXECUTE FUNCTION cairn.refuse('projection_outbox_identity_frozen');

CREATE TRIGGER trg_realms_no_delete BEFORE DELETE ON cairn.realms
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_realm');
CREATE TRIGGER trg_realms_no_update BEFORE UPDATE ON cairn.realms
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_realm');
CREATE TRIGGER trg_realms_no_truncate BEFORE TRUNCATE ON cairn.realms
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_realm');

CREATE TRIGGER trg_schema_migrations_no_delete BEFORE DELETE ON cairn.schema_migrations
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_schema_migration');
CREATE TRIGGER trg_schema_migrations_no_update BEFORE UPDATE ON cairn.schema_migrations
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_schema_migration');
CREATE TRIGGER trg_schema_migrations_no_truncate BEFORE TRUNCATE ON cairn.schema_migrations
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_schema_migration');

CREATE TRIGGER trg_instance_gate_no_delete BEFORE DELETE ON cairn.instance_gate
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_instance_gate');
CREATE TRIGGER trg_instance_gate_no_truncate BEFORE TRUNCATE ON cairn.instance_gate
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_instance_gate');
CREATE TRIGGER trg_instance_gate_ownership BEFORE UPDATE ON cairn.instance_gate
    FOR EACH ROW EXECUTE FUNCTION cairn.instance_gate_ownership('instance_gate_ownership');

CREATE TRIGGER trg_store_marker_no_update BEFORE UPDATE ON cairn.store_marker
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_store_marker');
CREATE TRIGGER trg_store_marker_no_delete BEFORE DELETE ON cairn.store_marker
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_store_marker');
CREATE TRIGGER trg_store_marker_no_truncate BEFORE TRUNCATE ON cairn.store_marker
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_store_marker');

CREATE TRIGGER trg_store_activation_no_update BEFORE UPDATE ON cairn.store_activation
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_store_activation');
CREATE TRIGGER trg_store_activation_no_delete BEFORE DELETE ON cairn.store_activation
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_store_activation');
CREATE TRIGGER trg_store_activation_no_truncate BEFORE TRUNCATE ON cairn.store_activation
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_store_activation');

CREATE TRIGGER trg_attic_payloads_no_update BEFORE UPDATE ON cairn.attic_payloads
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_attic_payload');
CREATE TRIGGER trg_attic_payloads_no_delete BEFORE DELETE ON cairn.attic_payloads
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_attic_payload');
CREATE TRIGGER trg_attic_payloads_no_truncate BEFORE TRUNCATE ON cairn.attic_payloads
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_attic_payload');

CREATE TRIGGER trg_fact_descriptors_no_update BEFORE UPDATE ON cairn.fact_descriptors
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_fact_descriptor');
CREATE TRIGGER trg_fact_descriptors_no_delete BEFORE DELETE ON cairn.fact_descriptors
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_fact_descriptor');
CREATE TRIGGER trg_fact_descriptors_no_truncate BEFORE TRUNCATE ON cairn.fact_descriptors
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_fact_descriptor');

CREATE TRIGGER trg_fact_derived_descriptors_no_update BEFORE UPDATE ON cairn.fact_derived_descriptors
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_fact_derived_descriptor');
CREATE TRIGGER trg_fact_derived_descriptors_no_delete BEFORE DELETE ON cairn.fact_derived_descriptors
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_fact_derived_descriptor');
CREATE TRIGGER trg_fact_derived_descriptors_no_truncate BEFORE TRUNCATE ON cairn.fact_derived_descriptors
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_fact_derived_descriptor');
