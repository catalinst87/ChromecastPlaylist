"""Shared JSON codec for commands, events and the snapshot (M4.1).

A message is a frozen dataclass deriving from :class:`Message`. ``to_dict()`` gives
``{"v": PROTOCOL_VERSION, "type": <TYPE>, <field>: <value>, ...}`` with JSON-compatible values
only; ``decode(data, registry)`` turns such a dictionary back into the message class that the
``type`` tag names. The Qt bridge and the WebSocket protocol use the same messages.

Rules for ``decode``
    * ``v`` must be exactly ``PROTOCOL_VERSION`` (else :class:`ProtocolVersionError`); a missing
      or unknown ``type`` is an :class:`InvalidDataError`.
    * Field values are checked against the dataclass annotations: ``bool`` is never accepted as a
      number, floats must be finite, ``X | None`` accepts null, ``tuple[X, ...]`` comes from a JSON
      list, a ``StrEnum`` from one of its values, ``Path`` from a non-empty string without NUL.
      Nested dataclasses are decoded the same way; a class with ``from_dict`` (the models in
      ``core/models.py``) decodes itself.
    * A missing key takes the field default; a missing key with no default is an error. Null is
      only accepted for optional fields. Unknown keys are ignored, so a newer peer that adds an
      optional field can still talk to an older one.
    * Every failure is an :class:`InvalidDataError` whose message names the message type and field
      and the expected type, never the received value (it may be a path).

Range checks that go beyond the type (a negative seek target, a volume above 1) live in each
message's ``__post_init__`` and raise :class:`InvalidDataError` too, so a message built in code is
held to the same rules as one decoded from JSON.
"""

import dataclasses
import json
import math
import types
from collections.abc import Mapping
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import Any, ClassVar, Union, get_args, get_origin, get_type_hints

from chromecastplaylist.core.errors import InvalidDataError, ProtocolVersionError

PROTOCOL_VERSION = 1
"""Bumped on any change an older peer would misread (a removed or retyped field, a new meaning)."""


@dataclasses.dataclass(frozen=True, slots=True)
class Message:
    """Base of every command, event and the snapshot. Subclasses set ``TYPE``."""

    TYPE: ClassVar[str] = ""

    def to_dict(self) -> dict[str, Any]:
        body = _encode_fields(self)
        return {"v": PROTOCOL_VERSION, "type": self.TYPE, **body}

    def to_json(self) -> str:
        # ASCII output: a lone surrogate (a non-UTF-8 Linux file name) becomes a \\udcXX escape
        # that json.loads turns back into the same str, so the text always encodes as UTF-8.
        return json.dumps(self.to_dict(), allow_nan=False, ensure_ascii=True)


def build_registry[M: Message](classes: tuple[type[M], ...]) -> dict[str, type[M]]:
    """Map ``TYPE`` to class; refuses an empty or duplicate tag (a programming error)."""
    registry: dict[str, type[M]] = {}
    for cls in classes:
        if not cls.TYPE or cls.TYPE in registry:
            raise ValueError(f"message type tag missing or duplicated: {cls.__name__}")
        registry[cls.TYPE] = cls
    return registry


def decode[M: Message](data: object, registry: Mapping[str, type[M]]) -> M:
    """Build the message ``data`` describes; see the module docstring for the rules."""
    if not isinstance(data, Mapping):
        raise InvalidDataError("message: expected an object")
    version = data.get("v")
    if isinstance(version, bool) or not isinstance(version, int):
        raise InvalidDataError("message.v: expected an integer")
    if version != PROTOCOL_VERSION:
        raise ProtocolVersionError("message.v: unsupported protocol version")
    tag = data.get("type")
    cls = registry.get(tag) if isinstance(tag, str) else None
    if cls is None:
        raise InvalidDataError("message.type: expected a known message type")
    return _decode_dataclass(cls, data, cls.TYPE)


def decode_fields[T](cls: type[T], data: object, owner: str) -> T:
    """A plain dataclass (not a tagged message) from a mapping, by the same rules."""
    return _decode_dataclass(cls, data, owner)


