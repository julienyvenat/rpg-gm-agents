import pytest


@pytest.fixture(autouse=True)
def _isolated_database(monkeypatch):
    """Aucun test ne touche à ./var : base en mémoire par défaut."""
    monkeypatch.setenv("GM_AGENTS_DATABASE_URL", "sqlite://")
    monkeypatch.setenv("GM_AGENTS_ALLOWED_HOSTS", "testserver,testserver:*")
