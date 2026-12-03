# 🌿 OpenPlantbook Integration for Home Assistant

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=for-the-badge)](https://github.com/hacs/integration)
[![GitHub Release](https://img.shields.io/github/v/release/Olen/home-assistant-openplantbook?style=for-the-badge)](https://github.com/Olen/home-assistant-openplantbook/releases)

Connects Home Assistant to the [OpenPlantbook API](https://open.plantbook.io/) for searching plant species, fetching care data, and uploading sensor readings. Used as the data backend for the [Plant Monitor](https://github.com/Olen/homeassistant-plant) integration.  To set up plant monitoring and tracking of your plant related sensors, you need to install that integration.

> [!NOTE]
> **OpenPlantbook requires Home Assistant 2026.8 or newer.** On older Home Assistant versions, use OpenPlantbook 1.8.2, the last release that supports them.

---

## 📑 Table of Contents

- [🌿 OpenPlantbook Integration for Home Assistant](#-openplantbook-integration-for-home-assistant)
  - [📦 Installation](#-installation)
  - [🔧 Setup](#-setup)
  - [⚙️ Configuration Options](#️-configuration-options)
    - [📤 Upload Plant Sensor Data](#-upload-plant-sensor-data)
    - [🌍 Share Location](#-share-location)
    - [🌐 International Common Names](#-international-common-names)
    - [🖼️ Automatically Download Images](#️-automatically-download-images)
  - [📡 Actions (Service Calls)](#-actions-service-calls)
  - [🖥️ GUI Example](#️-gui-example)
  - [☕ Support](#-support)

---

## 📦 Installation

### Via the Marketplace *(recommended)*

OpenPlantbook is in the default catalog of the Marketplace (HACS before Home Assistant 2026.11).

<!-- ha-marketplace:exclude-start -->
[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Olen&repository=home-assistant-openplantbook&category=integration)

1. Select the button above, or open **Settings** → **Marketplace** (**HACS** before 2026.11) and search for "OpenPlantbook"
2. Click **Install** (**Download** in HACS)
3. Restart Home Assistant
<!-- ha-marketplace:exclude-end -->

> [!NOTE]
> Until November 2026 the catalog listed a fork of this repository, `slaxor505/home-assistant-openplantbook`. If you installed the fork, uninstall it in the Marketplace (or HACS), install this repository, and restart. Both use the domain `openplantbook`, so your OpenPlantbook configuration is kept.

<!-- ha-marketplace:exclude-start -->
### Manual Installation

1. Copy `custom_components/openplantbook/` to your `<config>/custom_components/` directory
2. Restart Home Assistant
<!-- ha-marketplace:exclude-end -->

---

## 🔧 Setup

You need an OpenPlantbook account (free) with API credentials.

1. Register at [open.plantbook.io](https://open.plantbook.io/)
2. Find your `client_id` and `secret` at https://open.plantbook.io/apikey/show/
3. In Home Assistant: **Settings** → **Devices & Services** → **Add Integration** → **OpenPlantbook**
4. Enter your credentials — the integration validates them and shows an error if incorrect
5. Configure upload settings (optional but recommended)

---

## ⚙️ Configuration Options

After setup, click **Configure** on the integration card to access additional options.

![Configuration options](./images/config-options.png)

### 📤 Upload Plant Sensor Data

> [!NOTE]
> All data is shared anonymously.

When enabled, the integration periodically (once a day) uploads sensor data from your plants to OpenPlantbook. This helps build a useful community dataset. More info: https://open.plantbook.io/ui/sensor-data/

- First upload: last 24 hours of data
- If sensors are disconnected, it retries daily for up to 7 days of historical data
- Can also be triggered manually via the `openplantbook.upload` action
- Daily uploads are scheduled at a randomized time-of-day per installation (stable for a given config entry) to even load distribution

#### Upload health

Three diagnostic entities on the **OpenPlantbook** device show how uploads are going:

- **Upload problem** (binary sensor): on while uploads need attention - the latest upload failed or hit the rate limit, no data has reached OpenPlantbook for 3 days, or a plant cannot be registered. Its attributes say why (`reason`: `failed`, `rate_limited`, `overdue` or `plants_failed`) and list the plants that cannot be registered. A plant stays on that list until it registers again. The sensor is unavailable while uploading is off.
- **Upload status**: how the latest run went - `uploaded`, `nothing_new`, `failed`, `rate_limited`, or `disabled` when uploading is off - with the time of the run, the plants that could not be registered, and the error.
- **Last upload**: when data last reached OpenPlantbook, from a successful run or from OpenPlantbook's own record.

There are two triggers for automations: `openplantbook.upload_problem_started` and `openplantbook.upload_problem_cleared`, which fire when **Upload problem** turns on and off.

The triggers fire when the sensor changes from off to on (or back). A problem that begins while Home Assistant is down, or that is already there when you turn uploading back on, shows on the sensor but does not fire them. To be told about it after a restart, check the sensor when Home Assistant starts:

```yaml
triggers:
  - trigger: homeassistant
    event: start
conditions:
  - condition: state
    entity_id: binary_sensor.openplantbook_upload_problem
    state: "on"
actions:
  - action: notify.mobile_app_phone
    data:
      message: "OpenPlantbook uploads need attention"
```

The **OpenPlantbook upload problem** blueprint uses both - pick what should happen, such as a notification: [![Import blueprint](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2FOlen%2Fhome-assistant-openplantbook%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fopenplantbook%2Fupload_problem.yaml)

### 🌍 Share Location

Optionally share your Home Assistant location to complement sensor data. Two levels:

| Option | What is shared |
|--------|---------------|
| **Country only** | Country from HA configuration |
| **Coordinates** | Lat/lon from HA configuration |

Location is configured in HA under **Settings** → **System** → **General**.

![Location settings](./images/hass-location.png)

> [!TIP]
> Enable DEBUG logging for the integration to see exactly what data is being shared.
>
> ![Debug logging](./images/debug-logging.png)

### 🌐 International Common Names

When enabled, the integration sends your Home Assistant language to OpenPlantbook so the API can return common names in that language when available.

[More information about this OpenPlantbook feature](https://github.com/slaxor505/OpenPlantbook-client/wiki/Plant-Common-names).

### 🖼️ Automatically Download Images

Available in the integration's Options (click **Configure** after setup).

- Default path: `/config/www/images/plants`
- Specify any directory the HA user has write access to
- Relative paths are relative to your config directory

**Path behavior:**
- If the path contains `www/` → `image_url` is replaced with a `/local/` reference
- If the path does **not** contain `www/` → the full OpenPlantbook URL is kept

**Which images are downloaded:**
- Only `https://` links are followed, and redirects are not
- The link must end in `.jpg`, `.jpeg`, `.png` or `.webp`, and the server must answer with an image
- Images larger than 10 MB are skipped
- The file gets the name of the image file in the link

When an image is skipped or the download fails, `image_url` keeps the OpenPlantbook link and the reason is written to the Home Assistant log.

> [!NOTE]
> Existing files are never overwritten: if the file is already there, it is used as it is. The target directory must exist before configuring.

---

## 📡 Actions (Service Calls)

The integration has four actions: `openplantbook.search`, `openplantbook.get`, `openplantbook.clean_cache` and `openplantbook.upload`. They are available as soon as Home Assistant has started, so you can use them in automations and scripts, and test them under **Developer Tools** → **Actions**. They only work once the integration is set up and running; see [Errors](#errors) below.

`search`, `get` and `upload` can also return their result directly to a script with `response_variable`.

### `openplantbook.search`

Search for plants matching a string:

```yaml
action: openplantbook.search
data:
  alias: Capsicum
```

| Field | Required | Description |
|-------|----------|-------------|
| `alias` | Yes | The text to search for |

Read results from `openplantbook.search_result`:

```jinja2
Number of plants found: {{ states('openplantbook.search_result') }}
{%- for pid in states.openplantbook.search_result.attributes %}
  {%- set name = state_attr('openplantbook.search_result', pid) %}
  * {{ pid }} -> {{ name }}
{%- endfor %}
```

**Example output:**

```
Number of plants found: 40
  * capsicum annuum -> Capsicum annuum
  * capsicum baccatum -> Capsicum baccatum
  * capsicum chinense -> Capsicum chinense
  (...)
```

Or use the response in a script. It is the same list of `pid` → display name:

```yaml
- action: openplantbook.search
  data:
    alias: Capsicum
  response_variable: found
- action: persistent_notification.create
  data:
    message: "Found {{ found | count }} plants"
```

### `openplantbook.get`

Get detailed data for a single species:

```yaml
action: openplantbook.get
data:
  species: capsicum annuum
```

| Field | Required | Default | Description |
|-------|----------|---------|-------------|
| `species` | Yes | | The species, written exactly as the `pid` from `openplantbook.search` |
| `include` | No | | Extra data categories, comma-separated (see below) |
| `cache` | No | `true` | Set to `false` to skip the cache and fetch fresh data from OpenPlantbook |

> [!NOTE]
> The species string must match exactly the `pid` returned by `openplantbook.search`.

The result is stored as an entity named after the species, such as `openplantbook.capsicum_annuum`, and is also returned as the action's response. Results are cached for 24 hours: asking for the same species again within that time does not call OpenPlantbook. Use `cache: false` when you know the data has changed, or [`openplantbook.clean_cache`](#openplantbookclean_cache) to clear older entries.

#### Extra data categories

Request additional categories with the optional `include` parameter (comma-separated). Currently the API supports `care`, which adds `watering`, `sunlight`, `soil`, `pruning`, and `fertilization`:

```yaml
action: openplantbook.get
data:
  species: monstera deliciosa
  include: care
```

The extra fields are merged into the same entity and returned in the service response. Cached entries remember which categories they already contain, so requesting `care` for a plant that was previously fetched without it triggers a fresh API call.

After an `include: care` call, the care fields are available as attributes on the entity:

```jinja2
* Watering: {{ state_attr('openplantbook.monstera_deliciosa', 'watering') }}
* Sunlight: {{ state_attr('openplantbook.monstera_deliciosa', 'sunlight') }}
* Soil: {{ state_attr('openplantbook.monstera_deliciosa', 'soil') }}
* Pruning: {{ state_attr('openplantbook.monstera_deliciosa', 'pruning') }}
* Fertilization: {{ state_attr('openplantbook.monstera_deliciosa', 'fertilization') }}
```

Read results from `openplantbook.capsicum_annuum`:

```jinja2
Details for plant {{ states('openplantbook.capsicum_annuum') }}
* Max moisture: {{ state_attr('openplantbook.capsicum_annuum', 'max_soil_moist') }}
* Min moisture: {{ state_attr('openplantbook.capsicum_annuum', 'min_soil_moist') }}
* Max temperature: {{ state_attr('openplantbook.capsicum_annuum', 'max_temp') }}
* Image: {{ state_attr('openplantbook.capsicum_annuum', 'image_url') }}
```

### `openplantbook.clean_cache`

Remove cached species data, and the matching `openplantbook.…` entities, older than a number of hours:

```yaml
action: openplantbook.clean_cache
data:
  hours: 6
```

| Field | Required | Default | Description |
|-------|----------|---------|-------------|
| `hours` | No | `24` | Minimum age of the entries to remove, in whole hours. `0` removes everything |

`hours` must be a number. Text such as `"six"` is rejected with an error.

### `openplantbook.upload`

Manually trigger uploading of plant sensor data:

```yaml
action: openplantbook.upload
```

If there was nothing new to upload, the response's `result` is `null`. When the rate limit is hit, or something else goes wrong during the upload, the action fails with an error. Either way, the [upload health](#upload-health) entities show how the run went, and the HA log has the details.

### Errors

When an action cannot do its job, it fails with a message you see in the UI, in **Developer Tools**, or in the automation's trace:

| Message | What to do |
|---------|------------|
| OpenPlantbook is not set up, or its setup failed. | Add the integration, or check why it did not start under **Settings** → **Devices & Services** |
| The OpenPlantbook API rate limit was exceeded. Please try again later. | Wait and try again. OpenPlantbook limits how many requests each account can make |
| OpenPlantbook did not accept the credentials. Please reauthenticate the integration. | Home Assistant asks you to enter the client ID and secret again. Check them at [open.plantbook.io](https://open.plantbook.io/apikey/show/) |

A missing field, such as a `get` without `species`, or an `hours` that is not a number, is rejected before anything is sent to OpenPlantbook.

---

## 🖥️ GUI Example

An example of using the actions to build a plant search UI in Home Assistant:

![OpenPlantbook GUI](images/openplantbook.gif)

> [!NOTE]
> This UI is **not** part of the integration — it's an example of what you can build with the actions.

For a full walkthrough with helpers, automations, and Lovelace cards, see **[examples/GUI.md](examples/GUI.md)**.

---

## ☕ Support

<a href="https://www.buymeacoffee.com/olatho" target="_blank">
<img src="https://user-images.githubusercontent.com/203184/184674974-db7b9e53-8c5a-40a0-bf71-c01311b36b0a.png" style="height: 50px !important;">
</a>
