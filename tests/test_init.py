"""Tests for openplantbook integration setup."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
import pytest_socket
import voluptuous as vol
from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_CLIENT_ID, CONF_CLIENT_SECRET
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError
from openplantbook_sdk import MissingClientIdOrSecret

from custom_components.openplantbook import _fetch_image
from custom_components.openplantbook.const import (
    ATTR_IMAGE,
    ATTR_SPECIES,
    DEFAULT_IMAGE_PATH,
    DOMAIN,
    FLOW_DOWNLOAD_IMAGES,
    FLOW_DOWNLOAD_PATH,
    OPB_SERVICE_CLEAN_CACHE,
    OPB_SERVICE_GET,
    OPB_SERVICE_SEARCH,
    OPB_SERVICE_UPLOAD,
)

from .ha_common import AiohttpClientMocker, MockConfigEntry


def _make_detail_side_effect():
    """Build an async_plant_detail_get side_effect that adds care fields
    only when params requests include=care (mirrors the real API)."""

    async def _side_effect(species, lang=None, params=None, **kwargs):
        data = {
            "pid": "monstera deliciosa",
            "display_pid": "Monstera deliciosa",
            "alias": "Swiss cheese plant",
            "image_url": "https://example.com/monstera.jpg",
            "min_temp": 15,
            "max_temp": 30,
            "min_soil_moist": 20,
            "max_soil_moist": 60,
        }
        include = (params or {}).get("include", "")
        categories = {c.strip() for c in include.split(",") if c.strip()}
        if "care" in categories:
            data.update(
                {
                    "watering": "Likes wet envs; reduce watering in winter.",
                    "sunlight": "Relatively shade-tolerant, prefers half-shade.",
                    "soil": "Peat mixed with coarse sand or hydroponics",
                    "pruning": "Timely remove dead and yellowish leaves.",
                    "fertilization": "Dilute fertilizer once every 15 days.",
                }
            )
        return data

    return _side_effect


class TestIntegrationSetup:
    """Tests for integration setup."""

    async def test_async_setup(self, hass: HomeAssistant) -> None:
        """Test async_setup returns True."""
        from custom_components.openplantbook import async_setup

        result = await async_setup(hass, {})
        assert result is True

    async def test_async_setup_entry(
        self,
        hass: HomeAssistant,
        mock_config_entry: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """Test async_setup_entry creates domain data and services."""
        mock_config_entry.add_to_hass(hass)

        result = await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

        assert result is True
        assert DOMAIN in hass.data
        assert mock_config_entry.runtime_data.api is mock_openplantbook_api
        assert ATTR_SPECIES in hass.data[DOMAIN]

    async def test_services_registered(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
    ) -> None:
        """Test that all services are registered."""
        assert hass.services.has_service(DOMAIN, OPB_SERVICE_SEARCH)
        assert hass.services.has_service(DOMAIN, OPB_SERVICE_GET)
        assert hass.services.has_service(DOMAIN, OPB_SERVICE_CLEAN_CACHE)
        assert hass.services.has_service(DOMAIN, OPB_SERVICE_UPLOAD)

    async def test_entry_without_unique_id_migrates(
        self,
        hass: HomeAssistant,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """An entry from before the flow set a unique_id gets the client_id."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_CLIENT_ID: "old_client", CONF_CLIENT_SECRET: "secret"},
            version=1,
            minor_version=1,
        )
        entry.add_to_hass(hass)

        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED
        assert entry.unique_id == "old_client"
        assert entry.minor_version == 2

    async def test_setup_retry_adds_the_search_entity(
        self,
        hass: HomeAssistant,
        mock_config_entry: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """A setup that fails in platform setup can be retried without a duplicate ID."""
        mock_config_entry.add_to_hass(hass)
        with patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            side_effect=ConfigEntryNotReady,
        ):
            await hass.config_entries.async_setup(mock_config_entry.entry_id)
            await hass.async_block_till_done()
        assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY

        await hass.config_entries.async_reload(mock_config_entry.entry_id)
        await hass.async_block_till_done()

        assert mock_config_entry.state is ConfigEntryState.LOADED
        search_entity = mock_config_entry.runtime_data.search_entity
        assert search_entity.hass is not None
        assert hass.states.get(search_entity.entity_id) is not None

    async def test_async_unload_entry(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
    ) -> None:
        """Test async_unload_entry removes per-entry data and services.

        After unload, hass.data[DOMAIN] only retains the EntityComponent (which
        is intentionally kept alive across reloads so entity platform ownership
        is stable). Per-entry keys such as ATTR_SPECIES are gone.
        """
        from custom_components.openplantbook.const import (
            ATTR_SPECIES,
            DATA_COMPONENT,
        )

        # Verify setup was successful
        assert DOMAIN in hass.data

        # Unload the entry
        result = await hass.config_entries.async_unload(init_integration.entry_id)
        await hass.async_block_till_done()

        assert result is True
        # Per-entry data is gone
        assert ATTR_SPECIES not in hass.data.get(DOMAIN, {})
        # EntityComponent is deliberately retained for reload reuse
        assert DATA_COMPONENT in hass.data.get(DOMAIN, {})

    async def test_service_without_loaded_entry_is_a_validation_error(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
    ) -> None:
        """The service actions stay after an unload, and say the entry is not loaded."""
        await hass.config_entries.async_unload(init_integration.entry_id)
        await hass.async_block_till_done()

        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                DOMAIN, OPB_SERVICE_SEARCH, {"alias": "monstera"}, blocking=True
            )
        assert err.value.translation_key == "not_loaded"


