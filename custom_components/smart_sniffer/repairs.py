"""Repairs for SMART Sniffer (v1.3): the removed App.

app_presence.py raises the issue "app_removed_<entry_id>" when the SMART
Sniffer App of a machine is no longer installed. Its fix asks once and
removes the machine (its config entry), as the Control Center's trash does;
removing it in either place clears both. A machine already removed when
the fix is confirmed ends the flow with a short note instead.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow
from homeassistant.core import HomeAssistant

from .app_presence import ISSUE_PREFIX
from .const import DOMAIN


class AppRemovedRepairFlow(ConfirmRepairFlow):
    """Confirm, then remove the machine's entry."""

    def __init__(self, entry_id: str) -> None:
        super().__init__()
        self._entry_id = entry_id

    async def async_step_confirm(self, user_input: dict[str, str] | None = None) -> Any:
        if user_input is None:
            return await super().async_step_confirm(None)
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None or entry.domain != DOMAIN:
            return self.async_abort(reason="already_removed")
        await self.hass.config_entries.async_remove(entry.entry_id)
        return self.async_create_entry(data={})


async def async_create_fix_flow(hass: HomeAssistant, issue_id: str,
                                data: dict[str, Any] | None) -> RepairsFlow:
    """The fix of one of this integration's issues."""
    entry_id = (data or {}).get("entry_id") or issue_id.removeprefix(ISSUE_PREFIX)
    return AppRemovedRepairFlow(str(entry_id))
