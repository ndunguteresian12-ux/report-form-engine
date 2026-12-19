#!/usr/bin/env python3
"""
Dumps the Elimu Hub Neon Postgres database, compresses it, uploads it to
Supabase Storage, and CHECKS that the backup is real. Run daily via GitHub
Actions (scheduled), or on-demand via the "Backup Now" button in the Super
Admin Portal (which triggers this same workflow through GitHub's API).

Required environment variables (set as GitHub Secrets, names must match):
    DATABASE_URL         - Neon connection string (use the DIRECT one, not "-pooler")
    SUPABASE_URL         - same value as in Render's env vars
    SUPABASE_SECRET_KEY  - the Supabase SECRET/service_role key (not the
                           publishable/anon key — it needs write access)

Every run prints how many rows of each table it saved, so you can see at a
glance that the backup holds your real data.
"""
import os
import re
import gzip
import shutil
import subprocess
import datetime
import sys

BUCKET_NAME = "db-backups"
RETENTION_DAYS = 14       # backups older than this are deleted...
MIN_BACKUPS_TO_KEEP = 7   # ...but the newest backups are always kept, however old
NAME_RE = re.compile(r"^backup_(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})\.sql(\.gz)?$")


def fail(message):
    print(f"BACKUP FAILED: {message}", file=sys.stderr)
    raise SystemExit(1)


def read_settings():
    names = ["DATABASE_URL", "SUPABASE_URL", "SUPABASE_SECRET_KEY"]
    missing = [n for n in names if not os.environ.get(n, "").strip()]
    if missing:
        fail("these GitHub secrets are missing or empty: " + ", ".join(missing) +
             ". Add them under Settings > Secrets and variables > Actions, with exactly these names.")
    return [os.environ[n].strip() for n in names]


def count_rows(sql_path):
    """Rows saved per table, read from the COPY blocks of a plain-text pg_dump."""
    counts, table = {}, None
    with open(sql_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if table is None:
                if line.startswith("COPY "):
                    table = line.split()[1]
                    counts[table] = 0
            elif line.startswith("\\."):
                table = None
            else:
                counts[table] += 1
    return counts


def main():
    database_url, supabase_url, supabase_key = read_settings()
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    stamp = now.strftime("%Y-%m-%d_%H-%M-%S")
    sql_path = f"/tmp/backup_{stamp}.sql"
    gz_name = f"backup_{stamp}.sql.gz"
    gz_path = f"/tmp/{gz_name}"

    # 1. Dump
    print("Dumping database ...", flush=True)
    result = subprocess.run(["pg_dump", database_url, "-f", sql_path, "--no-owner", "--no-acl"],
                            capture_output=True, text=True)
    if result.returncode != 0:
        fail("pg_dump error: " + result.stderr.strip()[-1500:])
    raw_size = os.path.getsize(sql_path)

    # 2. Prove the dump holds real data, not just empty tables
    counts = count_rows(sql_path)
    total_rows = sum(counts.values())
    print(f"Dump is {raw_size:,} bytes: {len(counts)} tables hold data blocks, {total_rows:,} rows in total.")
    for table, n in sorted(counts.items(), key=lambda kv: -kv[1])[:15]:
        print(f"    {table}: {n:,} rows")
    if total_rows == 0:
        fail("the dump contains no data rows. DATABASE_URL probably points at an empty or wrong database. "
             "Compare it with the one Render uses.")

    # 3. Compress (smaller upload, stays under storage file-size limits)
    with open(sql_path, "rb") as src, gzip.open(gz_path, "wb", compresslevel=9) as dst:
        shutil.copyfileobj(src, dst)
    os.remove(sql_path)
    gz_size = os.path.getsize(gz_path)
    print(f"Compressed to {gz_size:,} bytes. Uploading '{gz_name}' to bucket '{BUCKET_NAME}' ...", flush=True)

    # 4. Upload
    try:
        from supabase import create_client
        client = create_client(supabase_url, supabase_key)
        bucket = client.storage.from_(BUCKET_NAME)
        with open(gz_path, "rb") as f:
            bucket.upload(path=gz_name, file=f.read(), file_options={"content-type": "application/gzip"})
    except Exception as exc:
        fail(f"upload to Supabase failed: {exc}")

    # 5. Confirm the file really is in the bucket
    try:
        listing = bucket.list(path="", options={"limit": 1000})
        if gz_name not in [item.get("name") for item in listing]:
            fail(f"'{gz_name}' is not in the bucket after upload.")
        print(f"Verified: '{gz_name}' is in the bucket.")
    except SystemExit:
        raise
    except Exception as exc:
        print(f"Warning: could not list the bucket to double-check the upload ({exc}). The upload itself reported success.")
        listing = []

    # 6. Tidy old backups. The newest MIN_BACKUPS_TO_KEEP are never deleted,
    #    so a long gap in backups can never leave the bucket empty.
    try:
        names = sorted((i.get("name", "") for i in listing if NAME_RE.match(i.get("name", ""))), reverse=True)
        cutoff = now - datetime.timedelta(days=RETENTION_DAYS)
        old = [n for n in names[MIN_BACKUPS_TO_KEEP:]
               if datetime.datetime.strptime(NAME_RE.match(n).group(1), "%Y-%m-%d_%H-%M-%S") < cutoff]
        if old:
            bucket.remove(old)
            print(f"Removed {len(old)} backup(s) older than {RETENTION_DAYS} days.")
    except Exception as exc:
        print(f"Cleanup step failed (non-fatal, today's backup is safe): {exc}")

    os.remove(gz_path)
    print("Done.")


if __name__ == "__main__":
    main()