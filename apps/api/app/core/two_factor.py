"""Time-based one-time passwords (TOTP) for two-factor authentication.

The implementation follows RFC 6238 and works with any standard authenticator
app (Google Authenticator, Microsoft Authenticator, 1Password, Authy). Secrets
are stored per user; recovery codes are stored only as SHA-256 hashes so a
database leak cannot be replayed against the login form.
"""
from __future__ import annotations

import base64
import hashlib
import io
import secrets
from typing import Iterable, Optional

import pyotp
import qrcode
import qrcode.image.svg

ISSUER = "QualityAgent"
CODE_LENGTH = 6
RECOVERY_CODE_COUNT = 8
_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def generate_secret() -> str:
    """New base32 secret (160 bits)."""
    return pyotp.random_base32()


def provisioning_uri(secret: str, email: str) -> str:
    """otpauth:// URI that authenticator apps import."""
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name=ISSUER)


def qr_svg_data_url(uri: str) -> str:
    """Render the provisioning URI as an inline SVG image (no Pillow needed)."""
    image = qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
    buffer = io.BytesIO()
    image.save(buffer)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def normalize_code(code: Optional[str]) -> str:
    return (code or "").strip().replace(" ", "")


def verify_code(secret: Optional[str], code: Optional[str], valid_window: int = 1) -> bool:
    """Check a 6-digit code, allowing one step of clock drift (~30s)."""
    if not secret:
        return False
    candidate = normalize_code(code)
    if len(candidate) != CODE_LENGTH or not candidate.isdigit():
        return False
    return pyotp.TOTP(secret).verify(candidate, valid_window=valid_window)


def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> list[str]:
    """Human-friendly one-time codes such as ``ABCD-EFGH``."""
    codes = []
    for _ in range(count):
        raw = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(8))
        codes.append(f"{raw[:4]}-{raw[4:]}")
    return codes


def hash_recovery_code(code: str) -> str:
    normalized = normalize_code(code).upper().replace("-", "")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def hash_recovery_codes(codes: Iterable[str]) -> list[str]:
    return [hash_recovery_code(code) for code in codes]


def consume_recovery_code(stored_hashes: Optional[list[str]], code: str) -> Optional[list[str]]:
    """Return the remaining hashes when ``code`` matches, otherwise ``None``."""
    if not stored_hashes:
        return None
    candidate = hash_recovery_code(code)
    if candidate not in stored_hashes:
        return None
    remaining = [value for value in stored_hashes if value != candidate]
    return remaining
