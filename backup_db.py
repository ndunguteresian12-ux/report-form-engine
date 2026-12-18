#!/usr/bin/env python3
"""
Dumps the Elimu Hub Neon Postgres database and uploads the result to
Supabase Storage. Run daily via GitHub Actions (scheduled), or on-demand
via the "Backup Now" button in the Super Admin Portal (which triggers this
same workflow through GitHub's API).

Required environment variables (set as GitHub Secrets):
    DATABASE_URL        - the same Neon connection string Render uses
    SUPABASE_URL         - same value as in Render's env vars
    SUPABASE_SECRET_KEY  - the Supabase SECRET/service_role key (not the
                            publishable/anon key — it needs write access)
"""
import os
import subprocess
import datetime
import sys

from supabase import create_client

DATABASE_URL = os.environ["DATABASE_URL"]
SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_SECRET_KEY"]
BUCKET_NAME = "db-backups"
RETENTION_DAYS = 14  # older backups are automatically deleted to avoid unbounded storage growth
MIN_BACKUPS_TO_KEEP = 7  # the newest backups are never deleted, however old they are


def main():
    timestamp = datetime.datetime.utcnow().strftime("%Y-%m-%d_%H-%M-%S")
    filename = f"backup_{timestamp}.sql"
    filepath = f"/tmp/{filename}"

    print(f"Dumping database to {filepath} ...")
    result = subprocess.run(
        ["pg_dump", DATABASE_URL, "-f", filepath, "--no-owner", "--no-acl"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print("pg_dump FAILED:", result.stderr, file=sys.stderr)
        raise SystemExit(1)

    dump_size = os.path.getsize(filepath)
    if dump_size < 100:
        # A near-empty file almost certainly means pg_dump silently failed
        # to connect rather than genuinely producing an empty database —
        # better to fail loudly here than upload a useless "backup".
        print(f"Dump file is suspiciously small ({dump_size} bytes) — treating as a failure.", file=sys.stderr)
        raise SystemExit(1)

    print(f"Dump successful ({dump_size:,} bytes). Uploading to Supabase ...")
    supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
    with open(filepath, "rb") as f:
        data = f.read()

    supabase.storage.from_(BUCKET_NAME).upload(
        path=filename,
        file=data,
        file_options={"content-type": "application/sql"},
    )
    print(f"Uploaded '{filename}' to Supabase bucket '{BUCKET_NAME}'.")

    # Clean up old backups so storage doesn't grow forever. The newest
    # MIN_BACKUPS_TO_KEEP are always kept, so a long gap in backups can never
    # leave the bucket with nothing but today's file.
    try:
        existing = supabase.storage.from_(BUCKET_NAME).list()
        cutoff = datetime.datetime.utcnow() - datetime.timedelta(days=RETENTION_DAYS)
        backups = sorted(
            (item.get("name", "") for item in existing
             if item.get("name", "").startswith("backup_") and item.get("name", "").endswith(".sql")),
            reverse=True,  # timestamped names sort newest first
        )
        deleted_count = 0
        for name in backups[MIN_BACKUPS_TO_KEEP:]:
            try:
                date_part = name.replace("backup_", "").replace(".sql", "")
                file_date = datetime.datetime.strptime(date_part, "%Y-%m-%d_%H-%M-%S")
            except ValueError:
                continue
            if file_date < cutoff:
                supabase.storage.from_(BUCKET_NAME).remove([name])
                deleted_count += 1
        if deleted_count:
            print(f"Cleaned up {deleted_count} backup(s) older than {RETENTION_DAYS} days.")
    except Exception as e:
        # Cleanup failing must never fail the whole backup job — today's
        # backup already succeeded and is safely uploaded by this point.
        print(f"Cleanup step failed (non-fatal, today's backup is still safe): {e}")

    os.remove(filepath)
    print("Done.")


if __name__ == "__main__":
    main()