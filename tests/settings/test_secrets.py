from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import TYPE_CHECKING, Annotated, ClassVar

import pytest
from keyring.backends.fail import Keyring as FailKeyring
from pydantic import BaseModel
from PySide6.QtWidgets import QLineEdit
from pytest_mock import MockerFixture
from pytestqt.qtbot import QtBot

from vsview.api import Login, PluginSecrets, SecretLineEdit
from vsview.app.settings.models import extract_settings
from vsview.app.settings.secrets import SecretsError, SecretsManager

if TYPE_CHECKING:
    from tests.conftest import InMemoryKeyring

pytestmark = [pytest.mark.unit, pytest.mark.qt]


class MockSecretModel(BaseModel):
    __section__: ClassVar[str] = "Test"

    token: Annotated[
        str | None,
        SecretLineEdit(
            label="Token",
            namespace="test_ns",
            context="auth",
            key="token",
            placeholder_text="Enter token",
            tooltip="Auth token tooltip",
        ),
    ] = None


def test_secret_line_edit_create_widget(qtbot: QtBot) -> None:
    meta = SecretLineEdit(
        label="Secret",
        namespace="ns",
        context="ctx",
        key="key",
        placeholder_text="Enter secret...",
        tooltip="Secret tooltip",
    )

    widget = meta.create_widget()
    qtbot.addWidget(widget)
    assert isinstance(widget, QLineEdit)
    assert widget.echoMode() == QLineEdit.EchoMode.PasswordEchoOnEdit
    assert widget.placeholderText() == "Enter secret..."
    assert widget.toolTip() == "Secret tooltip"


def test_secret_line_edit_load_value(mocker: MockerFixture, qtbot: QtBot) -> None:
    get_spy = mocker.patch.object(SecretsManager, "get", return_value="super_secret_123")

    meta = SecretLineEdit(
        label="Secret",
        namespace="my_namespace",
        context="my_context",
        key="my_key",
    )

    widget = meta.create_widget()
    qtbot.addWidget(widget)
    meta.load_value(widget, None)

    get_spy.assert_called_once_with("my_namespace", "my_context", "my_key")
    assert widget.text() == "super_secret_123"


def test_secret_line_edit_load_value_none(mocker: MockerFixture, qtbot: QtBot) -> None:
    get_spy = mocker.patch.object(SecretsManager, "get", return_value=None)

    meta = SecretLineEdit(
        label="Secret",
        namespace="my_namespace",
        context="my_context",
        key="my_key",
    )

    widget = meta.create_widget()
    qtbot.addWidget(widget)
    widget.setText("old_text")
    meta.load_value(widget, None)

    get_spy.assert_called_once_with("my_namespace", "my_context", "my_key")
    assert widget.text() == ""


def test_secret_line_edit_get_value_sets_secret(mocker: MockerFixture, qtbot: QtBot) -> None:
    set_spy = mocker.patch.object(SecretsManager, "set")
    delete_spy = mocker.patch.object(SecretsManager, "delete")

    meta = SecretLineEdit(
        label="Secret",
        namespace="my_namespace",
        context="my_context",
        key="my_key",
    )

    widget = meta.create_widget()
    qtbot.addWidget(widget)
    widget.setText("  new_secret_val  ")

    ret = meta.get_value(widget)
    assert ret is None
    set_spy.assert_called_once_with("my_namespace", "my_context", "my_key", "new_secret_val")
    delete_spy.assert_not_called()


def test_secret_line_edit_get_value_deletes_when_empty(mocker: MockerFixture, qtbot: QtBot) -> None:
    set_spy = mocker.patch.object(SecretsManager, "set")
    delete_spy = mocker.patch.object(SecretsManager, "delete")

    meta = SecretLineEdit(
        label="Secret",
        namespace="my_namespace",
        context="my_context",
        key="my_key",
    )

    widget = meta.create_widget()
    qtbot.addWidget(widget)
    widget.setText("   ")

    ret = meta.get_value(widget)
    assert ret is None
    delete_spy.assert_called_once_with("my_namespace", "my_context", "my_key")
    set_spy.assert_not_called()


def test_extract_settings_secret_fields() -> None:
    entries = extract_settings(MockSecretModel, section="Test")
    entry_dict = {e.key: e.metadata for e in entries}

    assert "token" in entry_dict
    assert isinstance(entry_dict["token"], SecretLineEdit)
    assert entry_dict["token"].namespace == "test_ns"
    assert entry_dict["token"].context == "auth"
    assert entry_dict["token"].key == "token"


