"""One-time copy of all data from the old database (Railway Postgres) to the new one (Supabase).

Set two Railway variables on the app service:
  OLD_DATABASE_URL = ${{Postgres.DATABASE_URL}}   (the Railway database, as a reference)
  DATABASE_URL     = the Supabase "Session pooler" connection string
On the next start the app creates the tables in Supabase, copies every row across with
Postgres COPY, checks the row counts match, records that the move is done, and only then
starts the worker. It never runs twice: the "migration" record in pipeline_state stops it.
"""

import datetime as dt
import logging
import time

import psycopg

from app import config, db

log = logging.getLogger("migrate")

TABLES = ["sellers", "keyword_cache", "serper_cache", "hunter_cache", "pipeline_state"]
# (search_profiles, search_runs and api_usage are new and start empty in a new database.)
STATUS = {"state": "idle"}   # shown on the dashboard while the copy runs


def needed():
    old = (config.OLD_DATABASE_URL or "").strip()
    if not old or old == (config.DATABASE_URL or "").strip():
        return False
    done = db.get_state("migration") or {}
    return done.get("status") != "done"


def _columns(conn, table):
    rows = conn.execute(
        """SELECT column_name FROM information_schema.columns
           WHERE table_schema = 'public' AND table_name = %s ORDER BY ordinal_position""",
        (table,),
    ).fetchall()
    return [r[0] if isinstance(r, tuple) else r["column_name"] for r in rows]


def run(delay=30):
    """Copy everything from OLD_DATABASE_URL into DATABASE_URL. Raises on any mismatch."""
    # Give Railway time to stop the previous deployment, which still writes to the old database.
    STATUS.update(state="waiting", started_at=dt.datetime.now(dt.timezone.utc).isoformat())
    time.sleep(delay)
    STATUS.update(state="copying")
    counts = {}
    with psycopg.connect(config.OLD_DATABASE_URL, autocommit=True) as src, \
            psycopg.connect(config.DATABASE_URL, autocommit=True) as dst:
        present = [t for t in TABLES if src.execute("SELECT to_regclass(%s)", (f"public.{t}",)).fetchone()[0]]
        # Start from empty tables, so a copy interrupted by a restart can simply run again.
        dst.execute("TRUNCATE " + ", ".join(TABLES))
        for i, table in enumerate(present, start=1):
            src_cols = _columns(src, table)
            dst_cols = set(_columns(dst, table))
            cols = [c for c in src_cols if c in dst_cols]
            col_list = ", ".join(f'"{c}"' for c in cols)
            total = src.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            STATUS.update(table=table, step=i, steps=len(present), total=total)
            log.info("Copying %s: %s rows", table, total)
            with src.cursor().copy(f"COPY {table} ({col_list}) TO STDOUT (FORMAT BINARY)") as out:
                with dst.cursor().copy(f"COPY {table} ({col_list}) FROM STDIN (FORMAT BINARY)") as inp:
                    for block in out:
                        inp.write(block)
            copied = dst.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            if copied != total:
                raise RuntimeError(f"{table}: copied {copied} rows but the old database has {total}")
            counts[table] = copied
            log.info("Copied %s: %s rows", table, copied)
    db.set_state("migration", {
        "status": "done",
        "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "rows": counts,
    })
    STATUS.update(state="done", rows=counts)
    log.info("Move to the new database finished: %s", counts)
    return counts


def status_message():
    s = STATUS
    if s.get("state") == "waiting":
        return "Moving data to Supabase: starting in a few seconds (the worker resumes when it's done)."
    if s.get("state") == "copying":
        return (f"Moving data to Supabase: copying {s.get('table')} ({s.get('step')} of {s.get('steps')}, "
                f"{s.get('total', 0):,} rows). The worker resumes when it's done.")
    return None
