"""Container entry point: start the API, keeping the demo usable if the configured database is gone.

Normal case: the PostgreSQL named by CLARITY_DATABASE_URL / DATABASE_URL answers, and uvicorn starts against it.

If it does not answer (expired, suspended, deleted, or the setting is wrong), a PostgreSQL bundled in the image is started
inside this container and used instead. Accounts, scans and reports saved there are LOST on every restart or redeploy, so:
  * /health says `database_storage: temporary`, and the log says why;
  * the configured database is never written to or migrated from here;
  * once it answers again, a restart (or redeploy) goes back to it.
Set CLARITY_TEMPORARY_DB=0 to turn this off.
"""
import glob
import os
import shutil
import subprocess
import sys
import time

import psycopg

TRIES = int(os.environ.get("CLARITY_DB_TRIES", "4"))
PG_DATA = os.environ.get("CLARITY_PG_DATA", "/var/lib/clarity-pg")
PG_SOCKET = os.environ.get("CLARITY_PG_SOCKET", "/tmp/clarity-pg-socket")


def log(msg):
    print(f"[start] {msg}", flush=True)


def configured_database_answers():
    dsn = os.environ.get("CLARITY_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not dsn:
        log("no DATABASE_URL is set")
        return False
    for attempt in range(1, TRIES + 1):
        try:
            with psycopg.connect(dsn, connect_timeout=10) as c:
                c.execute("SELECT 1")
            return True
        except Exception as e:  # any failure means "not usable right now"
            log(f"configured database did not answer (try {attempt}/{TRIES}): {type(e).__name__}")
            if attempt < TRIES:
                time.sleep(5)
    return False


def start_temporary_database():
    """Start the bundled PostgreSQL on a local socket only. Returns its connection string."""
    bins = os.environ.get("CLARITY_PG_BIN") or next(iter(sorted(glob.glob("/usr/lib/postgresql/*/bin"), reverse=True)), "")
    if not bins:
        raise RuntimeError("PostgreSQL is not installed in this image")
    # PostgreSQL refuses to run as root
    as_postgres = ["runuser", "-u", "postgres", "--"] if os.geteuid() == 0 else []

    os.makedirs(PG_SOCKET, exist_ok=True)
    if as_postgres:
        shutil.chown(PG_SOCKET, "postgres", "postgres")
    if not os.path.exists(os.path.join(PG_DATA, "PG_VERSION")):
        os.makedirs(PG_DATA, exist_ok=True)
        if as_postgres:
            shutil.chown(PG_DATA, "postgres", "postgres")
        subprocess.run(as_postgres + [f"{bins}/initdb", "-D", PG_DATA, "-U", "clarity", "--auth=trust", "--encoding=UTF8"],
                       check=True)

    # small footprint: this shares a 512 MB instance with the API
    options = (f"-k {PG_SOCKET} -c listen_addresses='' -c shared_buffers=16MB -c max_connections=20 -c work_mem=2MB "
               "-c maintenance_work_mem=16MB -c synchronous_commit=off -c autovacuum_max_workers=1 -c jit=off")
    subprocess.run(as_postgres + [f"{bins}/pg_ctl", "-D", PG_DATA, "-l", os.path.join(PG_SOCKET, "postgres.log"),
                                  "-o", options, "-w", "-t", "180", "start"], check=True)
    return f"postgresql://clarity@/postgres?host={PG_SOCKET}"


def main():
    if os.environ.get("CLARITY_TEMPORARY_DB", "1") != "0" and not configured_database_answers():
        try:
            os.environ["CLARITY_DATABASE_URL"] = start_temporary_database()
            os.environ["CLARITY_DATABASE_IS_TEMPORARY"] = "1"
            log("=" * 72)
            log("USING A TEMPORARY DATABASE inside this container. Data is lost on every restart or redeploy.")
            log("Restore or replace the configured database (DATABASE_URL), then restart this service.")
            log("=" * 72)
        except Exception as e:
            log(f"could not start the temporary database: {e}")
    os.execv(sys.executable, [sys.executable, "-m", "uvicorn", "backend.main:app",
                              "--host", "0.0.0.0", "--port", os.environ.get("PORT", "8010")])


if __name__ == "__main__":
    main()
