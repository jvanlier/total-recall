"""FastAPI web application for reviewing cards."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import secrets
import time
import warnings as pywarnings
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from recall.cards import Card, ParseResult
from recall.gitsync import GitSync, SyncResult
from recall.parser import load_repo, markdown_files
from recall.render import RenderedCard, render_card
from recall.scheduler import Scheduler, _local_timezone, load_config
from recall.store import Review, ReviewStore, SuspendedCard

_LOGGER = logging.getLogger(__name__)
_STATIC_DIR = Path(__file__).parent / "static"
_TEMPLATES_DIR = Path(__file__).parent / "templates"
_IMAGE_EXTENSIONS = {
    ".avif",
    ".bmp",
    ".gif",
    ".ico",
    ".jpeg",
    ".jpg",
    ".png",
    ".svg",
    ".tif",
    ".tiff",
    ".webp",
}


@dataclass(frozen=True, slots=True)
class Settings:
    """Runtime settings for the web app."""

    cards_dir: Path
    host: str = "0.0.0.0"
    port: int = 8000
    git_sync: bool = True
    git_sync_timeout: float = 15.0
    db_path: Path | None = None

    def __post_init__(self) -> None:
        cards_dir = Path(self.cards_dir).expanduser()
        if not cards_dir.is_dir():
            raise ValueError(f"RECALL_CARDS_DIR must be an existing directory: {cards_dir}")
        db_path = cards_dir / ".recall" / "reviews.db" if self.db_path is None else Path(self.db_path).expanduser()
        object.__setattr__(self, "db_path", db_path)
        if not isinstance(self.host, str) or not self.host:
            raise ValueError("HOST must be a non-empty string")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("PORT must be an integer between 1 and 65535")
        if type(self.git_sync) is not bool:
            raise ValueError("RECALL_GIT_SYNC must be 0 or 1")
        if self.git_sync_timeout <= 0:
            raise ValueError("git sync timeout must be positive")
        object.__setattr__(self, "cards_dir", cards_dir)


AppSettings = Settings


def _git_sync_enabled(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in {"0", "false", "no", "off"}:
        return False
    if isinstance(value, str) and value.strip().lower() in {"1", "true", "yes", "on"}:
        return True
    raise ValueError("RECALL_GIT_SYNC must be 0 or 1")


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Read and validate settings from the environment."""
    values = os.environ if environ is None else environ
    cards_dir = values.get("RECALL_CARDS_DIR")
    if not cards_dir:
        raise ValueError("RECALL_CARDS_DIR is required and must point to a directory")

    raw_port = values.get("PORT", "8000")
    try:
        port = int(raw_port)
    except (TypeError, ValueError) as error:
        raise ValueError("PORT must be an integer between 1 and 65535") from error
    return Settings(
        cards_dir=Path(cards_dir),
        host=values.get("HOST", "0.0.0.0"),
        port=port,
        git_sync=_git_sync_enabled(values.get("RECALL_GIT_SYNC", "1")),
        db_path=Path(values["RECALL_DB"]) if values.get("RECALL_DB") else None,
    )


@dataclass(frozen=True, slots=True)
class AppWarning:
    """A warning displayed on the deck list."""

    text: str


@dataclass(slots=True)
class ReviewSession:
    """The small amount of per-browser state needed by the review loop."""

    scope: str
    reviewed: int = 0
    current_card: str | None = None
    presentation_token: str | None = None
    completed: bool = False


@dataclass(slots=True)
class DeckNode:
    """A folder or deck in the deck-list tree."""

    name: str
    path: str
    kind: str
    due: int
    new: int
    new_total: int
    children: list[DeckNode] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class BrowseCard:
    """A rendered card and the status shown on the browse page."""

    card: Card
    rendered: RenderedCard
    status: str
    due_date: str | None = None


@dataclass(slots=True)
class AppState:
    """Mutable application state shared by the routes."""

    settings: Settings
    log: ReviewStore
    git_sync: GitSync | None = None
    parse_result: ParseResult | None = None
    scheduler: Scheduler | None = None
    markdown_fingerprint: tuple[tuple[str, int, int], ...] | None = None
    parse_warnings: list[AppWarning] = field(default_factory=list)
    warnings: list[AppWarning] = field(default_factory=list)
    sync_warnings: list[str] = field(default_factory=list)
    sync_error: str | None = None
    last_sync_attempt: float = 0.0
    sync_gate: asyncio.Lock = field(default_factory=asyncio.Lock)
    sync_task: asyncio.Task[SyncResult] | None = None
    sessions: dict[str, ReviewSession] = field(default_factory=dict)


