from __future__ import annotations

import inspect
from abc import ABC, ABCMeta, abstractmethod
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import KW_ONLY, dataclass, field
from functools import cache, wraps
from itertools import chain
from logging import getLogger
from typing import TYPE_CHECKING, Any, Concatenate, Final, TypeGuard, get_args, get_origin, override

from jetpytools import CustomTypeError, SupportsRichComparison, to_arr
from pydantic import TypeAdapter, ValidationError
from PySide6.QtCore import QAbstractItemModel, Qt, QTime
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QLineEdit,
    QPlainTextEdit,
    QSpinBox,
    QTimeEdit,
    QWidget,
)

from ...types import is_callable
from ..utils import get_all_original_bases
from .secrets import SecretsManager
from .widgets import (
    ColorPickerInput,
    CustomSpinBox,
    FilePickerWidget,
    ListEditWidget,
    LoginCredentialsInput,
    PathListEditWidget,
)

logger = getLogger(__name__)


class WidgetMetadataMeta(ABCMeta):
    """Metaclass for WidgetMetadata."""

    def __new__[MetaSelf: WidgetMetadataMeta](
        mcls: type[MetaSelf],
        name: str,
        bases: tuple[type, ...],
        namespace: dict[str, Any],
        /,
        *,
        tooltip: bool = True,
        **kwargs: Any,
    ) -> MetaSelf:
        cls = super().__new__(mcls, name, bases, namespace, **kwargs)

        if tooltip:
            func = getattr(cls, "create_widget")

            if not getattr(func, "__isdecorated__", False):
                setattr(cls, "create_widget", mcls._set_tool_tip(func))

        return cls

    @staticmethod
    def _set_tool_tip[WidgetMetadataT: WidgetMetadata[QWidget], **P](
        method: Callable[Concatenate[WidgetMetadataT, P], QWidget],
    ) -> Callable[Concatenate[WidgetMetadataT, P], QWidget]:
        """Decorator to set the tooltip of the widget."""

        @wraps(method)
        def wrapper(self: WidgetMetadataT, *args: P.args, **kwargs: P.kwargs) -> QWidget:
            widget = method(self, *args, **kwargs)

            if self.tooltip:
                widget.setToolTip(self.tooltip)
            if self.whats_this:
                widget.setWhatsThis(self.whats_this)

            return widget

        setattr(wrapper, "__isdecorated__", True)

        return wrapper


@dataclass(frozen=True, slots=True)
class WidgetMetadata[W: QWidget](ABC, metaclass=WidgetMetadataMeta):
    """Base class for widget metadata."""

    label: str
    """Display label for the setting."""

    _: KW_ONLY

    tooltip: str | None = None
    """Tooltip text for the setting."""
    whats_this: str | None = None
    """Rich-text What's This help for the setting."""
    to_ui: Callable[[Any], Any] | None = None
    """Transform value before loading into UI (e.g., seconds -> ms)."""
    from_ui: Callable[[Any], Any] | None = None
    """Transform value after extracting from UI (e.g., ms -> seconds)."""

    @abstractmethod
    def create_widget(self, parent: QWidget | None = None) -> W:
        """Create and configure a widget for this metadata."""

    @abstractmethod
    def load_value(self, widget: W, value: Any) -> None:
        """Load a value into the widget."""

    @abstractmethod
    def get_value(self, widget: W) -> Any:
        """Get the current value from the widget."""

    def normalize_default(self, default: Any) -> Any:
        """Canonicalize a model default value to match the form returned by get_value."""
        return default

    @contextmanager
    def apply_transform[T0, T1](self, value: T0, transform: Callable[[T0], T1] | None) -> Generator[T0 | T1]:
        if transform:
            try:
                yield transform(value)
            except Exception as e:
                logger.error("Failed to convert value: %r with error: %s", value, e)
                raise
        else:
            yield value

    @classmethod
    @cache
    def get_widget_type(cls) -> W | None:
        all_bases = get_all_original_bases(cls)

        for arg in chain.from_iterable(get_args(b) for b in all_bases):
            arg = get_origin(arg) or arg
            if isinstance(arg, type) and issubclass(arg, QWidget):
                return arg  # pyrefly: ignore[bad-return]
        return None


