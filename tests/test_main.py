"""Tests for the FastAPI review application."""

import asyncio
import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from recall.gitsync import GitSync, SyncResult
from recall.main import AppState, Settings, _run_sync, create_app, load_settings
from recall.parser import load_repo
from recall.store import ReviewStore


def app_for(tmp_path: Path, source: str = "Question::Answer\n"):
    (tmp_path / "Deck.md").write_text(source, encoding="utf-8")
    return create_app(Settings(tmp_path))


def presentation_token(html: str) -> str:
    match = re.search(r'name="presentation" value="([^"]+)"', html)
    assert match is not None
    return match.group(1)


def test_deck_list_counts_and_healthz(tmp_path: Path) -> None:
    with TestClient(app_for(tmp_path)) as client:
        assert client.get("/healthz").status_code == 200
        response = client.get("/")

    assert response.status_code == 200
    assert "Deck" in response.text
    assert ">0</strong> due" in response.text
    assert ">1</strong> new" in response.text


def test_deck_list_shows_available_and_total_new_cards(tmp_path: Path) -> None:
    def deck_source(size: int) -> str:
        return "".join(f"Question {size}-{index}::Answer\n" for index in range(size))

    app = app_for(tmp_path, deck_source(33))
    folder = tmp_path / "Folder"
    folder.mkdir()
    (folder / "Small.md").write_text(deck_source(5), encoding="utf-8")
    (folder / "Large.md").write_text(deck_source(12), encoding="utf-8")
    with TestClient(app) as client:
        response = client.get("/")

    assert ">10</strong> (33) new" in response.text
    assert ">5</strong> new" in response.text
    assert ">15</strong> (17) new" in response.text


def test_links_stay_on_browser_origin_behind_reverse_proxy(tmp_path: Path) -> None:
    # The proxy serves HTTPS to the browser but forwards to the app over HTTP.
    with TestClient(app_for(tmp_path), base_url="http://recall:8000") as client:
        decks = client.get("/")
        review = client.get("/review")
        assert client.get("/static/app.css").status_code == 200

    assert 'href="/static/app.css"' in decks.text
    assert 'href="/manifest.webmanifest"' in decks.text
    assert 'src="/static/htmx.min.js"' in decks.text
    assert 'hx-post="/review/rate"' in review.text
    assert "http://recall:8000" not in decks.text + review.text


def test_browse_renders_fixture_cards_including_hidden_cards(tmp_path: Path) -> None:
    cards_dir = Path(__file__).parents[1] / "examples" / "cards"
    with TestClient(create_app(Settings(cards_dir, git_sync=False, db_path=tmp_path / "reviews.db"))) as client:
        response = client.get("/browse/Foundations")

    assert response.status_code == 200
    assert response.text.count('<article class="browse-card') == 9
    assert "This card is hidden from the review queue." in response.text
    assert "card-status-hidden" in response.text
    assert '<span class="math inline">x^2</span>' in response.text
    assert 'src="/media/images/recall.svg"' in response.text
    assert "Foundations.md" in response.text


def test_browse_links_are_available_for_decks_and_folders(tmp_path: Path) -> None:
    (tmp_path / "Folder").mkdir()
    (tmp_path / "Folder" / "Deck.md").write_text("Question::Answer\n", encoding="utf-8")

    with TestClient(create_app(Settings(tmp_path, git_sync=False))) as client:
        response = client.get("/")
        folder = client.get("/browse/Folder")

    assert 'href="/browse/Folder"' in response.text
    assert folder.status_code == 200
    assert "Question" in folder.text


def test_manifest_is_served_as_installable_web_manifest(tmp_path: Path) -> None:
    with TestClient(create_app(Settings(tmp_path, git_sync=False))) as client:
        response = client.get("/manifest.webmanifest")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/manifest+json")
    manifest = json.loads(response.text)
    assert manifest["display"] == "standalone"
    assert {icon["sizes"] for icon in manifest["icons"]} >= {"192x192", "512x512"}


