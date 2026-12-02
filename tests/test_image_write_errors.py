"""Tests for errors while saving a downloaded plant image."""

from __future__ import annotations

import errno
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.openplantbook.const import (
    ATTR_IMAGE,
    ATTR_SPECIES,
    DOMAIN,
    FLOW_DOWNLOAD_IMAGES,
    FLOW_DOWNLOAD_PATH,
    OPB_SERVICE_GET,
)

from .ha_common import AiohttpClientMocker, MockConfigEntry

IMAGE_URL = "https://example.com/monstera.jpg"


@pytest.mark.parametrize(
    "write_error",
    [
        PermissionError(errno.EACCES, "Permission denied"),
        OSError(errno.ENOSPC, "No space left on device"),
        OSError(errno.EROFS, "Read-only file system"),
    ],
    ids=["permission", "disk_full", "read_only"],
)
async def test_failed_image_write_keeps_remote_url_and_creates_entity(
    hass: HomeAssistant,
    mock_openplantbook_api: MagicMock,
    aioclient_mock: AiohttpClientMocker,
    tmp_path: Path,
    write_error: OSError,
) -> None:
    """Any file-system error while saving still gives a working species entity."""
    mock_openplantbook_api.async_plant_detail_get = AsyncMock(
        return_value={
            "pid": "monstera deliciosa",
            "display_pid": "Monstera deliciosa",
            "image_url": IMAGE_URL,
        }
    )
    aioclient_mock.get(
        IMAGE_URL, content=b"fake image data", headers={"Content-Type": "image/jpeg"}
    )
    download_dir = tmp_path / "www" / "images" / "plants"
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"client_id": "test_client_id", "client_secret": "test_client_secret"},
        options={FLOW_DOWNLOAD_IMAGES: True, FLOW_DOWNLOAD_PATH: str(download_dir)},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    image_file = download_dir / "monstera.jpg"
    real_open = Path.open
    write_attempts = []

    def failing_open(self: Path, *args, **kwargs):
        if self == image_file:
            write_attempts.append(self)
            # Leave a partial file behind, like a write that fails midway
            with real_open(self, "wb") as partial:
                partial.write(b"fake")
            raise write_error
        return real_open(self, *args, **kwargs)

    with patch.object(Path, "open", failing_open):
        result = await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa"},
            blocking=True,
            return_response=True,
        )

    assert write_attempts == [image_file]
    assert not image_file.exists()
    assert result[ATTR_IMAGE] == IMAGE_URL
    state = hass.states.get("openplantbook.monstera_deliciosa")
    assert state is not None
    assert state.attributes[ATTR_IMAGE] == IMAGE_URL
    assert "monstera deliciosa" in hass.data[DOMAIN][ATTR_SPECIES]
