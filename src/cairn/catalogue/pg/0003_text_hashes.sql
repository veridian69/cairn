-- One SHA-256 per stored text of a fact: its body, and the reason of its
-- invalidation. fact_id and text name the row the hash is of. This step
-- creates the table empty; rows are only ever added, never changed.
--
-- The table does not say that a 'reason' row needs an invalidation: a CHECK
-- cannot read another table, and a trigger would fix the order in which a
-- mutation writes its rows.

CREATE TABLE cairn.text_hashes (
    fact_id text COLLATE "C" NOT NULL,
    text text COLLATE "C" NOT NULL,
    sha256 bytea NOT NULL,
    CONSTRAINT pk_text_hashes PRIMARY KEY (fact_id, text),
    CONSTRAINT fk_text_hashes_fact FOREIGN KEY (fact_id)
        REFERENCES cairn.facts (fact_id),
    CONSTRAINT ck_text_hashes_text CHECK (text IN ('body', 'reason')),
    CONSTRAINT ck_text_hashes_sha256 CHECK (octet_length(sha256) = 32)
);

CREATE TRIGGER trg_text_hashes_no_update BEFORE UPDATE ON cairn.text_hashes
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_text_hash');
CREATE TRIGGER trg_text_hashes_no_delete BEFORE DELETE ON cairn.text_hashes
    FOR EACH ROW EXECUTE FUNCTION cairn.refuse('immutable_text_hash');
CREATE TRIGGER trg_text_hashes_no_truncate BEFORE TRUNCATE ON cairn.text_hashes
    FOR EACH STATEMENT EXECUTE FUNCTION cairn.refuse('immutable_text_hash');
