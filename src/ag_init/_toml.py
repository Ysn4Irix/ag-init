"""Python 3.10+ compatible TOML loader and deterministic TOML serializer."""

from __future__ import annotations

import json
import re
import sys
from typing import Any, Mapping

if sys.version_info >= (3, 11):
    import tomllib as _tomllib
else:
    import tomli as _tomllib  # type: ignore[import-not-found]

TOMLDecodeError = _tomllib.TOMLDecodeError

_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def loads(text: str) -> dict[str, Any]:
    """Parse TOML text into a dictionary using stdlib tomllib (3.11+) or tomli (3.10)."""
    data = _tomllib.loads(text)
    if not isinstance(data, dict):
        raise ValueError("Parsed TOML root must be a table.")
    return data


def _format_key(key: str) -> str:
    if _BARE_KEY_RE.match(key):
        return key
    return json.dumps(key, ensure_ascii=False)


def _format_string(value: str) -> str:
    if "\n" in value and '"""' not in value and not value.endswith('"'):
        # Normalize CR to LF and escape backslashes cleanly inside basic multiline strings.
        normalized = value.replace("\r\n", "\n").replace("\r", "\n")
        escaped = normalized.replace("\\", "\\\\")
        if normalized.endswith("\n"):
            return f'"""\n{escaped}"""'
        return f'"""\n{escaped}\\\n"""'
    return json.dumps(value, ensure_ascii=False)


def _format_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return _format_string(value)
    if isinstance(value, list):
        items = ", ".join(_format_value(item) for item in value)
        return f"[{items}]"
    if isinstance(value, Mapping):
        pairs = ", ".join(f"{_format_key(str(k))} = {_format_value(v)}" for k, v in value.items() if v is not None)
        return f"{{ {pairs} }}"
    raise TypeError(f"Unsupported TOML value type: {type(value).__name__}")


def _emit_table(
    lines: list[str],
    data: Mapping[str, Any],
    prefix: tuple[str, ...] = (),
) -> None:
    scalars: list[tuple[str, Any]] = []
    subtables: list[tuple[str, Mapping[str, Any]]] = []
    table_arrays: list[tuple[str, list[Mapping[str, Any]]]] = []

    for key, value in data.items():
        if value is None:
            continue
        if isinstance(value, Mapping):
            subtables.append((str(key), value))
        elif isinstance(value, list) and value and all(isinstance(i, Mapping) for i in value):
            table_arrays.append((str(key), value))
        else:
            scalars.append((str(key), value))

    if prefix:
        header = ".".join(_format_key(part) for part in prefix)
        if lines:
            lines.append("")
        lines.append(f"[{header}]")

    for key, value in scalars:
        lines.append(f"{_format_key(key)} = {_format_value(value)}")

    for key, sub in subtables:
        _emit_table(lines, sub, prefix + (key,))

    for key, items in table_arrays:
        header = ".".join(_format_key(part) for part in (prefix + (key,)))
        for item in items:
            if lines:
                lines.append("")
            lines.append(f"[[{header}]]")
            _emit_table(lines, item, prefix=())


def dumps(data: Mapping[str, Any], *, validate: bool = True) -> str:
    """Serialize a mapping to deterministic TOML text and optionally validate round-trip parsing."""
    lines: list[str] = []
    _emit_table(lines, data)
    rendered = "\n".join(lines).rstrip() + "\n"
    if validate:
        loads(rendered)
    return rendered
