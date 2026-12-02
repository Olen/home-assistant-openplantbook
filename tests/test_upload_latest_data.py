"""Tests for reading OpenPlantbook's latest_data during an upload run."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.const import CONF_CLIENT_ID

from custom_components.openplantbook import uploader
from custom_components.openplantbook.const import DOMAIN


def _device(device_id: str, name: str) -> Mock:
    device = Mock(id=device_id, name_by_user=None, model="Plant")
    device.name = name
    return device


def _plant_entity(device_id: str) -> Mock:
    return Mock(domain="plant", entity_id=f"plant.{device_id}")


async def _run_upload(register_responses: list) -> tuple[Mock, Mock]:
    """Upload two plants; return the API mock and the announced run."""
    devices = [_device("fern", "Fern"), _device("basil", "Basil")]

    hass = Mock()
    hass.data = {DOMAIN: {}}
    entry = Mock(options={}, data={CONF_CLIENT_ID: "client"})
    api = entry.runtime_data.api
    api.async_plant_instance_register = AsyncMock(side_effect=register_responses)
    api.async_plant_data_upload = AsyncMock(return_value=True)

    plant_state = Mock(attributes={"species_original": "capsicum annuum"})

    async def executor(func, *args, **kwargs):
        if func is uploader.get_last_state_changes:
            return {args[2]: [plant_state]}
        return {}

    recorder = Mock(async_add_executor_job=AsyncMock(side_effect=executor))

    with (
        patch(
            "custom_components.openplantbook.uploader._plant_devices",
            return_value=devices,
        ),
        patch("custom_components.openplantbook.uploader.entity_registry.async_get"),
        patch(
            "custom_components.openplantbook.uploader.entity_registry.async_entries_for_device",
            side_effect=lambda _reg, device_id: [_plant_entity(device_id)],
        ),
        patch(
            "custom_components.openplantbook.uploader.get_instance",
            return_value=recorder,
        ),
        patch("custom_components.openplantbook.uploader.announce_run") as announce,
    ):
        await uploader.plant_data_upload(hass, entry)

    return api, announce.call_args[0][1]


@pytest.mark.parametrize("bad_value", ["not-a-date", "2026-13-45T99:00:00"])
async def test_unreadable_latest_data_fails_only_that_plant(bad_value: str) -> None:
    """A bad timestamp for one plant does not stop the others from uploading."""
    api, run = await _run_upload(
        [
            [{"id": "opb-fern", "latest_data": bad_value}],
            [{"id": "opb-basil", "latest_data": "2026-01-01T00:00:00+00:00"}],
        ]
    )

    assert api.async_plant_instance_register.await_count == 2
    assert run.failed_plants == {"fern": "Fern"}
    assert run.registered_plants == {"basil"}
    assert run.cloud_latest == datetime(2026, 1, 1, tzinfo=UTC)
    assert "Unreadable latest_data" in run.error


def test_parse_latest_data() -> None:
    assert uploader._parse_latest_data(None) is None
    assert uploader._parse_latest_data("") is None
    assert uploader._parse_latest_data("2026-01-01T02:00:00+02:00") == datetime(
        2026, 1, 1, tzinfo=UTC
    )
    with pytest.raises(ValueError):
        uploader._parse_latest_data("not-a-date")