def _markdown_fingerprint(root: Path) -> tuple[tuple[str, int, int], ...]:
    result: list[tuple[str, int, int]] = []
    for path in markdown_files(root):
        stat = path.stat()
        result.append((path.relative_to(root).as_posix(), stat.st_mtime_ns, stat.st_size))
    return tuple(result)


def _warning_texts(parse_result: ParseResult, captured: list[object]) -> list[AppWarning]:
    result = [AppWarning(f"{warning.file}:{warning.line}: {warning.message}") for warning in parse_result.warnings]
    result.extend(AppWarning(f"review log: {warning}") for warning in captured)
    return result


def _sync_warning_texts(state: AppState) -> list[AppWarning]:
    result = [AppWarning(f"git sync: {warning}") for warning in state.sync_warnings]
    if state.sync_error is not None:
        result.append(AppWarning(f"git sync: {state.sync_error}"))
    return result


def refresh_decks(state: AppState, *, force: bool = False) -> bool:
    """Reload decks and review state when a markdown file has changed."""
    fingerprint = _markdown_fingerprint(state.settings.cards_dir)
    if not force and state.scheduler is not None:
        if fingerprint == state.markdown_fingerprint:
            return False

    with pywarnings.catch_warnings(record=True) as captured:
        pywarnings.simplefilter("always")
        parse_result = load_repo(state.settings.cards_dir)
        reviews = state.log.read()
        config = load_config(state.settings.cards_dir)
        scheduler = Scheduler(parse_result, reviews, log=state.log, config=config)

    state.parse_result = parse_result
    state.scheduler = scheduler
    state.markdown_fingerprint = fingerprint
    state.parse_warnings = _warning_texts(parse_result, list(captured))
    state.warnings = [*state.parse_warnings, *_sync_warning_texts(state)]
    return True


def _normalise_scope(scope: str | None) -> str:
    if scope is None:
        return "all"
    value = scope.strip().strip("/")
    if not value or value in {".", "all", "*"}:
        return "all"
    if any(part in {".", ".."} for part in PurePosixPath(value).parts):
        return ""
    return value


def _known_scopes(parse_result: ParseResult) -> set[str]:
    scopes = {"all"}
    for deck in parse_result.decks:
        parts = deck.split("/")
        scopes.update("/".join(parts[:index]) for index in range(1, len(parts) + 1))
    return scopes


def _validated_scope(state: AppState, scope: str | None) -> str:
    value = _normalise_scope(scope)
    if not value or state.parse_result is None or value not in _known_scopes(state.parse_result):
        raise HTTPException(status_code=400, detail="unknown review scope")
    return value


def _in_scope(card: Card, scope: str) -> bool:
    return scope == "all" or card.deck == scope or card.deck.startswith(f"{scope}/")


def _card_by_id(state: AppState, card_id: str) -> Card | None:
    if state.parse_result is None:
        return None
    return next((card for card in state.parse_result.cards if card.id == card_id), None)


def _session_from_cookie(
    request: Request, state: AppState, scope: str, *, replace: bool
) -> tuple[str, ReviewSession, bool]:
    token = request.cookies.get("recall_session")
    session = state.sessions.get(token) if token else None
    if session is None or replace:
        token = secrets.token_urlsafe(24)
        session = ReviewSession(scope=scope)
        state.sessions[token] = session
        return token, session, True
    if session.scope != scope:
        raise HTTPException(status_code=400, detail="review scope does not match session")
    assert token is not None
    return token, session, False


def _present(session: ReviewSession, card: Card | None) -> None:
    """Record exactly which card presentation the browser is allowed to rate."""
    session.current_card = card.id if card is not None else None
    session.presentation_token = secrets.token_urlsafe(16) if card is not None else None
    session.completed = card is None


def _set_session_cookie(response, token: str, new: bool) -> None:
    if new:
        response.set_cookie(
            "recall_session",
            token,
            httponly=True,
            max_age=60 * 60 * 24 * 30,
            samesite="lax",
        )


