from __future__ import annotations

import hashlib
import hmac
import secrets
import sys
from cryptography.fernet import Fernet, InvalidToken

_MISSING_KEY_HELP = (
    "FERNET_KEY is missing or invalid.\n"
    "Generate a new secure key with:\n"
    "  python -m app.security generate-key\n\n"
    "Then configure FERNET_KEY using one of:\n"
    "  1. .env file:        FERNET_KEY=<generated-key>\n"
    "  2. OS / container:   export FERNET_KEY=<generated-key>  (or -e FERNET_KEY=... in Docker)\n"
    "  3. Secret provider:  inject FERNET_KEY via your secret manager or wrapper script\n"
    "                       (see app/security.py for plugging in a custom retrieval hook)."
)


class TokenCipher:
    """Encrypts and decrypts social account access tokens at rest using Fernet.

    TODO (see ROADMAP.md): Support plugging in an external secret-manager / API
    retrieval hook for fetching FERNET_KEY dynamically instead of reading it from env.
    """

    def __init__(self, key: str) -> None:
        raw_key = (key or "").strip()
        if not raw_key:
            raise ValueError(_MISSING_KEY_HELP)
        try:
            self._fernet = Fernet(raw_key.encode("utf-8"))
        except Exception as exc:
            raise ValueError(f"{_MISSING_KEY_HELP}\n\nDetails: {exc}") from exc

    def encrypt(self, plaintext: str | None) -> str | None:
        if plaintext is None:
            return None
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, ciphertext: str | None) -> str | None:
        if ciphertext is None:
            return None
        try:
            return self._fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except InvalidToken as exc:
            raise ValueError("Unable to decrypt token with the configured FERNET_KEY.") from exc


def generate_fernet_key() -> str:
    """Return a newly generated URL-safe base64-encoded Fernet key."""
    return Fernet.generate_key().decode("utf-8")


def hash_local_password(password: str) -> str:
    """Hash a per-account local password using stdlib scrypt with a random salt."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_local_password(password: str | None, stored_hash: str | None) -> bool:
    """Verify a candidate local password in constant time.

    Returns True if the account has no local password configured.
    """
    if not stored_hash:
        return True
    if not password:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "scrypt":
        return False
    try:
        salt = bytes.fromhex(parts[1])
        expected = bytes.fromhex(parts[2])
    except ValueError:
        return False
    candidate = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
    return hmac.compare_digest(candidate, expected)


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args or args[0] in {"generate-key", "--help", "-h"}:
        if args and args[0] in {"--help", "-h"}:
            print("Usage: python -m app.security generate-key")
            return 0
        print(generate_fernet_key())
        return 0
    print(f"Unknown command: {args[0]}. Usage: python -m app.security generate-key", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
