"""Tests for FSRS replay and review queue selection."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from random import Random
from zoneinfo import ZoneInfo

import pytest

from recall.parser import load_repo
from recall.scheduler import DeckCounts, Scheduler, SchedulerConfig, _day_bounds, load_config
from recall.store import Review, ReviewStore

NOW = datetime(2026, 6, 10, 12, tzinfo=UTC)


def parsed_repo(tmp_path: Path, source: str):
    (tmp_path / "Deck.md").write_text(source, encoding="utf-8")
    return load_repo(tmp_path)


def test_replay_is_deterministic(tmp_path: Path) -> None:
    result = parsed_repo(tmp_path, "one::1\n")
    card_id = result.cards[0].id
    reviews = [
        Review(card_id, NOW - timedelta(days=10), 3, 1000),
        Review(card_id, NOW - timedelta(days=1), 2, 900),
    ]

    first = Scheduler(result, reviews).card_state(card_id)
    second = Scheduler(result, reviews).card_state(card_id)

    assert first is not None and second is not None
    assert first.to_dict() == second.to_dict()


def test_unknown_reviews_are_ignored(tmp_path: Path) -> None:
    result = parsed_repo(tmp_path, "one::1\n")
    unknown = Review("deleted-card", NOW, 3, 100)

    scheduler = Scheduler(result, [unknown])

    assert scheduler.card_state("deleted-card") is None
    assert scheduler.next_card("all", NOW) is not None


def test_new_card_limit_is_per_leaf_deck(tmp_path: Path) -> None:
    folder = tmp_path / "Folder"
    folder.mkdir()
    (folder / "A.md").write_text("one::1\ntwo::2\n", encoding="utf-8")
    (folder / "B.md").write_text("three::3\n", encoding="utf-8")
    (tmp_path / "C.md").write_text("four::4\n", encoding="utf-8")
    result = load_repo(tmp_path)
    log = ReviewStore(tmp_path / "reviews.db")
    scheduler = Scheduler(
        result,
        log=log,
        config=SchedulerConfig(new_per_day=1),
    )

    assert SchedulerConfig().new_per_day == 10
    assert scheduler.counts("Folder", NOW) == DeckCounts(0, 2, 3)
    assert scheduler.counts("all", NOW) == DeckCounts(0, 3, 4)

    first = scheduler.next_card("Folder/A", NOW)
    assert first is not None and first.id is not None
    scheduler.record(first.id, 4, 100, NOW)

    assert scheduler.counts("Folder/A", NOW) == DeckCounts(0, 0, 1)
    assert scheduler.counts("Folder/B", NOW) == DeckCounts(0, 1, 1)
    assert scheduler.counts("Folder", NOW) == DeckCounts(0, 1, 2)
    assert scheduler.counts("all", NOW) == DeckCounts(0, 2, 3)
    next_card = scheduler.next_card("Folder", NOW)
    assert next_card is not None and next_card.deck == "Folder/B"


def test_day_boundary_uses_four_am(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    result = parsed_repo(tmp_path, "one::1\ntwo::2\n")
    first, second = result.cards
    reviews = [Review(first.id, datetime(2026, 6, 10, 3, 59, tzinfo=UTC), 3, 1)]
    scheduler = Scheduler(result, reviews, config=SchedulerConfig(new_per_day=1))

    assert scheduler.counts("all", datetime(2026, 6, 10, 3, 59, tzinfo=UTC)).new == 0
    assert scheduler.counts("all", datetime(2026, 6, 10, 4, tzinfo=UTC)).new == 1
    assert second.id != first.id


def test_day_boundary_uses_timezone_rules_for_dst(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TZ", "Europe/Amsterdam")
    now = datetime(2026, 3, 29, 3, 30, tzinfo=ZoneInfo("Europe/Amsterdam"))

    start, end = _day_bounds(now, 4)

    assert start == datetime(2026, 3, 28, 3, tzinfo=UTC)
    assert end == datetime(2026, 3, 29, 2, tzinfo=UTC)


def test_reversible_sibling_is_buried_but_learning_card_returns(tmp_path: Path) -> None:
    result = parsed_repo(tmp_path, "front:::back\n")
    log = ReviewStore(tmp_path / "reviews.db")
    scheduler = Scheduler(
        result,
        log=log,
        config=SchedulerConfig(learning_steps=(timedelta(minutes=1),)),
    )
    first = scheduler.next_card("all", NOW)
    assert first is not None and first.id is not None
    sibling = next(card for card in result.cards if card.id != first.id)

    scheduler.record(first.id, 1, 100, NOW)

    assert scheduler.next_card("all", NOW + timedelta(minutes=2)) == first
    assert scheduler.next_card("all", NOW + timedelta(minutes=2)) != sibling


def test_queue_priority_keeps_learning_steps_in_due_order(tmp_path: Path) -> None:
    result = parsed_repo(tmp_path, "".join(f"card {index}::answer\n" for index in range(6)))
    due_later, due_first, review, new, future_later, future_first = result.cards
    reviews = [
        Review(due_later.id, NOW - timedelta(minutes=10), 1, 0),
        Review(due_first.id, NOW - timedelta(minutes=11), 1, 0),
        Review(review.id, NOW - timedelta(days=100), 4, 0),
        Review(future_later.id, NOW - timedelta(minutes=1), 1, 0),
        Review(future_first.id, NOW - timedelta(minutes=2), 1, 0),
    ]
    scheduler = Scheduler(result, reviews, config=SchedulerConfig(learning_steps=(timedelta(minutes=10),)))

    remaining = list(result.cards)
    for expected in [due_first, due_later, review, new, future_first, future_later]:
        assert scheduler.next_card("all", NOW) == expected
        remaining.remove(expected)
        scheduler.reload(replace(result, cards=remaining), reviews)


def test_due_reviews_are_shuffled_and_new_draws_use_full_pool(tmp_path: Path) -> None:
    result = parsed_repo(tmp_path, "".join(f"card {index}::answer\n" for index in range(5)))
    for reviews in ([], [Review(card.id, NOW - timedelta(days=100), 4, 0) for card in result.cards]):
        scheduler = Scheduler(result, reviews, config=SchedulerConfig(new_per_day=1))
        scheduler._queue_rng = Random(42)
        queue_seed = scheduler._queue_rng.getstate()
        scheduler.counts("all", NOW)
        assert scheduler._queue_rng.getstate() == queue_seed
        drawn = set()
        for _ in range(30):
            card = scheduler.next_card("all", NOW)
            assert card is not None
            drawn.add(card.id)
        assert drawn == {card.id for card in result.cards}


def test_suspension_excludes_due_and_new_cards_until_unsuspended(tmp_path: Path) -> None:
    result = parsed_repo(tmp_path, "reviewed::answer\nunseen::answer\n")
    reviewed, unseen = result.cards
    assert reviewed.id is not None and unseen.id is not None
    log = ReviewStore(tmp_path / "reviews.db")
    scheduler = Scheduler(result, log=log)
    scheduler.record(reviewed.id, 4, 0, NOW - timedelta(days=100))
    log.suspend(reviewed.id, "Fix question", NOW)
    log.suspend(unseen.id, "Fix answer", NOW)

    assert scheduler.counts("all", NOW) == DeckCounts(0, 0, 0)
    assert scheduler.next_card("all", NOW) is None

    log.unsuspend(reviewed.id)
    log.unsuspend(unseen.id)
    assert scheduler.counts("all", NOW) == DeckCounts(1, 1, 1)
    assert scheduler.next_card("all", NOW) == reviewed


def test_bury_survives_restart_until_next_local_review_day(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "Europe/Amsterdam")
    result = parsed_repo(tmp_path, "question::answer\n")
    card = result.cards[0]
    assert card.id is not None
    db_path = tmp_path / "reviews.db"
    log = ReviewStore(db_path)
    config = SchedulerConfig(day_start_hour=5)
    scheduler = Scheduler(result, log=log, config=config)
    scheduler.bury(card.id, NOW)
    assert log.read() == []
    assert scheduler.next_card("Deck", NOW) is None

    restarted = Scheduler(result, log=ReviewStore(db_path), config=config)
    next_day = datetime(2026, 6, 11, 3, tzinfo=UTC)  # 05:00 in Amsterdam
    assert restarted.counts("all", next_day - timedelta(seconds=1)).new == 0
    assert restarted.next_card("all", next_day - timedelta(seconds=1)) is None
    assert restarted.next_card("all", next_day) == card


def test_record_matches_state_after_reloading_log(tmp_path: Path) -> None:
    result = parsed_repo(tmp_path, "one::1\n")
    log = ReviewStore(tmp_path / "reviews.db")
    scheduler = Scheduler(result, log=log)
    card = scheduler.next_card("all", NOW)
    assert card is not None and card.id is not None

    scheduler.record(card.id, 4, 100, NOW.replace(microsecond=123456))
    restarted = Scheduler(result, log.read())

    live_state = scheduler.card_state(card.id)
    restarted_state = restarted.card_state(card.id)
    assert live_state is not None and restarted_state is not None
    assert live_state.to_dict() == restarted_state.to_dict()


def test_last_reviewed_at_uses_latest_timestamp_and_tracks_undo(tmp_path: Path) -> None:
    result = parsed_repo(tmp_path, "one::1\n")
    card_id = result.cards[0].id
    assert card_id is not None
    log = ReviewStore(tmp_path / "reviews.db")
    scheduler = Scheduler(result, log=log)
    assert scheduler.last_reviewed_at(card_id) is None

    scheduler.record(card_id, 3, 100, NOW)
    scheduler.record(card_id, 1, 100, NOW - timedelta(minutes=10))
    assert scheduler.last_reviewed_at(card_id) == NOW
    scheduler.undo()
    assert scheduler.last_reviewed_at(card_id) == NOW
    scheduler.undo()
    assert scheduler.last_reviewed_at(card_id) is None


def test_undo_replays_the_card(tmp_path: Path) -> None:
    result = parsed_repo(tmp_path, "one::1\n")
    log = ReviewStore(tmp_path / "reviews.db")
    scheduler = Scheduler(result, log=log)
    card = scheduler.next_card("all", NOW)
    assert card is not None and card.id is not None

    scheduler.record(card.id, 3, 100, NOW)
    removed = scheduler.undo()

    assert removed == Review(card.id, NOW, 3, 100)
    assert scheduler.card_state(card.id) is None
    assert scheduler.next_card("all", NOW) == card


def test_preview_intervals_are_stable_and_do_not_change_state(tmp_path: Path) -> None:
    result = parsed_repo(tmp_path, "one::1\n")
    card_id = result.cards[0].id
    assert card_id is not None
    log = ReviewStore(tmp_path / "reviews.db")
    scheduler = Scheduler(result, log=log)

    new_previews = scheduler.preview_intervals(card_id, NOW)
    assert list(new_previews) == [1, 2, 3, 4]
    assert new_previews[1] == timedelta(minutes=1)
    assert new_previews[3] == timedelta(minutes=10)
    assert all(new_previews[rating] < new_previews[rating + 1] for rating in range(1, 4))
    assert scheduler.card_state(card_id) is None
    assert log.read() == []

    scheduler.record(card_id, 4, 100, NOW - timedelta(days=30))
    state = scheduler.card_state(card_id)
    assert state is not None
    before_state = state.to_dict()
    before_reviews = log.read()
    previews = scheduler.preview_intervals(card_id, NOW)
    assert all(previews[rating] < previews[rating + 1] for rating in range(1, 4))
    assert scheduler.preview_intervals(card_id, NOW) == previews
    assert state.to_dict() == before_state
    assert scheduler.card_state(card_id) is state
    assert log.read() == before_reviews


def test_config_defaults_and_invalid_values_warn(tmp_path: Path) -> None:
    (tmp_path / ".recall").mkdir()
    (tmp_path / ".recall" / "config.toml").write_text(
        """
        desired_retention = 2
        new_per_day = -1
        day_start_hour = 25
        unknown = true
        """,
        encoding="utf-8",
    )

    with pytest.warns(UserWarning) as caught:
        config = load_config(tmp_path)

    assert config == SchedulerConfig()
    assert len(caught) == 4


def test_config_rejects_durations_that_overflow(tmp_path: Path) -> None:
    (tmp_path / ".recall").mkdir()
    (tmp_path / ".recall" / "config.toml").write_text(
        'learning_steps = ["999999999999d"]\n',
        encoding="utf-8",
    )

    with pytest.warns(UserWarning, match="duration is too large"):
        config = load_config(tmp_path)

    assert config.learning_steps == SchedulerConfig().learning_steps


def test_config_parses_durations_and_parameters(tmp_path: Path) -> None:
    (tmp_path / ".recall").mkdir()
    (tmp_path / ".recall" / "config.toml").write_text(
        """
        desired_retention = 0.85
        learning_steps = ["1m", "2h"]
        relearning_steps = []
        new_per_day = 7
        day_start_hour = 3
        learn_ahead_minutes = 5
        """,
        encoding="utf-8",
    )

    config = load_config(tmp_path)

    assert config.desired_retention == 0.85
    assert config.learning_steps == (timedelta(minutes=1), timedelta(hours=2))
    assert config.relearning_steps == ()
    assert config.new_per_day == 7
    assert config.day_start_hour == 3
    assert config.learn_ahead_minutes == 5


def test_learn_ahead_card_is_counted_in_due(tmp_path: Path) -> None:
    result = parsed_repo(tmp_path, "one::1\n")
    log = ReviewStore(tmp_path / "reviews.db")
    scheduler = Scheduler(
        result,
        log=log,
        config=SchedulerConfig(learning_steps=(timedelta(minutes=10),), learn_ahead_minutes=20),
    )
    card = scheduler.next_card("all", NOW)
    assert card is not None and card.id is not None

    scheduler.record(card.id, 1, 100, NOW)

    assert scheduler.counts("all", NOW) == DeckCounts(1, 0, 0)
    assert scheduler.next_card("all", NOW) == card


def test_learning_card_beyond_learn_ahead_is_excluded_from_due_and_next_card(tmp_path: Path) -> None:
    result = parsed_repo(tmp_path, "one::1\n")
    log = ReviewStore(tmp_path / "reviews.db")
    scheduler = Scheduler(
        result,
        log=log,
        config=SchedulerConfig(learning_steps=(timedelta(minutes=30),), learn_ahead_minutes=20),
    )
    card = scheduler.next_card("all", NOW)
    assert card is not None and card.id is not None

    scheduler.record(card.id, 1, 100, NOW)

    assert scheduler.counts("all", NOW) == DeckCounts(0, 0, 0)
    assert scheduler.next_card("all", NOW) is None


def test_counts_zero_matches_next_card_none_invariant(tmp_path: Path) -> None:
    result = parsed_repo(tmp_path, "one::1\ntwo::2\n")
    log = ReviewStore(tmp_path / "reviews.db")
    scheduler = Scheduler(
        result,
        log=log,
        config=SchedulerConfig(learning_steps=(timedelta(minutes=10),), learn_ahead_minutes=20),
    )
    first = scheduler.next_card("all", NOW)
    assert first is not None and first.id is not None
    # Put first card in future_learning; second card is still new and should be served before future_learning.
    scheduler.record(first.id, 1, 100, NOW)
    second = scheduler.next_card("all", NOW)
    assert second is not None and second.id is not None and second.id != first.id
    assert scheduler.counts("all", NOW) == DeckCounts(1, 1, 1)

    # Graduate second card with Easy; only future_learning card remains.
    scheduler.record(second.id, 4, 100, NOW)
    assert scheduler.counts("all", NOW) == DeckCounts(1, 0, 0)
    assert scheduler.next_card("all", NOW) == first

    # Graduate first card with Easy; queue is now empty.
    scheduler.record(first.id, 4, 100, NOW)
    assert scheduler.counts("all", NOW) == DeckCounts(0, 0, 0)
    assert scheduler.next_card("all", NOW) is None
