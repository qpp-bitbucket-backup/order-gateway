"""
HP Site Flow OneFlow API Authentication

Validates requests using signed headers:
- x-oneflow-authorization: Token:Signature
- x-oneflow-date: ISO 8601 timestamp used in signing
- x-oneflow-algorithm: SHA256
"""
from datetime import datetime, timedelta, timezone
from typing import List, Optional
import hashlib
import hmac
import logging
import re

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader
from sqlmodel import Session, select

from app.core.config import settings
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
    description=(
        "Signing algorithm. SHA256 (the contract), or SHA1 — legacy, "
        "accepted only while ONEFLOW_ALLOW_SHA1_SIGNATURES is enabled."
    ),
    auto_error=False,
)


def build_string_to_sign(method: str, path: str, timestamp: str) -> str:
    """Build the string to sign: METHOD PATH TIMESTAMP."""
    return f"{method.upper()} {path} {timestamp}"


def generate_signature(
    secret: str, method: str, path: str, timestamp: str, *, algorithm: str = "sha256",
) -> str:
    """Generate the HMAC signature for a request (hex digest).

    *algorithm* selects the hash — "sha256" (the contract, 64 hex chars)
    or "sha1" (legacy compatibility, 40 hex chars)."""
    digest = hashlib.sha1 if algorithm == "sha1" else hashlib.sha256
    string_to_sign = build_string_to_sign(method, path, timestamp)
    return hmac.new(
        secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        digest,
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


# JavaScript Date string forms, parsed with ONE month-first regex after a
# token reorder: Date.prototype.toUTCString() is DAY-first
# ("Thu, 10 Dec 2026 02:46:57 GMT") while Date.prototype.toString() is
# month-first ("Thu Dec 10 2026 10:46:57 GMT+0800 (China Standard Time)")
# — the day-first form's two tokens are swapped before matching. The
# weekday token and the locale-dependent parenthetical timezone name are
# ignored; the optional ", " and GMT±HHMM offset tell the forms apart.
_JS_MONTHS = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
}
_JS_DATE_RE = re.compile(
    r"^[A-Za-z]{3},?\s+([A-Za-z]{3})\s+(\d{1,2})\s+(\d{4})\s+"
    r"(\d{1,2}):(\d{2}):(\d{2})\s+GMT(?:([+-])(\d{1,2})(\d{2}))?$"
)


def _parse_iso_timestamp(timestamp: str) -> Optional[datetime]:
    """Parse the x-oneflow-date value into an instant.

    Primary format is ISO 8601 (the OneFlow contract). Also tolerated —
    the JavaScript ``Date`` string forms some clients emit, e.g. Postman
    scripts that string-concatenate a raw Date object:
    ``Date.prototype.toString()`` ("Thu Dec 10 2026 10:46:57 GMT+0800
    (China Standard Time)" — the locale-dependent parenthetical timezone
    name is dropped, the GMT±HHMM offset pins the instant) and
    ``Date.prototype.toUTCString()`` ("Thu, 10 Dec 2026 02:46:57 GMT",
    treated as UTC).
    """
    raw = str(timestamp or "").strip()
    try:
        normalized = raw.replace("Z", "+00:00")
        return datetime.fromisoformat(normalized)
    except (ValueError, TypeError):
        pass
    # JS forms: strip the parenthetical timezone name ("(China Standard
    # Time)" / "(中国标准时间)" / "(Coordinated Universal Time)" — locale
    # dependent), then reorder toUTCString's day-first tokens
    # ("Thu, 10 Dec") into toString's month-first order ("Thu Dec 10")
    # so the single month-first regex below covers both.
    js_form = raw.split("(", 1)[0].strip()
    tokens = js_form.split()
    if len(tokens) >= 3 and tokens[1].rstrip(",").isdigit():
        tokens[1], tokens[2] = tokens[2], tokens[1]
        js_form = " ".join(tokens)
    match = _JS_DATE_RE.match(js_form)
    if match:
        mon, day, year, hh, mi, ss, sign, off_h, off_m = match.groups()
        month = _JS_MONTHS.get(mon.capitalize())
        if month is None:
            return None
        if sign is not None:
            offset = timedelta(hours=int(off_h), minutes=int(off_m))
            if sign == "-":
                offset = -offset
            tz = timezone(offset)
        else:
            tz = timezone.utc  # toUTCString: GMT wall clock is UTC
        try:
            return datetime(
                int(year), month, int(day), int(hh), int(mi), int(ss),
                tzinfo=tz,
            )
        except ValueError:
            return None
    return None


def _verify_timestamp(timestamp: str, max_age: int = MAX_TIMESTAMP_AGE_SECONDS) -> bool:
    request_time = _parse_iso_timestamp(timestamp)
    if request_time is None:
        return False

    if request_time.tzinfo is None:
        request_time = request_time.replace(tzinfo=timezone.utc)

    current_time = datetime.now(timezone.utc)
    return abs((current_time - request_time).total_seconds()) <= max_age


# Clients are expected to sign the SAME string they send in x-oneflow-date
# (the contract). VFS however renders its +08:00 local timestamps
# differently between signing and the header — e.g. it signs the
# UTC-normalized "...Z" form while sending the "+08:00" offset form of the
# same instant, or vice versa — so the signature mismatches although the
# instant is identical. Verification therefore accepts the canonical
# renderings of the SAME parsed instant (see _timestamp_signature_forms);
# freshness still bounds the instant itself (+-MAX_TIMESTAMP_AGE_SECONDS),
# so replay protection is unchanged.
_FALLBACK_SIGN_TZ = timezone(timedelta(hours=8))


