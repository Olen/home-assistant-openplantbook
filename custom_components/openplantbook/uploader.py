import logging
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import homeassistant.util.dt as dt_util
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import (
    get_last_state_changes,
    get_significant_states,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_CLIENT_ID,
    LIGHT_LUX,
    UnitOfConductivity,
    UnitOfRatio,
    UnitOfTemperature,
)
from homeassistant.core import Event, HassJob, HomeAssistant, callback
from homeassistant.helpers import device_registry, entity_registry
from homeassistant.helpers.event import (
    async_call_later,
    async_track_time_change,
)
from homeassistant.util import dt
from json_timeseries import JtsDocument, TimeSeries, TsRecord
from openplantbook_sdk import ValidationError
from openplantbook_sdk.sdk import RateLimitError

from .const import (
    DOMAIN,
    FLOW_UPLOAD_DATA,
    FLOW_UPLOAD_HASS_LOCATION_COORD,
    FLOW_UPLOAD_HASS_LOCATION_COUNTRY,
    OPB_MEASUREMENTS_TO_UPLOAD,
)
from .data import OpenPlantbookConfigEntry
from .plantbook_exception import OpenPlantbookException
from .upload_health import (
    STATUS_FAILED,
    STATUS_RATE_LIMITED,
    UploadRun,
    announce_run,
    announce_schedule,
    classify_run,
    newest,
)

PLANT_DOMAIN = "plant"
UPLOAD_TIME_INTERVAL = timedelta(days=1)
UPLOAD_WAIT_AFTER_RESTART = timedelta(hours=4)

_LOGGER = logging.getLogger(__name__)


# Take HASS state and verify if it is sane and supported by OPB and convert if necessary
def get_supported_state_value(state) -> tuple:
    def validate_measurement(supported_unit, value_range):
        nonlocal state_error

        if unit_of_measurement != supported_unit:
            _LOGGER.debug(
                "Unit '%s' of '%s' measurement is not supported. Its value '%s' disregarded",
                unit_of_measurement,
                current_measurement,
                supported_state,
            )
            state_error = current_measurement

        elif supported_state < value_range[0] or supported_state > value_range[1]:
            _LOGGER.debug(
                "Value '%s' of %s is out of range %s - disregarded",
                supported_state,
                current_measurement,
                value_range,
            )
            state_error = current_measurement

        return

    current_measurement = state.attributes.get("device_class")
    unit_of_measurement = state.attributes.get("unit_of_measurement")
    state_error = None

    try:
        supported_state = round(float(state.state))
    except (ValueError, TypeError):
        _LOGGER.debug(
            "State is not a number - disregarded: state_value: '%s', state: %s",
            state.state,
            state,
        )
        return None, current_measurement

    # temperature
    if current_measurement == "temperature":
        # Convert Fahrenheit to Celsius
        if unit_of_measurement == UnitOfTemperature.FAHRENHEIT:
            supported_state = round((supported_state - 32) * 5 / 9)
            _LOGGER.debug(
                "Temperature converted from %s °F to %s °C",
                state.state,
                supported_state,
            )
            unit_of_measurement = UnitOfTemperature.CELSIUS

        # Convert Kelvin to Celsius
        elif unit_of_measurement == UnitOfTemperature.KELVIN:
            supported_state = round(supported_state - 273.15)
            _LOGGER.debug(
                "Temperature converted from %s K to %s °C",
                state.state,
                supported_state,
            )
            unit_of_measurement = UnitOfTemperature.CELSIUS

        validate_measurement(UnitOfTemperature.CELSIUS, (-50, 70))

    # humidity
    elif current_measurement == "humidity":
        validate_measurement(UnitOfRatio.PERCENTAGE, (0, 100))

    # illuminance
    elif current_measurement == "illuminance":
        validate_measurement(LIGHT_LUX, (0, 200000))

    # moisture
    elif current_measurement == "moisture":
        validate_measurement(UnitOfRatio.PERCENTAGE, (0, 100))

    # conductivity
    elif current_measurement == "conductivity":
        validate_measurement(UnitOfConductivity.MICROSIEMENS_PER_CM, (0, 3000))

    # unsupported device_class
    else:
        _LOGGER.debug("Unsupported device_class: %s", state)
        state_error = "device_class"

    return supported_state, state_error


def _plant_devices(hass: HomeAssistant) -> list[device_registry.DeviceEntry]:
    """Return the plant integration's devices that the user has not renamed."""
    device_reg = device_registry.async_get(hass)
    return [
        device
        for entry in hass.config_entries.async_entries(PLANT_DOMAIN)
        for device in device_registry.async_entries_for_config_entry(
            device_reg, entry.entry_id
        )
        if device.name_by_user is None
    ]


