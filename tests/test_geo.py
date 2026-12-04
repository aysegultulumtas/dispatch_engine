import pytest

from dispatch_engine.domain import GeoPoint, distance_km, travel_minutes


def test_distance_matches_a_known_pair() -> None:
    # Istanbul (Sultanahmet) to Ankara (Kızılay): about 350 km as the crow flies.
    istanbul, ankara = GeoPoint(41.0054, 28.9768), GeoPoint(39.9208, 32.8541)
    assert distance_km(istanbul, ankara) == pytest.approx(350, abs=5)


def test_travel_time_is_zero_without_a_location() -> None:
    assert travel_minutes(None, GeoPoint(41, 29)) == 0
    assert travel_minutes(GeoPoint(41, 29), GeoPoint(41, 29)) == 0


def test_travel_time_across_the_bosphorus() -> None:
    kadikoy, besiktas = GeoPoint(40.9905, 29.0290), GeoPoint(41.0430, 29.0070)
    assert 10 <= travel_minutes(kadikoy, besiktas) <= 25
