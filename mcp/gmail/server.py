#!/usr/bin/env python3
"""Gmail MCP Server - Custom, minimal, auditable.

A Model Context Protocol server for Gmail, Google Calendar, Drive, Tasks, and People.
Scopes: gmail.modify + gmail.send + calendar.events + drive.readonly + tasks + contacts.readonly.

Tools:
    - search_emails: Search Gmail with query syntax
    - get_email: Get full content of an email by ID
    - download_attachment: Download an email attachment to disk
    - send_email: Send an email (supports file attachments)
    - create_draft: Create a draft (for review before sending, supports file attachments)
    - reply_email: Reply to an email (stays in same thread)
    - reply_draft: Create a draft reply (for review before sending)
    - mark_as_read: Mark one or more emails as read
    - mark_as_unread: Mark one or more emails as unread
    - get_today_schedule: Get today's full calendar schedule
    - list_events: List upcoming calendar events
    - create_event: Create a calendar event
    - update_event: Update an existing calendar event
    - delete_event: Delete a calendar event
    - search_drive: Search files in Google Drive
    - get_drive_file: Get metadata and content of a Drive file
    - list_tasks: List tasks from a task list
    - create_task: Create a new task
    - batch_create_tasks: Create multiple tasks at once
    - create_subtask: Create a subtask under a parent task
    - list_subtasks: List all subtasks for a parent task
    - complete_task: Mark a task as completed
    - search_contacts: Search Google Contacts by name or email
"""

import base64
import logging
import mimetypes
import os
import sys
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "shared"))

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
import http_runner
from mcp.server.fastmcp import FastMCP
from security import RateLimiter, validate_email_address, validate_subject, wrap_untrusted_content

# --- Configuration -----------------------------------------------------------

CONFIG_DIR = os.environ.get(
    "GMAIL_CONFIG_DIR",
    os.path.expanduser("~/.gmail-mcp"),
)

TOKEN_PATH = os.environ.get(
    "GMAIL_TOKEN_PATH",
    os.path.join(CONFIG_DIR, "token.json"),
)

SIGNATURE_PATH = os.path.join(CONFIG_DIR, "signature.txt")

DEFAULT_CALENDAR_ID = os.environ.get(
    "GMAIL_DEFAULT_CALENDAR_ID",
    "6e7e891bc3b7f4aa88220b85f33306f82a67fad570adbdfa5630fcf195832351@group.calendar.google.com",
)

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/tasks",
    "https://www.googleapis.com/auth/contacts.readonly",
]

# Logging to stderr only (stdout is reserved for MCP JSON-RPC)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("gmail-mcp")

# --- Gmail Service -----------------------------------------------------------