def test_timed_out_sync_refreshes_when_worker_finishes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "Deck.md").write_text("Question::Answer\n", encoding="utf-8")
    settings = Settings(tmp_path, git_sync_timeout=0.01)
    log = ReviewStore(tmp_path / "reviews.db")
    syncer = GitSync(tmp_path)
    state = AppState(settings=settings, log=log, git_sync=syncer)

    def slow_sync() -> SyncResult:
        time.sleep(0.05)
        return SyncResult(head_changed=True)

    monkeypatch.setattr(syncer, "sync", slow_sync)

    async def exercise() -> None:
        result = await _run_sync(state, force=True)
        assert result is not None and result.error is not None
        await asyncio.sleep(0.1)

    asyncio.run(exercise())

    assert state.sync_error is None
    assert state.scheduler is not None


def test_database_path_defaults_inside_cards_dir_and_can_be_overridden(tmp_path: Path) -> None:
    assert Settings(tmp_path).db_path == tmp_path / ".recall" / "reviews.db"
    settings = load_settings({"RECALL_CARDS_DIR": str(tmp_path), "RECALL_DB": str(tmp_path / "data" / "r.db")})
    assert settings.db_path == tmp_path / "data" / "r.db"


def test_suspending_requires_note_and_current_presentation(tmp_path: Path) -> None:
    app = app_for(tmp_path, "First question::First answer\nSecond question::Second answer\n")
    with TestClient(app) as client:
        response = client.get("/review/Deck")
        presented = re.search(r'data-card-id="([^"]+)"', response.text)
        assert presented is not None
        payload = {"card": presented[1], "scope": "Deck", "presentation": presentation_token(response.text)}
        assert client.post("/review/suspend", data=payload).status_code == 400
        assert client.post("/review/suspend", data={**payload, "note": "  "}).status_code == 400
        assert (
            client.post("/review/suspend", data={**payload, "note": "Fix it", "presentation": "stale"}).status_code
            == 400
        )
        response = client.post("/review/suspend", data={**payload, "note": "Fix it"})
        assert response.status_code == 200
        assert 'data-reviewed="0"' in response.text
        assert 'data-remaining="1"' in response.text
        assert f'data-card-id="{presented[1]}"' not in response.text
        assert client.post("/review/suspend", data={**payload, "note": "Fix it again"}).status_code == 400
        assert 'class="card-status card-status-suspended">suspended' in client.get("/browse").text

    log = ReviewStore(tmp_path / ".recall" / "reviews.db")
    assert log.read() == []
    assert [(item.card_id, item.note) for item in log.list_suspended()] == [(presented[1], "Fix it")]


@pytest.mark.parametrize("action", ["bury", "suspend"])
def test_undo_exclusion_from_session_summary_before_undoing_rating(tmp_path: Path, action: str) -> None:
    app = app_for(tmp_path)
    card = load_repo(tmp_path).cards[0]
    with TestClient(app) as client:
        response = client.get("/review/Deck")
        assert f'hx-post="/review/{action}"' in response.text
        response = client.post(
            "/review/rate",
            data={
                "card": card.id,
                "scope": "Deck",
                "rating": "1",
                "ms": "42",
                "presentation": presentation_token(response.text),
            },
        )
        payload = {"card": card.id, "scope": "Deck", "presentation": presentation_token(response.text)}
        if action == "suspend":
            payload["note"] = "Fix it"
        assert client.post(f"/review/{action}", data={**payload, "presentation": "stale"}).status_code == 400

        response = client.post(f"/review/{action}", data=payload)
        assert response.status_code == 200
        assert "Session complete" in response.text
        assert 'data-reviewed="1"' in response.text
        assert "data-undo" in response.text
        assert ">0</strong> due" in client.get("/").text
        assert len(app.state.recall.log.read()) == 1

        response = client.post("/review/undo", data={"scope": "Deck"})
        assert f'data-card-id="{card.id}"' in response.text
        assert 'data-reviewed="1"' in response.text
        assert 'data-remaining="1"' in response.text
        assert len(app.state.recall.log.read()) == 1
        assert app.state.recall.log.list_suspended() == []

        response = client.post("/review/undo", data={"scope": "Deck"})
        assert 'data-reviewed="0"' in response.text
        assert app.state.recall.log.read() == []


