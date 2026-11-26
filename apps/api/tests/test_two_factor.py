"""TOTP helpers (no database required)."""
import base64

import pyotp

from app.core.two_factor import (
    consume_recovery_code,
    generate_recovery_codes,
    generate_secret,
    hash_recovery_code,
    hash_recovery_codes,
    normalize_code,
    provisioning_uri,
    qr_svg_data_url,
    verify_code,
)


def test_generated_secret_is_base32_and_verifiable():
    secret = generate_secret()
    assert len(secret) >= 16
    assert verify_code(secret, pyotp.TOTP(secret).now())


def test_verify_code_accepts_spaces_and_rejects_bad_input():
    secret = generate_secret()
    code = pyotp.TOTP(secret).now()
    spaced = f"{code[:3]} {code[3:]}"
    assert verify_code(secret, spaced)
    assert not verify_code(secret, "12345")
    assert not verify_code(secret, "abcdef")
    assert not verify_code(secret, "")
    assert not verify_code(None, code)


def test_verify_code_allows_one_step_of_drift():
    secret = generate_secret()
    previous = pyotp.TOTP(secret).at(__import__("time").time() - 30)
    assert verify_code(secret, previous, valid_window=1)


def test_provisioning_uri_contains_issuer_and_secret():
    secret = generate_secret()
    uri = provisioning_uri(secret, "user@example.com")
    assert uri.startswith("otpauth://totp/")
    assert "QualityAgent" in uri
    assert f"secret={secret}" in uri
    assert "user%40example.com" in uri


def test_qr_data_url_is_inline_svg():
    uri = provisioning_uri(generate_secret(), "user@example.com")
    data_url = qr_svg_data_url(uri)
    assert data_url.startswith("data:image/svg+xml;base64,")
    raw = base64.b64decode(data_url.split(",", 1)[1])
    assert b"<svg" in raw


def test_recovery_codes_are_unique_and_formatted():
    codes = generate_recovery_codes()
    assert len(codes) == 8
    assert len(set(codes)) == 8
    for code in codes:
        assert len(code) == 9 and code[4] == "-"


def test_recovery_code_hashing_is_case_and_separator_insensitive():
    assert hash_recovery_code("abcd-efgh") == hash_recovery_code("ABCD EFGH")
    assert normalize_code(" 123 456 ") == "123456"


def test_consuming_a_recovery_code_removes_only_that_code():
    codes = generate_recovery_codes(3)
    hashes = hash_recovery_codes(codes)
    remaining = consume_recovery_code(hashes, codes[1].lower())
    assert remaining is not None
    assert len(remaining) == 2
    assert hash_recovery_code(codes[1]) not in remaining
    assert consume_recovery_code(remaining, codes[1]) is None
    assert consume_recovery_code(hashes, "ZZZZ-ZZZZ") is None
    assert consume_recovery_code(None, codes[0]) is None
