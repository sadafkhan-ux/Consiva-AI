"""Symmetric encryption for a secret this process must store and later read back,
keyed by one deployment-wide Fernet key (CREDENTIAL_ENCRYPTION_KEY).

Split out of app/agents/ropa/connectors/{base,factory}.py when ROPA moved to the
Enterprise codebase: `encrypt_credential`/`decrypt_credential` were never actually
ROPA-specific -- app/services/agent_webhook_service.py has always used them too, for a
per-run/per-scan callback secret override (migration 0032), on the same reasoning as
ROPA's own stored source credentials (migration 0031): one Fernet master key per
deployment for anything sensitive at rest is simpler than a key per use case, and the
threat model is identical -- a secret a caller hands us that must never be readable
from a database dump.
"""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken

from app.config import get_settings


class ConnectorError(Exception):
    """Base for any failure that stops a connector, or this encryption helper,
    before it can do its job: bad credentials, an unreachable host, a timeout, or
    (here) a misconfigured or rotated encryption key."""


class CredentialEncryptionNotConfigured(ConnectorError):
    """ROPA_CREDENTIAL_ENCRYPTION_KEY is unset, so neither encrypting a new
    secret nor decrypting a previously-stored one is possible. Raised instead
    of silently doing nothing, because a stored credential a deployment can no
    longer decrypt is a discovery that will fail obscurely later if this isn't
    surfaced clearly first."""


def _fernet() -> Fernet:
    key = get_settings().ropa_credential_encryption_key
    if not key:
        raise CredentialEncryptionNotConfigured(
            "ROPA_CREDENTIAL_ENCRYPTION_KEY is not set; set it to encrypt a stored "
            "secret at rest (a webhook callback secret override, or -- in the "
            "Enterprise codebase, where ROPA now lives -- a data source credential)"
        )
    try:
        return Fernet(key.encode("utf-8"))
    except (ValueError, TypeError) as exc:
        raise CredentialEncryptionNotConfigured(
            "ROPA_CREDENTIAL_ENCRYPTION_KEY is set but is not a valid Fernet key "
            "(expected 32 url-safe base64-encoded bytes)"
        ) from exc


def encrypt_credential(secret: str) -> str:
    """Returns the ciphertext to store; the plaintext `secret` is never retained
    by this function's caller after this call."""
    return _fernet().encrypt(secret.encode("utf-8")).decode("utf-8")


def decrypt_credential(ciphertext: str) -> str:
    try:
        return _fernet().decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        # Never include the ciphertext in the message -- it's not the secret
        # itself, but it's derived from it and still doesn't belong in a log.
        raise ConnectorError(
            "stored credential could not be decrypted -- ROPA_CREDENTIAL_ENCRYPTION_KEY "
            "may have changed since it was set; re-run POST /sources/{id}/credential"
        ) from exc
