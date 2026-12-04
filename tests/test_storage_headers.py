"""Storage calls work with both Supabase key kinds (legacy service_role JWT, new secret key)."""

from app.core.storage import _headers


def test_new_secret_keys_go_on_the_apikey_header_only() -> None:
    h = _headers("sb_secret_abc123_def45678", **{"Content-Type": "application/pdf"})
    assert h == {"apikey": "sb_secret_abc123_def45678", "Content-Type": "application/pdf"}
    assert "Authorization" not in h


def test_the_legacy_service_role_jwt_keeps_both_headers() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.e30.sig"
    assert _headers(jwt) == {"apikey": jwt, "Authorization": f"Bearer {jwt}"}
