-- Run inside the review transaction created by check_living_matrix.py.
DO $test$
DECLARE
    rows jsonb := (SELECT batch FROM fixture);
    t timestamptz := '2030-01-01T00:00:00Z';
    first_rev text := repeat('a',40);
    second_rev text := repeat('b',40);
    third_rev text := repeat('c',40);
    bad_rev text := repeat('d',40);
    invalid jsonb;
    rev text;
    stats record;
BEGIN
    BEGIN
        PERFORM lm_catalog.stage(first_rev,t,rows,3,2,50000);
        RAISE EXCEPTION 'row limit ignored';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
    BEGIN
        PERFORM lm_catalog.stage(first_rev,t,rows,3,3,1);
        RAISE EXCEPTION 'byte limit ignored';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
    BEGIN
        PERFORM lm_catalog.stage(first_rev,t,rows,4,4,50000);
        RAISE EXCEPTION 'incomplete snapshot accepted';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
    ASSERT NOT EXISTS (SELECT FROM lm_catalog.snapshot);
    ASSERT lm_catalog.stage(first_rev,t,rows,3,3,50000);
    ASSERT lm_catalog.stage(first_rev,t,rows,3,3,50000);
    ASSERT lm_catalog.publish(first_rev,NULL);
    BEGIN
        PERFORM lm_catalog.stage(first_rev,t,rows - 0,2,3,50000);
        RAISE EXCEPTION 'same revision replaced';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;

    INSERT INTO lm_catalog.proof(ref,release_id,verdict,checked_at,expires_at,consent_until,runtime)
        SELECT 'proof:1.0.0', id, 'pass', t, t+interval '1 day', t+interval '2 days', 'python-3.12'
        FROM lm_catalog.release WHERE product_id='weather' AND version='1.0.0';
    ASSERT (SELECT verified=0 FROM lm_catalog.counts(t));
    UPDATE lm_catalog.proof SET independent=true, publication_approved=true;
    SELECT * INTO stats FROM lm_catalog.counts(t);
    ASSERT (stats.products,stats.releases,stats.installable,stats.verified,stats.missing_references)=(2,3,2,1,1);
    ASSERT (SELECT verified=0 FROM lm_catalog.counts(t+interval '1 day'));
    ASSERT (SELECT status='stale' FROM lm_catalog.project(t+interval '1 day') WHERE proof_ref='proof:1.0.0');
    UPDATE lm_catalog.proof SET withdrawn=true;
    ASSERT (SELECT verified=0 FROM lm_catalog.counts(t));
    UPDATE lm_catalog.proof SET withdrawn=false,consent_until=t;
    ASSERT (SELECT verified=0 FROM lm_catalog.counts(t));
    UPDATE lm_catalog.proof SET consent_until=t+interval '2 days';

    ASSERT lm_catalog.stage(second_rev,t+interval '1 minute',rows,3,3,50000);
    ASSERT lm_catalog.publish(second_rev,first_rev);
    ASSERT lm_catalog.publish(second_rev,first_rev);
    ASSERT NOT lm_catalog.publish(first_rev,second_rev);
    ASSERT (SELECT count(*)=3 FROM lm_catalog.release);
    SELECT * INTO stats FROM lm_catalog.counts(t+interval '2 minutes');
    ASSERT (stats.products,stats.releases,stats.installable,stats.verified,stats.missing_references)=(2,3,2,1,1);

    invalid := jsonb_set(rows #- '{0,artifact_digest}', '{1,publisher}', '"other.example"');
    ASSERT NOT lm_catalog.stage(bad_rev,t+interval '2 minutes',invalid,3,3,50000);
    ASSERT (SELECT count(*)=2 FROM lm_catalog.quarantine WHERE revision=bad_rev);
    ASSERT NOT lm_catalog.publish(bad_rev,second_rev);
    ASSERT NOT lm_catalog.stage(repeat('e',40),t,rows||jsonb_build_array(rows->0),4,4,50000);
    ASSERT (SELECT revision=second_rev FROM lm_catalog.head);
    ASSERT (SELECT count(*)=3 FROM lm_catalog.release);

    BEGIN
        ASSERT lm_catalog.stage(third_rev,t+interval '3 minutes',rows,3,3,50000);
        RAISE EXCEPTION 'interrupt' USING ERRCODE='P0016';
    EXCEPTION WHEN SQLSTATE 'P0016' THEN NULL;
    END;
    ASSERT NOT EXISTS (SELECT FROM lm_catalog.snapshot WHERE revision=third_rev);
    ASSERT (SELECT revision=second_rev FROM lm_catalog.head);
    ASSERT lm_catalog.stage(third_rev,t+interval '3 minutes',rows,3,3,50000);
    ASSERT (SELECT bool_and(revision=second_rev) FROM lm_catalog.project(t+interval '5 minutes'));
    ASSERT NOT lm_catalog.publish(third_rev,first_rev);
    ASSERT lm_catalog.publish(third_rev,second_rev);
    ASSERT (SELECT count(*)=3 FROM lm_catalog.release);
    SELECT * INTO stats FROM lm_catalog.counts(t+interval '5 minutes');
    ASSERT (stats.products,stats.releases,stats.installable,stats.verified,stats.missing_references)=(2,3,2,1,1);
    ASSERT NOT EXISTS (
        SELECT publisher,product_id,version,transport,artifact_digest
        FROM jsonb_to_recordset(rows) AS r(publisher text,product_id text,version text,transport text,artifact_digest text)
        EXCEPT SELECT publisher,product_id,version,transport,artifact_digest
        FROM lm_catalog.project(t+interval '5 minutes')
    );
    -- A valid proof reference for another release never transfers a badge.
    rev := repeat('f',40);
    ASSERT lm_catalog.stage(rev,t+interval '6 minutes',jsonb_set(rows,'{2,proof_ref}','"proof:1.0.0"'),3,3,50000);
    ASSERT lm_catalog.publish(rev,third_rev);
    ASSERT (SELECT status='untested' AND missing_reference AND proof_ref IS NULL
            FROM lm_catalog.project(t+interval '7 minutes') WHERE version='2.0.0');
    ASSERT lm_catalog.publish(second_rev,rev,true);
    ASSERT (SELECT revision=second_rev FROM lm_catalog.head);
END $test$;
