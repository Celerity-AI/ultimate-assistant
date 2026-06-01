#!/usr/bin/env python3
"""Beeper Desktop API MCP Server.

Connects to the Beeper Desktop API (v1) for decrypted message access
across all bridged chat networks (Signal, WhatsApp, LINE, etc.).

Tools:
    - list_chats: List all chats
    - get_messages: Get recent messages from a chat
    - send_message: Send a message to a chat
    - send_file: Send a file to a chat
    - search_messages: Search for messages across chats
"""

import json
import logging
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "shared"))

import requests
import http_runner
from mcp.server.fastmcp import FastMCP
from security import RateLimiter, wrap_untrusted_content

send_limiter = RateLimiter(max_calls=20, period=60)

# --- Configuration -----------------------------------------------------------

CONFIG_DIR = os.environ.get(
    "MATRIX_CONFIG_DIR",
    os.path.expanduser("~/.matrix-mcp"),
)
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("beeper-mcp")


def load_config() -> dict:
    """Load Beeper Desktop API config.

    Expected config.json:
    {
        "beeper_api_url": "http://localhost:23373",
        "access_token": "your-oauth-token"
    }
    """
    if not os.path.exists(CONFIG_PATH):
        raise RuntimeError(f"No config at {CONFIG_PATH}")
    with open(CONFIG_PATH) as f:
        return json.load(f)


# --- Beeper API Helpers ------------------------------------------------------


def beeper_request(method: str, endpoint: str, **kwargs) -> dict:
    """Make an authenticated request to the Beeper Desktop API."""
    config = load_config()
    base_url = config.get("beeper_api_url", "http://localhost:23373").rstrip("/")
    token = config["access_token"]

    url = f"{base_url}{endpoint}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    response = requests.request(method, url, headers=headers, **kwargs)

    if not response.ok:
        raise RuntimeError(
            f"Beeper API error {response.status_code}: {response.text}"
        )

    if response.status_code == 204:
        return {}

    return response.json()


def format_timestamp(ts_str: str) -> str:
    """Format ISO timestamp to readable date."""
    try:
        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ts_str or ""


def format_message(msg: dict) -> str:
    """Format a Beeper message into readable text."""
    sender = msg.get("senderID", "unknown")
    text = msg.get("text", "")
    ts = format_timestamp(msg.get("timestamp", ""))
    attachments = msg.get("attachments", [])

    parts = []
    if text:
        parts.append(text)
    for att in attachments:
        att_type = att.get("mimeType", "file")
        att_name = att.get("fileName", "")
        parts.append(f"[{att_type}: {att_name}]")

    body = " ".join(parts) if parts else "[no content]"
    return f"[{ts}] {sender}: {body}"


# --- MCP Server + Tools ------------------------------------------------------

mcp = FastMCP("beeper-mcp")


@mcp.tool()
def list_chats(limit: int = 30) -> str:
    """List all chats across all connected networks.

    Returns chat IDs, titles, and networks. Use the chat ID with other tools.
    Includes Signal, WhatsApp, LINE, iMessage, etc.

    Args:
        limit: Maximum number of chats to return (default 30)
    """
    result = beeper_request("GET", "/v1/chats", params={"limit": limit})
    items = result.get("items", [])

    if not items:
        return "No chats found."

    output = [f"Found {len(items)} chat(s):\n"]

    for chat in items:
        title = chat.get("title", "Unnamed")
        chat_id = chat.get("id", "")
        network = chat.get("network", "unknown")
        chat_type = chat.get("type", "")
        last_activity = format_timestamp(chat.get("lastActivity", ""))

        output.append(f"  [{network}] {title} ({chat_type})")
        output.append(f"    ID: {chat_id}")
        output.append(f"    Last active: {last_activity}")

    return "\n".join(output)


