"""Runtime diagnostics of the coordinator (setup and reload are in tests_ha)."""

import asyncio
import json
from pathlib import Path

import pytest
from test_coordinator import FakeAPI, FakeProbe, make_coordinator

from custom_components.mycloud.const import (
    INTEGRATION_VERSION,
)
from custom_components.mycloud.power_probe import POWER_ACTIVE


def test_running_version_matches_manifest():
    manifest = Path(__file__).parents[1] / "custom_components/mycloud/manifest.json"
    assert json.loads(manifest.read_text())["version"] == INTEGRATION_VERSION == "1.4.0"


@pytest.mark.asyncio
async def test_api_failure_and_interval_wait_have_separate_diagnostics():
    api = FakeAPI(fail_system_info=[TimeoutError("private-marker")])
    coordinator, _ = make_coordinator(api, FakeProbe({"/dev/sda": POWER_ACTIVE, "/dev/sdc": POWER_ACTIVE}))
    with pytest.raises(Exception, match="WD API snapshot failed"):
        await coordinator._async_update_data()
    failed = coordinator.runtime_diagnostics
    assert failed["api_stage"] == "system_info"
    assert failed["api_poll_decision"] == "api_failed"
    assert coordinator.api_poll_allowed is True
    await coordinator._async_update_data()
    waiting = coordinator.runtime_diagnostics
    assert waiting["api_poll_decision"] == "interval_wait"
    assert waiting["api_interval_remaining_seconds"] > 0
    assert waiting["next_periodic_api_poll_at"]
    assert "private-marker" not in json.dumps(waiting)
    assert api.calls.count("system_info") == 1


@pytest.mark.asyncio
async def test_pending_api_stage_is_published_before_snapshot_exists():
    entered = asyncio.Event()

    class WaitingAPI(FakeAPI):
        async def system_info(self):
            entered.set()
            await asyncio.Future()

    api = WaitingAPI()
    coordinator, _ = make_coordinator(api, FakeProbe({"/dev/sda": POWER_ACTIVE, "/dev/sdc": POWER_ACTIVE}), with_cache=False)
    published = []
    coordinator.async_add_listener(lambda: published.append(coordinator.runtime_diagnostics["api_stage"]))
    task = asyncio.create_task(coordinator._async_update_data())
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        assert "opening_client" in published
        assert published[-1] == "system_info"
        assert coordinator.runtime_diagnostics["api_stage"] == "system_info"
        assert coordinator.last_api_attempt_status == "in_progress"
        assert coordinator.data is None
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await coordinator.async_shutdown()
    assert api.calls[-1] == "exit"
