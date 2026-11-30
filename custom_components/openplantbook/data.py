"""Runtime data of a loaded OpenPlantbook config entry."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from openplantbook_sdk import OpenPlantBookApi

from .entity import OpenPlantbookSearchResult


@dataclass
class OpenPlantbookData:
    """The API client and the search result entity of the loaded entry."""

    api: OpenPlantBookApi
    search_entity: OpenPlantbookSearchResult


type OpenPlantbookConfigEntry = ConfigEntry[OpenPlantbookData]
