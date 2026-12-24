from __future__ import annotations

import hashlib
import hmac
import secrets
import shutil
import sys
from datetime import datetime
from pathlib import Path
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


def ensure_env_fernet_key(
    env_path: Path = Path(".env"),
    *,
    example_path: Path = Path(".env.example"),
    fail_if_configured: bool = False,
) -> tuple[str, str]:
    """Ensure `env_path` exists and contains a non-empty `FERNET_KEY`.

    Returns `(fernet_key, status_message)`.
    When `fail_if_configured=True`, raises `RuntimeError` if `.env` already has a
    non-empty `FERNET_KEY`. If `.env` exists without a key, backs it up before updating.
    """
    existing_lines: list[str] = []
    if env_path.exists():
        existing_lines = env_path.read_text(encoding="utf-8").splitlines()
        for line in existing_lines:
            stripped = line.strip()
            if stripped.startswith("FERNET_KEY=") and not stripped.startswith("#"):
                value = stripped.split("=", 1)[1].strip().strip('"').strip("'")
                if value:
                    if fail_if_configured:
                        raise RuntimeError(
                            f"{env_path} is already configured with a FERNET_KEY. "
                            "Please run PostCue without --auto-setup."
                        )
                    return value, f"{env_path} already has a FERNET_KEY configured."

    new_key = generate_fernet_key()
    if env_path.exists():
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        backup_path = env_path.with_name(f"{env_path.name}.backup.{stamp}")
        counter = 1
        while backup_path.exists():
            backup_path = env_path.with_name(f"{env_path.name}.backup.{stamp}-{counter}")
            counter += 1
        shutil.copy2(env_path, backup_path)

        updated = False
        new_lines: list[str] = []
        for line in existing_lines:
            if line.strip().startswith("FERNET_KEY=") and not line.strip().startswith("#") and not updated:
                new_lines.append(f"FERNET_KEY={new_key}")
                updated = True
            else:
                new_lines.append(line)
        if not updated:
            new_lines.append(f"FERNET_KEY={new_key}")
        env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        return (
            new_key,
            f"FERNET_KEY was missing in {env_path}. Backed up the existing file to {backup_path.name} and added a new FERNET_KEY.",
        )

    if example_path.exists():
        content = example_path.read_text(encoding="utf-8")
        lines = content.splitlines()
        updated = False
        new_lines = []
        for line in lines:
            if line.strip().startswith("FERNET_KEY=") and not updated:
                new_lines.append(f"FERNET_KEY={new_key}")
                updated = True
            else:
                new_lines.append(line)
        if not updated:
            new_lines.append(f"FERNET_KEY={new_key}")
        env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    else:
        env_path.write_text(
            "\n".join(
                [
                    f"FERNET_KEY={new_key}",
                    "DATABASE_URL=sqlite+aiosqlite:///./data/postcue.db",
                    "DATA_DIR=./data",
                    "MEDIA_DIR=./data/media",
                    "LOG_FILE=./data/logs/postcue.log",
                    "MAX_UPLOAD_BYTES=8388608",
                    "MOCK_PUBLISH=true",
                    "PUBLIC_BASE_URL=http://localhost:8000",
                    "IG_GRAPH_API_VERSION=v27.0",
                    "IG_GRAPH_API_BASE_URL=https://graph.instagram.com",
                    "META_APP_ID=",
                    "META_APP_SECRET=",
                    "META_OAUTH_REDIRECT_URI=",
                    "TOKEN_REFRESH_WINDOW_DAYS=7",
                    "ENABLE_EMBEDDED_WORKER=true",
                    "WORKER_POLL_INTERVAL_SECONDS=30",
                    "WORKER_MAX_RETRIES=3",
                    "WORKER_BASE_BACKOFF_SECONDS=30",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
    return new_key, f"Created {env_path} with a generated FERNET_KEY and default settings."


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