@dataclass(frozen=True, slots=True, kw_only=True)
class WidgetMetadataWithDependency[W: QWidget](WidgetMetadata[W]):
    depends_on: str | None = None
    """Key of the setting this widget depends on (e.g., 'appearance.theme')."""

    @abstractmethod
    def populate(self, widget: W, parent_value: Any | None = None) -> None: ...


LOADED_PROPERTY: Final[str] = "_loaded_secret"
LOAD_FAILED_PROPERTY: Final[str] = "_secret_load_failed"


@dataclass(frozen=True, slots=True)
class SecretWidgetMetadata[W: QWidget](WidgetMetadata[W]):
    """Base class for widget metadata that keeps its secret in the keyring."""

    def prepare_load(self, widget: W) -> None:
        """Prepare the widget on the main thread before fetching its secret."""

    @abstractmethod
    def fetch_secret(self, value: Any) -> Any:
        """Fetch secret data from the keyring (safe to run off the main thread)."""

    @abstractmethod
    def apply_secret(self, widget: W, secret_data: Any) -> None:
        """Apply fetched secret data to the widget on the main thread."""

    @override
    def load_value(self, widget: W, value: Any) -> None:
        self.prepare_load(widget)
        self.apply_secret(widget, self.fetch_secret(value))

    @abstractmethod
    def read_value(self, widget: W) -> Any:
        """Get the value for the settings model, without touching the keyring."""

    @abstractmethod
    def store_secret(self, widget: W) -> None:
        """Write the secret of the widget to the keyring."""

    @override
    def get_value(self, widget: W) -> Any:
        value = self.read_value(widget)
        self.store_secret(widget)
        return value

    def has_value(self, widget: W) -> bool:
        """Return whether the widget currently holds a configured secret value."""
        return bool(self.read_value(widget))


@dataclass(frozen=True)
class Login(SecretWidgetMetadata[LoginCredentialsInput]):
    """Login credentials widget metadata."""

    namespace: str
    """Namespace for the secret."""
    context: str
    """Context for the secret"""

    _: KW_ONLY
    to_ui: None = None
    from_ui: None = None

    @override
    def create_widget(self, parent: QWidget | None = None) -> LoginCredentialsInput:
        return LoginCredentialsInput(parent)

    @override
    def prepare_load(self, widget: LoginCredentialsInput) -> None:
        widget.setProperty(LOADED_PROPERTY, None)
        widget.setProperty(LOAD_FAILED_PROPERTY, True)

    def fetch_secret(self, value: str) -> tuple[str, str]:
        username = value
        password = ""

        if username:
            password = SecretsManager.get(self.namespace, self.context, username) or ""
        elif cred := SecretsManager.get_credential(self.namespace, self.context):
            username = cred.username
            password = cred.password or ""

        return username or "", password or ""

    def apply_secret(self, widget: LoginCredentialsInput, secret_data: tuple[str, str]) -> None:
        username, password = secret_data
        widget.credentials = (username, password)
        widget.setProperty("_old_username", username)
        widget.setProperty(LOADED_PROPERTY, (username, password))
        widget.setProperty(LOAD_FAILED_PROPERTY, False)

    def read_value(self, widget: LoginCredentialsInput) -> Any:
        username, _ = widget.credentials
        return username

    def store_secret(self, widget: LoginCredentialsInput) -> None:
        # After a failed load the fields are empty, so writing them would delete stored credentials
        if widget.property(LOAD_FAILED_PROPERTY):
            logger.warning("Skipping the secret %s/%s: it could not be loaded", self.namespace, self.context)
            return

        username, password = widget.credentials
        if (username, password) == widget.property(LOADED_PROPERTY):
            return

        old_username = widget.property("_old_username")

        if old_username and old_username != username:
            SecretsManager.delete(self.namespace, self.context, old_username)

        if username and password:
            SecretsManager.set(self.namespace, self.context, username, password)
        elif username:
            SecretsManager.delete(self.namespace, self.context, username)

        widget.setProperty("_old_username", username)
        widget.setProperty(LOADED_PROPERTY, (username, password))

    @override
    def has_value(self, widget: LoginCredentialsInput) -> bool:
        return any(widget.credentials)


