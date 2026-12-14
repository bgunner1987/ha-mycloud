"""Tests for the config entry migration (unloading is covered in tests_ha)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.mycloud import async_migrate_entry
from custom_components.mycloud.const import CONF_POWER_PROBE_INTERVAL


@pytest.mark.asyncio
@pytest.mark.parametrize("stored,expected", [(60, 10), (30, 30), (None, None)])
async def test_v1_entry_migrates_only_the_old_probe_default(stored, expected):
    updates = []

    class ConfigEntries:
        def async_update_entry(self, entry, **kwargs):
            updates.append(kwargs)

    options = {"preserved": True}
    if stored is not None:
        options[CONF_POWER_PROBE_INTERVAL] = stored
    entry = SimpleNamespace(version=1, options=options)
    hass = SimpleNamespace(config_entries=ConfigEntries())
    assert await async_migrate_entry(hass, entry)
    assert updates == [{
        "options": {
            "preserved": True,
            **({CONF_POWER_PROBE_INTERVAL: expected} if expected is not None else {}),
        },
        "version": 2,
    }]