def test_model_dump_json_does_not_contain_secrets(mocker: MockerFixture, qtbot: QtBot) -> None:
    mocker.patch.object(SecretsManager, "get", return_value="very_secret_token")
    mocker.patch.object(SecretsManager, "set")
    mocker.patch.object(SecretsManager, "delete")
    meta = SecretLineEdit(label="Token", namespace="test_ns", context="auth", key="token")

    widget = meta.create_widget()
    qtbot.addWidget(widget)
    meta.load_value(widget, None)
    # The widget has the secret in memory
    assert widget.text() == "very_secret_token"

    # When get_value is called, it returns None for the model
    val = meta.get_value(widget)
    assert val is None

    model = MockSecretModel(token=val)
    dumped = model.model_dump_json()
    assert "very_secret_token" not in dumped


def test_secrets_manager_get(mocker: MockerFixture) -> None:
    mock_keyring = mocker.MagicMock()
    mock_keyring.get_password.return_value = "my_token"
    mocker.patch.object(SecretsManager, "_keyring", mock_keyring)

    res = SecretsManager.get("test_ns", "auth", "token")
    assert res == "my_token"
    mock_keyring.get_password.assert_called_once_with("jet.vsview.test_ns/auth", "token")


def test_secrets_manager_set(mocker: MockerFixture) -> None:
    mock_keyring = mocker.MagicMock()
    mocker.patch.object(SecretsManager, "_keyring", mock_keyring)

    SecretsManager.set("test_ns", "auth", "token", "new_secret")
    mock_keyring.delete_password.assert_called_once_with("jet.vsview.test_ns/auth", "token")
    mock_keyring.set_password.assert_called_once_with("jet.vsview.test_ns/auth", "token", "new_secret")


def test_secrets_manager_set_empty_username_raises() -> None:
    with pytest.raises(ValueError, match="Empty usernames are prohibited"):
        SecretsManager.set("test_ns", "auth", "", "new_secret")


def test_secrets_manager_delete(mocker: MockerFixture) -> None:
    mock_keyring = mocker.MagicMock()
    mocker.patch.object(SecretsManager, "_keyring", mock_keyring)

    SecretsManager.delete("test_ns", "auth", "token")
    mock_keyring.delete_password.assert_called_once_with("jet.vsview.test_ns/auth", "token")


def test_secrets_manager_json(mocker: MockerFixture) -> None:
    mock_keyring = mocker.MagicMock()
    mock_keyring.get_password.return_value = '{"foo": "bar", "num": 42}'
    mocker.patch.object(SecretsManager, "_keyring", mock_keyring)

    data = SecretsManager.get_json("test_ns", "auth", "config")
    assert data == {"foo": "bar", "num": 42}

    SecretsManager.set_json("test_ns", "auth", "config", {"key": "val"})
    mock_keyring.set_password.assert_called_with("jet.vsview.test_ns/auth", "config", '{"key":"val"}')

    SecretsManager.delete_json("test_ns", "auth", "config")
    mock_keyring.delete_password.assert_called_with("jet.vsview.test_ns/auth", "config")


def test_secrets_manager_error_handling(mocker: MockerFixture) -> None:
    mock_keyring = mocker.MagicMock()
    mock_keyring.get_password.side_effect = Exception("Backend failure")
    mock_keyring.set_password.side_effect = Exception("Backend failure")
    mock_keyring.delete_password.side_effect = Exception("Backend failure")
    mocker.patch.object(SecretsManager, "_keyring", mock_keyring)
    mocker.patch.object(SecretsManager, "_PasswordDeleteError", KeyError)

    with pytest.raises(SecretsError, match="Failed to read secret"):
        SecretsManager.get("test_ns", "auth", "token")

    with pytest.raises(SecretsError, match="Failed to delete secret"):
        SecretsManager.delete("test_ns", "auth", "token")

    with pytest.raises(SecretsError, match="Failed to delete secret"):
        SecretsManager.set("test_ns", "auth", "token", "secret")


def test_secrets_manager_in_memory_integration() -> None:
    SecretsManager.set("test_ns", "auth", "api_key", "secret_123")
    assert SecretsManager.get("test_ns", "auth", "api_key") == "secret_123"

    SecretsManager.delete("test_ns", "auth", "api_key")
    assert SecretsManager.get("test_ns", "auth", "api_key") is None


