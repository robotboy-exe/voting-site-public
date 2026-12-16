"""Cryptographic security utilities for Online Student Election.

Handles:
- Voting code HMAC-SHA256 calculation (normalized uppercase, stripped)
- Session token generation and SHA-256 hashing
- TOTP verification via pyotp
- CSRF token generation and validation via itsdangerous
"""

import hmac
import hashlib
import secrets
import string
import pyotp
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from typing import Optional, Tuple


def normalize_voting_code(code: str) -> str:
    """
    Normalize voter input code:
    Uppercase, remove whitespace, remove hyphens.
    Expected to yield a 12-character string.
    """
    if not code:
        return ""
    cleaned = "".join(c for c in code.upper() if c not in ("-", " ", "\t", "\n", "\r"))
    return cleaned


def compute_code_hmac(normalized_code: str, hmac_key: bytes) -> bytes:
    """
    Compute HMAC-SHA256 of the normalized voting code.
    Returns 32 raw bytes suitable for bytea storage/lookup.
    """
    return hmac.new(hmac_key, normalized_code.encode("utf-8"), hashlib.sha256).digest()


def generate_session_token() -> Tuple[str, bytes]:
    """
    Generate a cryptographically secure 32-byte URL-safe random token.
    Returns (raw_token_for_cookie, sha256_hash_for_db).
    """
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).digest()
    return raw_token, token_hash


def hash_token(raw_token: str) -> bytes:
    """
    Compute SHA-256 digest of a session token string.
    Returns 32 raw bytes matching voter_session.token_hash / admin_session.token_hash.
    """
    return hashlib.sha256(raw_token.encode("utf-8")).digest()


def verify_totp(secret: str, code: str, valid_window: int = 1) -> bool:
    """
    Verify a 6-digit TOTP code against a base32 secret with valid_window (±1 time step = ±30s).
    """
    if not secret or not code:
        return False
    totp = pyotp.TOTP(secret)
    cleaned_code = code.strip().replace(" ", "")
    return bool(totp.verify(cleaned_code, valid_window=valid_window))


class CSRFManager:
    """CSRF token generator and validator using itsdangerous with session binding."""

    def __init__(self, secret_key: bytes):
        self._serializer = URLSafeTimedSerializer(secret_key, salt="voting-csrf-salt")

    def generate_token(self, session_context: str) -> str:
        """
        Generate a timed CSRF token bound to a session identifier (e.g. token_hash or IP/user-agent).
        """
        return self._serializer.dumps({"ctx": session_context})

    def validate_token(self, token: str, session_context: str, max_age: int = 3600) -> bool:
        """
        Validate CSRF token signature, expiry (max_age seconds), and session context match.
        """
        if not token:
            return False
        try:
            data = self._serializer.loads(token, max_age=max_age)
            return hmac.compare_digest(data.get("ctx", ""), session_context)
        except (BadSignature, SignatureExpired):
            return False

    def check_token(self, token: str, session_context: str, max_age: int = 3600) -> str:
        """Say why a token is or is not good: "ok", "expired" or "invalid" (T296).

        "expired" means ONLY that the age failed: the signature is genuine and the token was made for this very
        context. A missing token, a forged or damaged one, and one made for another context or session are all
        "invalid", however old or new they are. Only "expired" may be answered by renewing the page.
        """
        if not token:
            return "invalid"
        try:
            data = self._serializer.loads(token, max_age=max_age)
        except SignatureExpired as exc:
            try:
                payload = self._serializer.load_payload(exc.payload)
            except Exception:
                return "invalid"
            if isinstance(payload, dict) and hmac.compare_digest(str(payload.get("ctx", "")), session_context):
                return "expired"
            return "invalid"
        except BadSignature:
            return "invalid"
        return "ok" if isinstance(data, dict) and hmac.compare_digest(str(data.get("ctx", "")), session_context) else "invalid"