def _tree_nodes(
    scheduler: Scheduler, parse_result: ParseResult, now: datetime, excluded_ids: set[str]
) -> list[DeckNode]:
    roots: list[DeckNode] = []
    by_path: dict[str, DeckNode] = {}
    for deck in parse_result.decks:
        parts = deck.split("/")
        parent_children = roots
        for index, name in enumerate(parts):
            path = "/".join(parts[: index + 1])
            node = by_path.get(path)
            if node is None:
                kind = "deck" if index == len(parts) - 1 else "folder"
                counts = scheduler.counts(path, now, excluded_ids=excluded_ids)
                node = DeckNode(name, path, kind, counts.due, counts.new, counts.new_total)
                by_path[path] = node
                parent_children.append(node)
                parent_children.sort(key=lambda item: (item.kind != "folder", item.name.casefold()))
            parent_children = node.children
    return roots


def _relative_review_time(reviewed_at: datetime, now: datetime) -> str:
    minutes = int((now.timestamp() - reviewed_at.timestamp()) // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes}m ago"

    local_now = now.astimezone(_local_timezone(now))
    local_reviewed = reviewed_at.astimezone(_local_timezone(reviewed_at))
    days = (local_now.date() - local_reviewed.date()).days
    if days <= 0:
        return f"{minutes // 60}h ago"
    if days == 1:
        return "yesterday"
    for unit, length in (("year", 365), ("month", 30), ("week", 7)):
        count = days // length
        if count:
            return f"{count} {unit}{'s' if count != 1 else ''} ago"
    return f"{days} days ago"


def _review_history_context(state: AppState, card: Card | None) -> dict[str, str | None]:
    if card is None:
        return {}
    assert state.scheduler is not None and card.id is not None
    last_reviewed = state.scheduler.last_reviewed_at(card.id)
    return {
        "last_reviewed": _relative_review_time(last_reviewed, datetime.now(UTC)) if last_reviewed else None,
        "last_reviewed_exact": last_reviewed.astimezone(_local_timezone(last_reviewed)).isoformat()
        if last_reviewed
        else None,
    }


def _rendered_card(state: AppState, card: Card) -> RenderedCard:
    return render_card(card, state.settings.cards_dir)


def _browse_cards(state: AppState, scope: str) -> list[BrowseCard]:
    assert state.parse_result is not None and state.scheduler is not None
    result: list[BrowseCard] = []
    suspended_ids = state.log.suspended_ids()
    for card in state.parse_result.cards:
        if not _in_scope(card, scope):
            continue
        if card.id in suspended_ids:
            status = "suspended"
            due_date = None
        elif card.hidden:
            status = "hidden"
            due_date = None
        else:
            card_state = state.scheduler.card_state(card.id) if card.id is not None else None
            status = "new" if card_state is None else "due"
            due_date = None if card_state is None else card_state.due.astimezone().date().isoformat()
        result.append(BrowseCard(card, _rendered_card(state, card), status, due_date))
    return result


def _browse_warnings(state: AppState, scope: str) -> list[AppWarning]:
    if state.parse_result is None:
        return _sync_warning_texts(state)
    result = [
        AppWarning(f"{warning.file}:{warning.line}: {warning.message}")
        for warning in state.parse_result.warnings
        if scope == "all"
        or warning.file.with_suffix("").as_posix() == scope
        or warning.file.with_suffix("").as_posix().startswith(f"{scope}/")
    ]
    result.extend(_sync_warning_texts(state))
    return result


def _apply_sync_result(state: AppState, result: SyncResult) -> None:
    state.sync_warnings = list(result.warnings)
    state.sync_error = result.error
    state.warnings = [*state.parse_warnings, *_sync_warning_texts(state)]


def _complete_sync_task(state: AppState, task: asyncio.Task[SyncResult]) -> SyncResult:
    try:
        result = task.result()
    except Exception as error:
        _LOGGER.warning("git sync failed: %s", error)
        result = SyncResult(error=str(error))
    state.sync_task = None
    _apply_sync_result(state, result)
    if result.head_changed:
        refresh_decks(state, force=True)
    return result


async def _finish_sync_task(state: AppState, task: asyncio.Task[SyncResult]) -> None:
    async with state.sync_gate:
        if state.sync_task is task:
            _complete_sync_task(state, task)


async def _wait_for_running_sync(state: AppState) -> None:
    task = state.sync_task
    if task is None:
        return
    if not task.done():
        await asyncio.shield(task)
    if state.sync_task is task:
        _complete_sync_task(state, task)


async def _run_sync(state: AppState, *, force: bool = False) -> SyncResult | None:
    """Run git away from the event loop, subject to the deck-load interval."""
    async with state.sync_gate:
        syncer = state.git_sync
        if syncer is None:
            return None

        existing = state.sync_task
        if existing is not None:
            if not force and not existing.done():
                return None
            try:
                await asyncio.wait_for(asyncio.shield(existing), timeout=state.settings.git_sync_timeout)
            except TimeoutError:
                _LOGGER.warning("git sync timed out after %gs", state.settings.git_sync_timeout)
                result = SyncResult(error=f"timed out after {state.settings.git_sync_timeout:g}s")
                _apply_sync_result(state, result)
                return result
            return _complete_sync_task(state, existing)

        now = time.monotonic()
        if not force and now - state.last_sync_attempt < 60:
            return None
        state.last_sync_attempt = now
        task = asyncio.create_task(asyncio.to_thread(syncer.sync))
        state.sync_task = task
        task.add_done_callback(lambda completed: asyncio.create_task(_finish_sync_task(state, completed)))
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=state.settings.git_sync_timeout)
        except TimeoutError:
            _LOGGER.warning("git sync timed out after %gs", state.settings.git_sync_timeout)
            result = SyncResult(error=f"timed out after {state.settings.git_sync_timeout:g}s")
            _apply_sync_result(state, result)
            return result
        return _complete_sync_task(state, task)


