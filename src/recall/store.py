"""Durable review history in SQLite."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY,
    card TEXT NOT NULL CHECK (card <> ''),
    t TEXT NOT NULL,
    rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 4),
    ms INTEGER NOT NULL CHECK (ms >= 0)
);
CREATE TABLE IF NOT EXISTS suspended_cards (
    card_id TEXT PRIMARY KEY NOT NULL CHECK (card_id <> ''),
    note TEXT NOT NULL CHECK (note <> ''),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS buried_cards (
    card_id TEXT PRIMARY KEY NOT NULL CHECK (card_id <> ''),
    until_time TEXT NOT NULL
);
"""


@dataclass(frozen=True, slots=True)
class Review:
    """One recorded review."""

    card: str
    t: datetime
    rating: int
    ms: int


@dataclass(frozen=True, slots=True)
class Burial:
    card: str
    until: datetime


@dataclass(frozen=True, slots=True)
class SuspendedCard:
    card_id: str
    note: str
    created_at: datetime


def _validate_card(card: object) -> str:
    if not isinstance(card, str) or not card:
        raise ValueError("card ID must be a non-empty string")
    return card


def _validate_rating(rating: object) -> int:
    if type(rating) is not int or not 1 <= rating <= 4:
        raise ValueError("rating must be an integer from 1 to 4")
    return rating


def _validate_ms(ms: object) -> int:
    if type(ms) is not int or not 0 <= ms < 2**63:
        raise ValueError("ms must be a non-negative integer")
    return ms


def _parse_timestamp(value: object) -> datetime:
    if isinstance(value, datetime):
        timestamp = value
    elif isinstance(value, str):
        iso_value = f"{value[:-1]}+00:00" if value.endswith("Z") else value
        try:
            timestamp = datetime.fromisoformat(iso_value)
        except ValueError as exc:
            raise ValueError("t must be an ISO 8601 timestamp") from exc
    else:
        raise ValueError("t must be an ISO 8601 timestamp")

    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("t must be timezone-aware")
    return timestamp


def _format_timestamp(timestamp: datetime) -> str:
    return timestamp.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _review(card: object, t: object, rating: object, ms: object) -> Review:
    return Review(
        card=_validate_card(card),
        t=_parse_timestamp(t).astimezone(UTC).replace(microsecond=0),
        rating=_validate_rating(rating),
        ms=_validate_ms(ms),
    )


class ReviewStore:
    """Read, append, and undo reviews in a SQLite database."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._undoable: list[tuple[int, Review] | Burial | SuspendedCard] = []
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Open a connection and commit (or roll back) one transaction."""
        with self._lock, closing(sqlite3.connect(self.path)) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = FULL")
            with connection:
                yield connection

    @property
    def pending(self) -> int:
        """Return the number of actions this process can still undo."""
        with self._lock:
            return len(self._undoable)

    def append(self, card_id: str, t: datetime, rating: int, ms: int) -> Review:
        """Validate and durably store one review."""
        review = _review(card_id, t, rating, ms)
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT INTO reviews (card, t, rating, ms) VALUES (?, ?, ?, ?)",
                (review.card, _format_timestamp(review.t), review.rating, review.ms),
            )
            assert cursor.lastrowid is not None
            self._undoable.append((cursor.lastrowid, review))
        return review

    def read(self) -> list[Review]:
        """Return every stored review in insertion order."""
        with self._connect() as connection:
            rows = connection.execute("SELECT card, t, rating, ms FROM reviews ORDER BY id").fetchall()
        return [Review(card, _parse_timestamp(t), rating, ms) for card, t, rating, ms in rows]

    def suspend(self, card_id: str, note: str, at: datetime) -> None:
        card_id = _validate_card(card_id)
        if not isinstance(note, str) or not note.strip():
            raise ValueError("a suspension note is required")
        suspension = SuspendedCard(card_id, note.strip(), _parse_timestamp(at).astimezone(UTC).replace(microsecond=0))
        with self._lock:
            with self._connect() as connection:
                connection.execute(
                    "INSERT INTO suspended_cards (card_id, note, created_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(card_id) DO UPDATE SET note = excluded.note, created_at = excluded.created_at",
                    (suspension.card_id, suspension.note, _format_timestamp(suspension.created_at)),
                )
            self._forget_suspension(card_id)
            self._undoable.append(suspension)

    def _forget_suspension(self, card_id: str) -> None:
        self._undoable = [
            action for action in self._undoable if not (isinstance(action, SuspendedCard) and action.card_id == card_id)
        ]

    def unsuspend(self, card_id: str) -> None:
        with self._lock:
            with self._connect() as connection:
                connection.execute("DELETE FROM suspended_cards WHERE card_id = ?", (_validate_card(card_id),))
            self._forget_suspension(card_id)

    def list_suspended(self) -> list[SuspendedCard]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT card_id, note, created_at FROM suspended_cards ORDER BY created_at DESC, card_id"
            ).fetchall()
        return [SuspendedCard(card_id, note, _parse_timestamp(at)) for card_id, note, at in rows]

    def suspended_ids(self) -> set[str]:
        with self._connect() as connection:
            return {card_id for (card_id,) in connection.execute("SELECT card_id FROM suspended_cards")}

    def bury(self, card_id: str, until: datetime) -> None:
        burial = Burial(_validate_card(card_id), _parse_timestamp(until))
        with self._lock:
            with self._connect() as connection:
                connection.execute(
                    "INSERT INTO buried_cards (card_id, until_time) VALUES (?, ?) "
                    "ON CONFLICT(card_id) DO UPDATE SET until_time = excluded.until_time",
                    (burial.card, _format_timestamp(burial.until)),
                )
            self._undoable.append(burial)

    def buried_ids(self, now: datetime) -> set[str]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT card_id FROM buried_cards WHERE until_time > ?", (_format_timestamp(_parse_timestamp(now)),)
            )
            return {card_id for (card_id,) in rows}

    def undo_last(self) -> Review | Burial | SuspendedCard | None:
        """Undo the last rating, burial, or suspension recorded by this process, if any."""
        with self._lock:
            if not self._undoable:
                return None
            action = self._undoable[-1]
            with self._connect() as connection:
                if isinstance(action, Burial):
                    connection.execute(
                        "DELETE FROM buried_cards WHERE card_id = ? AND until_time = ?",
                        (action.card, _format_timestamp(action.until)),
                    )
                    removed = action
                elif isinstance(action, SuspendedCard):
                    connection.execute(
                        "DELETE FROM suspended_cards WHERE card_id = ? AND note = ? AND created_at = ?",
                        (action.card_id, action.note, _format_timestamp(action.created_at)),
                    )
                    removed = action
                else:
                    row_id, removed = action
                    connection.execute("DELETE FROM reviews WHERE id = ?", (row_id,))
            self._undoable.pop()
            return removed