def test_login_metadata_load_value_with_username(mocker: MockerFixture, qtbot: QtBot) -> None:
    get_spy = mocker.patch.object(SecretsManager, "get", return_value="pass123")
    meta = Login(label="Login", namespace="test_ns", context="login")
    widget = meta.create_widget()
    qtbot.addWidget(widget)

    meta.load_value(widget, "user@example.com")
    get_spy.assert_called_once_with("test_ns", "login", "user@example.com")
    assert widget.credentials == ("user@example.com", "pass123")
    assert widget.property("_old_username") == "user@example.com"


def test_login_metadata_load_value_fallback_to_keyring(mocker: MockerFixture, qtbot: QtBot) -> None:
    cred_mock = mocker.MagicMock(username="keyring_user@example.com", password="keyring_pass")
    get_cred_spy = mocker.patch.object(SecretsManager, "get_credential", return_value=cred_mock)
    meta = Login(label="Login", namespace="test_ns", context="login")
    widget = meta.create_widget()
    qtbot.addWidget(widget)

    meta.load_value(widget, "")
    get_cred_spy.assert_called_once_with("test_ns", "login")
    assert widget.credentials == ("keyring_user@example.com", "keyring_pass")
    assert widget.property("_old_username") == "keyring_user@example.com"


def test_login_metadata_get_value_updates_and_deletes_old_username(mocker: MockerFixture, qtbot: QtBot) -> None:
    set_spy = mocker.patch.object(SecretsManager, "set")
    delete_spy = mocker.patch.object(SecretsManager, "delete")
    meta = Login(label="Login", namespace="test_ns", context="login")
    widget = meta.create_widget()
    qtbot.addWidget(widget)

    widget.setProperty("_old_username", "old_user@example.com")
    widget.credentials = ("new_user@example.com", "new_pass")

    result = meta.get_value(widget)
    assert result == "new_user@example.com"
    delete_spy.assert_called_once_with("test_ns", "login", "old_user@example.com")
    set_spy.assert_called_once_with("test_ns", "login", "new_user@example.com", "new_pass")
    assert widget.property("_old_username") == "new_user@example.com"


