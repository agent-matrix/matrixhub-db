# Offline catalog reconciliation

The existing entity counts describe rows by type. The isolated review schema tracks products and releases separately. Nothing in host initialization or hosted synchronization invokes this script.

## Review locally

Use an unprivileged account with PostgreSQL 16 `initdb` and `postgres` on PATH. Set `LM_CATALOG_ROOT` to a trusted checkout of [catalog #105 at ba8841e](https://github.com/agent-matrix/catalog/pull/105) to regenerate the three synthetic release identities and compare them to the frozen fixture. Run `python3 tests/check_living_matrix.py`. With no checkout the runner reports the skipped export comparison and still tests the frozen fixture.

The runner creates a private temporary data directory, rejects socket authentication, invokes the standalone backend without a network listener and rolls back the review transaction. It accepts no database URL. The SQL is for a fresh fixture database. Do not add it to host bootstrap.

## Snapshot flow

1. Normalize the index with a trusted manifest resolver. Supply publisher, product ID, exact version, transport and artifact digest from the catalog release key. Supply the actual manifest path and independently resolved server name, install support and optional proof reference. The fixture derives support and proof links synthetically. Enrollment alone does not establish either.
2. Stage one immutable batch with its 40-character source revision, observation timestamp, independently expected row count and finite row and serialized-byte budgets. The byte limit is an input precheck. It is not a storage forecast. A changed batch under the same revision fails. A malformed identity quarantines the candidate as a whole. Preserve the ordinal and reason for diagnosis.
3. Only a separate trusted reviewer may populate `lm_catalog.proof`. Keep that write capability separate from ingestion. A proof must match the release, have independent review, publication approval and current consent. Revoked or unrelated proof contributes no verified badge.
4. Commit staging, then use `lm_catalog.publish(candidate, expected_head)` in a short transaction. Check its boolean result. A false result leaves the previous pointer unchanged. An interrupted or superseded publisher must reconcile before retrying.
5. The Hub can read `lm_catalog.visible_release` in a single statement. For repeatable offline checks use `lm_catalog.project(as_of)` and `lm_catalog.counts(as_of)` with a fixed UTC instant. A missing proof keeps discovery available. A query failure is distinct from an empty result.
6. Roll back with `lm_catalog.publish(previous, current, true)` after checking the expected pointer. Keep release identities, staged diagnostics and evidence. No automatic promotion, production grants or hosted writes are included.

## Load one reviewed calibration locally

`scripts/load_evidence.py` connects an accepted Matrix OS pilot run to this schema, so the Hub can show it. It is a dry run unless `--apply` is given, accepts only a PostgreSQL database on the same machine and is part of no workflow.

1. Apply `reconcile_snapshot.sql` and the Hub's `catalog_evidence_binding.sql` to a local database that holds the Hub's entities.
2. Export an accepted run with `python -m matrix_os pilot export RUN_ID`.
3. Describe the release in a JSON file with the five key fields, `manifest_path`, `server_name` and `installable`. Its artifact digest must be the file that was calibrated.
4. Run the loader with the entity's `uid` and `content_hash`. Name the release owner with `--approve-publication` and limit the consent with `--consent-until`.
5. Start the Hub with `CATALOG_EVIDENCE_ENABLED=true`. The website's docs chat shows the result with `MATRIX_DOCS_EVIDENCE=1`.

The calibration itself stays marked as not eligible for publication. The owner's approval is a second decision for a local review. Publishing calibrations on the live site would need a change to the curation rules in the catalog first.
