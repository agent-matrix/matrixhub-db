#!/usr/bin/env python3
"""Measure (and optionally fix) the catalog queries behind api.matrixhub.io.

After the catalog import of 2026-12-21 the entity table grew to ~414k rows
and GET /catalog started answering HTTP 500 whenever its query needed
longer than the Hub's 3 s statement_timeout: a name filter without a type
(lower(name) LIKE '%q%' has no usable index) and listings by type (the
planner walks ix_entity_created_at and fetches rows from disk to test their
type). This script runs exactly those queries with EXPLAIN ANALYZE and
reports their real time on this database.

With --fix it then adds two indexes and refreshes the statistics:
  ix_entity_type_created_at  (type, created_at DESC)  listings and counts by type
  ix_entity_lower_name_trgm  GIN (lower(name) gin_trgm_ops)  the q= name filter
built with CREATE INDEX CONCURRENTLY (no write lock, safe while the API
runs), followed by VACUUM (ANALYZE) entity, and measures again.

Read-only unless --fix is given. Needs AIVEN_URL (or DATABASE_URL) and
psycopg. Writes a Markdown report to $GITHUB_STEP_SUMMARY when set.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time

import psycopg

API_TIMEOUT_MS = 3000          # what the Hub sets per request (src/db.py)

SEL = ("uid, type, name, version, summary, description, homepage, source_url, license, "
       "capabilities, frameworks, providers, quality_score, created_at, updated_at")
# The SQL the deployed GET /catalog issues (src/routes/catalog_list.py).
QUERIES = [
    ("type=agent: list", f"SELECT {SEL} FROM entity WHERE type = 'agent' ORDER BY created_at DESC LIMIT 30"),
    ("type=agent: count", "SELECT count(*) FROM entity WHERE type = 'agent'"),
    ("type=mcp_server: list", f"SELECT {SEL} FROM entity WHERE type = 'mcp_server' ORDER BY created_at DESC LIMIT 30"),
    ("type=mcp_server: count", "SELECT count(*) FROM entity WHERE type = 'mcp_server'"),
    ("type=tool: count", "SELECT count(*) FROM entity WHERE type = 'tool'"),
    ("no filter: count", "SELECT count(*) FROM entity"),
    ("q=weather: list", f"SELECT {SEL} FROM entity WHERE lower(name) LIKE '%weather%' ORDER BY created_at DESC LIMIT 1"),
    ("q=weather: count", "SELECT count(*) FROM entity WHERE lower(name) LIKE '%weather%'"),
    ("q=no-match: count", "SELECT count(*) FROM entity WHERE lower(name) LIKE '%zzzzqqq%'"),
]

INDEXES = [
    ("ix_entity_type_created_at",
     "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_entity_type_created_at ON entity (type, created_at DESC)"),
    ("ix_entity_lower_name_trgm",
     "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_entity_lower_name_trgm ON entity USING gin (lower(name) gin_trgm_ops)"),
]


def emit(text: str) -> None:
    """Print now and append to the run summary now (a dropped connection
    later must not lose what was already measured)."""
    print(text, flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text + "\n")


def to_libpq(u: str) -> str:
    u = re.sub(r"^postgresql\+(psycopg|asyncpg)://", "postgresql://", u)
    return re.sub(r"^postgres://", "postgresql://", u)


def measure(conn) -> list[tuple[str, float, str]]:
    out = []
    with conn.cursor() as cur:
        cur.execute("SET statement_timeout = '120s'")
        for label, sql in QUERIES:
            t0 = time.perf_counter()
            cur.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) " + sql)
            plan = [r[0] for r in cur.fetchall()]
            wall = (time.perf_counter() - t0) * 1000
            ms = next((float(m.group(1)) for line in plan
                       if (m := re.search(r"Execution Time: ([\d.]+) ms", line))), wall)
            node = next((p.strip() for p in plan if "Scan" in p), plan[0].strip())
            out.append((label, ms, re.sub(r"\s+\(cost=.*", "", node.replace("->", "").strip())))
    return out


def report(title: str, rows) -> str:
    lines = [f"### {title}", "", "| Query | Time | Within the API's 3 s limit | Plan |", "|---|---:|:---:|---|"]
    for label, ms, node in rows:
        ok = "✅" if ms < API_TIMEOUT_MS else "❌"
        lines.append(f"| {label} | {ms:,.0f} ms | {ok} | `{node}` |")
    return "\n".join(lines) + "\n"


def sizes(conn) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM entity")
        n = cur.fetchone()[0]
        cur.execute("SELECT pg_size_pretty(pg_relation_size('entity')), pg_size_pretty(pg_total_relation_size('entity')), "
                    "pg_size_pretty(pg_database_size(current_database())), pg_is_in_recovery(), "
                    "current_setting('default_transaction_read_only'), current_setting('transaction_read_only')")
        heap, total, db, recovery, ro_default, ro_now = cur.fetchone()
        cur.execute(
            "SELECT c.relname, i.indisvalid, pg_relation_size(c.oid) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE i.indrelid = 'entity'::regclass ORDER BY 3 DESC")
        idx = cur.fetchall()
        cur.execute("SELECT datname, pg_size_pretty(pg_database_size(datname)) FROM pg_database "
                    "WHERE datistemplate = false ORDER BY pg_database_size(datname) DESC")
        dbs = ", ".join(f"{d} {sz}" for d, sz in cur.fetchall())
    lines = [f"entity rows: {n:,} · table data: {heap} · table + indexes: {total} · this database: {db}",
             f"all databases: {dbs}",
             f"read-only: default_transaction_read_only={ro_default}, transaction_read_only={ro_now}, "
             f"standby (pg_is_in_recovery)={recovery}", "",
             "| Index | Size | Valid |", "|---|---:|:---:|"]
    lines += [f"| {name} | {size / 1024 / 1024:,.0f} MB | {'✅' if valid else '❌ INVALID'} |" for name, valid, size in idx]
    return "\n".join(lines) + "\n"


def invalid_indexes(conn) -> set[str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE i.indrelid = 'entity'::regclass AND NOT i.indisvalid")
        return {r[0] for r in cur.fetchall()}


def connect(url: str):
    return psycopg.connect(to_libpq(url), autocommit=True, connect_timeout=20)


def apply_fix(url: str, attempts: int = 3) -> None:
    """Build the indexes one at a time, surviving a dropped connection.

    An interrupted CREATE INDEX CONCURRENTLY leaves an INVALID index that
    queries never use and that IF NOT EXISTS would silently keep, so invalid
    leftovers of our own indexes are dropped and rebuilt.
    """
    ours = {name for name, _ in INDEXES}
    for attempt in range(1, attempts + 1):
        try:
            conn = connect(url)
            with conn.cursor() as cur:
                cur.execute("SET statement_timeout = 0")
                cur.execute("SET maintenance_work_mem = '64MB'")
                cur.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
                for name in sorted(invalid_indexes(conn) & ours):
                    emit(f"- dropping invalid leftover `{name}` from an interrupted build")
                    cur.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
                for name, sql in INDEXES:
                    t0 = time.perf_counter()
                    emit(f"- building `{name}` ...")
                    cur.execute(sql)
                    emit(f"- `{name}` ready in {time.perf_counter() - t0:.1f}s")
                t0 = time.perf_counter()
                emit("- `VACUUM (ANALYZE) entity` ...")
                cur.execute("VACUUM (ANALYZE) entity")
                emit(f"- `VACUUM (ANALYZE) entity` done in {time.perf_counter() - t0:.1f}s\n")
            conn.close()
            return
        except psycopg.OperationalError as e:
            emit(f"- ⚠️ connection lost on attempt {attempt}/{attempts}: `{str(e).splitlines()[0]}`")
            if attempt == attempts:
                raise
            time.sleep(int(os.environ.get("RETRY_WAIT", "30")) * attempt)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fix", action="store_true", help="add the indexes and VACUUM (ANALYZE) entity")
    a = ap.parse_args()
    url = os.environ.get("AIVEN_URL") or os.environ.get("DATABASE_URL")
    if not url:
        print("::error::set AIVEN_URL (or DATABASE_URL)")
        return 2
    conn = connect(url)
    emit("## Catalog query health\n")
    emit(sizes(conn))
    emit(report("Before" if a.fix else "Current", measure(conn)))
    conn.close()
    if not a.fix:
        return 0
    apply_fix(url)
    conn = connect(url)
    emit(sizes(conn))
    after = measure(conn)
    emit(report("After", after))
    left = invalid_indexes(conn)
    conn.close()
    if left:
        print(f"::error::invalid indexes remain: {', '.join(sorted(left))}")
        return 1
    if any(ms >= API_TIMEOUT_MS for _, ms, _ in after):
        print("::warning::some catalog queries still exceed the API's 3 s limit after the fix")
    return 0


if __name__ == "__main__":
    sys.exit(main())
