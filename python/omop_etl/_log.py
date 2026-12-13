"""Package logging (review 2026-12-13 F8).

Library progress and audit lines go through the ``omop_etl`` logger instead of ``print()``, so a caller can quiet,
redirect or capture them with the standard ``logging`` module::

    import logging
    logging.getLogger("omop_etl").setLevel(logging.WARNING)   # only warnings and errors

By default the ``omop_etl`` logger prints INFO and above to standard output with no prefix, as the ``print()`` calls did,
and does not pass records on to the root logger (so a configured root handler does not print them twice). A caller that
wants them in its own handlers sets ``logging.getLogger("omop_etl").propagate = True`` and removes the default handler
with :func:`remove_default_handler`. Command-line entry points still print their results.
"""
from __future__ import annotations

import logging
import sys

ROOT_LOGGER = "omop_etl"


class _StdoutHandler(logging.StreamHandler):
    """Writes to whatever ``sys.stdout`` is when a record is emitted (pytest's capsys, a notebook, a redirected stream)."""

    def __init__(self) -> None:
        super().__init__(sys.stdout)

    @property
    def stream(self):  # noqa: D401 - resolved at emit time
        return sys.stdout

    @stream.setter
    def stream(self, value) -> None:  # StreamHandler.__init__ assigns it; the property ignores it
        pass


_DEFAULT_HANDLER = _StdoutHandler()
_DEFAULT_HANDLER.setFormatter(logging.Formatter("%(message)s"))
_DEFAULT_HANDLER.set_name("omop_etl-default")

_root = logging.getLogger(ROOT_LOGGER)
if not any(h.get_name() == "omop_etl-default" for h in _root.handlers):
    _root.addHandler(_DEFAULT_HANDLER)
if _root.level == logging.NOTSET:
    _root.setLevel(logging.INFO)
_root.propagate = False


def get_logger(name: str) -> logging.Logger:
    """The logger for a package module (``omop_etl.<module>``)."""
    return logging.getLogger(name if name.startswith(ROOT_LOGGER) else f"{ROOT_LOGGER}.{name}")


def remove_default_handler() -> None:
    """Stop printing to standard output; records then reach only the handlers the caller adds."""
    _root.removeHandler(_DEFAULT_HANDLER)
