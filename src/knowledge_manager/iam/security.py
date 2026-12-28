"""Password hashing (Argon2id), JWT access tokens, and refresh token verifiers."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from knowledge_manager.config import PasswordPolicy
from knowledge_manager.errors import AuthenticationError, BusinessValidationError, ErrorCode

_PASSWORD_HASHER = PasswordHasher(time_cost=2, memory_cost=65536, parallelism=2)
_JWT_ALGORITHM = "HS256"


@dataclass(frozen=True, slots=True)
class TokenClaims:
    user_id: UUID
    session_id: UUID
    jti: str
    iat: int
    exp: int


def normalize_username(username: str) -> str:
    """Normalize usernames to stripped lowercase strings."""
    cleaned = username.strip().lower()
    if not cleaned:
        raise BusinessValidationError("Username cannot be empty")
    return cleaned


def validate_password_policy(password: str, policy: PasswordPolicy) -> None:
    """Validate plaintext password against configured policy constraints."""
    if len(password) < policy.min_length or len(password) > policy.max_length:
        raise BusinessValidationError(
            f"Password length must be between {policy.min_length} and {policy.max_length} characters"
        )
    if policy.require_letter and not any(ch.isalpha() for ch in password):
        raise BusinessValidationError("Password must include at least one letter")
    if policy.require_digit and not any(ch.isdigit() for ch in password):
        raise BusinessValidationError("Password must include at least one digit")
    if policy.require_special and not any(not ch.isalnum() for ch in password):
        raise BusinessValidationError("Password must include at least one special character")


def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    return _PASSWORD_HASHER.hash(password)


def verify_password(password_hash: str, plain_password: str) -> bool:
    """Verify a plaintext password against an Argon2id hash."""
    try:
        return bool(_PASSWORD_HASHER.verify(password_hash, plain_password))
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def issue_access_token(
    user_id: UUID,
    session_id: UUID,
    *,
    secret: str,
    ttl_seconds: int,
    now: datetime | None = None,
) -> str:
    """Issue a signed HS256 JWT containing sub, sid, iat, exp, and jti."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    expires_at = current + timedelta(seconds=ttl_seconds)
    claims = {
        "sub": str(user_id),
        "sid": str(session_id),
        "iat": int(current.timestamp()),
        "exp": int(expires_at.timestamp()),
        "jti": uuid4().hex,
    }
    return str(jwt.encode(claims, secret, algorithm=_JWT_ALGORITHM))


def decode_access_token(token: str, *, secret: str) -> TokenClaims:
    """Decode and validate an HS256 JWT access token."""
    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=[_JWT_ALGORITHM],
            options={"require": ["sub", "sid", "iat", "exp", "jti"]},
        )
        return TokenClaims(
            user_id=UUID(str(payload["sub"])),
            session_id=UUID(str(payload["sid"])),
            jti=str(payload["jti"]),
            iat=int(payload["iat"]),
            exp=int(payload["exp"]),
        )
    except Exception as exc:
        raise AuthenticationError("Invalid or expired access token", code=ErrorCode.TOKEN_INVALID) from exc


def hash_refresh_token(raw_token: str) -> str:
    """Compute SHA-256 hex verifier stored in auth_sessions instead of raw cookie token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_refresh_token() -> tuple[str, str]:
    """Generate a CSPRNG opaque refresh token and its SHA-256 verifier."""
    raw_token = secrets.token_urlsafe(48)
    return raw_token, hash_refresh_token(raw_token)
