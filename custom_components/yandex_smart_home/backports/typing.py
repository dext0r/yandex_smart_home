"""Compatibility with Home Assistant versions before 2026.12."""

from homeassistant.helpers import typing as ha_typing

# Do not access the deprecated alias on versions providing the new sentinel.
Undefined: object = getattr(ha_typing, "Undefined", None)
if Undefined is None:  # HA <2026.12
    Undefined = ha_typing.UNDEFINED
