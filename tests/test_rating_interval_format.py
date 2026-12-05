"""Tests for the rating button interval labels."""

from datetime import timedelta

import pytest

from recall.main import _format_interval


@pytest.mark.parametrize(
    ("interval", "label"),
    [
        (timedelta(seconds=59), "<1m"),
        (timedelta(minutes=1), "1m"),
        (timedelta(minutes=59), "59m"),
        (timedelta(hours=1), "1h"),
        (timedelta(hours=23), "23h"),
        (timedelta(days=1), "1d"),
        (timedelta(days=29), "29d"),
        (timedelta(days=30), "1mo"),
        (timedelta(days=75), "2.5mo"),
        (timedelta(days=365), "1y"),
        (timedelta(days=438), "1.2y"),
    ],
)
def test_format_rating_interval(interval: timedelta, label: str) -> None:
    assert _format_interval(interval) == label
