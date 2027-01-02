"""Safety catch for the staging copy. Does nothing unless APP_ENV=staging."""
import os

# Anything here could message a real parent, take real money or touch live files.
LIVE_ONLY = ["CELCOM_API_KEY", "ANDROID_GATEWAY_PASSWORD", "RESEND_API_KEY", "PAYSTACK_SECRET_KEY",
             "MPESA_CONSUMER_SECRET", "SUPABASE_KEY", "SUPABASE_SECRET_KEY", "SUPABASE_SERVICE_ROLE_KEY", "GITHUB_PAT"]


def check_staging():
    if os.getenv("APP_ENV", "").strip().lower() != "staging":
        return
    found = [n for n in LIVE_ONLY if os.getenv(n, "").strip()]
    if found:
        raise RuntimeError("Staging refused to start. Remove these settings from the staging service: " + ", ".join(found))
