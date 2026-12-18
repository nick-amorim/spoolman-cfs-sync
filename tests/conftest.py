"""Keep every test's storage and unexpected HTTP requests isolated."""
import pytest
import main


@pytest.fixture(autouse=True)
def isolated_app_data(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "DATA_DIR", tmp_path)
    for name in ("CONFIG_PATH", "STATE_PATH", "PROFILES_PATH", "AUDITS_PATH"):
        monkeypatch.setattr(main, name, tmp_path / getattr(main, name).name)
    def unexpected_network(*args, **kwargs):
        pytest.fail("Unexpected network access in isolated test")
    monkeypatch.setattr(main, "urlopen", unexpected_network)
