"""Tests for the relative last-reviewed labels."""

from datetime import UTC, datetime, timedelta

import pytest

from recall.main import _relative_review_time


@pytest.mark.parametrize(
    ("elapsed", "label"),
    [
        (timedelta(seconds=30), "just now"),
        (timedelta(minutes=5), "5m ago"),
        (timedelta(hours=2), "2h ago"),
        (timedelta(days=1), "yesterday"),
        (timedelta(days=5), "5 days ago"),
        (timedelta(weeks=3), "3 weeks ago"),
        (timedelta(days=60), "2 months ago"),
        (timedelta(days=365), "1 year ago"),
    ],
)
def test_relative_review_time(elapsed: timedelta, label: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    local_noon = datetime(2026, 6, 10, 12, tzinfo=UTC)
    assert _relative_review_time(local_noon - elapsed, local_noon) == label


def test_relative_review_time_across_local_midnight(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    now = datetime(2026, 6, 10, 15, 5, tzinfo=UTC)
    assert _relative_review_time(now - timedelta(minutes=10), now) == "10m ago"
    assert _relative_review_time(now - timedelta(hours=2), now) == "yesterday"

    monkeypatch.setenv("TZ", "UTC")
    assert _relative_review_time(now - timedelta(hours=2), now) == "2h ago"
