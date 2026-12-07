"""The OpenPlantBook integration."""

import asyncio
import logging
import os
import re
import urllib.parse
from asyncio import timeout as async_timeout
from datetime import datetime, timedelta
from pathlib import Path

import aiohttp
import voluptuous as vol
from homeassistant import exceptions
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_CLIENT_ID, CONF_CLIENT_SECRET, Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity import async_generate_entity_id
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.util import raise_if_invalid_filename, slugify
from openplantbook_sdk import MissingClientIdOrSecret, OpenPlantBookApi
from openplantbook_sdk.sdk import RateLimitError

from .const import (
    ATTR_ALIAS,
    ATTR_CACHE,
    ATTR_HOURS,
    ATTR_IMAGE,
    ATTR_INCLUDE,
    ATTR_SPECIES,
    CACHE_TIME,
    DATA_COMPONENT,
    DATA_SPECIES_ENTITIES,
    DLI_SANITY_MAX,
    DOMAIN,
    FLOW_DOWNLOAD_IMAGES,
    FLOW_DOWNLOAD_PATH,
    FLOW_SEND_LANG,
    IMAGE_EXTENSIONS,
    MAX_IMAGE_BYTES,
    MMOL_TO_DLI_FACTOR,
    OPB_ATTR_INCLUDES,
    OPB_ATTR_RESULTS,
    OPB_ATTR_TIMESTAMP,
    OPB_DISPLAY_PID,
    OPB_MAX_DLI,
    OPB_MAX_LIGHT_MMOL,
    OPB_MIN_DLI,
    OPB_MIN_LIGHT_MMOL,
    OPB_PID,
    OPB_SERVICE_CLEAN_CACHE,
    OPB_SERVICE_GET,
    OPB_SERVICE_SEARCH,
    OPB_SERVICE_UPLOAD,
    PLANTBOOK_BASEURL,
)
from .data import OpenPlantbookConfigEntry, OpenPlantbookData
from .entity import OpenPlantbookSearchResult, OpenPlantbookSpecies
from .plantbook_exception import OpenPlantbookException
from .uploader import (
    async_setup_upload_schedule,
    plant_data_upload,
)

CONFIG_SCHEMA = vol.Schema({DOMAIN: vol.Schema({})}, extra=vol.ALLOW_EXTRA)
SEARCH_SCHEMA = vol.Schema({vol.Required(ATTR_ALIAS): cv.string})
GET_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_SPECIES): cv.string,
        vol.Optional(ATTR_INCLUDE): cv.string,
        vol.Optional(ATTR_CACHE, default=True): cv.boolean,
    }
)
CLEAN_CACHE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_HOURS, default=CACHE_TIME): vol.All(
            vol.Coerce(int), vol.Range(min=0)
        )
    }
)
UPLOAD_SCHEMA = vol.Schema({})
_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR]


def _enrich_plant_data_with_dli(plant_data: dict) -> None:
    """Convert OpenPlantbook mmol light values to DLI (mol/m²/d).

    Adds max_dli and min_dli attributes to the plant data dict.

    OPB mmol values are daily integrals (mmol/m²/d) — a plain mmol→mol unit
    conversion (MMOL_TO_DLI_FACTOR) yields mol/m²/d (DLI). No ratio-based
    auto-detection needed; the PPFD x photoperiod interpretation was incorrect.

    The result is clamped to the physical maximum DLI: OPB aggregates loosely
    validated, multi-source data, so a stray unit mix-up could otherwise yield
    a biologically impossible threshold.
    """
    pid = plant_data.get(OPB_DISPLAY_PID, "unknown")
    max_mmol = plant_data.get(OPB_MAX_LIGHT_MMOL)
    min_mmol = plant_data.get(OPB_MIN_LIGHT_MMOL)

    if max_mmol is not None:
        plant_data[OPB_MAX_DLI] = _clamp_dli(
            round(float(max_mmol) * MMOL_TO_DLI_FACTOR, 1), "max", pid
        )
    if min_mmol is not None:
        plant_data[OPB_MIN_DLI] = _clamp_dli(
            round(float(min_mmol) * MMOL_TO_DLI_FACTOR, 1), "min", pid
        )


