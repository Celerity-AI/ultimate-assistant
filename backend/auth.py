"""JWT authentication — login and token verification."""

import os
import jwt
import time
from fastapi import HTTPException, Request

SECRET = os.environ.get("UA_JWT_SECRET", "dev-secret-change-me")
EXPECTED_USER = os.environ.get("UA_USERNAME", "admin")
EXPECTED_PASS = os.environ.get("UA_PASSWORD", "dev-password")
TOKEN_EXPIRY = 30 * 24 * 3600  # 30 days


def create_token(username: str) -> str:
    return jwt.encode(
        {"sub": username, "exp": time.time() + TOKEN_EXPIRY},
        SECRET,
        algorithm="HS256",
    )


def verify_token(token: str) -> str:
    """Returns username or raises HTTPException."""
    try:
        payload = jwt.decode(token, SECRET, algorithms=["HS256"])
        return payload["sub"]
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")


def authenticate(username: str, password: str) -> str:
    """Returns JWT token or raises HTTPException."""
    if username != EXPECTED_USER or password != EXPECTED_PASS:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    return create_token(username)


def get_current_user(request: Request) -> str:
    """Extract and verify JWT from Authorization header."""
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing token")
    return verify_token(auth[7:])
