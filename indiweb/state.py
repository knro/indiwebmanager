"""Application state types for INDI Web Manager."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from fastapi import FastAPI
from fastapi.templating import Jinja2Templates

from .database import Database
from .device import Device
from .driver import DriverCollection, DriverCollectionManager
from .flatpak import Flatpak
from .indi_server import IndiServer


@dataclass
class AppState:
    """Typed application state stored on the FastAPI app."""

    db: Database
    collection: DriverCollection
    indi_server: IndiServer
    indi_device: Device
    args: Any  # argparse.Namespace from parse_args()
    templates: Jinja2Templates
    hostname: str
    saved_profile: str | None
    active_profile: str
    # Driver collections of every driver source; drivers.system is collection
    drivers: DriverCollectionManager
    flatpak: Optional[Flatpak] = None


class IndiWebApp(FastAPI):
    """FastAPI application with typed AppState."""

    state: AppState  # type: ignore[assignment]
