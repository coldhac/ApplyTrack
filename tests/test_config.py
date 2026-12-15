import os

from applytrack.config import Settings


def clear_test_keys(monkeypatch):
    for key in ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "MODEL_API_KEY"):
        monkeypatch.delenv(key, raising=False)


def test_empty_credentials_reload_after_env_file_edit(tmp_path, monkeypatch):
    clear_test_keys(monkeypatch)
    env = tmp_path / ".env"
    env.write_text("GMAIL_ADDRESS=\nGMAIL_APP_PASSWORD=\nMODEL_API_KEY=\n", encoding="utf-8")
    first = Settings.load(env)
    assert not first.gmail_address and not first.gmail_app_password
    env.write_text(
        "GMAIL_ADDRESS=Example@gmail.com\nGMAIL_APP_PASSWORD=aaaa bbbb cccc dddd\nMODEL_API_KEY=test-key\n",
        encoding="utf-8",
    )
    second = Settings.load(env)
    assert second.gmail_address == "example@gmail.com"
    assert second.gmail_app_password == "aaaabbbbccccdddd"
    assert second.api_key == "test-key"
    assert "GMAIL_ADDRESS" not in os.environ
    assert "GMAIL_APP_PASSWORD" not in os.environ
    assert "MODEL_API_KEY" not in os.environ


def test_removed_credential_does_not_survive_in_memory(tmp_path, monkeypatch):
    clear_test_keys(monkeypatch)
    env = tmp_path / ".env"
    env.write_text("MODEL_API_KEY=old-test-key\n", encoding="utf-8")
    assert Settings.load(env).api_key == "old-test-key"
    env.write_text("", encoding="utf-8")
    assert Settings.load(env).api_key == ""


def test_explicit_shell_configuration_keeps_precedence(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("GMAIL_ADDRESS=file@gmail.com\n", encoding="utf-8")
    monkeypatch.setenv("GMAIL_ADDRESS", "shell@gmail.com")
    assert Settings.load(env).gmail_address == "shell@gmail.com"


def test_default_path_uses_current_project_directory(tmp_path, monkeypatch):
    clear_test_keys(monkeypatch)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("GMAIL_ADDRESS=project@gmail.com\n", encoding="utf-8")
    assert Settings.load().gmail_address == "project@gmail.com"
