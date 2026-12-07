"""Tests for the weekly 'never uploaded' warning."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.const import CONF_CLIENT_ID

from custom_components.openplantbook import uploader
from custom_components.openplantbook.const import DOMAIN

SUNDAY = datetime(2026, 1, 25, 12, tzinfo=UTC)
NEVER_UPLOADED = "has never been uploaded successfully"


async def _upload_one_plant_on_sunday(register_response) -> None:
    device = Mock(id="fern", name_by_user=None, model="Plant")
    device.name = "Fern"
    hass = Mock()
    hass.data = {DOMAIN: {}}
    entry = Mock(options={}, data={CONF_CLIENT_ID: "client"})
    entry.runtime_data.api.async_plant_instance_register = AsyncMock(
        return_value=register_response
    )
    plant_state = Mock(attributes={"species_original": "capsicum annuum"})

    async def executor(func, *args, **kwargs):
        if func is uploader.get_last_state_changes:
            return {args[2]: [plant_state]}
        return {}

    with (
        patch(
            "custom_components.openplantbook.uploader._plant_devices",
            return_value=[device],
        ),
        patch("custom_components.openplantbook.uploader.entity_registry.async_get"),
        patch(
            "custom_components.openplantbook.uploader.entity_registry.async_entries_for_device",
            return_value=[Mock(domain="plant", entity_id="plant.fern")],
        ),
        patch(
            "custom_components.openplantbook.uploader.get_instance",
            return_value=Mock(async_add_executor_job=AsyncMock(side_effect=executor)),
        ),
        patch("custom_components.openplantbook.uploader.announce_run"),
        patch("homeassistant.util.dt.now", return_value=SUNDAY),
    ):
        await uploader.plant_data_upload(hass, entry)


@pytest.mark.parametrize(
    "register_response",
    [None, []],
    ids=["no_response", "unexpected_response"],
)
async def test_no_warning_when_no_plant_registered(
    register_response, caplog: pytest.LogCaptureFixture
) -> None:
    """An outage says nothing about the upload history."""
    caplog.set_level(logging.WARNING)
    await _upload_one_plant_on_sunday(register_response)
    assert NEVER_UPLOADED not in caplog.text


async def test_warning_when_registered_plants_have_no_upload_history(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    await _upload_one_plant_on_sunday([{"id": "opb-fern", "latest_data": None}])
    assert NEVER_UPLOADED in caplog.text
