"""Unit tests for OneFlow signed-header authentication (app/core/auth_oneflow.py)."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.core.auth_oneflow import (
    SUPPORTED_ALGORITHM,
    build_auth_headers,
    build_string_to_sign,
    generate_signature,
    get_client_store_id,
    verify_oneflow_auth,
    _get_client_by_token,
    _get_client_secret,
    _parse_iso_timestamp,
    _verify_timestamp,
)
from app.models.client import Client

SECRET = "test-secret"
TOKEN = "test-token"
# Known-answer vector: HMAC-SHA256("test-secret", "POST /api/order 2026-01-01T12:00:00.000Z")
KNOWN_DIGEST = "5eb43d34789cde45f542b7de491e960cf570ed1cfb5b29b8b12d1514685241ba"
TS = "2026-01-01T12:00:00.000Z"


def _fresh_timestamp(offset_seconds: int = 0) -> str:
    return (
        datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    ).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _fake_request(method: str = "POST", path: str = "/api/order") -> SimpleNamespace:
    return SimpleNamespace(method=method, url=SimpleNamespace(path=path))


def _valid_headers(ts: str = TS) -> dict:
    signature = generate_signature(SECRET, "POST", "/api/order", ts)
    return {
        "x_oneflow_authorization": f"{TOKEN}:{signature}",
        "x_oneflow_date": ts,
        "x_oneflow_algorithm": SUPPORTED_ALGORITHM,
    }


def _fake_client(secret: str = SECRET):
    """Minimal clients-table row stand-in for verify_oneflow_auth (which
    now resolves the whole row instead of just the secret, so it can also
    enforce the per-client rate limit after authentication)."""
    return SimpleNamespace(secret=secret, rate_limit_rps=None, store_id="store-001")


class TestStringToSign:
    """Test build_string_to_sign."""

    def test_format(self):
        assert build_string_to_sign("POST", "/api/order", TS) == f"POST /api/order {TS}"

    def test_method_uppercased(self):
        assert build_string_to_sign("post", "/api/order", TS) == f"POST /api/order {TS}"


class TestGenerateSignature:
    """Test HMAC-SHA256 signature generation (known-answer vector)."""

    def test_known_answer(self):
        assert generate_signature(SECRET, "POST", "/api/order", TS) == KNOWN_DIGEST

    def test_changes_with_secret(self):
        assert generate_signature("other-secret", "POST", "/api/order", TS) != KNOWN_DIGEST

    def test_changes_with_path(self):
        assert generate_signature(SECRET, "POST", "/api/other", TS) != KNOWN_DIGEST

    def test_changes_with_timestamp(self):
        other_ts = "2026-01-01T12:00:01.000Z"
        assert generate_signature(SECRET, "POST", "/api/order", other_ts) != KNOWN_DIGEST


class TestBuildAuthHeaders:
    """Test outbound auth header construction."""

    def test_contains_all_three_headers(self):
        headers = build_auth_headers(TOKEN, SECRET, "POST", "/api/order", timestamp=TS)
        assert set(headers) == {
            "x-oneflow-authorization",
            "x-oneflow-date",
            "x-oneflow-algorithm",
        }

    def test_values(self):
        headers = build_auth_headers(TOKEN, SECRET, "POST", "/api/order", timestamp=TS)
        assert headers["x-oneflow-authorization"] == f"{TOKEN}:{KNOWN_DIGEST}"
        assert headers["x-oneflow-date"] == TS
        assert headers["x-oneflow-algorithm"] == "SHA256"

    def test_default_timestamp_is_fresh(self):
        # The header is millisecond-truncated, so allow a small rounding
        # margin on the lower bound.
        before = datetime.now(timezone.utc) - timedelta(milliseconds=5)
        headers = build_auth_headers(TOKEN, SECRET, "POST", "/api/order")
        parsed = _parse_iso_timestamp(headers["x-oneflow-date"])
        after = datetime.now(timezone.utc) + timedelta(milliseconds=5)
        assert parsed is not None and before <= parsed <= after


class TestParseIsoTimestamp:
    """Test ISO 8601 timestamp parsing."""

    def test_z_suffix(self):
        parsed = _parse_iso_timestamp("2026-01-01T12:00:00.000Z")
        assert parsed == datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    def test_explicit_offset(self):
        parsed = _parse_iso_timestamp("2026-01-01T20:00:00+08:00")
        assert parsed == datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    def test_invalid_returns_none(self):
        assert _parse_iso_timestamp("not-a-timestamp") is None
        assert _parse_iso_timestamp("") is None


class TestVerifyTimestamp:
    """Test timestamp freshness window (±300s)."""

    def test_fresh(self):
        assert _verify_timestamp(_fresh_timestamp()) is True

    def test_future_within_window(self):
        assert _verify_timestamp(_fresh_timestamp(offset_seconds=200)) is True

    def test_expired(self):
        assert _verify_timestamp(_fresh_timestamp(offset_seconds=-301)) is False

    def test_far_future_rejected(self):
        assert _verify_timestamp(_fresh_timestamp(offset_seconds=301)) is False

    def test_naive_treated_as_utc(self):
        naive = datetime.now(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M:%S")
        assert _verify_timestamp(naive) is True

    def test_invalid(self):
        assert _verify_timestamp("garbage") is False

    def test_parse_js_toutcstring_exact_string(self):
        # Direct parser pin: the exact Date.toUTCString() rendering must
        # resolve to the corresponding UTC instant.
        assert _parse_iso_timestamp("Thu, 10 Dec 2026 03:38:43 GMT") == datetime(
            2026, 12, 10, 3, 38, 43, tzinfo=timezone.utc
        )

    def test_parse_js_tostring_exact_string(self):
        # Direct parser pin: Date.toString() with the parenthetical name
        # dropped. The wall clock (10:46:57) is rendered in the +08:00
        # offset it declares — the same instant as 02:46:57 UTC.
        parsed = _parse_iso_timestamp(
            "Thu Dec 10 2026 10:46:57 GMT+0800 (China Standard Time)"
        )
        assert parsed == datetime(
            2026, 12, 10, 2, 46, 57, tzinfo=timezone.utc
        )

    def test_js_date_tostring_form_accepted(self):
        # Postman scripts that string-concatenate a raw Date sign AND send
        # Date.prototype.toString(): "Thu Dec 10 2026 10:46:57 GMT+0800
        # (China Standard Time)" — the parenthetical timezone name is
        # locale-dependent and dropped; the GMT±HHMM offset pins the
        # instant.
        now = datetime.now(timezone.utc)
        plus8 = timezone(timedelta(hours=8))
        js_ts = (
            now.astimezone(plus8).strftime("%a %b %d %Y %H:%M:%S")
            + " GMT+0800 (China Standard Time)"
        )
        assert _verify_timestamp(js_ts) is True
        # Chinese-locale parenthetical renders the same instant.
        assert _verify_timestamp(
            js_ts.replace("(China Standard Time)", "(中国标准时间)")
        ) is True
        # Offset is honored: a UTC clock 8 hours stale, dressed in +0800
        # wall time, is rejected.
        stale = (
            (now - timedelta(hours=8, seconds=1))
            .astimezone(plus8)
            .strftime("%a %b %d %Y %H:%M:%S")
            + " GMT+0800 (China Standard Time)"
        )
        assert _verify_timestamp(stale) is False

    def test_js_date_toutcstring_form_accepted(self):
        now = datetime.now(timezone.utc)
        utc_ts = now.strftime("%a, %d %b %Y %H:%M:%S") + " GMT"
        assert _verify_timestamp(utc_ts) is True
        stale = (now - timedelta(hours=1)).strftime("%a, %d %b %Y %H:%M:%S") + " GMT"
        assert _verify_timestamp(stale) is False


class TestVerifyOneflowAuth:
    """Test the FastAPI dependency end-to-end (DB lookup patched)."""

    def _call(self, headers: dict, request=None):
        return verify_oneflow_auth(
            request=request or _fake_request(),
            session=None,
            x_oneflow_authorization=headers.get("x_oneflow_authorization"),
            x_oneflow_date=headers.get("x_oneflow_date"),
            x_oneflow_algorithm=headers.get("x_oneflow_algorithm"),
        )

    @pytest.mark.parametrize("missing", ["authorization", "date", "algorithm"])
    def test_missing_header_rejected_401(self, missing):
        headers = _valid_headers(ts=_fresh_timestamp())
        headers.pop(f"x_oneflow_{missing}")
        with pytest.raises(HTTPException) as exc:
            self._call(headers)
        assert exc.value.status_code == 401

    def test_unsupported_algorithm_rejected_401(self):
        headers = _valid_headers(ts=_fresh_timestamp())
        headers["x_oneflow_algorithm"] = "MD5"
        with pytest.raises(HTTPException) as exc:
            self._call(headers)
        assert exc.value.status_code == 401

    def test_malformed_authorization_rejected_401(self):
        headers = _valid_headers(ts=_fresh_timestamp())
        headers["x_oneflow_authorization"] = "no-colon-here"
        with pytest.raises(HTTPException) as exc:
            self._call(headers)
        assert exc.value.status_code == 401

    def test_empty_token_or_signature_rejected_401(self):
        headers = _valid_headers(ts=_fresh_timestamp())
        headers["x_oneflow_authorization"] = ":sig-only"
        with pytest.raises(HTTPException) as exc:
            self._call(headers)
        assert exc.value.status_code == 401

    def test_unknown_token_rejected_403(self):
        headers = _valid_headers(ts=_fresh_timestamp())
        with patch("app.core.auth_oneflow._get_client_by_token", return_value=None):
            with pytest.raises(HTTPException) as exc:
                self._call(headers)
        assert exc.value.status_code == 403

    def test_expired_timestamp_rejected_401(self):
        headers = _valid_headers(ts=_fresh_timestamp(offset_seconds=-600))
        with patch("app.core.auth_oneflow._get_client_by_token", return_value=_fake_client()):
            with pytest.raises(HTTPException) as exc:
                self._call(headers)
        assert exc.value.status_code == 401

    def test_wrong_signature_rejected_403(self):
        ts = _fresh_timestamp()
        headers = {
            "x_oneflow_authorization": f"{TOKEN}:deadbeef",
            "x_oneflow_date": ts,
            "x_oneflow_algorithm": SUPPORTED_ALGORITHM,
        }
        with patch("app.core.auth_oneflow._get_client_by_token", return_value=_fake_client()):
            with pytest.raises(HTTPException) as exc:
                self._call(headers)
        assert exc.value.status_code == 403

    def test_valid_signature_returns_token(self):
        headers = _valid_headers(ts=_fresh_timestamp())
        with patch("app.core.auth_oneflow._get_client_by_token", return_value=_fake_client()):
            assert self._call(headers) == TOKEN

    def test_signature_matches_when_utc_and_local_forms_differ(self):
        # VFS renders its +08:00 timestamps differently between signing
        # and the header — same instant, different string — so the HMAC
        # differs although the timestamp is fresh. Both directions must
        # verify: signing the UTC "...Z" form while sending the "+08:00"
        # offset form, and the reverse.
        now_utc = datetime.now(timezone.utc)
        plus8 = timezone(timedelta(hours=8))
        utc_form = now_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        local_form = (
            now_utc.astimezone(plus8).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
            + "+08:00"
        )

        with patch("app.core.auth_oneflow._get_client_by_token", return_value=_fake_client()):
            # Signed the UTC form, sent the local offset form.
            assert verify_oneflow_auth(
                request=_fake_request(), session=None,
                x_oneflow_authorization=(
                    f"{TOKEN}:{generate_signature(SECRET, 'POST', '/api/order', utc_form)}"
                ),
                x_oneflow_date=local_form,
                x_oneflow_algorithm=SUPPORTED_ALGORITHM,
            ) == TOKEN
            # Signed the local offset form, sent the UTC form.
            assert verify_oneflow_auth(
                request=_fake_request(), session=None,
                x_oneflow_authorization=(
                    f"{TOKEN}:{generate_signature(SECRET, 'POST', '/api/order', local_form)}"
                ),
                x_oneflow_date=utc_form,
                x_oneflow_algorithm=SUPPORTED_ALGORITHM,
            ) == TOKEN

    def test_signature_matches_naive_form_without_z(self):
        # A client signing the naive UTC wall clock (no offset marker)
        # while sending the "...Z" header form of the same instant.
        utc_form = _fresh_timestamp()
        naive_form = utc_form[:-1]  # strip the trailing "Z"
        with patch("app.core.auth_oneflow._get_client_by_token", return_value=_fake_client()):
            assert verify_oneflow_auth(
                request=_fake_request(), session=None,
                x_oneflow_authorization=(
                    f"{TOKEN}:{generate_signature(SECRET, 'POST', '/api/order', naive_form)}"
                ),
                x_oneflow_date=utc_form,
                x_oneflow_algorithm=SUPPORTED_ALGORITHM,
            ) == TOKEN

    def test_js_date_tostring_headers_verify_end_to_end(self):
        # The exact Postman pattern: a raw Date object is string-
        # concatenated into BOTH the signed string and the x-oneflow-date
        # header — Date.prototype.toString() form everywhere. The
        # signature is verbatim-matched; the timestamp parser understands
        # the JS form.
        now = datetime.now(timezone.utc)
        plus8 = timezone(timedelta(hours=8))
        js_ts = (
            now.astimezone(plus8).strftime("%a %b %d %Y %H:%M:%S")
            + " GMT+0800 (China Standard Time)"
        )
        signature = generate_signature(SECRET, "POST", "/api/order", js_ts)
        with patch("app.core.auth_oneflow._get_client_by_token", return_value=_fake_client()):
            assert verify_oneflow_auth(
                request=_fake_request(), session=None,
                x_oneflow_authorization=f"{TOKEN}:{signature}",
                x_oneflow_date=js_ts,
                x_oneflow_algorithm=SUPPORTED_ALGORITHM,
            ) == TOKEN

    def test_signature_is_path_sensitive(self):
        # A signature valid for /api/order must not verify for another path.
        ts = _fresh_timestamp()
        signature = generate_signature(SECRET, "POST", "/api/order", ts)
        headers = {
            "x_oneflow_authorization": f"{TOKEN}:{signature}",
            "x_oneflow_date": ts,
            "x_oneflow_algorithm": SUPPORTED_ALGORITHM,
        }
        with patch("app.core.auth_oneflow._get_client_by_token", return_value=_fake_client()):
            with pytest.raises(HTTPException) as exc:
                self._call(headers, request=_fake_request(path="/api/order/other"))
        assert exc.value.status_code == 403


class TestGetClientStoreId:
    """Test the store-scoping wrapper around verify_oneflow_auth.

    Authentication is declared as Depends(verify_oneflow_auth) (cached per
    request), so the wrapper only maps a verified token to its client row.
    """

    def test_returns_client_store_id(self):
        with patch(
            "app.core.auth_oneflow._get_client_by_token",
            return_value=SimpleNamespace(store_id="store-001"),
        ):
            assert get_client_store_id(session=None, token=TOKEN) == "store-001"

    def test_missing_client_row_rejected_403(self):
        """No bootstrap credentials anymore: a verified token with no
        clients-table row (e.g. deactivated between the two lookups) is a
        403, not a None that would silently drop store scoping."""
        with patch(
            "app.core.auth_oneflow._get_client_by_token", return_value=None
        ):
            with pytest.raises(HTTPException) as exc:
                get_client_store_id(session=None, token=TOKEN)
        assert exc.value.status_code == 403
        assert exc.value.headers["X-Error-Code"] == "INVALID_TOKEN"


class TestNoEnvironmentVariableFallback:
    """Credentials live only in the clients table — there is no
    environment-variable fallback for the former bootstrap token."""

    @pytest.fixture(name="db_session")
    def db_session_fixture(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SQLModel.metadata.create_all(engine)
        with Session(engine) as session:
            yield session

    def test_empty_table_returns_none_for_any_token(self, db_session):
        # Even the former bootstrap default value has no special meaning.
        assert _get_client_by_token(db_session, "oneflow-token-change-in-production") is None
        assert _get_client_secret(db_session, "oneflow-token-change-in-production") is None
        assert _get_client_secret(db_session, "anything-else") is None

    def test_lookup_resolves_client_rows_only(self, db_session):
        db_session.add(Client(
            name="c1",
            store_id="store-001",
            token=TOKEN,
            secret=SECRET,
        ))
        db_session.commit()

        client = _get_client_by_token(db_session, TOKEN)
        assert client is not None and client.store_id == "store-001"
        assert _get_client_secret(db_session, TOKEN) == SECRET

    def test_inactive_client_not_resolved(self, db_session):
        db_session.add(Client(
            name="c1",
            store_id="store-001",
            token=TOKEN,
            secret=SECRET,
            is_active=False,
        ))
        db_session.commit()

        assert _get_client_by_token(db_session, TOKEN) is None
        assert _get_client_secret(db_session, TOKEN) is None


class TestRejectionLogging:
    """403 rejections must log the full request context so VFS-side signing
    problems are diagnosable from the gateway logs (method/URL, headers,
    token, string-to-sign, both signatures — never the secret)."""

    @staticmethod
    def _request(path="/api/order/validate"):
        return SimpleNamespace(
            method="POST",
            url=SimpleNamespace(path=path),
            headers={"user-agent": "vfs/1.0", "host": "og.example"},
        )

    def test_invalid_token_logs_request_info(self, caplog):
        headers = _valid_headers(ts=_fresh_timestamp())
        with patch("app.core.auth_oneflow._get_client_by_token", return_value=None):
            with pytest.raises(HTTPException) as exc:
                verify_oneflow_auth(
                    request=self._request(),
                    session=None,
                    x_oneflow_authorization=headers["x_oneflow_authorization"],
                    x_oneflow_date=headers["x_oneflow_date"],
                    x_oneflow_algorithm=headers["x_oneflow_algorithm"],
                )
        assert exc.value.status_code == 403

        msg = caplog.records[-1].getMessage()
        assert "403 INVALID_TOKEN" in msg
        assert "/api/order/validate" in msg
        assert f"token={TOKEN!r}" in msg
        assert "string_to_sign='POST /api/order/validate" in msg
        assert "vfs/1.0" in msg
        assert "expected_signatures=[-]" in msg  # no secret to compare against

    def test_invalid_signature_logs_both_signatures(self, caplog):
        ts = _fresh_timestamp()
        fake_client = SimpleNamespace(
            name="VFS Co", secret=SECRET, rate_limit_rps=None,
            store_id="store-001",
        )
        with patch("app.core.auth_oneflow._get_client_by_token", return_value=fake_client):
            with pytest.raises(HTTPException) as exc:
                verify_oneflow_auth(
                    request=self._request(),
                    session=None,
                    x_oneflow_authorization=f"{TOKEN}:deadbeef",
                    x_oneflow_date=ts,
                    x_oneflow_algorithm=SUPPORTED_ALGORITHM,
                )
        assert exc.value.status_code == 403

        msg = caplog.records[-1].getMessage()
        assert "403 INVALID_SIGNATURE" in msg
        assert "VFS Co (store-001)" in msg
        assert "deadbeef" in msg                          # provided signature
        assert f"POST /api/order/validate {ts}" in msg    # string to sign
        # Expected signature for ops to diff against the provided one.
        expected = generate_signature(SECRET, "POST", "/api/order/validate", ts)
        assert expected in msg
        # Digest-length diagnosis: 8 hex chars is not HMAC-SHA256.
        assert "8 hex chars" in msg

    def test_invalid_signature_sha1_length_hint(self, caplog):
        # A 40-hex-char signature is an HMAC-SHA1 digest: when even the
        # SHA-1 fallback does not match, the rejection says so.
        ts = _fresh_timestamp()
        fake_client = SimpleNamespace(
            name="VFS Co", secret=SECRET, rate_limit_rps=None,
            store_id="store-001",
        )
        sha1_len_sig = "a" * 40
        with patch("app.core.auth_oneflow._get_client_by_token", return_value=fake_client):
            with pytest.raises(HTTPException) as exc:
                verify_oneflow_auth(
                    request=SimpleNamespace(
                        method="POST", url=SimpleNamespace(path="/api/order/validate"),
                        headers={"user-agent": "vfs"},
                    ),
                    session=None,
                    x_oneflow_authorization=f"{TOKEN}:{sha1_len_sig}",
                    x_oneflow_date=ts,
                    x_oneflow_algorithm=SUPPORTED_ALGORITHM,
                )
        assert exc.value.status_code == 403

        msg = caplog.records[-1].getMessage()
        assert "40 hex chars" in msg
        assert "HMAC-SHA1 digest" in msg
        assert "did not match the SHA-1 HMAC" in msg

    def test_sha1_signature_accepted_as_legacy_fallback(self, caplog):
        # VFS production clients signing with HMAC-SHA1 (40 hex chars)
        # while the header declares SHA256: the same string-to-sign forms
        # are retried with SHA-1 and accepted (flag on by default), with a
        # WARNING so the legacy usage stays visible.
        ts = _fresh_timestamp()
        sha1_signature = generate_signature(
            SECRET, "POST", "/api/order", ts, algorithm="sha1",
        )
        assert len(sha1_signature) == 40  # SHA-1 digest length
        with patch("app.core.auth_oneflow._get_client_by_token", return_value=_fake_client()):
            assert verify_oneflow_auth(
                request=_fake_request(), session=None,
                x_oneflow_authorization=f"{TOKEN}:{sha1_signature}",
                x_oneflow_date=ts,
                x_oneflow_algorithm=SUPPORTED_ALGORITHM,
            ) == TOKEN
        assert any(
            "legacy HMAC-SHA1" in r.getMessage() for r in caplog.records
        )

    def test_sha1_signature_rejected_when_flag_off(self, monkeypatch, caplog):
        from app.core.config import settings
        monkeypatch.setattr(settings, "ONEFLOW_ALLOW_SHA1_SIGNATURES", False)
        ts = _fresh_timestamp()
        sha1_signature = generate_signature(
            SECRET, "POST", "/api/order", ts, algorithm="sha1",
        )
        with patch("app.core.auth_oneflow._get_client_by_token", return_value=_fake_client()):
            with pytest.raises(HTTPException) as exc:
                verify_oneflow_auth(
                    request=_fake_request(), session=None,
                    x_oneflow_authorization=f"{TOKEN}:{sha1_signature}",
                    x_oneflow_date=ts,
                    x_oneflow_algorithm=SUPPORTED_ALGORITHM,
                )
        assert exc.value.status_code == 403
        assert "ONEFLOW_ALLOW_SHA1_SIGNATURES=false" in caplog.records[-1].getMessage()

    def test_sha1_signature_form_mismatch_still_supported(self):
        # The legacy SHA-1 fallback goes through the same timestamp-form
        # candidates: sign the UTC form, send the local offset form.
        now_utc = datetime.now(timezone.utc)
        plus8 = timezone(timedelta(hours=8))
        utc_form = now_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        local_form = (
            now_utc.astimezone(plus8).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
            + "+08:00"
        )
        sha1_signature = generate_signature(
            SECRET, "POST", "/api/order", utc_form, algorithm="sha1",
        )
        with patch("app.core.auth_oneflow._get_client_by_token", return_value=_fake_client()):
            assert verify_oneflow_auth(
                request=_fake_request(), session=None,
                x_oneflow_authorization=f"{TOKEN}:{sha1_signature}",
                x_oneflow_date=local_form,
                x_oneflow_algorithm=SUPPORTED_ALGORITHM,
            ) == TOKEN

    def test_declared_sha1_with_sha1_signature_accepted(self, caplog):
        # Honest declaration: header says SHA1 and the signature really is
        # HMAC-SHA1 — verifies directly (no 401 at the algorithm gate).
        ts = _fresh_timestamp()
        sha1_signature = generate_signature(
            SECRET, "POST", "/api/order", ts, algorithm="sha1",
        )
        with patch("app.core.auth_oneflow._get_client_by_token", return_value=_fake_client()):
            assert verify_oneflow_auth(
                request=_fake_request(), session=None,
                x_oneflow_authorization=f"{TOKEN}:{sha1_signature}",
                x_oneflow_date=ts,
                x_oneflow_algorithm="SHA1",
            ) == TOKEN
        assert any(
            "legacy HMAC-SHA1 (header declares SHA1)" in r.getMessage()
            for r in caplog.records
        )

    def test_declared_sha1_rejected_when_flag_off(self, monkeypatch):
        from app.core.config import settings
        monkeypatch.setattr(settings, "ONEFLOW_ALLOW_SHA1_SIGNATURES", False)
        ts = _fresh_timestamp()
        sha1_signature = generate_signature(
            SECRET, "POST", "/api/order", ts, algorithm="sha1",
        )
        with patch("app.core.auth_oneflow._get_client_by_token", return_value=_fake_client()):
            with pytest.raises(HTTPException) as exc:
                verify_oneflow_auth(
                    request=_fake_request(), session=None,
                    x_oneflow_authorization=f"{TOKEN}:{sha1_signature}",
                    x_oneflow_date=ts,
                    x_oneflow_algorithm="SHA1",
                )
        assert exc.value.status_code == 401
        assert exc.value.headers["X-Error-Code"] == "UNSUPPORTED_ALGORITHM"

    def test_declared_sha1_with_sha256_signature_rejected(self):
        # Declared SHA1 but signed SHA256: no reverse fallback — the
        # declaration must match the digest.
        ts = _fresh_timestamp()
        sha256_signature = generate_signature(SECRET, "POST", "/api/order", ts)
        with patch("app.core.auth_oneflow._get_client_by_token", return_value=_fake_client()):
            with pytest.raises(HTTPException) as exc:
                verify_oneflow_auth(
                    request=_fake_request(), session=None,
                    x_oneflow_authorization=f"{TOKEN}:{sha256_signature}",
                    x_oneflow_date=ts,
                    x_oneflow_algorithm="SHA1",
                )
        assert exc.value.status_code == 403

    def test_logging_never_breaks_request_objects_without_headers(self, caplog):
        # The legacy test fake carries no headers attribute — the logging
        # helper must stay defensive and not turn a 403 into a 500.
        headers = _valid_headers(ts=_fresh_timestamp())
        with patch("app.core.auth_oneflow._get_client_by_token", return_value=None):
            with pytest.raises(HTTPException) as exc:
                verify_oneflow_auth(
                    request=_fake_request(),
                    session=None,
                    x_oneflow_authorization=headers["x_oneflow_authorization"],
                    x_oneflow_date=headers["x_oneflow_date"],
                    x_oneflow_algorithm=headers["x_oneflow_algorithm"],
                )
        assert exc.value.status_code == 403
        assert "403 INVALID_TOKEN" in caplog.records[-1].getMessage()
