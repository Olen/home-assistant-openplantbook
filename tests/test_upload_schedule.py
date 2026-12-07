"""Tests for starting and stopping the upload timers."""

from __future__ import annotations

from datetime import UTC
from unittest.mock import AsyncMock, Mock, patch

import homeassistant.util.dt as dt_util
from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_call_later, async_track_time_change

from custom_components.openplantbook import uploader
from custom_components.openplantbook.const import DOMAIN, FLOW_UPLOAD_DATA

CALL_LATER = "custom_components.openplantbook.uploader.async_call_later"
TRACK_TIME = "custom_components.openplantbook.uploader.async_track_time_change"


def _hass() -> Mock:
    hass = Mock()
    hass.data = {DOMAIN: {}}
    return hass


def _entry(*, upload: bool) -> Mock:
    entry = Mock()
    entry.options = {FLOW_UPLOAD_DATA: upload}
    entry.entry_id = "entry-id"
    entry.async_on_unload = Mock()
    return entry


async def test_disabling_upload_cancels_both_timers() -> None:
    """Turning uploads off stops the after-start timer as well as the daily one."""
    hass = _hass()
    entry = _entry(upload=True)
    cancel_startup, cancel_daily = Mock(), Mock()

    with (
        patch(CALL_LATER, return_value=cancel_startup),
        patch(TRACK_TIME, return_value=cancel_daily),
    ):
        await uploader.async_setup_upload_schedule(hass, entry)
        entry.options = {FLOW_UPLOAD_DATA: False}
        await uploader.async_setup_upload_schedule(hass, entry)

    cancel_startup.assert_called_once()
    cancel_daily.assert_called_once()


async def test_saving_options_again_does_not_add_a_second_timer() -> None:
    """Setting up the schedule again with uploads on replaces the old timers."""
    hass = _hass()
    entry = _entry(upload=True)
    first_startup, first_daily = Mock(), Mock()
    second_startup, second_daily = Mock(), Mock()

    with (
        patch(CALL_LATER, side_effect=[first_startup, second_startup]),
        patch(TRACK_TIME, side_effect=[first_daily, second_daily]),
    ):
        await uploader.async_setup_upload_schedule(hass, entry)
        await uploader.async_setup_upload_schedule(hass, entry)

    first_startup.assert_called_once()
    first_daily.assert_called_once()
    second_startup.assert_not_called()
    second_daily.assert_not_called()


async def test_timers_are_cancelled_on_unload() -> None:
    """Both timers are handed to the entry, so unloading it stops them."""
    hass = _hass()
    entry = _entry(upload=True)
    cancel_startup, cancel_daily = Mock(), Mock()

    with (
        patch(CALL_LATER, return_value=cancel_startup),
        patch(TRACK_TIME, return_value=cancel_daily),
    ):
        await uploader.async_setup_upload_schedule(hass, entry)

    entry.async_on_unload.assert_any_call(cancel_startup)
    entry.async_on_unload.assert_any_call(cancel_daily)


async def test_a_timer_that_fires_after_disabling_does_not_upload() -> None:
    """A run that was already scheduled skips the upload once uploads are off."""
    hass = _hass()
    entry = _entry(upload=True)

    with (
        patch(CALL_LATER),
        patch(TRACK_TIME) as track_mock,
        patch(
            "custom_components.openplantbook.uploader.plant_data_upload",
            new=AsyncMock(),
        ) as upload_mock,
    ):
        await uploader.async_setup_upload_schedule(hass, entry)
        upload_data = track_mock.call_args[0][1]
        entry.options = {FLOW_UPLOAD_DATA: False}
        await upload_data(dt_util.now(UTC))

    upload_mock.assert_not_called()


async def test_cancelling_a_timer_twice_is_safe(hass: HomeAssistant) -> None:
    """Disabling cancels a timer that unload cancels again later; HA allows that."""
    cancel_later = async_call_later(hass, 3600, lambda _now: None)
    cancel_daily = async_track_time_change(
        hass, lambda _now: None, hour=1, minute=2, second=3
    )
    for cancel in (cancel_later, cancel_daily):
        cancel()
        cancel()
