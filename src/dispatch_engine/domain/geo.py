"""Straight-line distance and an urban drive-time estimate.

No map API: for a pilot in one city, haversine distance stretched by a road factor
and divided by a typical urban speed is close enough to make sensible dispatch
decisions, costs nothing and never goes down. Road-network routing is on the
roadmap, not here.
"""

import math
from dataclasses import dataclass

EARTH_RADIUS_KM = 6371.0
ROAD_FACTOR = 1.3  # streets are longer than the crow flies
URBAN_SPEED_KMH = 25.0  # door-to-door average in city traffic


@dataclass(frozen=True)
class GeoPoint:
    lat: float
    lng: float

    def __post_init__(self) -> None:
        if not (-90 <= self.lat <= 90 and -180 <= self.lng <= 180):
            raise ValueError(f"invalid coordinates ({self.lat}, {self.lng})")


def distance_km(a: GeoPoint, b: GeoPoint) -> float:
    lat1, lng1, lat2, lng2 = map(math.radians, (a.lat, a.lng, b.lat, b.lng))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    )
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(h))


def travel_minutes(a: GeoPoint | None, b: GeoPoint | None) -> int:
    """Estimated drive time; 0 when either end has no known location."""
    if a is None or b is None:
        return 0
    return math.ceil(distance_km(a, b) * ROAD_FACTOR / URBAN_SPEED_KMH * 60)
