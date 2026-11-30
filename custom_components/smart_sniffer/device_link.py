"""How a drive or filesystem device points at the agent it belongs to.

Home Assistant nests one device under another through the device info a platform
returns. Until 2026.8 the only way to express that was ``via_device``, a
``(domain, identifier)`` tuple that the registry resolves by lookup. That lookup
is ambiguous, because an identifier is not unique across config entries, so
2026.8 added ``via_device_id``, which is the registry id of an already
registered device. From 2026.9 passing ``via_device`` logs a deprecation, and
core removes it in 2027.8.0.

This integration declares a floor of 2024.4.0, where ``DeviceInfo`` has no
``via_device_id`` key at all, and passing an unknown key makes the whole device
info invalid. So the link has to follow whatever the installed core supports.

That is decided by looking for the key on ``DeviceInfo`` itself rather than by
comparing version numbers: the key is the capability, and a version comparison
would be a second copy of the same fact, wrong the moment a backport or a fork
disagrees with it.

Nothing here imports Home Assistant at module level, so the pure decision can be
tested without it; ``agent_link`` imports ``DeviceInfo`` when called.
"""

from __future__ import annotations

from typing import Any

from .const import AGENT_DEVICE_ID, DOMAIN


def supports_via_device_id(device_info_cls: Any) -> bool:
    """Whether this Home Assistant's DeviceInfo accepts via_device_id.

    DeviceInfo was a TypedDict until 2026.10 and is a dataclass from 2026.11.
    Both list their keys in the class's own __annotations__, so that is the
    one place read. __required_keys__ and __optional_keys__ are not read: on
    the dataclass they are a compatibility shim that logs a deprecation
    warning on every read from 2026.12 and goes in 2027.12 (#80).
    """
    try:
        return "via_device_id" in (getattr(device_info_cls, "__annotations__", None) or {})
    except Exception:  # noqa: BLE001 - a lazily evaluated annotation may raise
        return False


def link_for(
    supported: bool,
    entry_id: str,
    agent_device_id: str | None,
) -> dict[str, Any]:
    """The via-link to merge into a device info dict.

    Returns exactly one key. Core rejects device info carrying both, and an
    agent device id that is not in the registry is an error there too, so the
    old form is also the fallback when the id is missing.
    """
    if supported and agent_device_id:
        return {"via_device_id": agent_device_id}
    return {"via_device": (DOMAIN, f"{entry_id}_agent")}


def agent_link(coordinator: Any) -> dict[str, Any]:
    """The via-link for a device that belongs to this entry's agent.

    The agent device is registered in async_setup_entry before any platform
    loads, and its registry id is kept in hass.data next to the coordinators.
    """
    from homeassistant.helpers.device_registry import (  # noqa: PLC0415
        DeviceInfo,  # imported here so this module stays importable without HA
    )

    entry_id = coordinator.config_entry.entry_id
    entry_data = (coordinator.hass.data.get(DOMAIN) or {}).get(entry_id) or {}
    return link_for(
        supports_via_device_id(DeviceInfo),
        entry_id,
        entry_data.get(AGENT_DEVICE_ID),
    )


def device_entry_ids(device: Any) -> set[str]:
    """The config entries a device registry entry belongs to.

    Up to 2026.8 a device can belong to several entries and lists them in
    ``config_entries``. From 2026.8 it belongs to one, ``config_entry_id``,
    and from 2026.10 reading ``config_entries`` logs a deprecation; core
    removes it in 2027.10.0. As with via_device_id above, the attribute is the
    capability: a core whose devices carry ``config_entry_id`` is asked for
    that, an older one for ``config_entries``. A restored composite device
    (a pre-split device id looked up after the 2026.8 migration) still
    answers ``config_entries`` with every entry, without the deprecation.
    """
    if not hasattr(device, "config_entry_id") or getattr(
        device, "is_composite_device", False
    ):
        return set(getattr(device, "config_entries", None) or ())
    entry_id = device.config_entry_id
    return {entry_id} if entry_id else set()


def remove_entry_device(registry: Any, device: Any, entry_id: str) -> None:
    """Take a device away from this config entry, the way the core asks.

    Up to 2026.8 a device can belong to several entries (the same drive on
    two machines), and ``async_update_device(remove_config_entry_id=...)``
    takes it from this entry only, deleting it when no entry is left. From
    2026.8 a device belongs to one entry, that keyword logs a deprecation
    from 2026.10, and core removes it in 2027.8.0: the device is deleted
    with ``async_remove_device``. As in ``device_entry_ids``, the attribute
    is the capability. A restored composite device (a pre-split device id)
    stands for every entry's device, so only this entry's own device under
    its identifiers is deleted, never the others'.
    """
    if not hasattr(device, "config_entry_id"):
        registry.async_update_device(device.id, remove_config_entry_id=entry_id)
        return
    if getattr(device, "is_composite_device", False):
        for identifier in device.identifiers:
            own = registry.async_get_device_by_identifier(identifier, entry_id)
            if own is not None:
                registry.async_remove_device(own.id)
                return
        return
    if device.config_entry_id == entry_id:
        registry.async_remove_device(device.id)


def devices_with_identifier(registry: Any, identifier: tuple[str, str]) -> list[Any]:
    """Every device registry entry carrying this identifier, of any entry.

    Up to 2026.8 that is at most one device (shared by entries), found with
    ``async_get_device(identifiers=...)``. From 2026.8 there is one per entry,
    and that call logs a deprecation (core removes it in 2027.8.0); the core
    then has ``async_get_devices``, which lists them all. The method is the
    capability.
    """
    get_all = getattr(registry, "async_get_devices", None)
    if get_all is not None:
        return list(get_all(identifiers={identifier}))
    device = registry.async_get_device(identifiers={identifier})
    return [device] if device is not None else []
