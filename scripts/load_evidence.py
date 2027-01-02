#!/usr/bin/env python3
"""Load one reviewed calibration into a local lm_catalog schema. Dry run unless --apply.

    python scripts/load_evidence.py --calibration run.json --release release.json \\
        --entity-uid 'mcp_server:...@0.1.0' --content-hash HEX --catalog-revision COMMIT \\
        --runtime python-3.11 --approve-publication NAME --consent-until 2027-02-01 [--apply]

`run.json` comes from `python -m matrix_os pilot export RUN_ID`, which exists only after a person
accepted the run. That record is calibration only. Showing it publicly is a second, separate
decision, so the release owner must be named with --approve-publication and must limit it with
--consent-until. The proof expires after --valid-days at the latest.

The database URL is read from LM_EVIDENCE_DATABASE_URL. Only a database on this machine is
accepted. This tool never creates the schema and is not part of any workflow.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

PROFILE = {"kind": "matrix.calibration.v1", "profile": "hello-v1", "verdict": "pass",
           "verifier": "isolated-stdio-oracle", "transport": "stdio",
           "revision": "c80b16a581ae8f4114bbc55850c64e7faef2600f", "publication_eligible": False}
# The single file that the calibration executed. The release must be exactly this artifact.
SOURCE = "sha256:504ce3489a042e17f1dc1b662b72c88a9dc18a1c7f5d63e170f59658eb355210"
KEY = ("publisher", "product_id", "version", "transport", "artifact_digest")


class Refused(ValueError):
    pass


def require(ok, reason):
    if not ok:
        raise Refused(reason)


def check_calibration(record: dict, now: datetime) -> datetime:
    require(isinstance(record, dict), "the calibration is not an object")
    body = {k: v for k, v in record.items() if k != "digest"}
    digest = "sha256:" + hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
    require(record.get("digest") == digest, "the calibration record was changed")
    for key, value in PROFILE.items():
        require(type(record.get(key)) is type(value) and record[key] == value, f"unexpected {key}")
    for key in ("reviewer", "reviewed_at", "run_id", "evidence_digest"):
        require(isinstance(record.get(key), str) and record[key].strip(), f"missing {key}")
    require(record["reviewer"] != record["verifier"], "the reviewer and the verifier must differ")
    checked = datetime.fromisoformat(record["verified_at"].replace("Z", "+00:00"))
    require(checked.tzinfo is not None and checked <= now, "verified in the future")
    require(now - checked <= timedelta(days=1), "the calibration is older than one day")
    return checked


def check_release(release: dict) -> dict:
    wanted = {*KEY, "manifest_path", "server_name", "installable"}
    require(isinstance(release, dict) and set(release) == wanted, "release needs exactly: " + ", ".join(sorted(wanted)))
    require(release["transport"] == "stdio" and release["artifact_digest"] == SOURCE,
            "the release is not the artifact that was calibrated")
    return release


def statements(args, record, release, checked, now):
    """Yield (sql, parameters, expected first value or None)."""
    expires = min(checked + timedelta(days=args.valid_days), args.consent_until)
    require(now < expires, "the proof would already be expired")
    ref = "proof:hello-" + hashlib.sha256(record["run_id"].encode() + record["digest"].encode()).hexdigest()[:24]
    row = dict(release, proof_ref=ref)
    key = [release[k] for k in KEY]
    same = " AND ".join(f"{k}=%s" for k in KEY)
    yield "SELECT revision FROM lm_catalog.head FOR UPDATE", [], None
    yield ("SELECT lm_catalog.stage(%s, %s, %s::jsonb, 1, 1, 50000)",
           [args.catalog_revision, now, json.dumps([row])], True)
    yield "SELECT lm_catalog.publish(%s, %s)", [args.catalog_revision, "HEAD"], True
    yield (f"INSERT INTO lm_catalog.proof(ref, release_id, verdict, checked_at, expires_at, consent_until, runtime,"
           f" independent, publication_approved) SELECT %s, id, 'pass', %s, %s, %s, %s, true, true"
           f" FROM lm_catalog.release WHERE {same} RETURNING ref",
           [ref, checked, expires, args.consent_until, args.runtime, *key], ref)
    yield ("INSERT INTO lm_catalog.entity_binding(revision, uid, content_hash, publisher, product_id, version,"
           " transport, artifact_digest) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING uid",
           [args.catalog_revision, args.entity_uid, args.content_hash, *key], args.entity_uid)
    yield (f"SELECT status FROM lm_catalog.visible_release WHERE {same}", key, "verified")


def run(connection, args, record, release, checked, now) -> str:
    head = ref = None
    with connection.cursor() as cursor:
        for sql, values, expected in statements(args, record, release, checked, now):
            values = [head if v == "HEAD" else v for v in values]
            cursor.execute(sql, values)
            found = cursor.fetchone()
            if expected is None:
                head = found[0] if found else None
            else:
                require(found is not None and found[0] == expected, "the database refused: " + sql.split("(")[0][:60])
            if isinstance(expected, str) and expected.startswith("proof:"):
                ref = expected
    (connection.commit if args.apply else connection.rollback)()
    return ref


def parse(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--calibration", required=True, type=Path)
    parser.add_argument("--release", required=True, type=Path)
    parser.add_argument("--entity-uid", required=True)
    parser.add_argument("--content-hash", required=True)
    parser.add_argument("--catalog-revision", required=True)
    parser.add_argument("--runtime", required=True)
    parser.add_argument("--approve-publication", required=True, metavar="NAME")
    parser.add_argument("--consent-until", required=True, type=lambda v: datetime.fromisoformat(v).replace(tzinfo=timezone.utc))
    parser.add_argument("--valid-days", type=int, default=7, choices=range(1, 31), metavar="1-30")
    parser.add_argument("--apply", action="store_true", help="commit; without it everything is rolled back")
    args = parser.parse_args(argv)
    require(re.fullmatch("[0-9a-f]{40}", args.catalog_revision), "invalid catalog revision")
    require(re.fullmatch("[0-9a-f]{64}", args.content_hash), "invalid content hash")
    require(re.fullmatch(r"[a-zA-Z0-9._+/-]{1,80}", args.runtime), "invalid runtime")
    require(args.approve_publication.strip(), "name the owner who approves publication")
    return args


def local_url(env=None) -> str:
    url = (os.environ if env is None else env).get("LM_EVIDENCE_DATABASE_URL", "")
    parts = urlsplit(url)
    require(parts.scheme in ("postgresql", "postgres") and parts.hostname in ("127.0.0.1", "localhost", "::1"),
            "LM_EVIDENCE_DATABASE_URL must name a PostgreSQL database on this machine")
    require("host=" not in parts.query, "host overrides are not accepted")
    return url


def main(argv=None) -> int:
    try:
        args, now = parse(argv), datetime.now(timezone.utc)
        record = json.loads(args.calibration.read_text())
        checked = check_calibration(record, now)
        release = check_release(json.loads(args.release.read_text()))
        url = local_url()
        import psycopg
        try:
            with psycopg.connect(url) as connection:
                ref = run(connection, args, record, release, checked, now)
        except psycopg.Error as exc:
            raise Refused(f"the database refused: {str(exc).splitlines()[0]}") from exc
    except (Refused, OSError, json.JSONDecodeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(f"{'loaded' if args.apply else 'dry run, nothing kept'}: {ref} approved by {args.approve_publication}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
