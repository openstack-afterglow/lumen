"""Exception locations that are safe to log.

Run failures cannot log messages or tracebacks: provider errors, prompts and
credentials end up in both. Code locations and class names are ours, so this
records only those, enough to find where an unexpected error was raised.
"""

from __future__ import annotations

import os
import re
import traceback

_MAX_CHAIN = 4
_MAX_FRAMES = 8
_PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.<>]{0,127}")


def _name(value: str) -> str:
    return value if _NAME.fullmatch(value) else "<invalid>"


def _location(frame: traceback.FrameSummary) -> str:
    path = os.path.abspath(frame.filename)
    if path.startswith(_PACKAGE_ROOT + os.sep):
        shown = "lumen/" + os.path.relpath(path, _PACKAGE_ROOT).replace(os.sep, "/")
    else:
        shown = os.path.basename(path)
    shown = shown if re.fullmatch(r"[A-Za-z0-9_./<>-]{1,160}", shown) else "<file>"
    return f"{shown}:{frame.lineno}:{_name(frame.name)}"


def safe_exception_trace(exc: BaseException) -> str:
    """``Type@file:line:func>...`` for the exception and up to three causes, innermost frames last."""
    links: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and len(links) < _MAX_CHAIN and id(current) not in seen:
        seen.add(id(current))
        frames = traceback.extract_tb(current.__traceback__)[-_MAX_FRAMES:]
        links.append(_name(type(current).__name__) + "@" + ">".join(_location(frame) for frame in frames))
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return " <- ".join(links)
