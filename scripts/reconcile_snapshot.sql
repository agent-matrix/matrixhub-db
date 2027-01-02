-- Offline review schema. Deliberately outside Docker initialization and hosted sync.
CREATE SCHEMA lm_catalog;

CREATE TABLE lm_catalog.snapshot (
    revision text PRIMARY KEY CHECK (revision ~ '^[0-9a-f]{40}$'),
    observed_at timestamptz NOT NULL,
    expected_rows integer NOT NULL CHECK (expected_rows > 0),
    batch_digest bytea NOT NULL,
    complete boolean NOT NULL DEFAULT false
);

CREATE TABLE lm_catalog.release (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    publisher text NOT NULL,
    product_id text NOT NULL,
    version text NOT NULL,
    transport text NOT NULL,
    artifact_digest text NOT NULL,
    UNIQUE (publisher, product_id, version, transport, artifact_digest)
);

CREATE TABLE lm_catalog.item (
    revision text REFERENCES lm_catalog.snapshot,
    release_id bigint REFERENCES lm_catalog.release,
    manifest_path text NOT NULL,
    installable boolean NOT NULL,
    proof_ref text,
    PRIMARY KEY (revision, release_id),
    UNIQUE (revision, manifest_path)
);

-- A separate trusted reviewer supplies evidence. An ingest row cannot approve itself.
CREATE TABLE lm_catalog.proof (
    ref text PRIMARY KEY,
    release_id bigint NOT NULL REFERENCES lm_catalog.release,
    verdict text NOT NULL CHECK (verdict IN ('pass', 'fail', 'uncertain')),
    checked_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL CHECK (checked_at < expires_at),
    consent_until timestamptz NOT NULL,
    runtime text NOT NULL CHECK (btrim(runtime) <> ''),
    independent boolean NOT NULL DEFAULT false,
    publication_approved boolean NOT NULL DEFAULT false,
    withdrawn boolean NOT NULL DEFAULT false
);

CREATE TABLE lm_catalog.quarantine (
    revision text REFERENCES lm_catalog.snapshot,
    ordinal bigint,
    reason text NOT NULL,
    PRIMARY KEY (revision, ordinal)
);

CREATE TABLE lm_catalog.head (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    revision text REFERENCES lm_catalog.snapshot
);
INSERT INTO lm_catalog.head DEFAULT VALUES;

-- Capacity is an explicit, local row and serialized-byte allowance. Reject before
-- expanding a batch. Reuse an existing revision only for an identical request.
CREATE FUNCTION lm_catalog.stage(
    source_revision text, observed timestamptz, batch jsonb,
    expected integer, row_budget integer, byte_budget bigint
) RETURNS boolean LANGUAGE plpgsql SET search_path = pg_catalog, lm_catalog AS $$
DECLARE
    prior lm_catalog.snapshot%ROWTYPE;
    fingerprint bytea;
    n integer;
BEGIN
    IF jsonb_typeof(batch) IS DISTINCT FROM 'array' OR expected IS NULL OR expected < 1
       OR expected <> jsonb_array_length(batch)
       OR row_budget IS NULL OR expected > row_budget
       OR byte_budget IS NULL OR octet_length(batch::text) > byte_budget
       OR observed IS NULL OR NOT isfinite(observed) THEN
        RAISE EXCEPTION 'incomplete batch or insufficient capacity' USING ERRCODE = '22023';
    END IF;
    fingerprint := sha256(convert_to(batch::text, 'UTF8'));
    INSERT INTO snapshot(revision, observed_at, expected_rows, batch_digest)
        VALUES (source_revision, observed, expected, fingerprint)
        ON CONFLICT DO NOTHING;
    IF NOT FOUND THEN
        SELECT * INTO STRICT prior FROM snapshot WHERE revision = source_revision;
        IF prior.batch_digest <> fingerprint OR prior.observed_at <> observed OR prior.expected_rows <> expected THEN
            RAISE EXCEPTION 'immutable snapshot changed' USING ERRCODE = '22023';
        END IF;
        RETURN prior.complete;
    END IF;

    WITH entries AS (
        SELECT ordinal, obj, obj->>'publisher' AS publisher, obj->>'product_id' AS product_id,
               obj->>'version' AS version, obj->>'transport' AS transport,
               obj->>'artifact_digest' AS artifact_digest, obj->>'manifest_path' AS path
        FROM jsonb_array_elements(batch) WITH ORDINALITY AS rows(obj, ordinal)
    ), checked AS (
        SELECT ordinal, CASE
           WHEN jsonb_typeof(obj) <> 'object' OR EXISTS (
               SELECT 1 FROM unnest(ARRAY['publisher','product_id','version','transport','manifest_path']) field
               WHERE jsonb_typeof(obj->field) IS DISTINCT FROM 'string'
           ) OR publisher !~ '^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$'
             OR product_id !~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$'
             OR version !~ '^[0-9]+(\.[0-9]+)+([-+][A-Za-z0-9._+-]+)?$'
             OR transport NOT IN ('stdio','sse','streamable-http') THEN 'invalid release identity'
           WHEN artifact_digest IS NULL OR artifact_digest !~ '^sha256:[0-9a-f]{64}$' THEN 'missing or malformed digest'
           WHEN (obj->>'server_name') IS DISTINCT FROM (publisher || '/' || product_id)
             OR path !~ '^servers/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/([A-Za-z0-9][A-Za-z0-9_.-]{0,99}/)?manifest\.json$'
             THEN 'publisher or path mismatch'
           WHEN jsonb_typeof(obj->'installable') IS DISTINCT FROM 'boolean'
             OR (obj->>'proof_ref' IS NOT NULL AND
                (jsonb_typeof(obj->'proof_ref') <> 'string' OR btrim(obj->>'proof_ref') = ''))
             THEN 'invalid support or reference'
           WHEN count(*) OVER (PARTITION BY publisher,product_id,version,transport,artifact_digest) > 1
             OR count(*) OVER (PARTITION BY path) > 1 THEN 'duplicate release or manifest'
        END AS reason FROM entries
    )
    INSERT INTO quarantine SELECT source_revision, ordinal, reason FROM checked WHERE reason IS NOT NULL;
    IF FOUND THEN RETURN false; END IF;

    INSERT INTO release(publisher,product_id,version,transport,artifact_digest)
        SELECT obj->>'publisher',obj->>'product_id',obj->>'version',obj->>'transport',obj->>'artifact_digest'
        FROM jsonb_array_elements(batch) obj ORDER BY 1,2,3,4,5
        ON CONFLICT DO NOTHING;
    INSERT INTO item(revision,release_id,manifest_path,installable,proof_ref)
        SELECT source_revision,r.id,obj->>'manifest_path',(obj->>'installable')::boolean,obj->>'proof_ref'
        FROM jsonb_array_elements(batch) obj
        JOIN release r ON (r.publisher,r.product_id,r.version,r.transport,r.artifact_digest) =
            (obj->>'publisher',obj->>'product_id',obj->>'version',obj->>'transport',obj->>'artifact_digest');
    GET DIAGNOSTICS n = ROW_COUNT;
    IF n <> expected THEN RAISE EXCEPTION 'release reconciliation failed'; END IF;
    UPDATE snapshot SET complete = true WHERE revision = source_revision;
    RETURN true;
