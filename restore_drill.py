"""Downloads the newest backup and restores it into a throwaway database, then counts rows.
Prints only table names and counts, never data."""
import gzip
import os
import subprocess
import sys

from supabase import create_client

bucket = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SECRET_KEY"]).storage.from_("db-backups")
names = sorted(i["name"] for i in bucket.list(path="", options={"limit": 1000}) if i["name"].startswith("backup_"))
if not names:
    sys.exit("DRILL FAILED: there is no backup in the bucket.")
newest = names[-1]
print("Restoring", newest)
data = bucket.download(newest)
sql = gzip.decompress(data) if newest.endswith(".gz") else data
psql = ["docker", "exec", "-i", "drill", "psql", "-U", "postgres", "-v", "ON_ERROR_STOP=1",
        "-v", "VERBOSITY=sqlstate", "-q"]
done = subprocess.run(psql, input=sql, capture_output=True)
if done.returncode:
    sys.exit("DRILL FAILED while restoring: " + done.stderr.decode(errors="replace")[-300:])
for table in ("schools", "users", "students", "student_scores"):
    out = subprocess.run(psql + ["-tA", "-c", f"SELECT COUNT(*) FROM {table}"], capture_output=True, text=True)
    count = int(out.stdout.strip() or 0)
    print(f"{table}: {count:,}")
    if not count:
        sys.exit(f"DRILL FAILED: {table} is empty after restoring.")
print("DRILL PASSED")
