"""
Which earthquakes a product contains, and how earthquakes of a sequence relate: the archive's rules,
in one place for the catalog builders. Pure functions; nothing here reads the network.

An earthquake is in a product when its origin lies between the product's last pre-event and first
post-event acquisition and its epicentre lies within one Wells & Coppersmith (1994) surface-rupture
length + 30 km of the product's footprint (large ruptures and offshore epicentres often lie outside
the frames that image them). The events a product was made for are in whenever the window brackets
them.

The mainshock of a group of earthquakes is the largest (ties: the later one, as the precise-orbit
runner's owner). Every other earthquake relates to it: "doublet partner" within 0.3 magnitude units,
else "foreshock" or "aftershock" by origin time.

Earthquakes are dicts with "mag", "time_ms", "lat" and "lon".
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

WC = (-3.22, 0.69)  # log10(surface rupture length, km) = a + b M (all slip types)
MARGIN_KM = 30.0
DOUBLET_DM = 0.3


def reach_km(mag: float) -> float:
    return 10 ** (WC[0] + WC[1] * mag) + MARGIN_KM


def dist_to_bbox_km(lat: float, lon: float, bbox: tuple[float, float, float, float]) -> float:
    """Great-circle distance from a point to the nearest point of a lon/lat box (0 inside)."""
    lon0, lat0, lon1, lat1 = bbox
    clat, clon = min(max(lat, lat0), lat1), min(max(lon, lon0), lon1)
    p1, p2 = math.radians(lat), math.radians(clat)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(clon - lon) / 2) ** 2)
    return 6371.0 * 2 * math.asin(math.sqrt(a))


def scene_ms(scene: str, end: bool = False) -> float:
    """Start (or end) time of a Sentinel-1 SLC from its name, in ms since the epoch (UTC)."""
    stamp = scene[33:48] if end else scene[17:32]
    return datetime.strptime(stamp, "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc).timestamp() * 1000


def window_ms(reference: Iterable[str], secondary: Iterable[str]) -> tuple[float, float]:
    """(end of the last pre-event SLC, start of the first post-event SLC) of a pair."""
    return max(scene_ms(s, end=True) for s in secondary), min(scene_ms(s) for s in reference)


def contains(quake: dict[str, Any], window: tuple[float, float],
             bbox: tuple[float, float, float, float]) -> bool:
    t0, t1 = window
    return (t0 <= quake["time_ms"] <= t1
            and dist_to_bbox_km(quake["lat"], quake["lon"], bbox) <= reach_km(quake["mag"]))


def contained(quakes: dict[str, dict[str, Any]], window: tuple[float, float],
              bbox: tuple[float, float, float, float], made_for: Iterable[str] = ()) -> list[str]:
    """Ids of the earthquakes in a product, in time order. made_for: the events it was made for (in
    when the window brackets them)."""
    t0, t1 = window
    ids = {q for q, v in quakes.items() if contains(v, window, bbox)}
    ids |= {q for q in made_for if q in quakes and t0 <= quakes[q]["time_ms"] <= t1}
    return sorted(ids, key=lambda q: (quakes[q]["time_ms"], q))


def mainshock(ids: Iterable[str], quakes: dict[str, dict[str, Any]]) -> str:
    """The largest earthquake (ties: the later one)."""
    return max(ids, key=lambda q: (quakes[q]["mag"] or 0, quakes[q]["time_ms"]))


def relation(quake: dict[str, Any], main: dict[str, Any]) -> str:
    """How an earthquake relates to the mainshock of its sequence (not the mainshock itself)."""
    if abs(quake["mag"] - main["mag"]) <= DOUBLET_DM:
        return "doublet partner"
    return "foreshock" if quake["time_ms"] < main["time_ms"] else "aftershock"