@dataclass(frozen=True, slots=True)
class SecretLineEdit(SecretWidgetMetadata[QLineEdit]):
    """Secret LineEdit widget metadata stored in SecretsManager."""

    namespace: str
    """Namespace for the secret."""
    context: str
    """Context for the secret."""
    key: str
    """Key for the secret."""

    _: KW_ONLY
    echo_mode: QLineEdit.EchoMode = QLineEdit.EchoMode.PasswordEchoOnEdit
    """Echo mode for the LineEdit widget."""
    placeholder_text: str | None = None
    """Placeholder text for the LineEdit widget."""
    strip: bool = True
    """Whether to strip leading and trailing whitespace from the secret."""
    to_ui: None = None
    from_ui: None = None

    def create_widget(self, parent: QWidget | None = None) -> QLineEdit:
        return QLineEdit(parent, echoMode=self.echo_mode, placeholderText=self.placeholder_text)

    @override
    def prepare_load(self, widget: QLineEdit) -> None:
        widget.setProperty(LOADED_PROPERTY, None)
        widget.setProperty(LOAD_FAILED_PROPERTY, True)

    def fetch_secret(self, value: Any) -> str:
        return SecretsManager.get(self.namespace, self.context, self.key) or ""

    def apply_secret(self, widget: QLineEdit, secret_data: str) -> None:
        widget.setText(secret_data)
        widget.setProperty(LOADED_PROPERTY, secret_data)
        widget.setProperty(LOAD_FAILED_PROPERTY, False)

    def read_value(self, widget: QLineEdit) -> Any:
        return None

    def store_secret(self, widget: QLineEdit) -> None:
        # After a failed load the field is empty, so writing it would delete the stored secret
        if widget.property(LOAD_FAILED_PROPERTY):
            logger.warning("Skipping the secret %s/%s: it could not be loaded", self.namespace, self.key)
            return

        secret = widget.text().strip() if self.strip else widget.text()

        # Only touch the keyring on a real change, so Apply keeps working when no backend is available
        if secret == widget.property(LOADED_PROPERTY):
            return

        if secret:
            SecretsManager.set(self.namespace, self.context, self.key, secret)
        else:
            SecretsManager.delete(self.namespace, self.context, self.key)

        widget.setProperty(LOADED_PROPERTY, secret)

    @override
    def has_value(self, widget: QLineEdit) -> bool:
        secret = widget.text().strip() if self.strip else widget.text()
        return bool(secret)


@dataclass(frozen=True, slots=True)
class ColorPicker(WidgetMetadata[ColorPickerInput]):
    """ColorPicker widget metadata."""

    @override
    def create_widget(self, parent: QWidget | None = None) -> ColorPickerInput:
        return ColorPickerInput(parent)

    @override
    def load_value(self, widget: ColorPickerInput, value: Any) -> None:
        with self.apply_transform(value, self.to_ui) as v:
            if isinstance(v, str):
                widget.color = QColor(v)
            elif isinstance(v, QColor):
                widget.color = v

    @override
    def get_value(self, widget: ColorPickerInput) -> Any:
        with self.apply_transform(widget.color, self.from_ui) as value:
            if isinstance(value, QColor):
                return value.name()
            return value

    @override
    def normalize_default(self, default: Any) -> Any:
        if self.to_ui is None and self.from_ui is None:
            if isinstance(default, str) and QColor.isValidColorName(default):
                return QColor(default).name()
            if isinstance(default, QColor) and default.isValid():
                return default.name()
        return default