@dataclass
class _RunTally:
    """What one upload run did, for classifying its outcome."""

    account: str
    plants_total: int = 0
    # Plant device id -> name
    failed_plants: dict[str, str] = field(default_factory=dict)
    registered_plants: set[str] = field(default_factory=set)
    errors: list[str] = field(default_factory=list)
    cloud_latest: datetime | None = None
    sent: bool = False
    accepted: bool = False

    def run(self, status: str, extra_error: str | None = None) -> UploadRun:
        """The run as the upload entities see it."""
        errors = [*self.errors, extra_error] if extra_error else self.errors
        return UploadRun(
            account=self.account,
            status=status,
            finished=dt_util.utcnow(),
            cloud_latest=self.cloud_latest,
            failed_plants=dict(self.failed_plants),
            registered_plants=set(self.registered_plants),
            error=_joined(errors),
        )


def _parse_latest_data(value: str | None) -> datetime | None:
    """OpenPlantbook's latest_data as UTC, None if empty; ValueError if unreadable."""
    if not value:
        return None
    parsed = dt_util.parse_datetime(value)
    if parsed is None:
        raise ValueError(f"Unreadable latest_data: {value!r}")
    return parsed.astimezone(dt.UTC)


async def plant_data_upload(
    hass: HomeAssistant, entry: OpenPlantbookConfigEntry, call=None
) -> dict[str, Any] | None:
    """Upload new plant-sensor data, and tell the upload entities how it went."""
    tally = _RunTally(account=entry.data[CONF_CLIENT_ID])
    try:
        result = await _plant_data_upload(hass, entry, call, tally)
    except RateLimitError:
        announce_run(
            hass,
            tally.run(STATUS_RATE_LIMITED, "OpenPlantbook API rate limit exceeded"),
        )
        raise
    except Exception as err:
        announce_run(hass, tally.run(STATUS_FAILED, str(err)))
        raise
    status = classify_run(
        plants_total=tally.plants_total,
        plants_failed=len(tally.failed_plants),
        sent=tally.sent,
        accepted=tally.accepted,
    )
    announce_run(hass, tally.run(status))
    return result


def _joined(errors: list[str]) -> str | None:
    """The distinct errors of a run, in the order they happened."""
    return "; ".join(dict.fromkeys(errors)) or None


