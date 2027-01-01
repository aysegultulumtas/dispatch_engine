"""Service types to start from, by trade. Only data: nothing in the product knows what
a boiler or a lift is, and a firm changes or removes whatever does not suit it.

Durations are a first guess to plan with. Prices are left empty: they are the firm's."""

from dataclasses import dataclass

from .domain import ServiceType


@dataclass(frozen=True)
class StarterSet:
    name: str
    entries: tuple[tuple[str, str, int], ...]  # name, skill, minutes

    @property
    def services(self) -> list[ServiceType]:
        return [ServiceType(name, skill, minutes) for name, skill, minutes in self.entries]


STARTER_SETS = {
    "kombi-klima": StarterSet(
        "Kombi ve klima",
        (
            ("Kombi arızası", "kombi", 60),
            ("Kombi bakımı", "kombi", 45),
            ("Kombi montajı", "montaj", 180),
            ("Petek temizliği", "petek", 120),
            ("Klima arızası", "klima", 60),
            ("Klima bakımı", "klima", 45),
            ("Klima gaz dolumu", "klima", 60),
            ("Klima montajı", "montaj", 150),
        ),
    ),
    "su-aritma": StarterSet(
        "Su arıtma",
        (
            ("Filtre değişimi", "su arıtma", 30),
            ("Membran değişimi", "su arıtma", 45),
            ("Su arıtma arızası", "su arıtma", 45),
            ("Su arıtma montajı", "su arıtma", 60),
        ),
    ),
    "asansor": StarterSet(
        "Asansör",
        (
            ("Asansör aylık bakımı", "asansör", 60),
            ("Asansör arızası", "asansör", 90),
            ("Asansör parça değişimi", "asansör", 180),
            ("Periyodik kontrole eşlik", "asansör", 120),
        ),
    ),
}