def test_deck_list_loads_suspended_ids_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = app_for(tmp_path)
    folder = tmp_path / "Folder"
    folder.mkdir()
    (folder / "Other.md").write_text("Other::Other answer\n", encoding="utf-8")
    log = app.state.recall.log
    read_ids = log.suspended_ids
    calls = 0

    def suspended_ids() -> set[str]:
        nonlocal calls
        calls += 1
        return read_ids()

    monkeypatch.setattr(log, "suspended_ids", suspended_ids)
    with TestClient(app) as client:
        assert client.get("/").status_code == 200
    assert calls == 1


def test_active_suspension_banner_listing_and_unsuspend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = app_for(tmp_path)
    card = load_repo(tmp_path).cards[0]
    assert card.id is not None
    log = ReviewStore(tmp_path / ".recall" / "reviews.db")
    log.suspend("orphaned", "Old note", datetime.now(UTC))
    monkeypatch.setattr(GitSync, "github_blob_base", lambda _: "https://github.com/owner/cards/blob/main/")

    with TestClient(app) as client:
        assert "suspended card" not in client.get("/").text
        response = client.get("/review/Deck")
        response = client.post(
            "/review/suspend",
            data={
                "card": card.id,
                "scope": "Deck",
                "presentation": presentation_token(response.text),
                "note": "Fix <wording>",
            },
        )
        assert "Session complete" in response.text
        assert "data-undo" in response.text
        assert 'href="/suspended">1 suspended card' in client.get("/").text
        response = client.get("/suspended")
        assert "Fix &lt;wording&gt;" in response.text
        assert "Old note" not in response.text
        assert "Question" in response.text and "Answer" in response.text
        assert card.id in response.text and "Deck.md:1" in response.text
        assert 'href="https://github.com/owner/cards/blob/main/Deck.md#L1"' in response.text
        response = client.post("/suspended/unsuspend", data={"card": card.id}, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/suspended"
        assert "suspended card" not in client.get("/").text
        response = client.get("/review/Deck")
        assert f'data-card-id="{card.id}"' in response.text
        assert app.state.recall.log.pending == 0


def test_review_remaining_count_tracks_scope_rate_undo_and_done(tmp_path: Path) -> None:
    app = app_for(tmp_path, "First::One\nSecond::Two\n")
    (tmp_path / "Other.md").write_text("Other::Three\n", encoding="utf-8")
    with TestClient(app) as client:
        response = client.get("/review/Deck")
        assert "0 reviewed · 2 left" in response.text
        presented = re.search(r'data-card-id="([^"]+)"', response.text)
        assert presented is not None
        response = client.post(
            "/review/rate",
            data={
                "card": presented[1],
                "scope": "Deck",
                "rating": "4",
                "ms": "42",
                "presentation": presentation_token(response.text),
            },
        )
        assert 'data-remaining="1"' in response.text
        response = client.post("/review/undo", data={"scope": "Deck"})
        assert 'data-remaining="2"' in response.text
        response = client.post("/review/done", data={"scope": "Deck"})
        assert "Session complete" in response.text
        assert "data-remaining" not in response.text


def test_review_cycle_stores_review(tmp_path: Path) -> None:
    app = app_for(tmp_path)
    card = load_repo(tmp_path).cards[0]

    with TestClient(app) as client:
        response = client.get("/review/Deck")
        assert response.status_code == 200
        assert "Question" in response.text
        assert "· New</p>" in response.text
        response = client.post(
            "/review/rate",
            data={
                "card": card.id,
                "scope": "Deck",
                "rating": "3",
                "ms": "42",
                "presentation": presentation_token(response.text),
            },
        )
        assert response.status_code == 200
        assert 'data-reviewed="1"' in response.text
        [review] = ReviewStore(tmp_path / ".recall" / "reviews.db").read()
        assert f'title="{review.t.astimezone().isoformat()}">Last reviewed ' in response.text
        response = client.post("/review/done", data={"scope": "Deck"})
        assert "Session complete" in response.text
        assert "data-undo>Undo</button>" in response.text

    reviews = ReviewStore(tmp_path / ".recall" / "reviews.db").read()
    assert [(review.card, review.rating, review.ms) for review in reviews] == [(card.id, 3, 42)]


def test_stale_rating_is_rejected_and_new_session_resets_count(tmp_path: Path) -> None:
    app = app_for(tmp_path)
    card = load_repo(tmp_path).cards[0]

    with TestClient(app) as client:
        response = client.get("/review/Deck")
        payload = {
            "card": card.id,
            "scope": "Deck",
            "rating": "3",
            "ms": "42",
            "presentation": presentation_token(response.text),
        }
        assert client.post("/review/rate", data=payload).status_code == 200
        assert client.post("/review/rate", data=payload).status_code == 400
        response = client.get("/review/Deck")

    assert "0 reviewed" in response.text


def test_review_page_shows_intervals_on_all_rating_buttons(tmp_path: Path) -> None:
    with TestClient(app_for(tmp_path)) as client:
        response = client.get("/review/Deck")

    buttons = re.findall(r'<span>(\w+)</span>\s+<small class="rating-interval">([^<]+)</small>', response.text)
    assert [label for label, _ in buttons] == ["Again", "Hard", "Good", "Easy"]
    assert dict(buttons)["Again"] == "1m"
    assert dict(buttons)["Good"] == "10m"


def test_undo_removes_last_review_and_shows_card_again(tmp_path: Path) -> None:
    app = app_for(tmp_path)
    card = load_repo(tmp_path).cards[0]

    with TestClient(app) as client:
        response = client.get("/review/Deck")
        client.post(
            "/review/rate",
            data={
                "card": card.id,
                "scope": "Deck",
                "rating": "3",
                "ms": "42",
                "presentation": presentation_token(response.text),
            },
        )
        response = client.post("/review/undo", data={"scope": "Deck"})

    assert response.status_code == 200
    assert "Question" in response.text
    assert ReviewStore(tmp_path / ".recall" / "reviews.db").read() == []


def test_deck_links_encode_url_delimiters(tmp_path: Path) -> None:
    (tmp_path / "C#.md").write_text("Question one::Answer one\n", encoding="utf-8")
    (tmp_path / "Folder?Name.md").write_text("Question two::Answer two\n", encoding="utf-8")

    with TestClient(create_app(Settings(tmp_path))) as client:
        response = client.get("/")
        assert 'href="/review/C%23"' in response.text
        assert 'href="/review/Folder%3FName"' in response.text
        assert client.get("/review/C%23").status_code == 200
        assert client.get("/review/Folder%3FName").status_code == 200


def test_invalid_card_and_rating_are_rejected(tmp_path: Path) -> None:
    with TestClient(app_for(tmp_path)) as client:
        assert (
            client.post(
                "/review/rate",
                data={"card": "missing", "scope": "Deck", "rating": "3", "ms": "0"},
            ).status_code
            == 400
        )
        card = load_repo(tmp_path).cards[0]
        assert (
            client.post(
                "/review/rate",
                data={"card": card.id, "scope": "Deck", "rating": "5", "ms": "0"},
            ).status_code
            == 400
        )


def test_media_validation(tmp_path: Path) -> None:
    (tmp_path / "images").mkdir()
    (tmp_path / "images" / "present.png").write_bytes(b"png")
    (tmp_path / "notes.txt").write_text("not media", encoding="utf-8")
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "secret.png").write_bytes(b"secret")
    outside = tmp_path.parent / "recall-media-outside.png"
    outside.write_bytes(b"outside")
    payload = tmp_path / "payload.html"
    payload.write_text("<script>alert(1)</script>", encoding="utf-8")
    (tmp_path / "escape.png").symlink_to(outside)
    (tmp_path / "active.png").symlink_to(payload)
    (tmp_path / "active.svg").write_text("<svg><script>alert(1)</script></svg>", encoding="utf-8")

    try:
        with TestClient(app_for(tmp_path)) as client:
            assert client.get("/media/images/present.png").status_code == 200
            assert client.get("/media/notes.txt").status_code == 404
            assert client.get("/media/.hidden/secret.png").status_code == 404
            assert client.get("/media/escape.png").status_code == 404
            assert client.get("/media/active.png").status_code == 404
            svg = client.get("/media/active.svg")
            assert svg.status_code == 200
            assert svg.headers["content-security-policy"] == "sandbox"
            assert svg.headers["x-content-type-options"] == "nosniff"
    finally:
        outside.unlink()
