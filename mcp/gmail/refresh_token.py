#!/usr/bin/env python3
"""Proactively refresh Gmail OAuth access token.

Run via cron every hour. Refreshes the access token silently if it's
expired or about to expire (within 10 minutes). Exits non-zero and
prints to stderr if the refresh token itself is revoked (requires
manual re-auth via auth.py on a machine with a browser).
"""

import os
import sys
from datetime import datetime, timezone, timedelta

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google.auth.exceptions import RefreshError

CONFIG_DIR = os.environ.get("GMAIL_CONFIG_DIR", os.path.expanduser("~/.gmail-mcp"))
TOKEN_PATH = os.environ.get("GMAIL_TOKEN_PATH", os.path.join(CONFIG_DIR, "token.json"))

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/tasks",
    "https://www.googleapis.com/auth/contacts.readonly",
]

REFRESH_THRESHOLD = timedelta(minutes=10)


def main():
    if not os.path.exists(TOKEN_PATH):
        print(f"ERROR: No token at {TOKEN_PATH}. Run auth.py first.", file=sys.stderr)
        sys.exit(1)

    creds = Credentials.from_authorized_user_file(TOKEN_PATH, SCOPES)

    if not creds.refresh_token:
        print("ERROR: No refresh token. Run auth.py to re-authenticate.", file=sys.stderr)
        sys.exit(1)

    expiry = creds.expiry
    if expiry and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    needs_refresh = (
        not creds.valid
        or (expiry and expiry - datetime.now(timezone.utc) < REFRESH_THRESHOLD)
    )

    if not needs_refresh:
        print(f"Token OK, expires {creds.expiry.isoformat()}")
        return

    try:
        creds.refresh(Request())
        with open(TOKEN_PATH, "w") as f:
            f.write(creds.to_json())
        os.chmod(TOKEN_PATH, 0o600)
        print(f"Token refreshed, new expiry: {creds.expiry.isoformat()}")
    except RefreshError as e:
        print(f"ERROR: Refresh token revoked — re-auth required via auth.py: {e}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