@dataclass(frozen=True, slots=True)
class Checkbox(WidgetMetadata[QCheckBox]):
    """Checkbox widget metadata."""

    text: str
    """Text displayed next to the checkbox."""

    tristate: bool = field(default=False, kw_only=True)
    """Whether the checkbox is a tri-state checkbox"""

    @override
    def create_widget(self, parent: QWidget | None = None) -> QCheckBox:
        return QCheckBox(self.text, parent, tristate=self.tristate)

    @override
    def load_value(self, widget: QCheckBox, value: Any) -> None:
        with self.apply_transform(value, self.to_ui) as v:
            if self.tristate:
                if isinstance(v, bool):
                    widget.setCheckState(Qt.CheckState.Checked if v else Qt.CheckState.Unchecked)
                else:
                    widget.setCheckState(Qt.CheckState(v))
            else:
                widget.setChecked(bool(v))

    @override
    def get_value(self, widget: QCheckBox) -> Any:
        val = widget.checkState() if self.tristate else widget.isChecked()
        with self.apply_transform(val, self.from_ui) as value:
            return value

    @override
    def normalize_default(self, default: Any) -> Any:
        if self.tristate and self.to_ui is None and self.from_ui is None and isinstance(default, bool):
            return Qt.CheckState.Checked if default else Qt.CheckState.Unchecked
        return default


@dataclass(frozen=True, slots=True)
class LineEdit(WidgetMetadata[QLineEdit]):
    """LineEdit widget metadata."""

    default_value: Any = field(default=None, kw_only=True)

    @override
    def create_widget(self, parent: QWidget | None = None) -> QLineEdit:
        return QLineEdit(parent)

    @override
    def load_value(self, widget: QLineEdit, value: Any) -> None:
        with self.apply_transform(value, self.to_ui) as v:
            widget.setText(v)

    @override
    def get_value(self, widget: QLineEdit) -> Any:
        with self.apply_transform(widget.text(), self.from_ui) as value:
            return self.default_value if not value and self.default_value is not None else value

    @override
    def normalize_default(self, default: Any) -> Any:
        if default is None and self.to_ui is None and self.from_ui is None:
            return self.default_value if self.default_value is not None else ""
        return default


@dataclass(frozen=True, slots=True)
class Dropdown(WidgetMetadataWithDependency[QComboBox]):
    """Dropdown/ComboBox widget metadata."""

    items: (
        Sequence[tuple[str, Any]]
        | QAbstractItemModel
        | Callable[[Any], Sequence[tuple[str, Any]] | QAbstractItemModel]
        | Callable[[], Sequence[tuple[str, Any]] | QAbstractItemModel]  # no format
    )
    """
    Iterable of (display_text, value) tuples or a callable that returns one.
    If `default_value` is specified the items must be a Sequence or a callable that takes one parameter.
    """

    _: KW_ONLY
    default_value: Any = None
    """Default value to return when unselected (currentIndex == -1) or fallback."""

    @override
    def create_widget(self, parent: QWidget | None = None) -> QComboBox:
        widget = QComboBox(parent)
        # Dependent dropdowns are populated from their parent setting in _load_settings_to_ui
        if self.depends_on:
            return widget
        items = self._resolve_items()
        if isinstance(items, QAbstractItemModel):
            widget.setModel(items)
        else:
            for display_text, value in items:
                widget.addItem(display_text, value)
        return widget

    @override
    def load_value(self, widget: QComboBox, value: Any) -> None:
        with self.apply_transform(value, self.to_ui) as v:
            widget.setCurrentIndex(widget.findData(v))

    @override
    def get_value(self, widget: QComboBox) -> Any:
        if widget.currentIndex() == -1:
            return self.default_value
        with self.apply_transform(widget.currentData(), self.from_ui) as value:
            return value

    @override
    def populate(self, widget: QComboBox, parent_value: Any | None = None) -> None:
        items = self._resolve_items(parent_value)
        if isinstance(items, QAbstractItemModel):
            widget.setModel(items)
        else:
            widget.clear()
            for display_text, value in items:
                widget.addItem(display_text, value)

        if (idx := widget.findData(self.default_value)) >= 0:
            widget.setCurrentIndex(idx)
        else:
            widget.setCurrentIndex(0)

    def _resolve_items(self, parent_value: Any | None = None) -> Sequence[tuple[str, Any]] | QAbstractItemModel:
        if not callable(self.items):
            return self.items

        sig = inspect.signature(self.items)

        def is_callable_0_param[R](cb: Callable[..., R]) -> TypeGuard[Callable[[], R]]:
            return len(sig.parameters) == 0

        def is_callable_1_param[R](cb: Callable[..., R]) -> TypeGuard[Callable[[Any], R]]:
            return len(sig.parameters) == 1

        if self.depends_on is None and is_callable_0_param(self.items):
            return self.items()

        if self.depends_on and is_callable_1_param(self.items):
            return self.items(parent_value)

        raise CustomTypeError(
            f"items callable accepts {len(sig.parameters)} argument(s), but 1 is required when depends_on is specified",
            func=f"{self.__class__.__name__}.{self.label}",
        )