def get_gmail_service():
    """Build and return an authenticated Gmail API service."""
    if not os.path.exists(TOKEN_PATH):
        raise RuntimeError(
            f"No auth token found at {TOKEN_PATH}. "
            f"Run 'python auth.py' first to authenticate."
        )

    creds = Credentials.from_authorized_user_file(TOKEN_PATH, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                # Save refreshed token
                with open(TOKEN_PATH, "w") as f:
                    f.write(creds.to_json())
                logger.info("Token refreshed successfully")
            except RefreshError:
                raise RuntimeError(
                    "Token expired and refresh failed. "
                    "Run 'python auth.py' to re-authenticate."
                )
        else:
            raise RuntimeError(
                "Token is invalid. Run 'python auth.py' to re-authenticate."
            )

    return build("gmail", "v1", credentials=creds)


def get_calendar_service():
    """Build and return an authenticated Google Calendar API service."""
    if not os.path.exists(TOKEN_PATH):
        raise RuntimeError(f"No auth token found at {TOKEN_PATH}. Run 'python auth.py' first.")

    creds = Credentials.from_authorized_user_file(TOKEN_PATH, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                with open(TOKEN_PATH, "w") as f:
                    f.write(creds.to_json())
            except RefreshError:
                raise RuntimeError("Token expired. Run 'python auth.py' to re-authenticate.")
        else:
            raise RuntimeError("Token invalid. Run 'python auth.py' to re-authenticate.")

    return build("calendar", "v3", credentials=creds)


def _get_creds() -> "Credentials":
    """Load and refresh credentials (shared helper)."""
    if not os.path.exists(TOKEN_PATH):
        raise RuntimeError(f"No auth token found at {TOKEN_PATH}. Run 'python auth.py' first.")
    creds = Credentials.from_authorized_user_file(TOKEN_PATH, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                with open(TOKEN_PATH, "w") as f:
                    f.write(creds.to_json())
            except RefreshError:
                raise RuntimeError("Token expired. Run 'python auth.py' to re-authenticate.")
        else:
            raise RuntimeError("Token invalid. Run 'python auth.py' to re-authenticate.")
    return creds


def get_drive_service():
    """Build and return an authenticated Google Drive API service."""
    return build("drive", "v3", credentials=_get_creds())


def get_tasks_service():
    """Build and return an authenticated Google Tasks API service."""
    return build("tasks", "v1", credentials=_get_creds())


def get_people_service():
    """Build and return an authenticated Google People API service."""
    return build("people", "v1", credentials=_get_creds())


# --- Email Parsing Helpers ---------------------------------------------------


def extract_header(headers: list, name: str) -> str:
    """Extract a header value from Gmail message headers."""
    for header in headers:
        if header["name"].lower() == name.lower():
            return header["value"]
    return ""


def extract_body(payload: dict) -> str:
    """Extract readable text from a Gmail message payload.

    Handles both simple messages and multipart MIME.
    Prefers plain text over HTML.
    """
    # Simple message with body data directly
    if payload.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="replace")

    # Multipart message - look through parts
    parts = payload.get("parts", [])
    plain_text = ""
    html_text = ""

    for part in parts:
        mime_type = part.get("mimeType", "")
        data = part.get("body", {}).get("data")

        if data:
            decoded = base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
            if mime_type == "text/plain":
                plain_text = decoded
            elif mime_type == "text/html":
                html_text = decoded

        # Handle nested multipart
        if part.get("parts"):
            nested = extract_body(part)
            if nested:
                plain_text = plain_text or nested

    # Prefer plain text, fall back to HTML (stripped of tags for readability)
    if plain_text:
        return plain_text
    if html_text:
        # Basic HTML tag stripping for readability
        import re
        text = re.sub(r"<br\s*/?>", "\n", html_text, flags=re.IGNORECASE)
        text = re.sub(r"<[^>]+>", "", text)
        text = re.sub(r"&nbsp;", " ", text)
        text = re.sub(r"&amp;", "&", text)
        text = re.sub(r"&lt;", "<", text)
        text = re.sub(r"&gt;", ">", text)
        return text.strip()

    return "(no readable content)"


def format_email_summary(msg: dict) -> str:
    """Format a Gmail message into a readable summary."""
    headers = msg.get("payload", {}).get("headers", [])
    return (
        f"ID: {msg['id']}\n"
        f"From: {extract_header(headers, 'From')}\n"
        f"To: {extract_header(headers, 'To')}\n"
        f"Date: {extract_header(headers, 'Date')}\n"
        f"Subject: {extract_header(headers, 'Subject')}\n"
        f"Snippet: {msg.get('snippet', '')}"
    )


def load_signature() -> str:
    """Load plain text signature if available."""
    if os.path.exists(SIGNATURE_PATH):
        with open(SIGNATURE_PATH) as f:
            return f.read()
    return ""


ATTACHMENT_DIR = os.path.join(os.environ.get("TMPDIR", "/tmp"), "mcp-attachments")


def extract_attachments_info(payload: dict) -> list[dict]:
    """Extract attachment metadata from a Gmail message payload."""
    attachments = []
    parts = payload.get("parts", [])
    for part in parts:
        filename = part.get("filename")
        if filename and part.get("body", {}).get("attachmentId"):
            attachments.append({
                "filename": filename,
                "mimeType": part.get("mimeType", ""),
                "size": part.get("body", {}).get("size", 0),
                "attachmentId": part["body"]["attachmentId"],
            })
        if part.get("parts"):
            attachments.extend(extract_attachments_info(part))
    return attachments


def build_body_with_signature(body: str) -> str:
    """Append signature to email body."""
    signature = load_signature()
    if signature:
        return f"{body}\n\n--\n{signature}"
    return body


def _build_mime_message(
    to: str, subject: str, body: str, attachment_paths: list[str]
):
    """Build a MIME message with optional file attachments.

    Returns MIMEText for plain emails, MIMEMultipart when attachments are present.
    Does not set threading headers (caller handles those).
    """
    if not attachment_paths:
        msg = MIMEText(body)
        msg["to"] = to
        msg["subject"] = subject
        return msg

    msg = MIMEMultipart()
    msg["to"] = to
    msg["subject"] = subject
    msg.attach(MIMEText(body))

    for path in attachment_paths:
        if not os.path.isfile(path):
            raise ValueError(f"Attachment not found: {path}")
        mime_type, _ = mimetypes.guess_type(path)
        main_type, sub_type = (mime_type or "application/octet-stream").split("/", 1)
        with open(path, "rb") as f:
            part = MIMEBase(main_type, sub_type)
            part.set_payload(f.read())
        encoders.encode_base64(part)
        part.add_header(
            "Content-Disposition", "attachment", filename=os.path.basename(path)
        )
        msg.attach(part)

    return msg


# --- MCP Server + Tools ------------------------------------------------------

send_limiter = RateLimiter(max_calls=10, period=60)
mcp = FastMCP("gmail-perso")


@mcp.tool()
def search_emails(query: str, max_results: int = 10) -> str:
    """Search Gmail using Gmail search syntax.

    Examples:
        - from:someone@example.com
        - subject:devis
        - from:vendor after:2025/01/01
        - is:unread from:caterer
        - label:inbox newer_than:7d

    Args:
        query: Gmail search query (same syntax as Gmail search bar)
        max_results: Maximum number of results to return (default 10, max 50)
    """
    max_results = min(max_results, 50)
    service = get_gmail_service()

    results = service.users().messages().list(
        userId="me",
        q=query,
        maxResults=max_results,
    ).execute()

    messages = results.get("messages", [])
    if not messages:
        return f"No emails found for query: {query}"

    output = [f"Found {len(messages)} email(s) for query: {query}\n"]

    for msg_ref in messages:
        msg = service.users().messages().get(
            userId="me",
            id=msg_ref["id"],
            format="metadata",
            metadataHeaders=["From", "To", "Subject", "Date"],
        ).execute()
        output.append(format_email_summary(msg))
        output.append("---")

    return "\n".join(output)


@mcp.tool()
def get_email(email_id: str) -> str:
    """Get the full content of an email by its ID.

    Use search_emails first to find the email ID, then use this to read it.

    Args:
        email_id: The Gmail message ID (from search_emails results)
    """
    service = get_gmail_service()

    msg = service.users().messages().get(
        userId="me",
        id=email_id,
        format="full",
    ).execute()

    payload = msg.get("payload", {})
    headers = payload.get("headers", [])
    body = extract_body(payload)
    attachments = extract_attachments_info(payload)

    result = (
        f"From: {extract_header(headers, 'From')}\n"
        f"To: {extract_header(headers, 'To')}\n"
        f"Date: {extract_header(headers, 'Date')}\n"
        f"Subject: {extract_header(headers, 'Subject')}\n"
    )

    if attachments:
        result += f"\nAttachments ({len(attachments)}):\n"
        for att in attachments:
            size_kb = att["size"] / 1024
            result += f"  - {att['filename']} ({size_kb:.1f} KB) [ID: {att['attachmentId']}]\n"

    result += f"\n--- Body ---\n\n{wrap_untrusted_content(body)}"
    return result


@mcp.tool()
def download_attachment(email_id: str, attachment_id: str, filename: str) -> str:
    """Download an email attachment to disk.

    Use get_email first to see available attachments with their IDs.

    Args:
        email_id: The Gmail message ID
        attachment_id: The attachment ID (from get_email results)
        filename: The filename to save as
    """
    service = get_gmail_service()

    att = service.users().messages().attachments().get(
        userId="me",
        messageId=email_id,
        id=attachment_id,
    ).execute()

    data = base64.urlsafe_b64decode(att["data"])

    os.makedirs(ATTACHMENT_DIR, exist_ok=True)
    safe_filename = os.path.basename(filename)
    filepath = os.path.join(ATTACHMENT_DIR, safe_filename)

    with open(filepath, "wb") as f:
        f.write(data)

    return f"Attachment saved.\nFile: {filepath}\nSize: {len(data) / 1024:.1f} KB"


@mcp.tool()
def send_email(
    to: str, subject: str, body: str, attachment_paths: list[str] = []
) -> str:
    """Send an email from your Gmail account.

    Args:
        to: Recipient email address
        subject: Email subject line
        body: Email body (plain text)
        attachment_paths: Optional list of absolute file paths to attach
    """
    to = validate_email_address(to)
    subject = validate_subject(subject)
    send_limiter.check()
    service = get_gmail_service()

    full_body = build_body_with_signature(body)
    message = _build_mime_message(to, subject, full_body, attachment_paths)

    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()

    sent = service.users().messages().send(
        userId="me",
        body={"raw": raw},
    ).execute()

    att_info = f"\nAttachments: {len(attachment_paths)} file(s)" if attachment_paths else ""
    return f"Email sent successfully.\nMessage ID: {sent['id']}\nTo: {to}\nSubject: {subject}{att_info}"


@mcp.tool()
def create_draft(
    to: str, subject: str, body: str, attachment_paths: list[str] = []
) -> str:
    """Create a draft email without sending it.

    Useful for reviewing the email in Gmail before sending.

    Args:
        to: Recipient email address
        subject: Email subject line
        body: Email body (plain text)
        attachment_paths: Optional list of absolute file paths to attach
    """
    to = validate_email_address(to)
    subject = validate_subject(subject)
    service = get_gmail_service()

    full_body = build_body_with_signature(body)
    message = _build_mime_message(to, subject, full_body, attachment_paths)

    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()

    draft = service.users().drafts().create(
        userId="me",
        body={"message": {"raw": raw}},
    ).execute()

    att_info = f"\nAttachments: {len(attachment_paths)} file(s)" if attachment_paths else ""
    return (
        f"Draft created successfully.\n"
        f"Draft ID: {draft['id']}\n"
        f"To: {to}\n"
        f"Subject: {subject}{att_info}\n"
        f"\nOpen Gmail to review and send the draft."
    )


@mcp.tool()
def reply_email(email_id: str, body: str) -> str:
    """Reply to an email, keeping it in the same thread.

    Automatically sets In-Reply-To, References, and threadId so the reply
    appears inline in the conversation.

    Args:
        email_id: The Gmail message ID to reply to (from search_emails or get_email)
        body: Reply body (plain text)
    """
    send_limiter.check()
    service = get_gmail_service()

    msg = service.users().messages().get(
        userId="me",
        id=email_id,
        format="full",
    ).execute()

    payload = msg.get("payload", {})
    headers = payload.get("headers", [])
    thread_id = msg.get("threadId")

    from_addr = extract_header(headers, "From")
    subject = extract_header(headers, "Subject")
    message_id_hdr = extract_header(headers, "Message-ID")
    references = extract_header(headers, "References")

    if not subject.lower().startswith("re:"):
        subject = f"Re: {subject}"

    full_body = build_body_with_signature(body)
    message = MIMEText(full_body)
    message["to"] = from_addr
    message["subject"] = subject
    if message_id_hdr:
        message["In-Reply-To"] = message_id_hdr
        refs = f"{references} {message_id_hdr}".strip() if references else message_id_hdr
        message["References"] = refs

    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()

    sent = service.users().messages().send(
        userId="me",
        body={"raw": raw, "threadId": thread_id},
    ).execute()

    return f"Reply sent.\nMessage ID: {sent['id']}\nTo: {from_addr}\nSubject: {subject}"


@mcp.tool()
def reply_draft(email_id: str, body: str) -> str:
    """Create a draft reply to an email, for review before sending.

    Automatically sets threading headers so the reply appears in the same
    conversation. Open Gmail to review and send the draft.

    Args:
        email_id: The Gmail message ID to reply to (from search_emails or get_email)
        body: Reply body (plain text)
    """
    service = get_gmail_service()

    msg = service.users().messages().get(
        userId="me",
        id=email_id,
        format="full",
    ).execute()

    payload = msg.get("payload", {})
    headers = payload.get("headers", [])
    thread_id = msg.get("threadId")

    from_addr = extract_header(headers, "From")
    subject = extract_header(headers, "Subject")
    message_id_hdr = extract_header(headers, "Message-ID")
    references = extract_header(headers, "References")

    if not subject.lower().startswith("re:"):
        subject = f"Re: {subject}"

    full_body = build_body_with_signature(body)
    message = MIMEText(full_body)
    message["to"] = from_addr
    message["subject"] = subject
    if message_id_hdr:
        message["In-Reply-To"] = message_id_hdr
        refs = f"{references} {message_id_hdr}".strip() if references else message_id_hdr
        message["References"] = refs

    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()

    draft = service.users().drafts().create(
        userId="me",
        body={"message": {"raw": raw, "threadId": thread_id}},
    ).execute()

    return (
        f"Reply draft created.\n"
        f"Draft ID: {draft['id']}\n"
        f"To: {from_addr}\n"
        f"Subject: {subject}\n"
        f"\nOpen Gmail to review and send the draft."
    )


@mcp.tool()
def mark_as_read(email_ids: list[str]) -> str:
    """Mark one or more emails as read (removes the UNREAD label).

    Args:
        email_ids: List of Gmail message IDs to mark as read
    """
    service = get_gmail_service()
    results = []
    for email_id in email_ids:
        service.users().messages().modify(
            userId="me",
            id=email_id,
            body={"removeLabelIds": ["UNREAD"]},
        ).execute()
        results.append(email_id)
    return f"Marked {len(results)} email(s) as read: {', '.join(results)}"


@mcp.tool()
def mark_as_unread(email_ids: list[str]) -> str:
    """Mark one or more emails as unread (adds the UNREAD label).

    Args:
        email_ids: List of Gmail message IDs to mark as unread
    """
    service = get_gmail_service()
    results = []
    for email_id in email_ids:
        service.users().messages().modify(
            userId="me",
            id=email_id,
            body={"addLabelIds": ["UNREAD"]},
        ).execute()
        results.append(email_id)
    return f"Marked {len(results)} email(s) as unread: {', '.join(results)}"


# --- Calendar Tools ----------------------------------------------------------


@mcp.tool()
def list_events(
    max_results: int = 10,
    calendar_id: str = DEFAULT_CALENDAR_ID,
    query: str = "",
) -> str:
    """List upcoming calendar events.

    Args:
        max_results: Maximum number of events to return (default 10, max 50)
        calendar_id: Calendar ID (default 'primary')
        query: Free-text search query to filter events
    """
    from datetime import datetime, timezone

    max_results = min(max_results, 50)
    service = get_calendar_service()

    now = datetime.now(timezone.utc).isoformat()
    params = {
        "calendarId": calendar_id,
        "timeMin": now,
        "maxResults": max_results,
        "singleEvents": True,
        "orderBy": "startTime",
    }
    if query:
        params["q"] = query

    result = service.events().list(**params).execute()
    events = result.get("items", [])

    if not events:
        return "No upcoming events found."

    lines = [f"Found {len(events)} upcoming event(s):\n"]
    for ev in events:
        start = ev.get("start", {})
        start_str = start.get("dateTime", start.get("date", "?"))
        lines.append(
            f"ID: {ev['id']}\n"
            f"  Title:    {ev.get('summary', '(no title)')}\n"
            f"  Start:    {start_str}\n"
            f"  Location: {ev.get('location', '')}\n"
            f"  Link:     {ev.get('htmlLink', '')}"
        )
    return "\n".join(lines)


@mcp.tool()
def get_today_schedule(calendar_id: str = DEFAULT_CALENDAR_ID) -> str:
    """Get today's calendar schedule, from midnight to midnight local time.

    Args:
        calendar_id: Calendar ID (default 'primary')
    """
    from datetime import datetime, timedelta, timezone

    # Use local timezone offset to bound today properly
    local_now = datetime.now().astimezone()
    tz = local_now.tzinfo

    today_start = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    today_end = today_start + timedelta(days=1)

    service = get_calendar_service()

    result = service.events().list(
        calendarId=calendar_id,
        timeMin=today_start.isoformat(),
        timeMax=today_end.isoformat(),
        singleEvents=True,
        orderBy="startTime",
    ).execute()

    events = result.get("items", [])
    date_str = today_start.strftime("%A, %B %d %Y")

    if not events:
        return f"No events scheduled for {date_str}."

    lines = [f"Schedule for {date_str} ({len(events)} event(s)):\n"]
    for ev in events:
        start = ev.get("start", {})
        end = ev.get("end", {})
        start_str = start.get("dateTime", start.get("date", "?"))
        end_str = end.get("dateTime", end.get("date", "?"))

        # Format times as HH:MM if datetime, keep date if all-day
        def fmt_time(s):
            try:
                dt = datetime.fromisoformat(s)
                return dt.strftime("%H:%M")
            except Exception:
                return s

        if "T" in start_str:
            time_range = f"{fmt_time(start_str)} – {fmt_time(end_str)}"
        else:
            time_range = "All day"

        location = ev.get("location", "")
        desc = ev.get("description", "")
        line = f"  [{time_range}] {ev.get('summary', '(no title)')}"
        if location:
            line += f"\n    Location: {location}"
        if desc:
            # Truncate long descriptions
            short_desc = desc[:120].replace("\n", " ")
            if len(desc) > 120:
                short_desc += "…"
            line += f"\n    Notes: {short_desc}"
        line += f"\n    ID: {ev['id']}"
        lines.append(line)

    return "\n".join(lines)


@mcp.tool()
def list_calendars() -> str:
    """List all Google Calendars accessible to the user.

    Returns calendar names and IDs.
    """
    service = get_calendar_service()
    result = service.calendarList().list().execute()
    lines = []
    for cal in result.get("items", []):
        name = cal.get("summary", "(no name)")
        cal_id = cal["id"]
        primary = " (PRIMARY)" if cal.get("primary") else ""
        lines.append(f"- {name}{primary}\n  ID: {cal_id}")
    return "\n".join(lines) if lines else "No calendars found."


@mcp.tool()
def create_event(
    title: str,
    start: str,
    end: str,
    description: str = "",
    location: str = "",
    google_meet: bool = False,
    attendees: list[str] = [],
    calendar_id: str = DEFAULT_CALENDAR_ID,
) -> str:
    """Create a Google Calendar event.

    Args:
        title: Event title/summary
        start: Start datetime in ISO 8601 format (e.g. '2026-03-01T14:00:00+08:00') or date ('2026-03-01')
        end: End datetime in ISO 8601 format or date
        description: Optional event description
        location: Optional location
        google_meet: If true, creates a Google Meet link for the event
        attendees: Optional list of attendee email addresses to invite
        calendar_id: Calendar ID (default 'primary')
    """
    service = get_calendar_service()

    # Detect all-day vs timed event
    time_key = "date" if "T" not in start else "dateTime"
    body = {
        "summary": title,
        "start": {time_key: start},
        "end": {time_key: end},
    }
    if description:
        body["description"] = description
    if location:
        body["location"] = location
    if attendees:
        body["attendees"] = [{"email": email} for email in attendees]
    if google_meet:
        import uuid
        body["conferenceData"] = {
            "createRequest": {
                "requestId": uuid.uuid4().hex,
                "conferenceSolutionKey": {"type": "hangoutsMeet"},
            }
        }

    ev = (
        service.events()
        .insert(
            calendarId=calendar_id,
            body=body,
            conferenceDataVersion=1 if google_meet else 0,
        )
        .execute()
    )

    meet_link = ""
    if google_meet:
        entry_points = (ev.get("conferenceData") or {}).get("entryPoints", [])
        for ep in entry_points:
            if ep.get("entryPointType") == "video":
                meet_link = ep.get("uri", "")
                break

    result = (
        f"Event created.\n"
        f"ID:    {ev['id']}\n"
        f"Title: {ev.get('summary')}\n"
        f"Start: {ev['start'].get('dateTime', ev['start'].get('date'))}\n"
        f"Link:  {ev.get('htmlLink')}"
    )
    if meet_link:
        result += f"\nMeet:  {meet_link}"
    if attendees:
        result += f"\nInvited: {', '.join(attendees)}"
    return result


@mcp.tool()
def update_event(
    event_id: str,
    title: str = "",
    start: str = "",
    end: str = "",
    description: str = "",
    location: str = "",
    calendar_id: str = DEFAULT_CALENDAR_ID,
) -> str:
    """Update an existing calendar event. Only provided fields are changed.

    Args:
        event_id: Event ID (from list_events)
        title: New title (leave empty to keep existing)
        start: New start datetime ISO 8601 (leave empty to keep existing)
        end: New end datetime ISO 8601 (leave empty to keep existing)
        description: New description (leave empty to keep existing)
        location: New location (leave empty to keep existing)
        calendar_id: Calendar ID (default 'primary')
    """
    service = get_calendar_service()

    ev = service.events().get(calendarId=calendar_id, eventId=event_id).execute()

    if title:
        ev["summary"] = title
    if start:
        time_key = "date" if "T" not in start else "dateTime"
        ev["start"] = {time_key: start}
    if end:
        time_key = "date" if "T" not in end else "dateTime"
        ev["end"] = {time_key: end}
    if description:
        ev["description"] = description
    if location:
        ev["location"] = location

    updated = service.events().update(calendarId=calendar_id, eventId=event_id, body=ev).execute()
    return (
        f"Event updated.\n"
        f"ID:    {updated['id']}\n"
        f"Title: {updated.get('summary')}\n"
        f"Start: {updated['start'].get('dateTime', updated['start'].get('date'))}\n"
        f"Link:  {updated.get('htmlLink')}"
    )


@mcp.tool()
def delete_event(event_id: str, calendar_id: str = DEFAULT_CALENDAR_ID) -> str:
    """Delete a calendar event permanently.

    Args:
        event_id: Event ID (from list_events)
        calendar_id: Calendar ID (default 'primary')
    """
    service = get_calendar_service()
    service.events().delete(calendarId=calendar_id, eventId=event_id).execute()
    return f"Event {event_id} deleted."


# --- Drive Tools -------------------------------------------------------------


@mcp.tool()
def search_drive(query: str, max_results: int = 10) -> str:
    """Search files in Google Drive.

    Examples:
        - "budget 2026"
        - "name contains 'proposal'"
        - "mimeType='application/vnd.google-apps.document'"

    Args:
        query: Search query (Drive query syntax or plain keywords)
        max_results: Maximum number of results (default 10, max 50)
    """
    max_results = min(max_results, 50)
    service = get_drive_service()

    results = service.files().list(
        q=query,
        pageSize=max_results,
        fields="files(id, name, mimeType, modifiedTime, webViewLink, size)",
    ).execute()

    files = results.get("files", [])
    if not files:
        return f"No files found for query: {query}"

    lines = [f"Found {len(files)} file(s):\n"]
    for f in files:
        size = f.get("size")
        size_str = f" ({int(size) / 1024:.1f} KB)" if size else ""
        lines.append(
            f"  {f['name']}{size_str}\n"
            f"    ID:       {f['id']}\n"
            f"    Type:     {f['mimeType']}\n"
            f"    Modified: {f.get('modifiedTime', '?')}\n"
            f"    Link:     {f.get('webViewLink', '')}"
        )
    return "\n".join(lines)


@mcp.tool()
def get_drive_file(file_id: str) -> str:
    """Get metadata and text content of a Google Drive file.

    Works best for Google Docs and plain text files. For binary files
    (PDFs, images, spreadsheets) returns metadata only.

    Args:
        file_id: The Drive file ID (from search_drive results)
    """
    service = get_drive_service()

    meta = service.files().get(
        fileId=file_id,
        fields="id, name, mimeType, modifiedTime, size, webViewLink, description",
    ).execute()

    result = (
        f"Name:     {meta['name']}\n"
        f"Type:     {meta['mimeType']}\n"
        f"Modified: {meta.get('modifiedTime', '?')}\n"
        f"Link:     {meta.get('webViewLink', '')}\n"
    )
    if meta.get("description"):
        result += f"Desc:     {meta['description']}\n"

    mime = meta["mimeType"]

    # Export Google Docs as plain text
    if mime == "application/vnd.google-apps.document":
        content = service.files().export(fileId=file_id, mimeType="text/plain").execute()
        text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else content
        result += f"\n--- Content ---\n\n{wrap_untrusted_content(text[:8000])}"
        if len(text) > 8000:
            result += "\n\n(content truncated — file is larger than 8000 chars)"
    elif mime in ("text/plain", "text/markdown", "text/csv"):
        content = service.files().get_media(fileId=file_id).execute()
        text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else content
        result += f"\n--- Content ---\n\n{wrap_untrusted_content(text[:8000])}"
        if len(text) > 8000:
            result += "\n\n(content truncated)"
    else:
        result += "\n(binary or unsupported file type — content not extracted)"

    return result


# --- Tasks Tools -------------------------------------------------------------


@mcp.tool()
def list_tasklists() -> str:
    """List all Google Tasks task lists.

    Returns list names and IDs. Use the ID to target a specific list
    in other task tools.
    """
    service = get_tasks_service()
    results = service.tasklists().list(maxResults=100).execute()
    lists = results.get("items", [])
    if not lists:
        return "No task lists found."
    lines = []
    for tl in lists:
        lines.append(f"- {tl.get('title', '(untitled)')}\n  ID: {tl['id']}")
    return "\n".join(lines)


@mcp.tool()
def create_tasklist(title: str) -> str:
    """Create a new Google Tasks task list.

    Args:
        title: Name of the task list (e.g. 'Kiara', 'Celerity', 'Personal')
    """
    service = get_tasks_service()
    tasklist = service.tasklists().insert(body={"title": title}).execute()
    return (
        f"Task list created.\n"
        f"ID:    {tasklist['id']}\n"
        f"Title: {tasklist['title']}"
    )


@mcp.tool()
def list_tasks(tasklist_id: str = "@default", show_completed: bool = False) -> str:
    """List tasks from a Google Tasks task list.

    Args:
        tasklist_id: Task list ID (default '@default' = your primary list)
        show_completed: Whether to include completed tasks (default False)
    """
    service = get_tasks_service()

    results = service.tasks().list(
        tasklist=tasklist_id,
        showCompleted=show_completed,
        showHidden=show_completed,
        maxResults=100,
    ).execute()

    tasks = results.get("items", [])
    if not tasks:
        return "No tasks found."

    pending = [t for t in tasks if t.get("status") != "completed"]
    done = [t for t in tasks if t.get("status") == "completed"]

    lines = [f"Tasks ({len(pending)} pending, {len(done)} completed):\n"]

    if pending:
        lines.append("Pending:")
        for t in pending:
            due = t.get("due", "")
            due_str = f" [due: {due[:10]}]" if due else ""
            notes = t.get("notes", "")
            line = f"  [ ] {t.get('title', '(untitled)')}{due_str}"
            if notes:
                line += f"\n      {notes[:100]}"
            line += f"\n      ID: {t['id']}"
            lines.append(line)

    if show_completed and done:
        lines.append("\nCompleted:")
        for t in done:
            lines.append(f"  [x] {t.get('title', '(untitled)')}  ID: {t['id']}")

    return "\n".join(lines)


@mcp.tool()
def create_task(
    title: str,
    notes: str = "",
    due: str = "",
    tasklist_id: str = "@default",
) -> str:
    """Create a new task in Google Tasks.

    Args:
        title: Task title
        notes: Optional notes/description
        due: Optional due date in RFC 3339 format (e.g. '2026-03-01T00:00:00.000Z')
        tasklist_id: Task list ID (default '@default')
    """
    service = get_tasks_service()

    body: dict = {"title": title, "status": "needsAction"}
    if notes:
        body["notes"] = notes
    if due:
        body["due"] = due

    task = service.tasks().insert(tasklist=tasklist_id, body=body).execute()

    return (
        f"Task created.\n"
        f"ID:    {task['id']}\n"
        f"Title: {task['title']}\n"
        + (f"Due:   {task.get('due', '')}\n" if task.get("due") else "")
    )


@mcp.tool()
def batch_create_tasks(
    tasks: list[dict],
    tasklist_id: str = "@default",
) -> str:
    """Create multiple tasks at once in Google Tasks.

    Args:
        tasks: List of task objects, each with 'title' (required), and optional 'notes' and 'due'
        tasklist_id: Task list ID (default '@default')
    """
    service = get_tasks_service()
    created = []

    for t in tasks:
        body: dict = {"title": t["title"], "status": "needsAction"}
        if t.get("notes"):
            body["notes"] = t["notes"]
        if t.get("due"):
            body["due"] = t["due"]

        task = service.tasks().insert(tasklist=tasklist_id, body=body).execute()
        created.append(task)

    lines = [f"Created {len(created)} tasks:\n"]
    for task in created:
        lines.append(f"- {task['title']} (ID: {task['id']})")

    return "\n".join(lines)


@mcp.tool()
def create_subtask(
    parent_task_id: str,
    title: str,
    notes: str = "",
    due: str = "",
    tasklist_id: str = "@default",
) -> str:
    """Create a subtask under a parent task in Google Tasks.

    Args:
        parent_task_id: The parent task ID (the task to create a subtask under)
        title: Subtask title
        notes: Optional notes/description
        due: Optional due date in RFC 3339 format (e.g. '2026-03-01T00:00:00.000Z')
        tasklist_id: Task list ID (default '@default')
    """
    service = get_tasks_service()

    body: dict = {"title": title, "status": "needsAction", "parent": parent_task_id}
    if notes:
        body["notes"] = notes
    if due:
        body["due"] = due

    task = service.tasks().insert(tasklist=tasklist_id, body=body).execute()

    return (
        f"Subtask created.\n"
        f"ID:     {task['id']}\n"
        f"Title:  {task['title']}\n"
        f"Parent: {parent_task_id}\n"
        + (f"Due:    {task.get('due', '')}\n" if task.get("due") else "")
    )


@mcp.tool()
def list_subtasks(parent_task_id: str, tasklist_id: str = "@default") -> str:
    """List all subtasks for a given parent task.

    Args:
        parent_task_id: The parent task ID
        tasklist_id: Task list ID (default '@default')
    """
    service = get_tasks_service()

    results = service.tasks().list(
        tasklist=tasklist_id,
        parent=parent_task_id,
        showCompleted=True,
        showHidden=True,
        maxResults=100,
    ).execute()

    tasks = results.get("items", [])
    if not tasks:
        return f"No subtasks found for parent task {parent_task_id}."

    pending = [t for t in tasks if t.get("status") != "completed"]
    done = [t for t in tasks if t.get("status") == "completed"]

    lines = [f"Subtasks ({len(pending)} pending, {len(done)} completed):\n"]

    if pending:
        lines.append("Pending:")
        for t in pending:
            due = t.get("due", "")
            due_str = f" [due: {due[:10]}]" if due else ""
            notes = t.get("notes", "")
            line = f"  [ ] {t.get('title', '(untitled)')}{due_str}"
            if notes:
                line += f"\n      {notes[:100]}"
            line += f"\n      ID: {t['id']}"
            lines.append(line)

    if done:
        lines.append("\nCompleted:")
        for t in done:
            lines.append(f"  [x] {t.get('title', '(untitled)')}  ID: {t['id']}")

    return "\n".join(lines)


@mcp.tool()
def complete_task(task_id: str, tasklist_id: str = "@default") -> str:
    """Mark a task as completed.

    Args:
        task_id: Task ID (from list_tasks)
        tasklist_id: Task list ID (default '@default')
    """
    service = get_tasks_service()

    task = service.tasks().get(tasklist=tasklist_id, task=task_id).execute()
    task["status"] = "completed"

    updated = service.tasks().update(
        tasklist=tasklist_id, task=task_id, body=task
    ).execute()

    return f"Task '{updated.get('title')}' marked as completed."


# --- People / Contacts Tools -------------------------------------------------


@mcp.tool()
def search_contacts(query: str, max_results: int = 10) -> str:
    """Search Google Contacts by name or email address.

    Useful for resolving a person's email before sending or replying.

    Args:
        query: Name or email to search for
        max_results: Maximum number of results (default 10)
    """
    max_results = min(max_results, 30)
    service = get_people_service()

    results = service.people().searchContacts(
        query=query,
        readMask="names,emailAddresses,phoneNumbers,organizations",
        pageSize=max_results,
    ).execute()

    people = results.get("results", [])
    if not people:
        return f"No contacts found for: {query}"

    lines = [f"Found {len(people)} contact(s):\n"]
    for entry in people:
        person = entry.get("person", {})
        names = person.get("names", [])
        emails = person.get("emailAddresses", [])
        phones = person.get("phoneNumbers", [])
        orgs = person.get("organizations", [])

        name = names[0].get("displayName", "(no name)") if names else "(no name)"
        email_list = ", ".join(e.get("value", "") for e in emails) or "(no email)"
        phone_list = ", ".join(p.get("value", "") for p in phones) if phones else ""
        org = orgs[0].get("name", "") if orgs else ""

        line = f"  {name}\n    Email: {email_list}"
        if org:
            line += f"\n    Org:   {org}"
        if phone_list:
            line += f"\n    Phone: {phone_list}"
        lines.append(line)

    return "\n".join(lines)


# --- Entry Point -------------------------------------------------------------

def main():
    logger.info(f"Token path: {TOKEN_PATH}")
    http_runner.run(mcp, default_port=9081)


if __name__ == "__main__":
    main()
