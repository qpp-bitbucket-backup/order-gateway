"""
HP Site Flow OneFlow API Authentication

Validates requests using signed headers:
- x-oneflow-authorization: Token:Signature
- x-oneflow-date: ISO 8601 timestamp used in signing
- x-oneflow-algorithm: SHA256
"""
from datetime import datetime, timezone
from typing import Optional
import hashlib
import hmac
import logging

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader
from sqlmodel import Session, select

from app.core.database import get_session
from app.core.rate_limit import enforce_client_rate_limit
from app.models.client import Client

logger = logging.getLogger(__name__)

SUPPORTED_ALGORITHM = "SHA256"
MAX_TIMESTAMP_AGE_SECONDS = 300

oneflow_authorization_header = APIKeyHeader(
    name="x-oneflow-authorization",
    scheme_name="OneFlowAuthorization",
    description=(
        "Token:Signature. Sign `{METHOD} {PATH} {TIMESTAMP}` with HMAC-SHA256 using your Secret."
    ),
    auto_error=False,
)
oneflow_date_header = APIKeyHeader(
    name="x-oneflow-date",
    scheme_name="OneFlowDate",
    description="ISO 8601 timestamp used when signing (e.g. 2026-01-01T12:00:00.000Z).",
    auto_error=False,
)
oneflow_algorithm_header = APIKeyHeader(
    name="x-oneflow-algorithm",
    scheme_name="OneFlowAlgorithm",
    description="Signing algorithm. Must be SHA256.",
    auto_error=False,
)


def build_string_to_sign(method: str, path: str, timestamp: str) -> str:
    """Build the string to sign: METHOD PATH TIMESTAMP."""
    return f"{method.upper()} {path} {timestamp}"


