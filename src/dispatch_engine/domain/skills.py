"""One skill, one spelling. Work is matched to technicians by exact text, so "Kombi"
and "KOMBİ" must never both be stored: whoever writes a skill goes through here."""

import unicodedata
from collections.abc import Iterable


def match_key(text: str) -> str:
    """For comparing only: case, Turkish letters, spaces and punctuation don't count."""
    folded = unicodedata.normalize("NFKD", text.casefold()).replace("ı", "i")
    return "".join(c for c in folded if c.isalnum())


class Spellings:
    """How each skill is already written; where two spellings exist, the first given."""

    def __init__(self, in_use: Iterable[str] = ()) -> None:
        self._written: dict[str, str] = {}
        for skill in in_use:
            self.spell(skill)

    def spell(self, skill: str) -> str:
        """`skill` as it is already written. A new one keeps the way it was typed, for
        the rest of this file or request too."""
        tidy = " ".join(skill.split())
        return self._written.setdefault(match_key(tidy) or tidy, tidy)
