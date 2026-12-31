"""Keyset pagination: on (created_at, id), or on what else a list is ordered by.

The body stays a plain JSON array (the UI depends on that shape); the position of
the next page travels in the X-Next-Cursor response header and is absent on the
last page. A cursor is the last row's sort values and id joined by "|",
urlsafe-base64 so it is opaque to clients and safe in a query string.
"""

import base64
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, HTTPException, Query, Response

from dispatch_engine.infra.repository import Keyset

from .schemas import EARLIEST, LATEST

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
NEXT_CURSOR_HEADER = "X-Next-Cursor"


def _moment(text: str) -> datetime:
    stamp = datetime.fromisoformat(text)
    if stamp.tzinfo is None or not EARLIEST <= stamp < LATEST:
        raise ValueError("not a position this API issued")
    return stamp


def _name(text: str) -> str:
    if "\x00" in text:
        raise ValueError("not a position this API issued")
    return text


def encode_cursor(position: Sequence[date | str | UUID]) -> str:
    parts = [part.isoformat() if isinstance(part, date) else str(part) for part in position]
    return base64.urlsafe_b64encode("|".join(parts).encode()).decode()


def decode_cursor(cursor: str, parsers: Sequence[Callable[[str], Any]]) -> tuple[Any, ...]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode()).decode()
        # From the right: only the first part can be a name, with a "|" of its own.
        parts = raw.rsplit("|", len(parsers) - 1)
        return tuple(parse(part) for parse, part in zip(parsers, parts, strict=True))
    except ValueError as exc:  # bad base64, a missing part, a bad date or uuid
        raise HTTPException(status_code=422, detail="invalid cursor") from exc


@dataclass(frozen=True)
class Page[Position: tuple[Any, ...]]:
    limit: int
    after: Position | None

    @property
    def fetch_limit(self) -> int:
        return self.limit + 1  # one extra row tells us whether another page exists

    def apply[T](
        self,
        items: Sequence[T],
        response: Response,
        position: Callable[[T], Position],
    ) -> list[T]:
        """Trim a fetch_limit-sized result to the page and announce the next cursor.
        `position` is what the list is ordered by, the same values `after` holds."""
        if len(items) > self.limit:
            items = items[: self.limit]
            response.headers[NEXT_CURSOR_HEADER] = encode_cursor(position(items[-1]))
        return list(items)


def _paged(*parsers: Callable[[str], Any]) -> Any:
    def params(
        limit: Annotated[int, Query(ge=1, description=f"page size, capped at {MAX_LIMIT}")] = (
            DEFAULT_LIMIT
        ),
        cursor: Annotated[
            str | None, Query(description="X-Next-Cursor of the previous page")
        ] = None,
    ) -> Page[Any]:
        after = decode_cursor(cursor, parsers) if cursor else None
        return Page(limit=min(limit, MAX_LIMIT), after=after)

    return Depends(params)


PageParams = Annotated[Page[Keyset], _paged(_moment, UUID)]
ByName = Annotated[Page[tuple[str, UUID]], _paged(_name, UUID)]
ByDay = Annotated[Page[tuple[date, UUID]], _paged(date.fromisoformat, UUID)]
ByDayAndMoment = Annotated[
    Page[tuple[date, datetime, UUID]], _paged(date.fromisoformat, _moment, UUID)
]