END $$;

-- Compare the expected head under a row lock. Repeat promotion is idempotent.
CREATE FUNCTION lm_catalog.publish(candidate text, expected_head text, rollback_requested boolean DEFAULT false)
RETURNS boolean LANGUAGE plpgsql SET search_path = pg_catalog, lm_catalog AS $$
DECLARE
    previous text;
    next_snapshot lm_catalog.snapshot%ROWTYPE;
BEGIN
    SELECT revision INTO STRICT previous FROM head WHERE singleton FOR UPDATE;
    SELECT * INTO next_snapshot FROM snapshot WHERE revision = candidate AND complete;
    IF NOT FOUND OR next_snapshot.expected_rows <> (SELECT count(*) FROM item WHERE revision = candidate)
       OR EXISTS (SELECT 1 FROM quarantine WHERE revision = candidate) THEN RETURN false; END IF;
    IF previous = candidate THEN RETURN true; END IF;
    IF previous IS DISTINCT FROM expected_head THEN RETURN false; END IF;
    IF rollback_requested IS NOT TRUE AND next_snapshot.observed_at <=
       (SELECT observed_at FROM snapshot WHERE revision = previous) THEN RETURN false; END IF;
    UPDATE head SET revision = candidate WHERE singleton;
    RETURN true;
END $$;

-- Only an exact, approved, consented proof can contribute to the verified count.
-- Keep untested releases visible. Never join evidence on a product name alone.
CREATE FUNCTION lm_catalog.project(as_of timestamptz)
RETURNS TABLE (
    revision text, observed_at timestamptz, publisher text, product_id text,
    version text, transport text, artifact_digest text, installable boolean,
    status text, checked_at timestamptz, expires_at timestamptz, runtime text,
    proof_ref text, missing_reference boolean
) LANGUAGE sql STABLE SET search_path = pg_catalog, lm_catalog AS $$
    SELECT s.revision, s.observed_at, r.publisher, r.product_id, r.version, r.transport,
           r.artifact_digest, i.installable,
           CASE WHEN p.ref IS NULL THEN 'untested'
                WHEN p.checked_at > as_of OR p.expires_at <= as_of THEN 'stale'
                WHEN p.verdict = 'pass' THEN 'verified'
                WHEN p.verdict = 'fail' THEN 'failed'
                ELSE 'uncertain' END,
           p.checked_at, least(p.expires_at,p.consent_until), p.runtime, p.ref,
           i.proof_ref IS NOT NULL AND NOT EXISTS (
               SELECT 1 FROM proof q WHERE q.ref = i.proof_ref AND q.release_id = i.release_id)
    FROM head h JOIN snapshot s ON s.revision=h.revision AND s.complete
    JOIN item i ON i.revision=s.revision JOIN release r ON i.release_id=r.id
    LEFT JOIN proof p ON p.ref=i.proof_ref AND p.release_id=i.release_id AND p.independent
        AND p.publication_approved AND NOT p.withdrawn AND p.consent_until > as_of
    WHERE h.singleton AND isfinite(as_of) AND s.observed_at <= as_of
$$;

CREATE VIEW lm_catalog.visible_release AS
    SELECT * FROM lm_catalog.project(statement_timestamp());

CREATE FUNCTION lm_catalog.counts(as_of timestamptz)
RETURNS TABLE(products bigint, releases bigint, installable bigint, verified bigint, missing_references bigint)
LANGUAGE sql STABLE AS $$
    SELECT count(DISTINCT (p.publisher,p.product_id)), count(*), count(*) FILTER (WHERE p.installable),
           count(*) FILTER (WHERE p.status='verified'), count(*) FILTER (WHERE p.missing_reference)
    FROM lm_catalog.project(as_of) p
$$;
