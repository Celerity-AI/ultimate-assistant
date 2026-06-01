#!/usr/bin/env python3
"""Gmail MCP - OAuth Authentication Helper.

Run this script once to authenticate with your Google account.
It opens a browser window for Google OAuth consent, then saves
the token to ~/.gmail-mcp/token.json for the MCP server to use.

Usage:
    python auth.py                          # Uses ~/.gmail-mcp/credentials.json
    python auth.py --creds /path/to/creds   # Custom credentials path
"""

import argparse
import os
import stat
import sys

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/tasks",
    "https://www.googleapis.com/auth/contacts.readonly",
]

CONFIG_DIR = os.environ.get("GMAIL_CONFIG_DIR", os.path.expanduser("~/.gmail-mcp"))
TOKEN_PATH = os.path.join(CONFIG_DIR, "token.json")
CREDS_PATH = os.path.join(CONFIG_DIR, "credentials.json")


def authenticate(creds_path: str = CREDS_PATH, token_path: str = TOKEN_PATH) -> Credentials:
    """Run OAuth flow and save token.

    If a valid token already exists, refreshes it if needed.
    Otherwise, opens browser for user consent.
    """
    os.makedirs(os.path.dirname(token_path), exist_ok=True)

    creds = None
    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            print("Refreshing expired token...", file=sys.stderr)
            creds.refresh(Request())
        else:
            if not os.path.exists(creds_path):
                print(
                    f"Error: OAuth credentials file not found at {creds_path}\n"
                    f"Download it from Google Cloud Console > APIs & Services > Credentials\n"
                    f"and save it as {creds_path}",
                    file=sys.stderr,
                )
                sys.exit(1)

            print("Opening browser for Google OAuth consent...", file=sys.stderr)
            flow = InstalledAppFlow.from_client_secrets_file(creds_path, SCOPES)
            creds = flow.run_local_server(port=0)

        # Save token with restricted permissions
        with open(token_path, "w") as f:
            f.write(creds.to_json())
        os.chmod(token_path, stat.S_IRUSR | stat.S_IWUSR)  # 600
        print(f"Token saved to {token_path} (permissions: 600)", file=sys.stderr)

    return creds


def main():
    parser = argparse.ArgumentParser(description="Authenticate Gmail MCP server")
    parser.add_argument(
        "--creds",
        default=CREDS_PATH,
        help=f"Path to OAuth credentials JSON (default: {CREDS_PATH})",
    )
    parser.add_argument(
        "--token",
        default=TOKEN_PATH,
        help=f"Path to save auth token (default: {TOKEN_PATH})",
    )
    args = parser.parse_args()

    creds = authenticate(creds_path=args.creds, token_path=args.token)
    print(f"Authenticated successfully. Scopes: {creds.scopes}", file=sys.stderr)


if __name__ == "__main__":
    main()