def _fragment_context(state: AppState, session: ReviewSession, card: Card | None, now: datetime) -> dict[str, object]:
    remaining = None
    if card is not None:
        assert state.scheduler is not None
        counts = state.scheduler.counts(session.scope, now)
        remaining = counts.due + counts.new
    return {
        "card": card,
        "rendered": _rendered_card(state, card) if card else None,
        "remaining": remaining,
        "session": session,
        **_review_history_context(state, card),
        "presentation_token": session.presentation_token,
        "pending": state.log.pending > 0,
        "intervals": _rating_intervals(state, card) if card else {},
    }


def _format_interval(interval: timedelta) -> str:
    minutes = interval.total_seconds() / 60
    if minutes < 1:
        return "<1m"
    if minutes < 60:
        return f"{int(minutes)}m"
    if minutes < 24 * 60:
        return f"{int(minutes / 60)}h"
    days = minutes / (24 * 60)
    if days < 30:
        return f"{int(days)}d"
    if days < 365:
        return f"{round(days / 30, 1):g}mo"
    return f"{round(days / 365, 1):g}y"


def _rating_intervals(state: AppState, card: Card) -> dict[int, str]:
    assert state.scheduler is not None and card.id is not None
    previews = state.scheduler.preview_intervals(card.id, datetime.now(UTC))
    return {rating: _format_interval(interval) for rating, interval in previews.items()}