@mcp.tool()
def get_messages(chat_id: str, limit: int = 20) -> str:
    """Get recent messages from a chat.

    Args:
        chat_id: The chat ID (from list_chats, starts with !)
        limit: Number of messages to retrieve (default 20, max 100)
    """
    limit = min(limit, 100)

    result = beeper_request(
        "GET",
        f"/v1/chats/{chat_id}/messages",
        params={"limit": limit},
    )

    items = result.get("items", [])
    if not items:
        return f"No messages found in chat {chat_id}"

    # Get chat title
    try:
        chat = beeper_request("GET", f"/v1/chats/{chat_id}")
        chat_title = chat.get("title", chat_id)
    except Exception:
        chat_title = chat_id

    output = [f"Messages from: {chat_title}\n"]

    for msg in reversed(items):
        output.append(format_message(msg))

    return wrap_untrusted_content("\n".join(output), label="CHAT MESSAGES")


@mcp.tool()
def send_message(chat_id: str, message: str) -> str:
    """Send a text message to a chat.

    Works with any bridged chat (Signal, WhatsApp, LINE, etc.).

    Args:
        chat_id: The chat ID (from list_chats, starts with !)
        message: The text message to send
    """
    send_limiter.check()

    beeper_request(
        "POST",
        f"/v1/chats/{chat_id}/messages",
        json={"text": message},
    )

    try:
        chat = beeper_request("GET", f"/v1/chats/{chat_id}")
        chat_title = chat.get("title", chat_id)
    except Exception:
        chat_title = chat_id

    return f"Message sent to {chat_title}."


@mcp.tool()
def send_file(chat_id: str, file_path: str, caption: str = "") -> str:
    """Send a file to a chat.

    Works with any bridged chat (Signal, WhatsApp, LINE, etc.).

    Args:
        chat_id: The chat ID (from list_chats, starts with !)
        file_path: Absolute path to the file to send
        caption: Optional text caption to send with the file
    """
    import mimetypes

    send_limiter.check()

    if not os.path.isfile(file_path):
        raise ValueError(f"File not found: {file_path}")

    filename = os.path.basename(file_path)
    mime_type, _ = mimetypes.guess_type(file_path)
    mime_type = mime_type or "application/octet-stream"
    file_size = os.path.getsize(file_path)

    config = load_config()
    base_url = config.get("beeper_api_url", "http://localhost:23373").rstrip("/")
    token = config["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # Send file directly as multipart form to the messages endpoint
    encoded_chat_id = requests.utils.quote(chat_id, safe="")
    with open(file_path, "rb") as f:
        form_data = {"file": (filename, f, mime_type)}
        if caption:
            form_data["text"] = (None, caption)
        response = requests.post(
            f"{base_url}/v1/chats/{encoded_chat_id}/messages",
            headers=headers,
            files=form_data,
        )

    if not response.ok:
        raise RuntimeError(f"Beeper API error {response.status_code}: {response.text}")

    try:
        chat = beeper_request("GET", f"/v1/chats/{chat_id}")
        chat_title = chat.get("title", chat_id)
    except Exception:
        chat_title = chat_id

    size_kb = file_size / 1024
    return (
        f"File sent to {chat_title}.\n"
        f"File: {filename} ({size_kb:.1f} KB)"
        + (f"\nCaption: {caption}" if caption else "")
    )


@mcp.tool()
def search_messages(query: str, limit: int = 10) -> str:
    """Search for messages across all chats.

    Args:
        query: Text to search for in messages
        limit: Maximum number of results (default 10, max 50)
    """
    limit = min(limit, 50)

    result = beeper_request(
        "GET",
        "/v1/messages/search",
        params={"query": query, "limit": limit},
    )

    items = result.get("items", [])
    if not items:
        return f"No messages found matching: {query}"

    output = [f"Found {len(items)} result(s) for: {query}\n"]

    for msg in items:
        chat_id = msg.get("chatID", "")
        output.append(f"Chat: {chat_id}")
        output.append(format_message(msg))
        output.append("---")

    return wrap_untrusted_content("\n".join(output), label="CHAT MESSAGES")


# --- Entry Point -------------------------------------------------------------

def main():
    logger.info(f"Config dir: {CONFIG_DIR}")
    http_runner.run(mcp, default_port=9082)


if __name__ == "__main__":
    main()
