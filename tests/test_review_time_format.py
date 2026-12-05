"""Tests for the relative last-reviewed labels."""

from datetime import datetime, timedelta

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
def test_relative_review_time(elapsed: timedelta, label: str) -> None:
    local_noon = datetime(2026, 6, 10, 12)
    assert _relative_review_time((local_noon - elapsed).astimezone(), local_noon.astimezone()) == label
