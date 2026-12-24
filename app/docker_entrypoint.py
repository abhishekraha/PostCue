from __future__ import annotations

import os
import sys
from pathlib import Path

from app.security import generate_fernet_key


def ensure_docker_fernet_key() -> str:
    """Ensure a persistent Fernet key exists, generating one in DATA_DIR if needed."""
    current = os.environ.get("FERNET_KEY", "").strip()
    if current:
        return current

    data_dir = Path(os.environ.get("DATA_DIR", "./data"))
    key_path = data_dir / ".fernet_key"
    if key_path.exists():
        saved = key_path.read_text(encoding="utf-8").strip()
        if saved:
            os.environ["FERNET_KEY"] = saved
            return saved

    key_path.parent.mkdir(parents=True, exist_ok=True)
    key = generate_fernet_key()
    key_path.write_text(f"{key}\n", encoding="utf-8")
    try:
        key_path.chmod(0o600)
    except OSError:
        pass
    os.environ["FERNET_KEY"] = key
    print(f"Generated FERNET_KEY and saved it to {key_path}", flush=True)
    return key


def main() -> None:
    ensure_docker_fernet_key()
    if len(sys.argv) < 2:
        raise SystemExit("No container command provided.")
    os.execvp(sys.argv[1], sys.argv[1:])


if __name__ == "__main__":
    main()
