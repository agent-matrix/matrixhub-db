"""The evidence loader accepts only an unchanged, accepted calibration of the exact artifact.

Set LM_EVIDENCE_TEST_URL to an empty local PostgreSQL database to exercise the real schema.
"""
import hashlib
import importlib.util
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("load_evidence", ROOT / "scripts/load_evidence.py")
loader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loader)
NOW = datetime.now(timezone.utc)


def record(**changes):
    body = {**loader.PROFILE, "run_id": "run_1", "trace_id": "t", "verified_at": (NOW - timedelta(minutes=5)).isoformat(),
            "evidence_digest": "sha256:e", "reviewer": "owner", "reviewed_at": NOW.isoformat(), **changes}
    return dict(body, digest="sha256:" + hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest())


RELEASE = {"publisher": "io.github.ruslanmv", "product_id": "hello-mcp", "version": "0.1.0", "transport": "stdio",
           "artifact_digest": loader.SOURCE, "manifest_path": "servers/hello-mcp/manifest.json",
           "server_name": "io.github.ruslanmv/hello-mcp", "installable": True}
ARGS = ["--calibration", "x", "--release", "x", "--entity-uid", "mcp_server:hello-mcp@0.1.0", "--content-hash", "b" * 64,
        "--catalog-revision", "a" * 40, "--runtime", "python-3.11", "--approve-publication", "owner",
        "--consent-until", (NOW + timedelta(days=20)).date().isoformat()]


class LoaderTests(unittest.TestCase):
    def test_only_an_unchanged_recent_reviewed_pass(self):
        loader.check_calibration(record(), NOW)
        changed = dict(record(), reviewer="someone")
        bad = [changed, record(verdict="fail"), record(revision="c" * 40), record(reviewer=""), record(publication_eligible=True),
               record(reviewer="isolated-stdio-oracle"), record(verified_at=(NOW - timedelta(days=2)).isoformat()),
               record(verified_at=(NOW + timedelta(hours=1)).isoformat())]
        for item in bad:
            with self.subTest(item=item), self.assertRaises(loader.Refused):
                loader.check_calibration(item, NOW)

    def test_only_the_calibrated_artifact(self):
        loader.check_release(RELEASE)
        for change in ({"artifact_digest": "sha256:" + "0" * 64}, {"transport": "sse"}, {"extra": 1}):
            with self.assertRaises(loader.Refused):
                loader.check_release({**RELEASE, **change})

    def test_only_a_local_database(self):
        ok = "postgresql://u@127.0.0.1:5432/x"
        self.assertEqual(loader.local_url({"LM_EVIDENCE_DATABASE_URL": ok}), ok)
        for url in ("", "postgresql://u@db.example.com/x", "postgresql://u@127.0.0.1/x?host=db.example.com", "mysql://127.0.0.1/x"):
            with self.subTest(url=url), self.assertRaises(loader.Refused):
                loader.local_url({"LM_EVIDENCE_DATABASE_URL": url})

    def test_expired_consent(self):
        args = loader.parse(ARGS[:-1] + [(NOW - timedelta(days=1)).date().isoformat()])
        with self.assertRaises(loader.Refused):
            list(loader.statements(args, record(), RELEASE, NOW, NOW))

    @unittest.skipUnless(os.environ.get("LM_EVIDENCE_TEST_URL"), "LM_EVIDENCE_TEST_URL is not set")
    def test_real_schema(self):
        import psycopg
        binding = os.environ["LM_BINDING_SQL"]
        with psycopg.connect(loader.local_url({"LM_EVIDENCE_DATABASE_URL": os.environ["LM_EVIDENCE_TEST_URL"]})) as db:
            db.execute((ROOT / "scripts/reconcile_snapshot.sql").read_text())
            db.execute(Path(binding).read_text())
            db.commit()
            count = "SELECT count(*) FROM lm_catalog.proof"
            checked = loader.check_calibration(record(), NOW)
            loader.run(db, loader.parse(ARGS), record(), RELEASE, checked, NOW)
            self.assertEqual(db.execute(count).fetchone()[0], 0)   # a dry run keeps nothing
            loader.run(db, loader.parse([*ARGS, "--apply"]), record(), RELEASE, checked, NOW)
            self.assertEqual(db.execute(count).fetchone()[0], 1)
            db.execute("DROP SCHEMA lm_catalog CASCADE")


if __name__ == "__main__":
    unittest.main()