async def _plant_data_upload(
    hass: HomeAssistant, entry: OpenPlantbookConfigEntry, call, tally: _RunTally
) -> dict[str, Any] | None:
    if DOMAIN not in hass.data:
        raise OpenPlantbookException("no data found for domain %s", DOMAIN)
    # _device_id = call.data.get(ATTR_PLANT_INSTANCE)

    if call:
        _LOGGER.info("Plant-sensors data upload service is triggered")

    _LOGGER.debug("Querying Plants' sensors data for upload")

    # Get location data as per selected Options
    location = {}
    if entry.options.get(FLOW_UPLOAD_HASS_LOCATION_COUNTRY):
        location["country"] = hass.config.country

    if entry.options.get(FLOW_UPLOAD_HASS_LOCATION_COORD):
        location["lon"] = hass.config.longitude
        location["lat"] = hass.config.latitude

    plant_devices = _plant_devices(hass)

    entity_reg = entity_registry.async_get(hass)
    jts_doc = JtsDocument()
    latest_data = None  # Track latest upload timestamp across all plants

    # Go through plant devices one by one and extract corresponding sensors' states
    for i in plant_devices:
        # Get entity ids for plant devices.
        plant_sensors_entries = entity_registry.async_entries_for_device(
            entity_reg, i.id
        )

        # It's hard to get to the PID for Plantbook so getting it via Plant-Device's entity_id and its states
        plant_device_state = None
        plant_entity_id = None
        for plant_entry in plant_sensors_entries:
            if plant_entry.domain == PLANT_DOMAIN:
                plant_entity_id = plant_entry.entity_id

                # Get OPB component's config state
                plant_device_state = await get_instance(hass).async_add_executor_job(
                    get_last_state_changes, hass, 1, plant_entity_id
                )
                break
        if not plant_device_state or not plant_entity_id:
            _LOGGER.error(
                "Unable to query because Config-state is not found for Plant-device %s - %s",
                i.name,
                i.model,
            )
            continue

        # Corresponding PID(Plant_ID)
        _LOGGER.debug("Plant_device_state: %s", plant_device_state)
        plant_attributes = plant_device_state[plant_entity_id][0].attributes
        opb_pid = plant_attributes.get("species_original")
        if not opb_pid:
            _LOGGER.warning(
                "Plant %s does not have 'species_original' attribute. "
                "This may happen if the plant is still initializing or was created "
                "without OpenPlantbook. Skipping upload for this plant.",
                plant_entity_id,
            )
            continue

        # Plant-instance ID
        plant_instance_id = i.id

        # Registering Plant-instance
        tally.plants_total += 1
        reg_map = {plant_instance_id: opb_pid}
        _LOGGER.debug("Registering Plant-instance: %s", reg_map)

        res = None
        caught_exception = None
        try:
            res = await entry.runtime_data.api.async_plant_instance_register(
                sensor_pid_map=reg_map,
                location_country=location.get("country"),
                location_lon=location.get("lon"),
                location_lat=location.get("lat"),
            )

        # OPB ValidationFailure
        except ValidationError as ex:
            caught_exception = ex
            opb_errors = ex.errors

            if opb_errors[0]["code"] == "invalid_pid":
                # workaround for case when HASS original_species is set to DISPLAY_PID rather than PID attempt to find
                # the plant using PID as DISPLAY_PID and if found only 1 plant and DISPLAY_PID match they retry
                try:
                    search_res = await entry.runtime_data.api.async_plant_search(
                        search_text=opb_pid
                    )

                    if search_res["count"] == 1:  # noqa: SIM102 - clearer as nested
                        if opb_pid == search_res["results"][0]["display_pid"]:
                            opb_disp_pid = opb_pid
                            opb_pid = search_res["results"][0]["pid"]
                            reg_map[plant_instance_id] = opb_pid

                            res = await entry.runtime_data.api.async_plant_instance_register(
                                sensor_pid_map=reg_map,
                                location_country=location.get("country"),
                                location_lon=location.get("lon"),
                                location_lat=location.get("lat"),
                            )

                            _LOGGER.debug(
                                "The workaround found match between display_pid '%s' and pid: '%s'. The "
                                "Plant-instance has been registered with %s",
                                opb_disp_pid,
                                opb_pid,
                                opb_pid,
                            )
                            caught_exception = None

                except RateLimitError:
                    raise
                except Exception as ex_in:
                    _LOGGER.debug(
                        "The 'display_pid workaround' failed to register Plant-instance: %s due to Exception: %s",
                        reg_map,
                        ex_in,
                    )

        except RateLimitError:
            raise
        except Exception as ex:
            caught_exception = ex

        if caught_exception:
            _LOGGER.error(
                "Cannot upload sensor data for plant '%s' because unable to register Plant-instance due to exception: %s",
                reg_map,
                caught_exception,
            )
            tally.failed_plants[i.id] = i.name
            tally.errors.append(str(caught_exception))
            continue

        if res is None:
            _LOGGER.error(
                "Unable to register Plant-instance %s: API returned no response (check credentials/token)",
                reg_map,
            )
            tally.failed_plants[i.id] = i.name
            tally.errors.append("OpenPlantbook returned no response")
            continue

        _LOGGER.debug("Registration is successful with response: %s", res)
        # Error out if unexpected response has been received
        try:
            # Get OpenPlantbook generated ID for the Plant-instance
            custom_id = res[0]["id"]
        except (IndexError, KeyError, TypeError):
            _LOGGER.exception("Cannot parse API response: %s", res)
            tally.failed_plants[i.id] = i.name
            tally.errors.append("Unexpected response from OpenPlantbook")
            continue

        # Get the latest_data timestamp from OPB response
        plant_latest_data = res[0].get("latest_data")
        _LOGGER.debug("Latest_data timestamp from OPB (in UTC): %s", plant_latest_data)
        try:
            plant_latest = _parse_latest_data(plant_latest_data)
        except ValueError:
            # Only this plant is skipped; the others still upload
            _LOGGER.exception(
                "Cannot upload sensor data for plant '%s': unreadable latest_data %r from OpenPlantbook",
                i.name,
                plant_latest_data,
            )
            tally.failed_plants[i.id] = i.name
            tally.errors.append("Unreadable latest_data from OpenPlantbook")
            continue
        tally.registered_plants.add(i.id)
        latest_data = plant_latest_data
        if plant_latest:
            tally.cloud_latest = newest(tally.cloud_latest, plant_latest)

        query_period_end_timestamp = dt_util.now(dt.UTC)

        if plant_latest:
            query_period_start_timestamp = plant_latest + timedelta(seconds=1)

            # If last upload was more than 7 days ago then only take last 7 days
            if query_period_end_timestamp - query_period_start_timestamp > timedelta(
                days=7
            ):
                query_period_start_timestamp = query_period_end_timestamp - timedelta(
                    days=7
                )
        else:
            # First time upload for the sensor as no latest_data in the response. Taking only last day of data
            query_period_start_timestamp = query_period_end_timestamp - timedelta(
                days=1
            )

        _LOGGER.debug(
            "Querying plant-sensors data from %s to %s",
            dt_util.as_local(query_period_start_timestamp),
            dt_util.as_local(query_period_end_timestamp),
        )

        # Create time_series for each measurement of the same "plant_id"
        measurements = {
            "temperature": TimeSeries(identifier=custom_id, name="temp"),
            "moisture": TimeSeries(identifier=custom_id, name="soil_moist"),
            "conductivity": TimeSeries(identifier=custom_id, name="soil_ec"),
            "illuminance": TimeSeries(identifier=custom_id, name="light_lux"),
            "humidity": TimeSeries(identifier=custom_id, name="env_humid"),
        }

        # Go through sensors entries
        for sensor_entry in plant_sensors_entries:
            # process supported measurements of the sensor
            if (
                sensor_entry.domain == "sensor"
                and sensor_entry.original_device_class in OPB_MEASUREMENTS_TO_UPLOAD
            ):
                # Get sensors states (history) over the period of time
                sensor_entity_states = await get_instance(hass).async_add_executor_job(
                    get_significant_states,
                    hass,
                    query_period_start_timestamp,
                    query_period_end_timestamp,
                    [sensor_entry.entity_id],
                )

                _LOGGER.debug("Parsing states of: %s", sensor_entry)

                measurement_errors = []

                # Convert HASS state to JTS time_series excluding 'unknown' states
                for entity_states in sensor_entity_states.values():
                    for state in entity_states:
                        # check if it is meaningful state
                        if state.state in ("unknown", "unavailable"):
                            continue
                        # check if we are getting the last value of the state which was not updated over query period
                        if dt_util.as_utc(state.last_updated) == dt_util.as_utc(
                            query_period_start_timestamp
                        ):
                            # This is last state without updates - skip it
                            continue

                        # Get supported state value
                        supported_state_value, state_error = get_supported_state_value(
                            state
                        )

                        if state_error:
                            # _LOGGER.debug(
                            #     "State value error detected: state_error - %s, state - %s"
                            #     % (state_error, state)
                            # )
                            if state_error not in measurement_errors:
                                measurement_errors.append(state_error)
                            continue

                        # Add a state to TimeSeries
                        measurements[sensor_entry.original_device_class].insert(
                            TsRecord(
                                dt_util.as_local(state.last_updated),
                                supported_state_value,
                            )
                        )
                        _LOGGER.debug(
                            "Added Time-Series Record: %s %s",
                            dt_util.as_local(state.last_updated),
                            supported_state_value,
                        )

                if measurement_errors:
                    _LOGGER.info(
                        "Plant (Entity) %s has errors in measurements: %s. The invalid values were disregarded. You may "
                        "enable debug logging for more information.",
                        sensor_entry,
                        measurement_errors,
                    )

        # Remove empty measurements
        for m in measurements.values():
            if len(m) != 0:
                jts_doc.addSeries(m)

    if len(jts_doc) > 0:
        _LOGGER.debug("Payload to upload: %s", jts_doc.toJSONString())
        _LOGGER.debug("Calling OPB SDK to upload data")
        tally.sent = True
        res = await entry.runtime_data.api.async_plant_data_upload(
            jts_doc, dry_run=False
        )
        tally.accepted = bool(res)
        _LOGGER.info(
            "Uploading data from %s sensors was %s",
            len(jts_doc),
            "successful" if res else "failure",
        )
        return {"result": res}
    _LOGGER.info("Found no sensors data to upload")

    if latest_data:
        days_since_upload = dt_util.now(dt.UTC) - dt_util.parse_datetime(
            latest_data
        ).astimezone(dt.UTC)
        if (days_since_upload.days > 3) and dt_util.now(dt.UTC).weekday() == 4:
            _LOGGER.warning(
                "The last time plant sensors data was successfully uploaded %s days ago. This may indicate a "
                "problem with Plants sensors or this integration. Please enable OpenPlantbook integration's debug "
                "logging for more information. "
                "You may report this issue via GitHub or support@plantbook.io attaching the debug log if you "
                "believe it is a bug.",
                days_since_upload.days,
            )
    # No latest_data from plants that registered fine means their data has
    # never been uploaded. If no plant registered (an outage, bad credentials,
    # or no plants), OpenPlantbook told us nothing about the upload history.
    elif tally.registered_plants and dt_util.now(dt.UTC).weekday() == 6:
        _LOGGER.warning(
            "Plants sensors data has never been uploaded successfully. This may indicate a problem with the sensors "
            "or this integration. Please enable OpenPlantbook integration's debug logging for more information. "
            "You may report this issue via GitHub or support@plantbook.io attaching the debug log if you "
            "believe it is a bug."
        )

    return None


