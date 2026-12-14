"""PCORnet null codes, shared by the ETL and the feature code (2026-12-14 null-code audit).

PCORnet CDM fields use ``NI`` (no information), ``UN`` (unknown) and ``OT`` (other) instead of an empty value. ``NI`` and ``UN``
say nothing about the value; ``OT`` says it is something the value set does not list. A rule that reads one of these codes as a
real value (a unit called "NI", a payer group, a race) gets it wrong, so every rule that reads a coded PCORnet field says which
of these it treats as missing.
"""

from __future__ import annotations

from typing import Any, Iterable

__all__ = ["PCORNET_NULL_CODES", "NO_INFORMATION_VALUES", "SOP_NO_PAYER_CODES", "is_no_information", "sql_in_list"]

#: The PCORnet null codes: no information, unknown, other.
PCORNET_NULL_CODES: tuple[str, ...] = ("NI", "UN", "OT")
#: Values (trimmed, upper case) that carry no information in a PCORnet coded field: blank, NI, UN, and the spelled-out forms
#: some extracts write. ``OT`` is not in it: "other" is information (a discharge status of OT is "other", not "missing").
NO_INFORMATION_VALUES: tuple[str, ...] = ("", "NI", "UN", "UNKNOWN", "NULL")
#: Source of Payment Typology codes that name no payer: 99 "No typology code available for payment source" and 9999
#: "Unavailable / no payer specified / blank". Their first digit is 9, the "miscellaneous / other" group, so a first-digit rule
#: read them as an "other" payer.
SOP_NO_PAYER_CODES: tuple[str, ...] = ("99", "9999")


def is_no_information(value: Any, extra: Iterable[str] = ()) -> bool:
    """True for ``None``, NaN, blank and the :data:`NO_INFORMATION_VALUES` (case and surrounding spaces ignored), and for
    any value in ``extra`` (for example ``("OT",)`` where "other" is no usable value either)."""
    if value is None:
        return True
    if not isinstance(value, str):
        try:
            if value != value:  # NaN
                return True
        except Exception:  # noqa: BLE001 - an object without comparison is not missing
            return False
        value = str(value)
    v = value.strip().upper()
    return v in NO_INFORMATION_VALUES or v in {str(x).strip().upper() for x in extra}


def sql_in_list(values: Iterable[str]) -> str:
    """``'A', 'B'`` for an SQL ``IN (...)`` list (quotes doubled)."""
    return ", ".join("'" + str(v).replace("'", "''") + "'" for v in values)