@dataclass(frozen=True, slots=True)
class Spin(WidgetMetadata[QSpinBox]):
    """SpinBox widget metadata for integers."""

    min: int = 0
    max: int = 100
    suffix: str = ""
    min_text: str | None = None
    max_text: str | None = None

    @override
    def create_widget(self, parent: QWidget | None = None) -> QSpinBox:
        if self.min_text is not None or self.max_text is not None:
            widget = CustomSpinBox(
                parent,
                min_text=self.min_text,
                max_text=self.max_text,
                custom_suffix=self.suffix,
            )
            widget.setMinimum(self.min)
            widget.setMaximum(self.max)
            return widget

        widget = QSpinBox(parent)
        widget.setMinimum(self.min)
        widget.setMaximum(self.max)
        widget.setSuffix(self.suffix)
        return widget

    @override
    def load_value(self, widget: QSpinBox, value: Any) -> None:
        with self.apply_transform(value, self.to_ui) as v:
            widget.setValue(v)

    @override
    def get_value(self, widget: QSpinBox) -> Any:
        with self.apply_transform(widget.value(), self.from_ui) as value:
            return value


@dataclass(frozen=True, slots=True)
class DoubleSpin(WidgetMetadata[QDoubleSpinBox]):
    """DoubleSpinBox widget metadata for floats."""

    min: float = 0.0
    max: float = 100.0
    suffix: str = ""
    decimals: int = 2

    @override
    def create_widget(self, parent: QWidget | None = None) -> QDoubleSpinBox:
        widget = QDoubleSpinBox(parent)
        widget.setMinimum(self.min)
        widget.setMaximum(self.max)
        widget.setSuffix(self.suffix)
        widget.setDecimals(self.decimals)
        widget.setStepType(QDoubleSpinBox.StepType.AdaptiveDecimalStepType)
        return widget

    @override
    def load_value(self, widget: QDoubleSpinBox, value: Any) -> None:
        with self.apply_transform(value, self.to_ui) as v:
            widget.setValue(v)

    @override
    def get_value(self, widget: QDoubleSpinBox) -> Any:
        with self.apply_transform(widget.value(), self.from_ui) as value:
            return value