def test_secrets_manager_set_rollback_on_write_failure(
    isolate_secrets: InMemoryKeyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = "jet.vsview.test_ns/auth"
    username = "token"
    old_secret = "initial_secret_123"
    new_secret = "failing_secret_456"

    SecretsManager.set("test_ns", "auth", username, old_secret)
    assert isolate_secrets.get_password(service, username) == old_secret
    assert SecretsManager.get("test_ns", "auth", username) == old_secret

    real_set_password = isolate_secrets.set_password

    def fail_on_new_secret(svc: str, user: str, pwd: str) -> None:
        if pwd == new_secret:
            raise isolate_secrets.errors.KeyringError("Backend write error")
        real_set_password(svc, user, pwd)

    monkeypatch.setattr(isolate_secrets, "set_password", fail_on_new_secret)

    with pytest.raises(SecretsError, match=r"Failed to store secret in keyring backend\."):
        SecretsManager.set("test_ns", "auth", username, new_secret)

    assert isolate_secrets.get_password(service, username) == old_secret
    assert SecretsManager.get("test_ns", "auth", username) == old_secret


def test_plugin_secrets_namespaces_calls_to_plugin_identifier() -> None:
    secrets = PluginSecrets(SimpleNamespace(identifier="test_ns"))  # pyrefly: ignore[bad-argument-type]

    secrets.set("auth", "token", "plugin_secret")

    assert SecretsManager.get("test_ns", "auth", "token") == "plugin_secret"
    assert secrets.get("auth", "token") == "plugin_secret"


def test_secrets_manager_set_keeps_old_secret_on_non_keyring_error(
    isolate_secrets: InMemoryKeyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    SecretsManager.set("test_ns", "auth", "token", "old_secret")
    real_set_password = isolate_secrets.set_password

    def fail_on_new_secret(svc: str, user: str, pwd: str) -> None:
        if pwd == "new_secret":
            raise OSError("CredWrite failed")
        real_set_password(svc, user, pwd)

    monkeypatch.setattr(isolate_secrets, "set_password", fail_on_new_secret)

    with pytest.raises(SecretsError, match=r"Failed to store secret in keyring backend\.") as exc_info:
        SecretsManager.set("test_ns", "auth", "token", "new_secret")

    assert isinstance(exc_info.value.__cause__, OSError)
    assert SecretsManager.get("test_ns", "auth", "token") == "old_secret"


@pytest.mark.parametrize(
    ("backend_method", "operation", "message"),
    [
        ("get_password", lambda: SecretsManager.get("test_ns", "auth", "token"), "Failed to read secret"),
        ("delete_password", lambda: SecretsManager.delete("test_ns", "auth", "token"), "Failed to delete secret"),
        ("get_credential", lambda: SecretsManager.get_credential("test_ns", "auth"), "Failed to get credential"),
    ],
)
def test_secrets_manager_maps_non_keyring_errors(
    isolate_secrets: InMemoryKeyring,
    monkeypatch: pytest.MonkeyPatch,
    backend_method: str,
    operation: Callable[[], object],
    message: str,
) -> None:
    def fail(*args: object) -> None:
        raise OSError("backend exploded")

    monkeypatch.setattr(isolate_secrets, backend_method, fail)

    with pytest.raises(SecretsError, match=message) as exc_info:
        operation()

    assert isinstance(exc_info.value.__cause__, OSError)


def _use_backend(monkeypatch: pytest.MonkeyPatch, backend: object) -> None:
    monkeypatch.setattr(SecretsManager, "_keyring", property(lambda self: backend))


def test_secret_line_edit_unchanged_value_does_not_touch_keyring(qtbot: QtBot, monkeypatch: pytest.MonkeyPatch) -> None:
    SecretsManager.set("test_ns", "auth", "token", "stored_secret")
    meta = SecretLineEdit(label="Token", namespace="test_ns", context="auth", key="token")
    widget = meta.create_widget()
    qtbot.addWidget(widget)
    meta.load_value(widget, None)
    _use_backend(monkeypatch, FailKeyring())

    result = meta.get_value(widget)

    assert result is None


def test_secret_line_edit_failed_load_keeps_stored_secret(
    isolate_secrets: InMemoryKeyring, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    SecretsManager.set("test_ns", "auth", "token", "stored_secret")
    meta = SecretLineEdit(label="Token", namespace="test_ns", context="auth", key="token")
    widget = meta.create_widget()
    qtbot.addWidget(widget)
    _use_backend(monkeypatch, FailKeyring())
    with pytest.raises(SecretsError, match=r"Failed to read secret from keyring backend\."):
        meta.load_value(widget, None)
    _use_backend(monkeypatch, isolate_secrets)

    meta.get_value(widget)

    assert widget.text() == ""
    assert SecretsManager.get("test_ns", "auth", "token") == "stored_secret"


def test_secret_line_edit_without_backend_does_not_raise_on_get_value(
    qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta = SecretLineEdit(label="Token", namespace="test_ns", context="auth", key="token")
    widget = meta.create_widget()
    qtbot.addWidget(widget)
    _use_backend(monkeypatch, FailKeyring())
    with pytest.raises(SecretsError, match=r"Failed to read secret from keyring backend\."):
        meta.load_value(widget, None)

    result = meta.get_value(widget)

    assert result is None


@pytest.mark.parametrize(
    ("new_text", "expected"),
    [("new_secret", "new_secret"), ("  padded_secret  ", "padded_secret"), ("", None)],
)
def test_secret_line_edit_changed_value_updates_keyring(qtbot: QtBot, new_text: str, expected: str | None) -> None:
    SecretsManager.set("test_ns", "auth", "token", "stored_secret")
    meta = SecretLineEdit(label="Token", namespace="test_ns", context="auth", key="token")
    widget = meta.create_widget()
    qtbot.addWidget(widget)
    meta.load_value(widget, None)
    widget.setText(new_text)

    meta.get_value(widget)

    assert SecretsManager.get("test_ns", "auth", "token") == expected


def test_login_clearing_password_deletes_stored_password(qtbot: QtBot) -> None:
    SecretsManager.set("test_ns", "login", "user@example.com", "stored_pass")
    meta = Login(label="Login", namespace="test_ns", context="login")
    widget = meta.create_widget()
    qtbot.addWidget(widget)
    meta.load_value(widget, "user@example.com")
    widget.credentials = ("user@example.com", "")

    result = meta.get_value(widget)

    assert result == "user@example.com"
    assert SecretsManager.get("test_ns", "login", "user@example.com") is None