UPLOAD_STARTUP_TIMER = "remove_upload_startup"
UPLOAD_DAILY_TIMER = "remove_upload_listener"


@callback
def _cancel_upload_schedule(hass: HomeAssistant) -> None:
    """Cancel the after-start and the daily upload timers, if any."""
    domain_data = hass.data.get(DOMAIN, {})
    for key in (UPLOAD_STARTUP_TIMER, UPLOAD_DAILY_TIMER):
        if cancel := domain_data.get(key):
            cancel()
            domain_data[key] = None


async def async_setup_upload_schedule(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Set up the plant-sensors upload schedule."""

    _LOGGER.debug("Setting up plant-sensors upload schedule")

    async def upload_data(now: datetime) -> None:
        # now = dt_util.as_local(now)
        # A timer can still fire after uploads were turned off; never upload then
        if not entry.options.get(FLOW_UPLOAD_DATA):
            _LOGGER.debug("Plant-sensors data upload is disabled; skipping run")
            return
        _LOGGER.info("Plant-sensors data upload initiated")
        try:
            await plant_data_upload(hass, entry)
        except RateLimitError:
            _LOGGER.warning(
                "Rate limit reached during scheduled upload; skipping until next scheduled run"
            )

    # Options can change while timers are running: start from a clean slate so
    # disabling stops every timer and re-enabling never adds a second one.
    _cancel_upload_schedule(hass)

    # Check if upload is enabled via OptionFlow
    upload_sensors = entry.options.get(FLOW_UPLOAD_DATA)

    if upload_sensors:

        @callback
        def start_schedule(_event: Event | None = None) -> None:
            """Start the send schedule after the started event."""
            # Wait UPLOAD_WAIT_AFTER_RESTART min after started to upload 1st batch
            remove_upload_startup = async_call_later(
                hass,
                UPLOAD_WAIT_AFTER_RESTART,
                HassJob(
                    upload_data,
                    name="opb sensors upload schedule after start",
                    cancel_on_shutdown=True,
                ),
            )
            hass.data[DOMAIN][UPLOAD_STARTUP_TIMER] = remove_upload_startup
            entry.async_on_unload(remove_upload_startup)

            # Daily upload at a randomized time (stable per config entry)
            random_seconds = random.Random(entry.entry_id).randrange(
                int(UPLOAD_TIME_INTERVAL.total_seconds())
            )
            hour, remainder = divmod(random_seconds, 3600)
            minute, second = divmod(remainder, 60)
            _LOGGER.info(
                "Plant-sensors daily upload scheduled at %02d:%02d:%02d",
                hour,
                minute,
                second,
            )

            remove_upload_listener = async_track_time_change(
                hass,
                upload_data,
                hour=hour,
                minute=minute,
                second=second,
            )
            hass.data[DOMAIN][UPLOAD_DAILY_TIMER] = remove_upload_listener
            entry.async_on_unload(remove_upload_listener)

        start_schedule(None)
        # hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, start_schedule)

    else:
        _LOGGER.info("Plant-sensors data upload schedule is disabled")

    announce_schedule(hass)


# class Plant_data_uploader:
#
#     def __init__(self, hass: HomeAssistant) -> None:
#         """Initialize the heartbeat."""
#         self._hass = hass
#         self._unsubscribe: CALLBACK_TYPE | None = None
#
#     async def async_setup(self) -> None:
#         """Set up the heartbeat."""
#         if self._unsubscribe is None:
#             await self.async_heartbeat(dt.datetime.now())
#             self._unsubscribe = event.async_track_time_interval(
#                 self._hass, self.async_heartbeat, self.HEARTBEAT_INTERVAL
#             )
#
#     async def async_unload(self) -> None:
#         """Unload the heartbeat."""
#         if self._unsubscribe is not None:
#             self._unsubscribe()
#             self._unsubscribe = None