@dataclass(frozen=True, slots=True)
class PlainTextEdit[T: SupportsRichComparison](WidgetMetadata[QPlainTextEdit]):
    """PlainTextEdit widget for editing a list of values (one per line)."""

    value_type: type[T]
    """Type of values in the list."""
    max_height: int = 120
    """Maximum height of the widget in pixels."""
    default_value: T | None = field(default=None, kw_only=True)
    """Default value for the setting."""

    def __post_init__(self) -> None:
        if self.from_ui is None:
            object.__setattr__(self, "from_ui", self._list_from_ui)
        if self.to_ui is None:
            object.__setattr__(self, "to_ui", self._list_to_ui)

    @override
    def create_widget(self, parent: QWidget | None = None) -> QPlainTextEdit:
        widget = QPlainTextEdit(parent)
        widget.setMinimumHeight(self.max_height)
        widget.setMaximumHeight(self.max_height)
        return widget

    @override
    def load_value(self, widget: QPlainTextEdit, value: Any) -> None:
        with self.apply_transform(value, self.to_ui) as v:
            widget.setPlainText(str(v))

    @override
    def get_value(self, widget: QPlainTextEdit) -> Any:
        with self.apply_transform(widget.toPlainText(), self.from_ui) as value:
            return value

    @override
    def normalize_default(self, default: Any) -> Any:
        if not isinstance(default, list):
            return default
        if not default:
            return [self.default_value] if self.default_value is not None else []
        with (
            self.apply_transform(default, self.to_ui) as ui_val,
            self.apply_transform(str(ui_val), self.from_ui) as value,
        ):
            return value

    def _list_to_ui(self, values: list[T]) -> str:
        return "\n".join(str(v) for v in values)

    def _list_from_ui(self, text: str) -> list[T]:
        adapter = TypeAdapter[T](self.value_type)
        values = list[T]()

        for line in text.splitlines():
            line = line.strip()
            if line:
                try:
                    values.append(adapter.validate_python(line))
                except ValidationError as e:
                    logger.error("Failed to parse value: %r with error: %s", line, e)

        if values:
            return sorted(set(values))

        if self.default_value is not None:
            return [self.default_value]

        raise ValueError("Default value is required for PlainTextEdit widget")


@dataclass(frozen=True, slots=True)
class ListEdit[T: SupportsRichComparison](WidgetMetadata[ListEditWidget[T]]):
    """ListEdit widget metadata using a QListWidget."""

    value_type: type[T]
    """Type of values in the list."""

    default_value: T | Sequence[T] | Callable[[], T | Sequence[T]] | None = field(default=None, kw_only=True)
    """Default value for the setting."""

    _: KW_ONLY

    dialog_label_text: str | None = None
    """Label text for the dialog."""

    completions: Sequence[str] | None = None
    """Completions for the dialog."""

    items: Sequence[tuple[str, T]] | Callable[[], Sequence[tuple[str, T]]] | None = None
    """Fixed choices of (display_text, value) tuples or a callable returning them."""

    unique: bool = True
    """Whether to deduplicate values."""

    sort: bool = True
    """Whether to sort values."""

    allow_empty: bool = False
    """Whether to allow an empty list even when default_value is specified."""

    @override
    def create_widget(self, parent: QWidget | None = None) -> ListEditWidget[T]:
        default_val = (
            self.default_value()
            if is_callable(self.default_value, Callable[[], T | Sequence[T]])
            else self.default_value
        )
        resolved_items = self.items() if is_callable(self.items, Callable[[], Sequence[tuple[str, T]]]) else self.items
        return ListEditWidget(
            self.value_type,
            parent,
            default_val,
            self.dialog_label_text,
            self.completions,
            resolved_items,
            self.allow_empty,
        )

    @override
    def load_value(self, widget: ListEditWidget[T], value: Any) -> None:
        with self.apply_transform(value, self.to_ui) as v:
            widget.set_values(v)

    @override
    def get_value(self, widget: ListEditWidget[T]) -> Any:
        with self.apply_transform(widget.get_values(), self.from_ui) as value:
            if not isinstance(value, list):
                return value
            if self.unique:
                value = list(dict.fromkeys(value))
            if self.sort:
                value = sorted(value)
            return value

    @override
    def normalize_default(self, default: Any) -> Any:
        with self.apply_transform(default, self.to_ui) as ui_values:
            if not isinstance(ui_values, Sequence) or isinstance(ui_values, (str, bytes)):
                return default
            values = list(ui_values)

        adapter = _get_type_adapter(self.value_type)
        parsed = list[Any]()
        for item in values:
            target = str(item) if self.items is None else item
            with suppress(ValidationError):
                parsed.append(adapter.validate_python(target))

        if not parsed and not self.allow_empty and self.default_value is not None:
            resolved_default = (
                self.default_value()
                if is_callable(self.default_value, Callable[[], T | Sequence[T]])
                else self.default_value
            )
            parsed = to_arr(resolved_default)

        with self.apply_transform(parsed, self.from_ui) as value:
            if not isinstance(value, list):
                return value
            if self.unique:
                value = list(dict.fromkeys(value))
            if self.sort:
                value = sorted(value)
            return value