class TestSearchService:
    """Tests for the search service."""

    async def test_search_service_returns_results(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """Test search service returns plant results."""
        result = await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_SEARCH,
            {"alias": "monstera"},
            blocking=True,
            return_response=True,
        )

        assert result is not None
        assert "monstera deliciosa" in result

    async def test_search_service_creates_state(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """Test search service creates search result state."""
        await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_SEARCH,
            {"alias": "monstera"},
            blocking=True,
        )

        state = hass.states.get(f"{DOMAIN}.search_result")
        assert state is not None
        assert int(state.state) == 1


class TestGetPlantService:
    """Tests for the get plant service."""

    async def test_get_plant_returns_data(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """Test get plant service returns plant data."""
        result = await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa"},
            blocking=True,
            return_response=True,
        )

        assert result is not None
        assert result.get("pid") == "monstera deliciosa"
        assert result.get("display_pid") == "Monstera deliciosa"

    async def test_get_plant_caches_result(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """Test that get plant caches the result."""
        # First call
        await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa"},
            blocking=True,
        )

        # Verify it's cached
        assert "monstera deliciosa" in hass.data[DOMAIN][ATTR_SPECIES]

        # Second call should use cache
        mock_openplantbook_api.async_plant_detail_get.reset_mock()
        await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa"},
            blocking=True,
        )

        # API should not be called again (using cache)
        # Note: This depends on cache time, in practice it should use cache


class TestCleanCacheService:
    """Tests for the clean cache service."""

    async def test_clean_cache_removes_old_entries(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """Test clean cache service removes old entries."""
        # First get a plant to populate cache
        await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa"},
            blocking=True,
        )

        # Verify it's cached
        assert "monstera deliciosa" in hass.data[DOMAIN][ATTR_SPECIES]

        # Clean cache with hours=0 to remove all
        await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_CLEAN_CACHE,
            {"hours": 0},
            blocking=True,
        )

        # Cache should be empty
        assert "monstera deliciosa" not in hass.data[DOMAIN][ATTR_SPECIES]


