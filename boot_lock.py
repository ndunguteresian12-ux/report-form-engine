"""Startup table checks: one worker at a time, and retried if the database reports a deadlock."""
import logging
import time

from psycopg2 import errors

from shared import get_db_connection


def run_safely(bootstrap, attempts=5):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(727001);")  # other workers wait here
        conn.commit()
        try:
            for attempt in range(1, attempts + 1):
                try:
                    return bootstrap()
                except (errors.DeadlockDetected, errors.LockNotAvailable):
                    if attempt == attempts:
                        raise
                    logging.warning("Startup check hit a database lock; retry %s", attempt)
                    time.sleep(3 * attempt)
        finally:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(727001);")
            conn.commit()
