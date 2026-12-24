import pytest

from app.config import Settings


@pytest.fixture(autouse=True)
def _ignore_local_dotenv(monkeypatch):
    """Keep tests isolated from a developer's local `.env` settings."""
    monkeypatch.setitem(Settings.model_config, "env_file", None)
