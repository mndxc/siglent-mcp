import pytest


@pytest.fixture(autouse=True)
def _lock_dir(tmp_path, monkeypatch):
    """Keep scope locks out of ~/.local/state during tests."""
    monkeypatch.setenv("SIGLENT_LOCK_DIR", str(tmp_path / "locks"))