async def _request_payload(request: Request) -> dict[str, object]:
    body = await request.body()
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("application/json"):
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise HTTPException(status_code=400, detail="invalid JSON body") from error
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="request body must be an object")
        for key, value in request.query_params.multi_items():
            payload.setdefault(key, value)
        return payload
    try:
        values = parse_qs(body.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError as error:
        raise HTTPException(status_code=400, detail="request body is not UTF-8") from error
    payload: dict[str, object] = {key: items[-1] for key, items in values.items() if items}
    for key, value in request.query_params.multi_items():
        payload.setdefault(key, value)
    return payload


def _required_string(payload: Mapping[str, object], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise HTTPException(status_code=400, detail=f"{key} is required")
    return value


def _validate_presentation(
    state: AppState, session: ReviewSession, card_id: str, payload: Mapping[str, object], now: datetime
) -> None:
    assert state.scheduler is not None
    card = _card_by_id(state, card_id)
    if (
        card is None
        or card.hidden
        or not _in_scope(card, session.scope)
        or card_id in state.scheduler.excluded_ids(now)
    ):
        raise HTTPException(status_code=400, detail="unknown card ID for scope")
    presentation = _required_string(payload, "presentation")
    if session.current_card != card_id or session.presentation_token != presentation:
        raise HTTPException(status_code=400, detail="card is no longer presented")


def _required_integer(payload: Mapping[str, object], key: str, *, minimum: int, maximum: int | None = None) -> int:
    value = payload.get(key)
    if isinstance(value, bool):
        raise HTTPException(status_code=400, detail=f"{key} must be an integer")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str) and value.isdecimal():
        result = int(value)
    else:
        raise HTTPException(status_code=400, detail=f"{key} must be an integer")
    if result < minimum or (maximum is not None and result > maximum):
        limit = f" through {maximum}" if maximum is not None else " or greater"
        raise HTTPException(status_code=400, detail=f"{key} must be {minimum}{limit}")
    return result


def _review_response(
    request: Request,
    templates: Jinja2Templates,
    state: AppState,
    session: ReviewSession,
    card: Card | None,
    now: datetime,
    *,
    full_page: bool = False,
):
    context = _fragment_context(state, session, card, now)
    if full_page:
        response = templates.TemplateResponse(
            request=request,
            name="review.html",
            context=context,
        )
    else:
        response = templates.TemplateResponse(
            request=request,
            name="review_card.html",
            context=context,
        )
    return response


def _media_file(root: Path, raw_path: str) -> Path:
    """Validate a media URL and return its in-repository file."""
    if not raw_path or "\x00" in raw_path or "\\" in raw_path:
        raise HTTPException(status_code=404, detail="media file not found")
    path = PurePosixPath(raw_path)
    if path.is_absolute() or ".." in path.parts or any(part.startswith(".") for part in path.parts[:-1]):
        raise HTTPException(status_code=404, detail="media file not found")
    if Path(path.name).suffix.lower() not in _IMAGE_EXTENSIONS:
        raise HTTPException(status_code=404, detail="media file not found")

    candidate = (root / Path(*path.parts)).resolve()
    try:
        relative = candidate.relative_to(root.resolve())
    except ValueError as error:
        raise HTTPException(status_code=404, detail="media file not found") from error
    if (
        any(part.startswith(".") for part in relative.parts[:-1])
        or not candidate.is_file()
        or candidate.suffix.lower() not in _IMAGE_EXTENSIONS
    ):
        raise HTTPException(status_code=404, detail="media file not found")
    return candidate


def create_app(settings: Settings | Mapping[str, object] | None = None) -> FastAPI:
    """Create the review web application."""
    if settings is None:
        app_settings = load_settings()
    elif isinstance(settings, Settings):
        app_settings = settings
    else:
        raw_cards_dir = settings.get("cards_dir", settings.get("RECALL_CARDS_DIR"))
        if not isinstance(raw_cards_dir, (str, Path)):
            raise ValueError("RECALL_CARDS_DIR is required and must point to a directory")
        raw_host = settings.get("host", settings.get("HOST", "0.0.0.0"))
        raw_port = settings.get("port", settings.get("PORT", 8000))
        raw_git_sync = settings.get(
            "git_sync",
            settings.get("RECALL_GIT_SYNC", os.environ.get("RECALL_GIT_SYNC", "1")),
        )
        if not isinstance(raw_host, str):
            raise ValueError("HOST must be a non-empty string")
        if not isinstance(raw_port, (str, int)) or isinstance(raw_port, bool):
            raise ValueError("PORT must be an integer between 1 and 65535")
        try:
            port = int(raw_port)
        except ValueError as error:
            raise ValueError("PORT must be an integer between 1 and 65535") from error
        raw_db = settings.get("db_path", settings.get("RECALL_DB"))
        app_settings = Settings(
            cards_dir=Path(raw_cards_dir),
            host=raw_host,
            port=port,
            git_sync=_git_sync_enabled(raw_git_sync),
            db_path=Path(raw_db) if isinstance(raw_db, (str, Path)) and raw_db else None,
        )

    assert app_settings.db_path is not None
    state = AppState(
        settings=app_settings,
        log=ReviewStore(app_settings.db_path),
    )
    if app_settings.git_sync:
        state.git_sync = GitSync(app_settings.cards_dir, timeout=app_settings.git_sync_timeout)
    templates = Jinja2Templates(directory=_TEMPLATES_DIR)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await _run_sync(state, force=True)
        refresh_decks(state, force=True)
        yield

    app = FastAPI(title="Total Recall", lifespan=lifespan)
    app.state.recall = state
    app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")

    @app.get("/healthz", name="healthz")
    async def healthz() -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @app.get("/manifest.webmanifest", name="manifest")
    async def manifest() -> FileResponse:
        return FileResponse(_STATIC_DIR / "manifest.webmanifest", media_type="application/manifest+json")

    @app.get("/", name="deck_list")
    async def deck_list(request: Request) -> HTMLResponse:
        await _run_sync(state)
        async with state.sync_gate:
            refresh_decks(state)
            assert state.parse_result is not None and state.scheduler is not None
            now = datetime.now(UTC)
            suspended_ids = state.log.suspended_ids()
            suspended_count = sum(card.id in suspended_ids for card in state.parse_result.cards)
            excluded_ids = suspended_ids | state.log.buried_ids(now)
            return templates.TemplateResponse(
                request=request,
                name="deck_list.html",
                context={
                    "tree": _tree_nodes(state.scheduler, state.parse_result, now, excluded_ids),
                    "suspended_count": suspended_count,
                    "warnings": state.warnings,
                },
            )

    async def show_browse(request: Request, scope: str | None) -> HTMLResponse:
        await _run_sync(state)
        async with state.sync_gate:
            await _wait_for_running_sync(state)
            refresh_decks(state)
            value = _validated_scope(state, scope)
            cards = _browse_cards(state, value)
            return templates.TemplateResponse(
                request=request,
                name="browse.html",
                context={
                    "cards": cards,
                    "scope": value,
                    "warnings": _browse_warnings(state, value),
                },
            )

    @app.get("/browse", name="browse")
    async def browse(request: Request) -> HTMLResponse:
        return await show_browse(request, None)

    @app.get("/browse/{scope:path}", name="browse_path")
    async def browse_path(request: Request, scope: str) -> HTMLResponse:
        return await show_browse(request, scope)

    @app.get("/suspended", name="suspended")
    async def suspended(request: Request) -> HTMLResponse:
        await _run_sync(state)
        async with state.sync_gate:
            await _wait_for_running_sync(state)
            refresh_decks(state)
            assert state.parse_result is not None
            cards = {card.id: card for card in state.parse_result.cards}
            active = [item for item in state.log.list_suspended() if item.card_id in cards]
            base = None
            if active:
                git = state.git_sync or GitSync(app_settings.cards_dir, timeout=app_settings.git_sync_timeout)
                base = await asyncio.to_thread(git.github_blob_base)
            entries = []
            for item in active:
                card = cards[item.card_id]
                url = f"{base}{quote(card.file.as_posix())}#L{card.line}" if base else None
                entries.append((card, _rendered_card(state, card), item.note, url))
            return templates.TemplateResponse(request=request, name="suspended.html", context={"entries": entries})

    @app.post("/suspended/unsuspend", name="unsuspend")
    async def unsuspend(request: Request) -> RedirectResponse:
        payload = await _request_payload(request)
        async with state.sync_gate:
            state.log.unsuspend(_required_string(payload, "card"))
        return RedirectResponse(request.url_for("suspended").path, status_code=303)

    async def show_review(request: Request, scope: str | None) -> HTMLResponse:
        async with state.sync_gate:
            await _wait_for_running_sync(state)
            refresh_decks(state)
            assert state.scheduler is not None
            value = _validated_scope(state, scope)
            token, session, new = _session_from_cookie(request, state, value, replace=True)
            now = datetime.now(UTC)
            card = state.scheduler.next_card(value, now)
            _present(session, card)
            response = _review_response(request, templates, state, session, card, now, full_page=True)
            _set_session_cookie(response, token, new)
            return response

    @app.get("/review", name="review")
    async def review(request: Request, scope: str | None = None) -> HTMLResponse:
        return await show_review(request, scope)

    @app.get("/review/{scope:path}", name="review_path")
    async def review_path(request: Request, scope: str) -> HTMLResponse:
        return await show_review(request, scope)

    @app.post("/review/rate", name="rate")
    async def rate(request: Request):
        payload = await _request_payload(request)
        async with state.sync_gate:
            await _wait_for_running_sync(state)
            refresh_decks(state)
            assert state.scheduler is not None
            card_key = "card" if "card" in payload else "card_id"
            elapsed_key = "ms" if "ms" in payload else "elapsed_ms"
            card_id = _required_string(payload, card_key)
            submitted_scope = _validated_scope(state, _required_string(payload, "scope"))
            rating = _required_integer(payload, "rating", minimum=1, maximum=4)
            elapsed = _required_integer(payload, elapsed_key, minimum=0)
            token, session, new = _session_from_cookie(request, state, submitted_scope, replace=False)
            reviewed_at = datetime.now(UTC)
            _validate_presentation(state, session, card_id, payload, reviewed_at)

            state.scheduler.record(card_id, rating, elapsed, reviewed_at)
            session.reviewed += 1
            next_card = state.scheduler.next_card(submitted_scope, reviewed_at)
            _present(session, next_card)
            response = _review_response(request, templates, state, session, next_card, reviewed_at)
        _set_session_cookie(response, token, new)
        return response

    @app.post("/review/bury", name="bury")
    async def bury(request: Request) -> HTMLResponse:
        payload = await _request_payload(request)
        card_id = _required_string(payload, "card")
        async with state.sync_gate:
            await _wait_for_running_sync(state)
            refresh_decks(state)
            assert state.scheduler is not None
            scope = _validated_scope(state, _required_string(payload, "scope"))
            token, session, new = _session_from_cookie(request, state, scope, replace=False)
            now = datetime.now(UTC)
            _validate_presentation(state, session, card_id, payload, now)
            state.scheduler.bury(card_id, now)
            card = state.scheduler.next_card(scope, now)
            _present(session, card)
            response = _review_response(request, templates, state, session, card, now)
        _set_session_cookie(response, token, new)
        return response

    @app.post("/review/suspend", name="suspend")
    async def suspend(request: Request) -> HTMLResponse:
        payload = await _request_payload(request)
        card_id = _required_string(payload, "card")
        note = _required_string(payload, "note").strip()
        if not note:
            raise HTTPException(status_code=400, detail="a suspension note is required")
        async with state.sync_gate:
            await _wait_for_running_sync(state)
            refresh_decks(state)
            assert state.scheduler is not None
            scope = _validated_scope(state, _required_string(payload, "scope"))
            token, session, new = _session_from_cookie(request, state, scope, replace=False)
            now = datetime.now(UTC)
            _validate_presentation(state, session, card_id, payload, now)
            state.log.suspend(card_id, note, now)
            card = state.scheduler.next_card(scope, now)
            _present(session, card)
            response = _review_response(request, templates, state, session, card, now)
        _set_session_cookie(response, token, new)
        return response

    @app.post("/review/undo", name="undo")
    async def undo(request: Request):
        payload = await _request_payload(request)
        async with state.sync_gate:
            await _wait_for_running_sync(state)
            refresh_decks(state)
            assert state.scheduler is not None
            submitted_scope = _validated_scope(state, _required_string(payload, "scope"))
            token, session, new = _session_from_cookie(request, state, submitted_scope, replace=False)
            removed = state.scheduler.undo()
            if isinstance(removed, Review):
                session.reviewed = max(0, session.reviewed - 1)
            now = datetime.now(UTC)
            card = None
            if removed is not None:
                card_id = removed.card_id if isinstance(removed, SuspendedCard) else removed.card
                card = _card_by_id(state, card_id)
            if (
                card is None
                or card.hidden
                or not _in_scope(card, submitted_scope)
                or card.id in state.scheduler.excluded_ids(now)
            ):
                card = state.scheduler.next_card(submitted_scope, now)
            _present(session, card)
            response = _review_response(request, templates, state, session, card, now)
        _set_session_cookie(response, token, new)
        return response

    @app.post("/review/done", name="done")
    async def done(request: Request):
        payload = await _request_payload(request)
        async with state.sync_gate:
            await _wait_for_running_sync(state)
            refresh_decks(state)
            submitted_scope = _validated_scope(state, _required_string(payload, "scope"))
            token, session, new = _session_from_cookie(request, state, submitted_scope, replace=False)
            _present(session, None)
            response = _review_response(request, templates, state, session, None, datetime.now(UTC))
        _set_session_cookie(response, token, new)
        return response

    @app.get("/media/{path:path}", name="media")
    async def media(path: str):
        file_path = _media_file(app_settings.cards_dir, path)
        media_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        headers = {"X-Content-Type-Options": "nosniff"}
        if file_path.suffix.lower() == ".svg":
            headers["Content-Security-Policy"] = "sandbox"
        return FileResponse(file_path, media_type=media_type, headers=headers)

    return app


__all__ = ["AppSettings", "Settings", "create_app", "load_settings", "refresh_decks"]
