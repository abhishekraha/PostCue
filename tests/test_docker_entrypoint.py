from app.docker_entrypoint import ensure_docker_fernet_key


def test_docker_entrypoint_uses_configured_fernet_key(monkeypatch):
    monkeypatch.setenv("FERNET_KEY", "configured-key")
    assert ensure_docker_fernet_key() == "configured-key"


def test_docker_entrypoint_generates_and_reuses_key_in_data_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("FERNET_KEY", raising=False)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))

    generated = ensure_docker_fernet_key()
    key_path = tmp_path / "data" / ".fernet_key"
    assert key_path.read_text(encoding="utf-8").strip() == generated
    assert generated

    monkeypatch.delenv("FERNET_KEY", raising=False)
    assert ensure_docker_fernet_key() == generated
