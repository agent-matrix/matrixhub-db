"""Run the SQL suite in a disposable, socket-free PostgreSQL backend."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def from_catalog(root):
    """Use only the synthetic release builder in the pinned LM-015 checkout."""
    sys.path.insert(0, str(root / "scripts"))
    from test_maintained_overlay import Overlay

    case = Overlay()
    try:
        case.setUp()
        third = case.add_release("maps", "1.0.0")
        case.enroll(case.old, case.new, third)
        case.refresh()
        result = case.read()
        if result["rejected"] or len(result["eligible"]) != 3:
            raise ValueError("unexpected enrollment fixture")
        rows = []
        for entry in result["eligible"]:
            fields = (
                "publisher",
                "product_id",
                "version",
                "transport",
                "artifact_digest",
                "manifest_path",
            )
            row = {k: entry[k] for k in fields}
            manifest = json.loads((case.root / row["manifest_path"]).read_text())
            row["server_name"] = manifest["name"]
            row["installable"] = row["product_id"] == "weather"
            row["proof_ref"] = (
                None if not row["installable"] else "proof:" + row["version"]
            )
            rows.append(row)
        return rows
    finally:
        case.doCleanups()


def main():
    batch = json.loads((ROOT / "tests/fixtures/lm_catalog.json").read_text())
    if checkout := os.environ.get("LM_CATALOG_ROOT"):
        if from_catalog(Path(checkout).resolve()) != batch:
            raise RuntimeError("LM-015 export differs from the checked fixture")
        print("LM-015 export matches all three release identities")
    else:
        print("Using frozen fixture only. LM-015 checkout comparison skipped.")
    sql = (ROOT / "scripts/reconcile_snapshot.sql").read_text()
    tests = (ROOT / "tests/living_matrix_reconcile.sql").read_text()
    literal = json.dumps(batch, allow_nan=False).replace("'", "''")
    statements = [
        "BEGIN;",
        "SET LOCAL plpgsql.check_asserts = on;",
        sql,
        "CREATE TEMP TABLE fixture AS SELECT '" + literal + "'::jsonb AS batch;",
        tests,
        "ROLLBACK;",
        "SELECT CASE WHEN to_regclass('lm_catalog.visible_release') IS NULL THEN 'rolled back' ELSE 'unexpected schema' END AS result;",
    ]
    # In single-user -j mode a blank line after a semicolon terminates input.
    script = (
        "\n\n".join(
            "\n".join(line for line in s.splitlines() if line.strip())
            for s in statements
        )
        + "\n\n"
    )
    with tempfile.TemporaryDirectory(prefix="lm016-") as directory:
        data = Path(directory) / "cluster"
        env = {
            "PATH": os.environ["PATH"],
            "HOME": directory,
            "LANG": "C",
            "TMPDIR": directory,
        }
        subprocess.run(
            [
                "initdb",
                "-D",
                str(data),
                "--no-locale",
                "-E",
                "UTF8",
                "--auth-host=reject",
                "--auth-local=reject",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            env=env,
            timeout=60,
        )
        result = subprocess.run(
            ["postgres", "--single", "-j", "-D", str(data), "postgres"],
            input=script,
            check=False,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=60,
        )
        if (
            result.returncode
            or 'result = "rolled back"' not in result.stdout
            or any(s in result.stdout for s in ("ERROR:", "FATAL:", "PANIC:"))
        ):
            raise RuntimeError(result.stdout)
        print("PostgreSQL assertions passed. The review transaction rolled back.")


if __name__ == "__main__":
    main()