@cache
def _get_type_adapter[T](value_type: type[T]) -> TypeAdapter[T]:
    return TypeAdapter(value_type)


@dataclass(frozen=True, slots=True)
class WidgetTimeEdit(WidgetMetadata[QTimeEdit]):
    """TimeEdit widget for times"""

    min: QTime | None = None
    max: QTime | None = None
    display_format: str | None = None

    if TYPE_CHECKING:
        _: KW_ONLY

        to_ui: Callable[[Any], QTime] | None = None
        from_ui: Callable[[QTime], Any] | None = None

    @override
    def create_widget(self, parent: QWidget | None = None) -> QTimeEdit:
        widget = QTimeEdit(parent)

        if self.min:
            widget.setMinimumTime(self.min)
        if self.max:
            widget.setMaximumTime(self.max)

        if self.display_format:
            widget.setDisplayFormat(self.display_format)

        return widget

    @override
    def load_value(self, widget: QTimeEdit, value: Any) -> None:
        with self.apply_transform(value, self.to_ui) as v:
            widget.setTime(QTime(v))

    @override
    def get_value(self, widget: QTimeEdit) -> Any:
        with self.apply_transform(widget.time(), self.from_ui) as value:
            return value


@dataclass(frozen=True, slots=True)
class PathListEdit(WidgetMetadata[PathListEditWidget]):
    """Widget metadata for PathListEditWidget (directory paths list)."""

    default_value: str | Sequence[str] | None = field(default=None, kw_only=True)

    @override
    def create_widget(self, parent: QWidget | None = None) -> PathListEditWidget:
        return PathListEditWidget(parent, self.default_value)

    @override
    def load_value(self, widget: PathListEditWidget, value: Any) -> None:
        with self.apply_transform(value, self.to_ui) as v:
            widget.set_values(v)

    @override
    def get_value(self, widget: PathListEditWidget) -> Any:
        with self.apply_transform(widget.get_values(), self.from_ui) as value:
            return sorted(set(value)) if isinstance(value, list) else value

    @override
    def normalize_default(self, default: Any) -> Any:
        with self.apply_transform(default, self.to_ui) as ui_values:
            if not isinstance(ui_values, Sequence) or isinstance(ui_values, (str, bytes)):
                return default
            values = [str(v) for v in ui_values]
            if not values and self.default_value:
                values = to_arr(self.default_value)
        with self.apply_transform(values, self.from_ui) as value:
            return sorted(set(value)) if isinstance(value, list) else value


@dataclass(frozen=True, slots=True)
class FilePicker(WidgetMetadata[FilePickerWidget]):
    """Widget metadata for FilePickerWidget (single file picker)."""

    file_filter: str = "All Files (*.*)"
    dialog_title: str = "Select File"

    @override
    def create_widget(self, parent: QWidget | None = None) -> FilePickerWidget:
        return FilePickerWidget(parent, self.file_filter, self.dialog_title)

    @override
    def load_value(self, widget: FilePickerWidget, value: Any) -> None:
        with self.apply_transform(value, self.to_ui) as v:
            widget.file_path = v or ""

    @override
    def get_value(self, widget: FilePickerWidget) -> Any:
        with self.apply_transform(widget.file_path, self.from_ui) as value:
            return value or None

    @override
    def normalize_default(self, default: Any) -> Any:
        if self.to_ui is None and self.from_ui is None:
            return default or None
        return default