def _clamp_dli(value: float, bound: str, pid: str) -> float:
    """Clamp a converted DLI to the physical maximum, warning if exceeded.

    Only an upper guard is applied: terrestrial DLI cannot exceed ~65 mol/m²/d,
    so a higher value signals suspect OPB data. There is deliberately no lower
    guard — legitimate deep-shade species have minimums that round toward 0, and
    clamping those would corrupt valid data.
    """
    if value > DLI_SANITY_MAX:
        _LOGGER.warning(
            "%s DLI %s mol/m²/d for %s exceeds the plausible maximum %s; "
            "clamping (check the OpenPlantbook source data)",
            bound,
            value,
            pid,
            DLI_SANITY_MAX,
        )
        return DLI_SANITY_MAX
    return value


def _parse_includes(include: str | None) -> set[str]:
    """Parse the comma-separated `include` service parameter into a set.

    Empty/whitespace-only input yields an empty set, which is a subset of any
    cached entry's satisfied categories — so a plain `get` never triggers an
    include-driven refetch of an already-cached entry (a first fetch or normal
    cache expiry still calls the API).
    """
    if not include:
        return set()
    return {part.strip() for part in include.split(",") if part.strip()}


def _image_filename(url: str) -> str | None:
    """Return a safe local filename for an image URL, or None if it should not be downloaded."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return None
    if parsed.scheme != "https" or not parsed.hostname:
        return None
    # The query string (e.g. ?v=abc123) is ignored so the filename stays stable
    name = Path(urllib.parse.unquote(parsed.path)).name
    extension = Path(name).suffix.lower()
    if extension not in IMAGE_EXTENSIONS:
        return None
    stem = slugify(Path(name).stem, separator=" ")
    if not stem:
        return None
    filename = f"{stem}{extension}"
    raise_if_invalid_filename(filename)
    return filename


async def _read_image(response: aiohttp.ClientResponse) -> bytes | None:
    """Read an image response, or return None when it is larger than MAX_IMAGE_BYTES."""
    data = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        data.extend(chunk)
        if len(data) > MAX_IMAGE_BYTES:
            return None
    return bytes(data)


async def _fetch_image(websession: aiohttp.ClientSession, url: str) -> bytes | None:
    """Download an image, or log why not and return None."""
    try:
        # A redirect could point at a host on the local network, so it counts as a failure
        async with (
            async_timeout(10),
            websession.get(url, allow_redirects=False) as resp,
        ):
            if resp.status != 200:
                _LOGGER.warning(
                    "Downloading '%s' failed, status_code=%d", url, resp.status
                )
                return None
            if not resp.content_type.startswith("image/"):
                _LOGGER.warning(
                    "Not saving '%s': it is %s, not an image", url, resp.content_type
                )
                return None
            data = await _read_image(resp)
    except TimeoutError:
        _LOGGER.warning("Downloading '%s' timed out", url)
        return None
    except aiohttp.ClientError as err:
        _LOGGER.warning("Downloading '%s' failed: %s", url, err)
        return None
    if data is None:
        _LOGGER.warning(
            "Not saving '%s': it is larger than %d bytes", url, MAX_IMAGE_BYTES
        )
    return data


async def _async_clean_cache(hass: HomeAssistant, hours: int) -> None:
    """Drop cached species older than `hours`, with their entities."""
    ent_reg = er.async_get(hass)
    for species in list(hass.data[DOMAIN][ATTR_SPECIES]):
        value = hass.data[DOMAIN][ATTR_SPECIES][species]
        # Skip in-flight entries: the get_plant concurrency guard stores
        # an empty sentinel dict ({}) before the API call completes, so it
        # has no timestamp/pid yet. It will be cleaned on a later pass.
        if OPB_ATTR_TIMESTAMP not in value:
            continue
        if datetime.now() > datetime.fromisoformat(
            value[OPB_ATTR_TIMESTAMP]
        ) + timedelta(hours=hours):
            _LOGGER.debug("Removing %s from cache", species)
            pid = value[OPB_PID]
            hass.data[DOMAIN][ATTR_SPECIES].pop(species)
            # The same pid can be cached under several input keys
            # (casing/alias differences map to one canonical pid, hence
            # one shared entity). Only tear the entity down once the last
            # cache entry referencing this pid is gone, so an expiring
            # key doesn't strand a still-cached one without its state.
            if any(
                v.get(OPB_PID) == pid for v in hass.data[DOMAIN][ATTR_SPECIES].values()
            ):
                continue
            entity = hass.data[DOMAIN][DATA_SPECIES_ENTITIES].pop(pid, None)
            if entity is not None:
                entity_id = entity.entity_id
                await entity.async_remove()
                # Purge the registry entry too, so dynamically-removed
                # species do not accumulate as stale "unavailable"
                # entities.
                if ent_reg.async_get(entity_id) is not None:
                    ent_reg.async_remove(entity_id)


@callback
def _loaded_entry(hass: HomeAssistant) -> OpenPlantbookConfigEntry:
    """Return the loaded config entry; the service actions need one."""
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        raise exceptions.ServiceValidationError(
            translation_domain=DOMAIN, translation_key="not_loaded"
        )
    return entries[0]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the OpenPlantBook component and its service actions."""
    _async_register_services(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate an old config entry to the current version."""
    if entry.version > 1:
        # Downgraded from a version this one cannot read.
        return False
    if entry.minor_version < 2:
        # Entries from before the config flow set a unique_id get the client_id.
        unique_id = entry.unique_id or entry.data[CONF_CLIENT_ID]
        hass.config_entries.async_update_entry(
            entry, unique_id=unique_id, minor_version=2
        )
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: OpenPlantbookConfigEntry
) -> bool:
    """Set up OpenPlantBook from a config entry."""

    if DOMAIN not in hass.data:
        hass.data[DOMAIN] = {}

    api = OpenPlantBookApi(
        entry.data.get(CONF_CLIENT_ID),
        entry.data.get(CONF_CLIENT_SECRET),
        base_url=PLANTBOOK_BASEURL,
    )

    if ATTR_SPECIES not in hass.data[DOMAIN]:
        hass.data[DOMAIN][ATTR_SPECIES] = {}

    if DATA_COMPONENT not in hass.data[DOMAIN]:
        # One EntityComponent owns all openplantbook.* entities for the life of
        # this HA instance; it is reused across config-entry reloads.
        hass.data[DOMAIN][DATA_COMPONENT] = EntityComponent(_LOGGER, DOMAIN, hass)
    if DATA_SPECIES_ENTITIES not in hass.data[DOMAIN]:
        hass.data[DOMAIN][DATA_SPECIES_ENTITIES] = {}

    search_entity = OpenPlantbookSearchResult(entry)
    entry.runtime_data = OpenPlantbookData(api=api, search_entity=search_entity)

    # Setup upload schedule
    await async_setup_upload_schedule(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Added last: a failed setup leaves nothing behind for the retry to collide with.
    await hass.data[DOMAIN][DATA_COMPONENT].async_add_entities([search_entity])
    # Setup optionFlow updates listener
    entry.async_on_unload(entry.add_update_listener(config_update_listener))

    # The per-species cache is in-memory only, so on a fresh start (e.g. after a
    # restart) it is empty and clean_cache has nothing to expire. Purge any
    # per-species entities left in the registry by a previous run so they don't
    # linger as stale, unavailable entities. The persistent search_result entity
    # is kept; no per-species entities are live yet at this point in setup.
    ent_reg = er.async_get(hass)
    for reg_entry in list(ent_reg.entities.values()):
        if (
            reg_entry.platform == DOMAIN
            and reg_entry.domain == DOMAIN
            and reg_entry.entity_id != search_entity.entity_id
        ):
            ent_reg.async_remove(reg_entry.entity_id)

    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: OpenPlantbookConfigEntry
) -> bool:
    """Unload a config entry."""
    _LOGGER.debug("Unloading %s", DOMAIN)
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    _LOGGER.debug("Removing cache")
    await _async_clean_cache(hass, 0)
    _LOGGER.debug("Removing search result")
    await entry.runtime_data.search_entity.async_remove()
    # Clear per-entry data but keep the EntityComponent, which is reused across
    # reloads (it owns the openplantbook.* entity platform).
    component = hass.data[DOMAIN].get(DATA_COMPONENT)
    hass.data[DOMAIN] = {DATA_COMPONENT: component} if component else {}

    return True


async def config_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle component's options update."""
    # await hass.config_entries.async_reload(entry.entry_id)

    _LOGGER.debug("Options update: %s, %s", entry.entry_id, entry.options)
    await async_setup_upload_schedule(hass, entry)


@callback
def _async_register_services(hass: HomeAssistant) -> None:
    """Register the service actions; they act on the loaded config entry."""

    async def get_plant(call: ServiceCall) -> ServiceResponse:
        entry = _loaded_entry(hass)
        api = entry.runtime_data.api
        species = call.data[ATTR_SPECIES]

        # Parse the optional `include` parameter (comma-separated extra data
        # categories, e.g. "care"). An empty request is satisfied by any entry.
        requested_includes = _parse_includes(call.data.get(ATTR_INCLUDE))

        # Decide whether to drop a cached entry and refetch. We refetch when the
        # caller bypasses the cache (cache: false) or when a cached entry does
        # not already contain all the requested include categories. In both
        # cases we require a *completed* entry (OPB_PID present), so we never
        # delete the in-flight sentinel ({}) used by the concurrency guard
        # below — a concurrent request waits for that fetch instead of starting
        # a duplicate one.
        use_cache = call.data[ATTR_CACHE]
        cached = hass.data[DOMAIN][ATTR_SPECIES].get(species)
        includes_unsatisfied = not requested_includes.issubset(
            set((cached or {}).get(OPB_ATTR_INCLUDES, []))
        )
        if (
            cached is not None
            and OPB_PID in cached
            and (not use_cache or includes_unsatisfied)
        ):
            _LOGGER.debug(
                "Refetching %s (bypass=%s, include=%s), clearing cached data",
                species,
                not use_cache,
                sorted(requested_includes),
            )
            del hass.data[DOMAIN][ATTR_SPECIES][species]

        # Here we try to ensure that we only run one API request for each species
        # The first process creates an empty dict, and accesses the API
        # Later requests for the same species either wait for the first one to complete
        # or they return immediately if we already have the data we need
        _LOGGER.debug("get_plant %s (include=%s)", species, sorted(requested_includes))
        if species not in hass.data[DOMAIN][ATTR_SPECIES]:
            _LOGGER.debug("I am the first process to get %s", species)
            hass.data[DOMAIN][ATTR_SPECIES][species] = {}
            # Pass requested extra categories straight through to the API. The
            # SDK merges `lang` in and treats an empty dict as no extra params.
            extra_params = {}
            if requested_includes:
                extra_params["include"] = ",".join(sorted(requested_includes))
            # The cache this request started with; an unload replaces it.
            species_cache = hass.data[DOMAIN][ATTR_SPECIES]
            fetched = False
            try:
                # Optionally pass Home Assistant language to OpenPlantbook API
                send_lang = entry.options.get(FLOW_SEND_LANG, True)
                if send_lang:
                    lang_code = hass.config.language or "en"
                    if isinstance(lang_code, str):
                        lang_code = lang_code.split("-")[0].lower()
                    else:
                        lang_code = "en"
                    plant_data = await api.async_plant_detail_get(
                        species, lang=lang_code, params=extra_params
                    )
                else:
                    plant_data = await api.async_plant_detail_get(
                        species, params=extra_params
                    )
                fetched = True
            except RateLimitError as err:
                plant_data = None
                _LOGGER.warning(
                    "Rate limit reached while fetching data for %s", species
                )
                raise exceptions.HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="rate_limited"
                ) from err
            except PermissionError as err:
                plant_data = None
                _LOGGER.exception(
                    "Authentication failed while fetching data for %s. Please reconfigure the integration",
                    species,
                )
                entry.async_start_reauth(hass)
                raise InvalidAuth(
                    translation_domain=DOMAIN, translation_key="invalid_auth"
                ) from err
            except MissingClientIdOrSecret:
                plant_data = None
                _LOGGER.exception(
                    "Missing client ID or secret. Please set up the integration again"
                )
                raise
            finally:
                # Any error or cancellation, expected or not: drop the in-flight
                # placeholder, or every later request would wait on it and fail.
                if not fetched:
                    species_cache.pop(species, None)

            if plant_data:
                _LOGGER.debug("Got data for %s", species)
                _enrich_plant_data_with_dli(plant_data)
                plant_data[OPB_ATTR_TIMESTAMP] = datetime.now().isoformat()
                plant_data[OPB_ATTR_INCLUDES] = sorted(requested_includes)
                hass.data[DOMAIN][ATTR_SPECIES][species] = plant_data
                entity_id = async_generate_entity_id(
                    f"{DOMAIN}.{{}}", plant_data[OPB_PID], current_ids={}
                )
                filename = None
                if entry.options.get(FLOW_DOWNLOAD_IMAGES) and plant_data.get(
                    ATTR_IMAGE
                ):
                    filename = _image_filename(plant_data[ATTR_IMAGE])
                    if filename is None:
                        _LOGGER.warning(
                            "Not downloading %s: not an https link to a %s image",
                            plant_data[ATTR_IMAGE],
                            "/".join(sorted(IMAGE_EXTENSIONS)),
                        )
                if filename is not None:
                    download_path = entry.options.get(FLOW_DOWNLOAD_PATH)
                    if not Path(download_path).is_absolute():
                        download_path = hass.config.path(download_path)

                    final_path = str(Path(download_path) / filename)
                    if await hass.async_add_executor_job(Path(final_path).is_file):
                        _LOGGER.warning("Filename %s already exists", final_path)
                        downloaded_file = final_path
                    else:
                        downloaded_file = await async_download_image(
                            plant_data.get(ATTR_IMAGE), final_path
                        )
                    if downloaded_file and "www/" in downloaded_file:
                        plant_data[ATTR_IMAGE] = re.sub(
                            "^.*www/", "/local/", downloaded_file
                        )

                _LOGGER.debug("data stored for %s: %s", species, plant_data)
                # Key the entity holder by the canonical pid (not the raw
                # service input), so different inputs that resolve to the same
                # pid (casing/alias differences) map to the one entity instead
                # of colliding on the shared entity_id/unique_id.
                pid = plant_data[OPB_PID]
                species_entities = hass.data[DOMAIN][DATA_SPECIES_ENTITIES]
                existing_entity = species_entities.get(pid)
                if existing_entity is None:
                    species_entity = OpenPlantbookSpecies(entry, entity_id, plant_data)
                    await hass.data[DOMAIN][DATA_COMPONENT].async_add_entities(
                        [species_entity]
                    )
                    # Record the entity only after it is successfully added, so a
                    # failed add does not leave a phantom (unattached) entity that
                    # a later update would call async_write_ha_state() on.
                    species_entities[pid] = species_entity
                else:
                    existing_entity.async_update_data(plant_data)
                return plant_data
            del hass.data[DOMAIN][ATTR_SPECIES][species]
            return {}
        if OPB_PID not in hass.data[DOMAIN][ATTR_SPECIES][species]:
            # If more than one "get_plant" is triggered for the same species, we wait for up to
            # 10 seconds for the first process to complete the API request.
            # We don't want to return immediately, as we want the state object to be set by
            # the running process before we return from this call.
            # Known limitation: if this request asked for extra `include`
            # categories but the in-flight request did not, we return the
            # in-flight (possibly base-only) result rather than refetching here.
            # The next call for those categories will refetch, so this is a
            # transient, self-correcting miss in the rare concurrent case.
            _LOGGER.debug(
                "Another process is currently trying to get the data for %s",
                species,
            )

            wait = 0
            while OPB_PID not in hass.data[DOMAIN][ATTR_SPECIES][species]:
                _LOGGER.debug("Waiting")
                wait += 1
                if wait == 10:
                    _LOGGER.error("Giving up waiting for OpenPlantBook")
                    raise OpenPlantbookException(
                        "another request is still in progress, but timed out"
                    )
                await asyncio.sleep(1)
            _LOGGER.debug("The other process completed successfully")
            return hass.data[DOMAIN][ATTR_SPECIES][species]
        if datetime.now() < datetime.fromisoformat(
            hass.data[DOMAIN][ATTR_SPECIES][species][OPB_ATTR_TIMESTAMP]
        ) + timedelta(hours=CACHE_TIME):
            # We already have the data we need, so let's just return
            _LOGGER.debug("We already have cached data for %s", species)
            return hass.data[DOMAIN][ATTR_SPECIES][species]
        del hass.data[DOMAIN][ATTR_SPECIES][species]
        raise OpenPlantbookException(
            "an unknown error occurred while fetching data for species %s", species
        )

    async def search_plantbook(call: ServiceCall) -> ServiceResponse:
        entry = _loaded_entry(hass)
        alias = call.data[ATTR_ALIAS]

        _LOGGER.info("Searching for %s", alias)
        try:
            plant_data = await entry.runtime_data.api.async_plant_search(alias)
        except RateLimitError as err:
            _LOGGER.warning("Rate limit reached while searching for %s", alias)
            raise exceptions.HomeAssistantError(
                translation_domain=DOMAIN, translation_key="rate_limited"
            ) from err
        except PermissionError as err:
            _LOGGER.exception(
                "Authentication failed while searching for %s. Please reconfigure the integration",
                alias,
            )
            entry.async_start_reauth(hass)
            raise InvalidAuth(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err
        except MissingClientIdOrSecret:
            _LOGGER.exception(
                "Missing client ID or secret. Please set up the integration again"
            )
            raise
        state = len(plant_data[OPB_ATTR_RESULTS])
        attrs = {}
        for plant in plant_data[OPB_ATTR_RESULTS]:
            pid = plant[OPB_PID]
            attrs[pid] = plant[OPB_DISPLAY_PID]
        entry.runtime_data.search_entity.async_update_results(state, attrs)

        return attrs

    async def plant_data_upload_service(call: ServiceCall) -> ServiceResponse:
        entry = _loaded_entry(hass)
        try:
            return {"result": await plant_data_upload(hass, entry=entry, call=call)}
        except RateLimitError as err:
            _LOGGER.warning("Rate limit reached while uploading plant data")
            raise exceptions.HomeAssistantError(
                translation_domain=DOMAIN, translation_key="rate_limited"
            ) from err

    async def clean_cache(call: ServiceCall) -> None:
        # The species cache only exists while the entry is loaded.
        _loaded_entry(hass)
        await _async_clean_cache(hass, call.data[ATTR_HOURS])

    def _remove_partial_file(path: str) -> None:
        """Delete a partly written image (runs in executor)."""
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            _LOGGER.debug("Could not remove partial image %s", path)

    def _write_file(path: str, data: bytes) -> None:
        """Write binary data to a file (runs in executor)."""
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with Path(path).open("wb") as fil:
            fil.write(data)

    async def async_download_image(url: str, download_to: str) -> str | bool:
        _LOGGER.debug(
            "Going to download image %s to %s",
            url,
            download_to,
        )
        if await hass.async_add_executor_job(os.path.isfile, download_to):
            _LOGGER.warning(
                "File %s already exists. Will not download again", download_to
            )
            return download_to
        data = await _fetch_image(async_get_clientsession(hass), url)
        if data is None:
            return False

        try:
            await hass.async_add_executor_job(_write_file, download_to, data)
        except OSError as err:
            # PermissionError, a full disk, a read-only folder...: keep the
            # remote image URL and still create the species entity.
            _LOGGER.warning("Cannot write image to %s: %s", download_to, err)
            await hass.async_add_executor_job(_remove_partial_file, download_to)
            return False

        _LOGGER.debug("Downloading of %s done", url)
        return download_to

    hass.services.async_register(
        DOMAIN,
        OPB_SERVICE_SEARCH,
        search_plantbook,
        SEARCH_SCHEMA,
        SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN, OPB_SERVICE_GET, get_plant, GET_SCHEMA, SupportsResponse.OPTIONAL
    )
    hass.services.async_register(
        DOMAIN,
        OPB_SERVICE_CLEAN_CACHE,
        clean_cache,
        CLEAN_CACHE_SCHEMA,
        SupportsResponse.NONE,
    )
    hass.services.async_register(
        DOMAIN,
        OPB_SERVICE_UPLOAD,
        plant_data_upload_service,
        UPLOAD_SCHEMA,
        SupportsResponse.OPTIONAL,
    )


class InvalidAuth(exceptions.HomeAssistantError):
    """Error to indicate there is invalid auth."""