def loads(text: str | bytes) -> object:
    """Parse JSON text; any parse failure (including absurd nesting) is an ``InvalidDataError``."""
    try:
        return json.loads(text)
    except (ValueError, RecursionError):  # JSONDecodeError and bad UTF-8 are ValueErrors
        raise InvalidDataError("message: expected JSON text") from None


# ---------------------------------------------------------------------------------------------
# Field checks shared by the message classes
# ---------------------------------------------------------------------------------------------


def check_number(
    owner: str, value: float, *, minimum: float = 0.0, maximum: float | None = None
) -> None:
    number = _decode_float(value, owner)  # rejects bool, non-numbers and huge ints
    if number < minimum or (maximum is not None and number > maximum):
        raise InvalidDataError(f"{owner}: expected a finite number in range")


def check_id(owner: str, value: str) -> None:
    if not value:
        raise InvalidDataError(f"{owner}: expected a non-empty string")


# ---------------------------------------------------------------------------------------------
# Encoding
# ---------------------------------------------------------------------------------------------


def _encode_fields(obj: object) -> dict[str, Any]:
    return {f.name: _encode(getattr(obj, f.name)) for f in dataclasses.fields(obj)}  # type: ignore[arg-type]


def _encode(value: object) -> Any:
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, tuple):
        return [_encode(item) for item in value]
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _encode_fields(value)
    return value


# ---------------------------------------------------------------------------------------------
# Decoding
# ---------------------------------------------------------------------------------------------


@cache
def _hints(cls: type) -> dict[str, Any]:
    return get_type_hints(cls)


def _decode_dataclass[T](cls: type[T], data: object, owner: str) -> T:
    if not isinstance(data, Mapping):
        raise InvalidDataError(f"{owner}: expected an object")
    hints = _hints(cls)  # type: ignore[arg-type]  # classes are hashable; mypy cannot see it
    values: dict[str, Any] = {}
    for f in dataclasses.fields(cls):  # type: ignore[arg-type]
        where = f"{owner}.{f.name}"
        if f.name not in data:
            if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
                raise InvalidDataError(f"{where}: required")
            continue
        values[f.name] = _decode_value(hints[f.name], data[f.name], where)
    return cls(**values)


def _decode_value(tp: Any, value: object, where: str) -> Any:
    origin = get_origin(tp)
    if origin is types.UnionType or origin is Union:
        options = [arg for arg in get_args(tp) if arg is not type(None)]
        if value is None and len(options) < len(get_args(tp)):
            return None
        if len(options) != 1:
            raise TypeError(f"unsupported union in {where}")  # programming error, not input
        return _decode_value(options[0], value, where)
    if origin is tuple:
        item_type, ellipsis = get_args(tp)
        if ellipsis is not Ellipsis:
            raise TypeError(f"unsupported tuple in {where}")
        if not isinstance(value, list | tuple):
            raise InvalidDataError(f"{where}: expected a list")
        return tuple(_decode_value(item_type, item, where) for item in value)
    if tp is bool:
        if not isinstance(value, bool):
            raise InvalidDataError(f"{where}: expected a boolean")
        return value
    if tp is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise InvalidDataError(f"{where}: expected an integer")
        return value
    if tp is float:
        return _decode_float(value, where)
    if tp is str:
        if not isinstance(value, str):
            raise InvalidDataError(f"{where}: expected a string")
        return value
    if tp is Path:
        if not isinstance(value, str) or not value or "\x00" in value:
            raise InvalidDataError(f"{where}: expected a path")
        return Path(value)
    if isinstance(tp, type) and issubclass(tp, StrEnum):
        if isinstance(value, str):
            try:
                return tp(value)
            except ValueError:
                pass
        raise InvalidDataError(f"{where}: expected a known value")
    from_dict = getattr(tp, "from_dict", None)
    if callable(from_dict):
        return from_dict(value)
    if isinstance(tp, type) and dataclasses.is_dataclass(tp):
        return _decode_dataclass(tp, value, where)
    raise TypeError(f"unsupported field type in {where}")


def _decode_float(value: object, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise InvalidDataError(f"{where}: expected a number")
    try:
        number = float(value)
    except OverflowError:  # an integer too large for a float (JSON allows any length)
        raise InvalidDataError(f"{where}: expected a finite number") from None
    if not math.isfinite(number):
        raise InvalidDataError(f"{where}: expected a finite number")
    return number