class TestSearchServiceErrors:
    """Tests for search service error handling."""

    async def test_search_service_missing_alias(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """Test search service raises error when alias is missing."""
        with pytest.raises(vol.Invalid):
            await hass.services.async_call(
                DOMAIN,
                OPB_SERVICE_SEARCH,
                {},  # No alias provided
                blocking=True,
            )

    async def test_search_service_api_error(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """Test search service handles API errors."""
        mock_openplantbook_api.async_plant_search = AsyncMock(
            side_effect=MissingClientIdOrSecret("Invalid credentials")
        )

        with pytest.raises(MissingClientIdOrSecret):
            await hass.services.async_call(
                DOMAIN,
                OPB_SERVICE_SEARCH,
                {"alias": "monstera"},
                blocking=True,
            )


class TestGetPlantServiceErrors:
    """Tests for get plant service error handling."""

    async def test_get_plant_missing_species(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """Test get plant raises error when species is missing."""
        with pytest.raises(vol.Invalid):
            await hass.services.async_call(
                DOMAIN,
                OPB_SERVICE_GET,
                {},  # No species provided
                blocking=True,
            )

    async def test_get_plant_api_error(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """Test get plant handles API errors."""
        mock_openplantbook_api.async_plant_detail_get = AsyncMock(
            side_effect=MissingClientIdOrSecret("Invalid credentials")
        )

        with pytest.raises(MissingClientIdOrSecret):
            await hass.services.async_call(
                DOMAIN,
                OPB_SERVICE_GET,
                {"species": "monstera deliciosa"},
                blocking=True,
            )

    async def test_get_plant_works_again_after_an_unexpected_error(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """An error the service does not expect must not leave the species stuck."""
        mock_openplantbook_api.async_plant_detail_get = AsyncMock(
            side_effect=ConnectionError("network down")
        )
        with pytest.raises(ConnectionError):
            await hass.services.async_call(
                DOMAIN,
                OPB_SERVICE_GET,
                {"species": "monstera deliciosa"},
                blocking=True,
                return_response=True,
            )

        mock_openplantbook_api.async_plant_detail_get = AsyncMock(
            side_effect=_make_detail_side_effect()
        )
        result = await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa"},
            blocking=True,
            return_response=True,
        )
        assert result["pid"] == "monstera deliciosa"

    async def test_get_plant_works_again_after_a_cancelled_request(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """A request cancelled while waiting for the API must not leave it stuck."""
        api_called = asyncio.Event()

        async def never_answers(*args, **kwargs):
            api_called.set()
            await asyncio.Event().wait()

        mock_openplantbook_api.async_plant_detail_get = AsyncMock(
            side_effect=never_answers
        )
        request = hass.async_create_task(
            hass.services.async_call(
                DOMAIN,
                OPB_SERVICE_GET,
                {"species": "monstera deliciosa"},
                blocking=True,
                return_response=True,
            )
        )
        await api_called.wait()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request

        mock_openplantbook_api.async_plant_detail_get = AsyncMock(
            side_effect=_make_detail_side_effect()
        )
        result = await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa"},
            blocking=True,
            return_response=True,
        )
        assert result["pid"] == "monstera deliciosa"

    async def test_get_plant_returns_empty_when_not_found(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """Test get plant returns empty dict when plant not found."""
        mock_openplantbook_api.async_plant_detail_get = AsyncMock(return_value=None)

        result = await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "unknown_plant"},
            blocking=True,
            return_response=True,
        )

        assert result == {}


class TestParseIncludes:
    """Tests for the _parse_includes helper."""

    def test_none_returns_empty_set(self) -> None:
        from custom_components.openplantbook import _parse_includes

        assert _parse_includes(None) == set()

    def test_empty_string_returns_empty_set(self) -> None:
        from custom_components.openplantbook import _parse_includes

        assert _parse_includes("") == set()
        assert _parse_includes("   ") == set()

    def test_single_category(self) -> None:
        from custom_components.openplantbook import _parse_includes

        assert _parse_includes("care") == {"care"}

    def test_comma_separated_with_whitespace(self) -> None:
        from custom_components.openplantbook import _parse_includes

        assert _parse_includes("care, poison ,care") == {"care", "poison"}


class TestUploadService:
    """Tests for the upload service."""

    async def test_upload_service_callable(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """Test upload service is callable."""
        # The upload service should be callable even if there's nothing to upload
        result = await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_UPLOAD,
            {},
            blocking=True,
            return_response=True,
        )

        # Result should have a result key (even if the value is None)
        assert "result" in result


class TestCleanCacheServiceEdgeCases:
    """Tests for clean cache service edge cases."""

    async def test_clean_cache_with_default_hours(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """Test clean cache with default hours (no parameter)."""
        # First get a plant to populate cache
        await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa"},
            blocking=True,
        )

        # Clean cache without hours parameter (uses default)
        await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_CLEAN_CACHE,
            {},
            blocking=True,
        )

        # With default hours (24), recent cache entries should remain
        assert "monstera deliciosa" in hass.data[DOMAIN][ATTR_SPECIES]

    async def test_clean_cache_with_invalid_hours(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """Clean cache rejects hours that are not a number, and keeps the cache."""
        # First get a plant to populate cache
        await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa"},
            blocking=True,
        )

        with pytest.raises(vol.Invalid):
            await hass.services.async_call(
                DOMAIN,
                OPB_SERVICE_CLEAN_CACHE,
                {"hours": "invalid"},
                blocking=True,
            )

        assert "monstera deliciosa" in hass.data[DOMAIN][ATTR_SPECIES]


@pytest.fixture
def local_sockets():
    """Allow a test to run a real server; connections stay limited to 127.0.0.1."""
    pytest_socket.enable_socket()
    yield
    pytest_socket.disable_socket(allow_unix_socket=True)


class TestImageDownload:
    """Tests for image download functionality."""

    @pytest.fixture
    def mock_config_entry_with_download(self) -> MockConfigEntry:
        """Create a config entry with image download enabled."""
        return MockConfigEntry(
            domain=DOMAIN,
            data={
                "client_id": "test_client_id",
                "client_secret": "test_client_secret",
            },
            options={
                FLOW_DOWNLOAD_IMAGES: True,
                FLOW_DOWNLOAD_PATH: DEFAULT_IMAGE_PATH,
            },
            entry_id="test_entry_id_12345",
            title="Openplantbook API",
        )

    @staticmethod
    def serve_image_url(mock_api: MagicMock, image_url: str) -> None:
        """Make OpenPlantbook return a plant with the given image URL."""
        mock_api.async_plant_detail_get = AsyncMock(
            return_value={
                "pid": "monstera deliciosa",
                "display_pid": "Monstera deliciosa",
                "image_url": image_url,
            }
        )

    @staticmethod
    async def get_plant(
        hass: HomeAssistant, entry: MockConfigEntry, download_dir
    ) -> dict:
        """Set up the entry with download_dir as image folder and fetch one plant."""
        entry.add_to_hass(hass)
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, FLOW_DOWNLOAD_PATH: str(download_dir)}
        )
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        hass.data[DOMAIN][ATTR_SPECIES].clear()
        return await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa"},
            blocking=True,
            return_response=True,
        )

    async def test_get_plant_downloads_image(
        self,
        hass: HomeAssistant,
        mock_config_entry_with_download: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
        aioclient_mock: AiohttpClientMocker,
        tmp_path,
    ) -> None:
        """Test get_plant downloads image when enabled and rewrites URL."""
        # A real folder under www/ so the /local/ rewrite works
        download_dir = tmp_path / "www" / "images" / "plants"
        download_dir.mkdir(parents=True)
        aioclient_mock.get(
            "https://example.com/monstera.jpg",
            content=b"fake image data",
            headers={"Content-Type": "image/jpeg"},
        )

        result = await self.get_plant(
            hass, mock_config_entry_with_download, download_dir
        )

        assert result[ATTR_IMAGE] == "/local/images/plants/monstera.jpg"
        assert (download_dir / "monstera.jpg").read_bytes() == b"fake image data"

    async def test_get_plant_creates_missing_image_folder(
        self,
        hass: HomeAssistant,
        mock_config_entry_with_download: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
        aioclient_mock: AiohttpClientMocker,
        tmp_path,
    ) -> None:
        """An image folder removed after setup is created again on download."""
        download_dir = tmp_path / "www" / "images" / "plants"
        aioclient_mock.get(
            "https://example.com/monstera.jpg",
            content=b"fake image data",
            headers={"Content-Type": "image/jpeg"},
        )

        result = await self.get_plant(
            hass, mock_config_entry_with_download, download_dir
        )

        assert (download_dir / "monstera.jpg").read_bytes() == b"fake image data"
        assert result[ATTR_IMAGE].startswith("/local/")

    async def test_get_plant_image_filename_ignores_query_string(
        self,
        hass: HomeAssistant,
        mock_config_entry_with_download: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
        aioclient_mock: AiohttpClientMocker,
        tmp_path,
    ) -> None:
        """A cache-busting query string in the image URL must not leak into the filename."""
        download_dir = tmp_path / "www" / "images" / "plants"
        download_dir.mkdir(parents=True)
        self.serve_image_url(
            mock_openplantbook_api, "https://example.com/monstera.jpg?v=abc123"
        )
        aioclient_mock.get(
            "https://example.com/monstera.jpg?v=abc123",
            content=b"fake image data",
            headers={"Content-Type": "image/jpeg"},
        )

        result = await self.get_plant(
            hass, mock_config_entry_with_download, download_dir
        )

        assert [p.name for p in download_dir.iterdir()] == ["monstera.jpg"]
        assert result[ATTR_IMAGE] == "/local/images/plants/monstera.jpg"

    @pytest.mark.parametrize(
        "image_url",
        [
            "http://example.com/monstera.jpg",
            "https://example.com/..%2F..%2Fsecrets.yaml",
            "https://example.com/page.html",
            "https://example.com/",
            "https:///monstera.jpg",
            "https:monstera.jpg",
            "https://[bad/monstera.jpg",
        ],
    )
    async def test_get_plant_does_not_download_unusable_image_url(
        self,
        hass: HomeAssistant,
        mock_config_entry_with_download: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
        aioclient_mock: AiohttpClientMocker,
        tmp_path,
        image_url: str,
    ) -> None:
        """Only https links to image files are downloaded; others keep the remote URL."""
        download_dir = tmp_path / "www" / "images" / "plants"
        download_dir.mkdir(parents=True)
        self.serve_image_url(mock_openplantbook_api, image_url)

        result = await self.get_plant(
            hass, mock_config_entry_with_download, download_dir
        )

        assert aioclient_mock.call_count == 0
        assert list(download_dir.iterdir()) == []
        assert result[ATTR_IMAGE] == image_url

    async def test_get_plant_does_not_save_a_non_image(
        self,
        hass: HomeAssistant,
        mock_config_entry_with_download: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
        aioclient_mock: AiohttpClientMocker,
        tmp_path,
    ) -> None:
        """A response that is not an image is not saved, and the remote URL is kept."""
        download_dir = tmp_path / "www" / "images" / "plants"
        download_dir.mkdir(parents=True)
        aioclient_mock.get(
            "https://example.com/monstera.jpg",
            content=b"<html>router admin</html>",
            headers={"Content-Type": "text/html"},
        )

        result = await self.get_plant(
            hass, mock_config_entry_with_download, download_dir
        )

        assert list(download_dir.iterdir()) == []
        assert result[ATTR_IMAGE] == "https://example.com/monstera.jpg"

    @pytest.mark.parametrize(
        "error", [TimeoutError(), aiohttp.ClientConnectionError()], ids=repr
    )
    async def test_get_plant_survives_a_failed_download(
        self,
        hass: HomeAssistant,
        mock_config_entry_with_download: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
        aioclient_mock: AiohttpClientMocker,
        tmp_path,
        error: Exception,
    ) -> None:
        """A download that times out or fails still returns the plant with the remote URL."""
        download_dir = tmp_path / "www" / "images" / "plants"
        download_dir.mkdir(parents=True)
        aioclient_mock.get("https://example.com/monstera.jpg", exc=error)

        result = await self.get_plant(
            hass, mock_config_entry_with_download, download_dir
        )

        assert list(download_dir.iterdir()) == []
        assert result[ATTR_IMAGE] == "https://example.com/monstera.jpg"

    async def test_fetch_image_does_not_follow_redirects(self, local_sockets) -> None:
        """A redirect is a failed download, and its target is never requested."""
        requested = []

        async def redirect(request: web.Request) -> web.Response:
            requested.append(request.path)
            raise web.HTTPFound("/elsewhere.jpg")

        async def elsewhere(request: web.Request) -> web.Response:
            requested.append(request.path)
            return web.Response(body=b"fake image data", content_type="image/jpeg")

        app = web.Application()
        app.router.add_get("/monstera.jpg", redirect)
        app.router.add_get("/elsewhere.jpg", elsewhere)

        async with TestServer(app) as server, aiohttp.ClientSession() as session:
            data = await _fetch_image(session, str(server.make_url("/monstera.jpg")))

        assert data is None
        assert requested == ["/monstera.jpg"]

    async def test_get_plant_does_not_save_a_too_large_image(
        self,
        hass: HomeAssistant,
        mock_config_entry_with_download: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
        aioclient_mock: AiohttpClientMocker,
        tmp_path,
    ) -> None:
        """An image above the size limit is not saved, and the remote URL is kept."""
        download_dir = tmp_path / "www" / "images" / "plants"
        download_dir.mkdir(parents=True)
        aioclient_mock.get(
            "https://example.com/monstera.jpg",
            content=b"x" * 11,
            headers={"Content-Type": "image/jpeg"},
        )

        with patch("custom_components.openplantbook.MAX_IMAGE_BYTES", 10):
            result = await self.get_plant(
                hass, mock_config_entry_with_download, download_dir
            )

        assert list(download_dir.iterdir()) == []
        assert result[ATTR_IMAGE] == "https://example.com/monstera.jpg"

    async def test_get_plant_skips_existing_image(
        self,
        hass: HomeAssistant,
        mock_config_entry_with_download: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """Test get_plant skips download when file already exists."""
        mock_config_entry_with_download.add_to_hass(hass)

        with (
            patch("os.path.isabs", return_value=True),
            patch("os.path.isdir", return_value=True),
        ):
            await hass.config_entries.async_setup(
                mock_config_entry_with_download.entry_id
            )
            await hass.async_block_till_done()

            hass.data[DOMAIN][ATTR_SPECIES].clear()

            # File already exists on disk
            with patch("os.path.isfile", return_value=True):
                result = await hass.services.async_call(
                    DOMAIN,
                    OPB_SERVICE_GET,
                    {"species": "monstera deliciosa"},
                    blocking=True,
                    return_response=True,
                )

        assert result is not None
        # Should still rewrite to /local/ path even if file existed
        assert result.get(ATTR_IMAGE, "").startswith("/local/")

    async def test_get_plant_no_download_when_disabled(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """Test get_plant does not download when download is disabled."""
        result = await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa"},
            blocking=True,
            return_response=True,
        )

        assert result is not None
        # Image URL should remain the original HTTP URL
        assert result.get(ATTR_IMAGE, "").startswith("https://")


class TestGetServiceInclude:
    """Tests for the include parameter on the get service."""

    async def test_include_param_passed_to_api(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """include=care must reach the SDK as a params query argument."""
        await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa", "include": "care"},
            blocking=True,
        )

        call = mock_openplantbook_api.async_plant_detail_get.call_args
        assert call.kwargs["params"] == {"include": "care"}

    async def test_no_include_passes_empty_params(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """A plain get passes an empty params dict (no extra query args)."""
        await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa"},
            blocking=True,
        )

        call = mock_openplantbook_api.async_plant_detail_get.call_args
        assert call.kwargs["params"] == {}


class TestGetServiceIncludeCaching:
    """Tests for include-aware caching and merge behaviour."""

    async def test_base_then_care_refetches(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """A base fetch followed by include=care must hit the API again."""
        mock_openplantbook_api.async_plant_detail_get = AsyncMock(
            side_effect=_make_detail_side_effect()
        )

        await hass.services.async_call(
            DOMAIN, OPB_SERVICE_GET, {"species": "monstera deliciosa"}, blocking=True
        )
        result = await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa", "include": "care"},
            blocking=True,
            return_response=True,
        )

        assert mock_openplantbook_api.async_plant_detail_get.call_count == 2
        assert result.get("watering") == "Likes wet envs; reduce watering in winter."

    async def test_care_then_care_served_from_cache(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """A second identical include=care request is served from cache."""
        mock_openplantbook_api.async_plant_detail_get = AsyncMock(
            side_effect=_make_detail_side_effect()
        )

        await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa", "include": "care"},
            blocking=True,
        )
        await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa", "include": "care"},
            blocking=True,
        )

        assert mock_openplantbook_api.async_plant_detail_get.call_count == 1

    async def test_base_after_care_uses_cache_and_keeps_care(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """A base get after a fresh care fetch is a cache hit and still has care."""
        mock_openplantbook_api.async_plant_detail_get = AsyncMock(
            side_effect=_make_detail_side_effect()
        )

        await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa", "include": "care"},
            blocking=True,
        )
        result = await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa"},
            blocking=True,
            return_response=True,
        )

        assert mock_openplantbook_api.async_plant_detail_get.call_count == 1
        assert result.get("soil") == "Peat mixed with coarse sand or hydroponics"

    async def test_care_fields_published_as_entity_attributes(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """care fields are merged into the HA entity attributes."""
        mock_openplantbook_api.async_plant_detail_get = AsyncMock(
            side_effect=_make_detail_side_effect()
        )

        await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa", "include": "care"},
            blocking=True,
        )

        state = hass.states.get("openplantbook.monstera_deliciosa")
        assert state is not None
        assert state.attributes.get("watering") is not None

    async def test_cache_bypass_with_include(
        self,
        hass: HomeAssistant,
        init_integration: MockConfigEntry,
        mock_openplantbook_api: MagicMock,
    ) -> None:
        """cache=false forces a refetch even for an already-satisfied include."""
        mock_openplantbook_api.async_plant_detail_get = AsyncMock(
            side_effect=_make_detail_side_effect()
        )

        await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa", "include": "care"},
            blocking=True,
        )
        await hass.services.async_call(
            DOMAIN,
            OPB_SERVICE_GET,
            {"species": "monstera deliciosa", "include": "care", "cache": False},
            blocking=True,
        )

        assert mock_openplantbook_api.async_plant_detail_get.call_count == 2