def generate_signature(secret: str, method: str, path: str, timestamp: str) -> str:
    """Generate HMAC-SHA256 signature for a request."""
    string_to_sign = build_string_to_sign(method, path, timestamp)
    return hmac.new(
        secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def build_auth_headers(
    token: str,
    secret: str,
    method: str,
    path: str,
    timestamp: Optional[str] = None,
) -> dict[str, str]:
    """Build OneFlow authentication headers for outbound requests."""
    if timestamp is None:
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    signature = generate_signature(secret, method, path, timestamp)
    return {
        "x-oneflow-authorization": f"{token}:{signature}",
        "x-oneflow-date": timestamp,
        "x-oneflow-algorithm": SUPPORTED_ALGORITHM,
    }


def _parse_iso_timestamp(timestamp: str) -> Optional[datetime]:
    try:
        normalized = timestamp.replace("Z", "+00:00")
        return datetime.fromisoformat(normalized)
    except (ValueError, TypeError):
        return None


def _verify_timestamp(timestamp: str, max_age: int = MAX_TIMESTAMP_AGE_SECONDS) -> bool:
    request_time = _parse_iso_timestamp(timestamp)
    if request_time is None:
        return False

    if request_time.tzinfo is None:
        request_time = request_time.replace(tzinfo=timezone.utc)

    current_time = datetime.now(timezone.utc)
    return abs((current_time - request_time).total_seconds()) <= max_age


def _get_client_by_token(session: Session, token: str) -> Optional[Client]:
    """Look up an active client by token (credentials live only in the
    clients table — there is no environment-variable fallback)."""
    return session.exec(
        select(Client).where(Client.token == token, Client.is_active == True)
    ).first()


def _get_client_secret(session: Session, token: str) -> Optional[str]:
    """Look up an active client's secret by token."""
    client = _get_client_by_token(session, token)
    return client.secret if client else None


def _log_auth_rejection(
    request: Request,
    *,
    reason: str,
    token: str = "",
    provided_signature: str = "",
    date_header: str = "",
    algorithm_header: str = "",
    expected_signature: str = "",
    client_label: str = "",
) -> None:
    """Log the full request context of a rejected OneFlow request (the 403
    paths of verify_oneflow_auth) so VFS-side signing problems are
    diagnosable from the gateway logs: method/URL, all request headers, the
    parsed auth parts, the exact string-to-sign and both signatures (the
    secret itself is never logged)."""
    string_to_sign = (
        build_string_to_sign(request.method, request.url.path, date_header)
        if date_header else ""
    )
    logger.warning(
        "[OneFlowAuth] 403 %s | method=%s url=%s client=%s token=%r "
        "date=%r algorithm=%r provided_signature=%r string_to_sign=%r "
        "expected_signature=%s headers=%s",
        reason,
        request.method,
        str(request.url),
        client_label or "-",
        token,
        date_header,
        algorithm_header,
        provided_signature,
        string_to_sign,
        expected_signature or "-",
        dict(request.headers),
    )


def verify_oneflow_auth(
    request: Request,
    session: Session = Depends(get_session),
    x_oneflow_authorization: Optional[str] = Security(oneflow_authorization_header),
    x_oneflow_date: Optional[str] = Security(oneflow_date_header),
    x_oneflow_algorithm: Optional[str] = Security(oneflow_algorithm_header),
) -> str:
    """
    Verify OneFlow signed request headers.

    Also enforces the client's per-second rate limit after the signature
    has been verified — only authenticated traffic consumes the budget
    (see app/core/rate_limit.py).

    Returns the authenticated token on success.
    """
    if not x_oneflow_authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="x-oneflow-authorization header is required",
            headers={"X-Error-Code": "MISSING_AUTHORIZATION"},
        )

    if not x_oneflow_date:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="x-oneflow-date header is required",
            headers={"X-Error-Code": "MISSING_DATE"},
        )

    if not x_oneflow_algorithm:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="x-oneflow-algorithm header is required",
            headers={"X-Error-Code": "MISSING_ALGORITHM"},
        )

    if x_oneflow_algorithm.upper() != SUPPORTED_ALGORITHM:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Unsupported algorithm. Expected {SUPPORTED_ALGORITHM}",
            headers={"X-Error-Code": "UNSUPPORTED_ALGORITHM"},
        )

    if ":" not in x_oneflow_authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid x-oneflow-authorization format. Expected Token:Signature",
            headers={"X-Error-Code": "INVALID_AUTHORIZATION_FORMAT"},
        )

    token, provided_signature = x_oneflow_authorization.split(":", 1)
    if not token or not provided_signature:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid x-oneflow-authorization format. Expected Token:Signature",
            headers={"X-Error-Code": "INVALID_AUTHORIZATION_FORMAT"},
        )

    client = _get_client_by_token(session, token)
    if client is None:
        _log_auth_rejection(
            request,
            reason="INVALID_TOKEN",
            token=token,
            provided_signature=provided_signature,
            date_header=x_oneflow_date,
            algorithm_header=x_oneflow_algorithm,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid token",
            headers={"X-Error-Code": "INVALID_TOKEN"},
        )

    if not _verify_timestamp(x_oneflow_date):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Request timestamp is invalid or expired",
            headers={"X-Error-Code": "EXPIRED_TIMESTAMP"},
        )
    expected_signature = generate_signature(
        client.secret,
        request.method,
        request.url.path,
        x_oneflow_date,
    )
    if not hmac.compare_digest(provided_signature, expected_signature):
        _log_auth_rejection(
            request,
            reason="INVALID_SIGNATURE",
            token=token,
            provided_signature=provided_signature,
            date_header=x_oneflow_date,
            algorithm_header=x_oneflow_algorithm,
            expected_signature=expected_signature,
            client_label=f"{client.name} ({client.store_id})" if client.store_id else (client.name or "-"),
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid signature",
            headers={"X-Error-Code": "INVALID_SIGNATURE"},
        )

    enforce_client_rate_limit(client, scope="oneflow", token=token)
    return token


def get_client_store_id(
    session: Session = Depends(get_session),
    token: str = Depends(verify_oneflow_auth),
) -> str:
    """
    Verify OneFlow auth and return the client's store_id.

    Authentication reuses the router-level ``verify_oneflow_auth``
    dependency through FastAPI's per-request dependency cache, so each
    request passes verification — and the per-client rate limiter inside
    it — exactly ONCE. Calling ``verify_oneflow_auth`` directly here (the
    previous shape) ran the limiter twice per request with DB work between
    the two checks; under overload, interleaved requests orphaned each
    other's quota slots and admitted throughput collapsed to ~0 instead of
    throttling to the configured rate.

    Every accepted token maps to a clients-table row (no bootstrap
    credentials anymore), so a token that passes verification but has no
    client row — e.g. the client was deactivated between the two lookups —
    is rejected with 403 instead of silently losing store scoping.
    """
    client = _get_client_by_token(session, token)

    if client is None:
        logger.warning(
            "[OneFlowAuth] 403 INVALID_TOKEN (get_client_store_id): token=%r "
            "passed verification but has no active client row — deactivated "
            "between lookups?", token,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid token",
            headers={"X-Error-Code": "INVALID_TOKEN"},
        )

    return client.store_id