def _timestamp_signature_forms(date_header: str) -> List[str]:
    """Candidate timestamp strings for the string-to-sign: the verbatim
    header value (the contract) plus canonical renderings of the SAME
    parsed instant — UTC millisecond form with and without "Z", the
    fallback (+08:00) wall-clock form with and without offset. Dedup'd; an
    unparseable header yields just the verbatim form (freshness rejects it
    anyway)."""
    forms = [date_header]
    instant = _parse_iso_timestamp(date_header)
    if instant is not None:
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=timezone.utc)
        utc_ms = instant.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
        local_ms = instant.astimezone(_FALLBACK_SIGN_TZ).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
        for base in (utc_ms, local_ms):
            for suffix in ("Z", ""):
                if base + suffix not in forms:
                    forms.append(base + suffix)
        offset_form = f"{local_ms}+08:00"
        if offset_form not in forms:
            forms.append(offset_form)
    return forms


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
    expected_signatures: Optional[List[str]] = None,
    client: Optional[Client] = None,
    hint: str = "",
) -> None:
    """Log the full request context of a rejected OneFlow request (the 403
    paths of verify_oneflow_auth) so VFS-side signing problems are
    diagnosable from the gateway logs: method/URL, all request headers, the
    parsed auth parts, the exact string-to-sign and both signatures (the
    secret itself is never logged). Defensive by design — logging must
    never break the auth path."""
    url = getattr(request, "url", None)
    headers = dict(getattr(request, "headers", None) or {})
    string_to_sign = (
        build_string_to_sign(request.method, url.path, date_header)
        if date_header else ""
    )
    client_label = "-"
    if client is not None:
        name = getattr(client, "name", None) or "-"
        store_id = getattr(client, "store_id", None)
        client_label = f"{name} ({store_id})" if store_id else str(name)
    expected = ", ".join(expected_signatures) if expected_signatures else ""
    logger.warning(
        "[OneFlowAuth] 403 %s | method=%s url=%s client=%s token=%r "
        "date=%r algorithm=%r provided_signature=%r string_to_sign=%r "
        "expected_signatures=[%s]%s headers=%s",
        reason,
        getattr(request, "method", "?"),
        str(url) if url is not None else "?",
        client_label,
        token,
        date_header,
        algorithm_header,
        provided_signature,
        string_to_sign,
        expected or "-",
        f" hint: {hint}" if hint else "",
        headers,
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

    allowed_algorithms = {"SHA256"}
    if settings.ONEFLOW_ALLOW_SHA1_SIGNATURES:
        allowed_algorithms.add("SHA1")
    if x_oneflow_algorithm.upper() not in allowed_algorithms:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=(
                f"Unsupported algorithm. Expected one of "
                f"{', '.join(sorted(allowed_algorithms))}"
            ),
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
    # Signature verification honors the DECLARED algorithm first: a SHA1
    # header verifies directly against HMAC-SHA1. A SHA256 declaration
    # that fails falls back to HMAC-SHA1 (ONEFLOW_ALLOW_SHA1_SIGNATURES,
    # default on) — some VFS production clients sign with SHA-1 (40 hex
    # chars) while their header still says SHA256. Every SHA-1 acceptance
    # is logged (WARNING) so the legacy usage stays visible until the
    # client migrates to HMAC-SHA256.
    primary_algorithm = "sha1" if x_oneflow_algorithm.upper() == "SHA1" else "sha256"
    expected_signatures = [
        generate_signature(
            client.secret, request.method, request.url.path, ts_form,
            algorithm=primary_algorithm,
        )
        for ts_form in _timestamp_signature_forms(x_oneflow_date)
    ]
    signature_verified = any(
        hmac.compare_digest(provided_signature, sig)
        for sig in expected_signatures
    )
    sha1_used = primary_algorithm == "sha1" and signature_verified

    if (
        not signature_verified
        and primary_algorithm == "sha256"
        and settings.ONEFLOW_ALLOW_SHA1_SIGNATURES
    ):
        sha1_signatures = [
            generate_signature(
                client.secret, request.method, request.url.path, ts_form,
                algorithm="sha1",
            )
            for ts_form in _timestamp_signature_forms(x_oneflow_date)
        ]
        if any(
            hmac.compare_digest(provided_signature, sig)
            for sig in sha1_signatures
        ):
            signature_verified = True
            sha1_used = True

    if sha1_used:
        logger.warning(
            "[OneFlowAuth] Order %s %s token=%r authenticated with legacy "
            "HMAC-SHA1 (header declares %s) — ask the client to migrate "
            "to HmacSHA256",
            request.method, request.url.path, token, x_oneflow_algorithm,
        )

    if not signature_verified:
        # Digest-length diagnosis: HMAC-SHA256 always yields 64 hex chars.
        # A 40-char signature is an HMAC-SHA1 digest — the client signed
        # with the wrong algorithm while the header still says SHA256.
        signature_hint = ""
        if len(provided_signature) != 64:
            if len(provided_signature) == 40:
                signature_hint = (
                    "provided signature is 40 hex chars (HMAC-SHA1 digest)"
                    + (
                        " but did not match the SHA-1 HMAC either"
                        if settings.ONEFLOW_ALLOW_SHA1_SIGNATURES
                        else " and HMAC-SHA1 is not accepted "
                             "(ONEFLOW_ALLOW_SHA1_SIGNATURES=false)"
                    )
                )
            else:
                signature_hint = (
                    f"provided signature is {len(provided_signature)} hex chars "
                    "(HMAC-SHA256 produces 64)"
                )
        _log_auth_rejection(
            request,
            reason="INVALID_SIGNATURE",
            token=token,
            provided_signature=provided_signature,
            date_header=x_oneflow_date,
            algorithm_header=x_oneflow_algorithm,
            expected_signatures=expected_signatures,
            client=client,
            hint=signature_hint,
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
