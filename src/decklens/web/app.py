"""DeckLens web app: a small API plus a static page.

    python -m decklens.web          # http://127.0.0.1:8000

The browser only ever talks to this server. The Clash Royale API key stays
server-side, every input is validated, every route is rate-limited, upstream
results are cached, and responses carry a strict Content Security Policy.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from importlib import resources
from pathlib import Path
from typing import Any, Callable, Iterator, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from ..api_client import ApiError, ClashRoyaleClient, NotFoundError
from ..archetypes import ArchetypeModel
from ..model import LinearMatchupModel, TreeMatchupModel
from .auth import Auth, LoginBusy, User
from .meta import meta
from .tiers import TIERS
from .tweaks import find_tweaks
from .watch import WatchBoard
from .security import (
    LOCAL_HOSTS, BodySizeLimitMiddleware, HostAllowlistMiddleware, RateLimiter,
    SameOriginMiddleware, SecurityHeadersMiddleware, TTLCache,
)
from .services import (
    CLAN_SEARCH_LIMIT, PAST_GAMES_LIMIT, Predictor, battle_mix, card_ids, last_opponent,
    live_clan_lookup, clan_country, deck_link, my_record, past_games, qr_rows, rank_at,
    rank_on_board, recent_decks,
    rematches, safe_tag, session, summarise_player, validate_deck,
)

log = logging.getLogger("decklens.web")

RATE_LIMITS = {
    "lookup": (30, 60.0),   # player / battle-log lookups: 30 a minute per client
    "search": (20, 60.0),   # name search: 20 a minute (slows down scraping the index)
    "predict": (60, 60.0),
    "meta": (30, 60.0),     # meta tables work over every stored battle
    "tweaks": (12, 60.0),   # a tweak search walks every stored deck close to yours
    "images": (600, 60.0),  # card art: a page shows up to ~40 cards at once
    "login": (10, 60.0),    # password guesses per client, on top of per-username lockout
    "clan_lookup": (6, 60.0),  # live clan lookups: 1 clan search + up to 40 member lists each
    "clan_members": (60, 60.0),  # member lists fetched from the API (cache hits are free)
    "boards": (4, 60.0),       # country leaderboards fetched from the API: up to 10 requests each
    "watch": (60, 60.0),       # screen watcher reports: about one per match
    "watch_poll": (120, 60.0), # the page checks for a new report every 2 seconds
    "watch_status": (40, 60.0),  # the stand-alone watcher's heartbeat (every 5 s or on change)
}
STATIC_DIR = Path(str(resources.files("decklens") / "web" / "static"))


@dataclass
class Services:
    client: Any                                   # ClashRoyaleClient (or a fake in tests)
    predictor: Predictor | None = None
    search_db: Callable[[], Any] | None = None    # returns a context manager yielding a connection
    images: Any = None                            # CardImages
    auth: Auth | None = None                      # None only for local use without logins
    limiter: RateLimiter = field(default_factory=lambda: RateLimiter(RATE_LIMITS))
    cache: TTLCache = field(default_factory=lambda: TTLCache(ttl=60.0, max_items=2000))
    watch: WatchBoard = field(default_factory=WatchBoard)
    quit_app: Callable[[], None] | None = None   # set only by the desktop app
    demo_tag: str | None = None                  # demo mode: the sample player to open


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(max_length=64)
    password: str = Field(max_length=128)


class WatchReport(BaseModel):
    """What the screen watcher read off the battle screen: text only."""
    model_config = ConfigDict(extra="forbid")
    kind: Literal["opponent", "unreadable", "ended"] = "opponent"
    name: str | None = Field(default=None, max_length=40)  # None: couldn't be read
    clan: str | None = Field(default=None, max_length=50)
    rating: int | None = Field(default=None, ge=0, le=20_000)


class WatchStatus(BaseModel):
    """The stand-alone watcher's heartbeat: what it can see."""
    model_config = ConfigDict(extra="forbid")
    state: Literal["connected", "screen_only", "no_window", "minimised", "starting",
                   "unavailable"]
    detail: str | None = Field(default=None, max_length=80)


class DeckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    deck: list[int]


class TweakRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    deck: list[int]
    band: Literal["all", "10000", "1000"] = "all"


class PredictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # unknown fields are rejected, not ignored
    deck_a: list[int]
    deck_b: list[int]


class _OverBudget(Exception):
    """A member list or leaderboard wasn't fetched: this client's upstream budget is spent."""


def create_app(services: Services, *, hsts: bool = False,
               hosts: frozenset[str] | None = None) -> FastAPI:
    """hosts: hostnames this site answers to (this computer's own names by default)."""
    # No interactive docs or schema in production: less surface, nothing to probe.
    app = FastAPI(title="DeckLens", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=4096)
    app.add_middleware(SameOriginMiddleware)
    app.add_middleware(HostAllowlistMiddleware, hosts=LOCAL_HOSTS if hosts is None else hosts)
    app.add_middleware(SecurityHeadersMiddleware, hsts=hsts)
    app.state.services = services  # the desktop app reaches the watch board through this
    auth = services.auth

    def limit(bucket: str) -> Callable[[Request], None]:
        def check(request: Request) -> None:
            client = request.client.host if request.client else "unknown"
            wait = services.limiter.check(client, bucket)
            if wait is not None:
                raise HTTPException(429, "Too many requests, slow down",
                                    headers={"Retry-After": str(int(wait) + 1)})
        return check

    def current_user(request: Request) -> User | None:
        if auth is None:
            return None
        return auth.session_user(request.cookies.get(auth.cookie_name))

    def require_user(request: Request) -> None:
        if auth is not None and current_user(request) is None:
            raise HTTPException(401, "Please log in")

    signed_in = [Depends(require_user)]

    def cached_call(key: tuple, fetch: Callable[[], Any], not_found: str) -> Any:
        """Upstream API call through the shared cache, with safe error messages."""
        try:
            return services.cache.get_or_set(key, fetch)
        except NotFoundError:
            raise HTTPException(404, not_found) from None
        except ApiError as exc:
            if exc.status == 403:
                log.error("Clash Royale API rejected our key (check the key and its IP whitelist)")
                raise HTTPException(503, "Lookups are unavailable right now") from None
            log.warning("Clash Royale API error: %s", exc)
            raise HTTPException(502, "The Clash Royale API isn't responding") from None

    def upstream(kind: str, tag: str) -> Any:
        fetch = services.client.get_player if kind == "player" else services.client.get_battle_log
        return cached_call((kind, tag), lambda: fetch(tag), "No player with that tag")

    def tag_or_400(raw: str) -> str:
        try:
            return safe_tag(raw)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    def predictor() -> Predictor:
        if services.predictor is None:
            raise HTTPException(503, "No trained model yet: run python -m decklens.train")
        return services.predictor

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error on %s", request.url.path)
        return JSONResponse({"detail": "Something went wrong"}, status_code=500)

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "model": services.predictor is not None,
                "search": services.search_db is not None}

    boards = TTLCache(ttl=600.0, max_items=50)  # country leaderboards: 10 pages each

    def country_rank(profile: dict[str, Any], client_host: str) -> dict[str, Any] | None:
        """Rank on the player's country leaderboard (top 1,000), or None. Their clan's
        location stands in for their country. Best effort: a failure just hides it."""
        clan = profile.get("clan") if isinstance(profile.get("clan"), dict) else {}

        def fetch_board(loc: int) -> list[dict[str, Any]]:
            # Charged only when the API is really asked: a board is up to 10 requests,
            # so looking up players from many countries can't drain the API key.
            if services.limiter.check(client_host, "boards") is not None:
                raise _OverBudget
            return services.client.get_ranked_leaderboard(str(loc))

        try:
            clan_tag = safe_tag(clan.get("tag"))
            country = clan_country(services.cache.get_or_set(
                ("clan", clan_tag), lambda: services.client.get_clan(clan_tag)))
            if country is None:
                return None
            loc, name = country
            rank = rank_on_board(profile.get("tag"), boards.get_or_set(loc, lambda: fetch_board(loc)))
        except (ValueError, ApiError, _OverBudget) as exc:
            log.info("country rank unavailable: %s", type(exc).__name__)
            return None
        return {"rank": rank, "country": name} if rank else None

    @app.get("/api/players/{tag}", dependencies=[*signed_in, Depends(limit("lookup"))])
    def player(tag: str) -> dict[str, Any]:
        return summarise_player(upstream("player", tag_or_400(tag)))

    @app.get("/api/players/{tag}/country-rank",
             dependencies=[*signed_in, Depends(limit("lookup"))])
    def country_rank_route(tag: str, request: Request) -> dict[str, Any]:
        """Asked for separately, after the profile: it needs the player's clan and their
        country's whole leaderboard, and the profile shouldn't wait for those."""
        profile = upstream("player", tag_or_400(tag))
        client_host = request.client.host if request.client else "unknown"
        ultimate = summarise_player(profile)["ultimate"]
        return {"country_rank": country_rank(profile, client_host) if ultimate else None}

    @app.get("/api/players/{tag}/decks", dependencies=[*signed_in, Depends(limit("lookup"))])
    def decks(tag: str) -> dict[str, Any]:
        tag = tag_or_400(tag)
        log_entries = upstream("battlelog", tag)
        # Decks per mode (Ranked, Trophy Road, 20-win challenge), plus what they've been
        # playing overall so an empty tab can say why.
        return {"tag": tag, "modes": recent_decks(tag, log_entries),
                "recent_modes": battle_mix(log_entries)}

    @app.get("/api/players/{tag}/last-opponent", dependencies=[*signed_in, Depends(limit("lookup"))])
    def last_opponent_route(tag: str) -> dict[str, Any]:
        tag = tag_or_400(tag)
        found = last_opponent(tag, upstream("battlelog", tag))
        if found is None:
            raise HTTPException(404, "No recent Ranked, Trophy Road or 20-win challenge battles")
        your = card_ids(found["your_deck"]["cards"])
        theirs = card_ids(found["deck"]["cards"])
        if services.predictor is not None and min(len(your), len(theirs)) >= 7:
            found["matchup"] = services.predictor.predict(your, theirs)
        return found

    @app.get("/api/players/{tag}/record", dependencies=[*signed_in, Depends(limit("lookup"))])
    def record_route(tag: str, days: int = Query(default=30, ge=1, le=90)) -> dict[str, Any]:
        tag = tag_or_400(tag)
        model = predictor()
        games: list[tuple] = []
        stored = False
        if services.search_db is not None:
            from .search import my_games

            try:
                with services.search_db() as conn:
                    games, stored = my_games(conn, tag, days), True
            except Exception as exc:  # database trouble: your battle log alone still answers
                log.warning("stored games unavailable: %s", type(exc).__name__)
        since = datetime.now(timezone.utc) - timedelta(days=days)
        record = my_record(games, upstream("battlelog", tag), tag, model.archetypes, since)
        return {**record, "days": days, "stored": stored and bool(games)}

    def stored(fetch: Callable[[Any], list[tuple]]) -> list[tuple]:
        """Rows from the database, or none if there isn't one or it's down."""
        if services.search_db is None:
            return []
        try:
            with services.search_db() as conn:
                return fetch(conn)
        except Exception as exc:  # database trouble: answer from the live API alone
            log.warning("stored rows unavailable: %s", type(exc).__name__)
            return []

    @app.get("/api/players/{tag}/games", dependencies=[*signed_in, Depends(limit("lookup"))])
    def games_route(tag: str, days: int = Query(default=7, ge=1, le=90)) -> dict[str, Any]:
        """Your past Ranked games, each with your record in that exact matchup and in
        7+ of 8 card versions of it, for the top 200, top 1,000 and all players."""
        tag = tag_or_400(tag)
        model = predictor()
        from .search import past_games as stored_past_games

        rows = stored(lambda conn: stored_past_games(conn, tag, days, PAST_GAMES_LIMIT))
        since = datetime.now(timezone.utc) - timedelta(days=days)
        games = past_games(rows, upstream("battlelog", tag), tag, since)
        window = None
        if games:
            for g, label in zip(games, model.archetypes.labels([g["ids"][1] for g in games])):
                g["their_archetype"] = label
        if games and model.tiers is not None:
            decks = [d for g in games for d in g["ids"]]
            archs = [int(a) for a in model.archetypes.assign(decks)]
            for n, g in enumerate(games):
                odds = model.tiers.matchup(*g["ids"], archs[2 * n], archs[2 * n + 1],
                                           levels=("exact", "7"), exclude=g["when"])
                if odds is not None:
                    g["odds"] = odds["levels"]
                    window = odds["window_days"]
        for g in games:
            del g["ids"], g["when"]
        return {"days": days, "window_days": window, "stored": bool(rows), "games": games}

    @app.get("/api/players/{tag}/rank-history", dependencies=[*signed_in, Depends(limit("lookup"))])
    def rank_history_route(tag: str, days: int = Query(default=30, ge=1, le=90)) -> dict[str, Any]:
        tag = tag_or_400(tag)
        from .search import rank_history

        profile = upstream("player", tag)
        last = profile.get("lastPathOfLegendSeasonResult")
        stale = last.get("rank") if isinstance(last, dict) else None  # last season's final rank
        points = [{"time": t.isoformat(), "rank": r, "rating": m}
                  for t, r, m in stored(lambda conn: rank_history(conn, tag, days))
                  if stale is None or r != stale]   # snapshots saved before last season's rank was filtered out
        now = summarise_player(profile)
        if now.get("rank"):
            points.append({"time": datetime.now(timezone.utc).isoformat(), "rank": now["rank"],
                           "rating": now.get("rating")})
        return {"days": days, "points": points}

    @app.get("/api/players/{tag}/session", dependencies=[*signed_in, Depends(limit("lookup"))])
    def session_route(tag: str) -> dict[str, Any]:
        tag = tag_or_400(tag)
        from .search import my_games, rank_history

        games = [(t, won) for t, won, _, _ in stored(lambda conn: my_games(conn, tag, 1))]
        out = session(games, upstream("battlelog", tag), tag)
        if out["games"]:
            now = summarise_player(upstream("player", tag)).get("rank")
            start = rank_at(stored(lambda conn: rank_history(conn, tag, 2)),
                            datetime.fromisoformat(out["started"]))
            out["rank"] = {"start": start, "now": now}
        return out

    @app.get("/api/players/{tag}/vs/{other}", dependencies=[*signed_in, Depends(limit("lookup"))])
    def rematch_route(tag: str, other: str) -> dict[str, Any]:
        me, them = tag_or_400(tag), tag_or_400(other)
        stored: list[tuple] = []
        if services.search_db is not None:
            from .search import stored_meetings

            try:
                with services.search_db() as conn:
                    stored = stored_meetings(conn, me, them)
            except Exception as exc:  # database trouble: the battle log alone still answers
                log.warning("stored meetings unavailable: %s", type(exc).__name__)
        meetings = rematches(me, them, upstream("battlelog", me), stored)
        if services.predictor is not None:
            labels = services.predictor.archetypes.labels(
                [tuple(card_ids(m["deck"]["cards"])) for m in meetings])
            for m, label in zip(meetings, labels):
                m["archetype"] = label
        return {"meetings": meetings}

    @app.get("/api/search", dependencies=[*signed_in, Depends(limit("search"))])
    def search(name: str | None = Query(default=None, max_length=40),
               clan: str | None = Query(default=None, max_length=40),
               near_rating: int | None = Query(default=None, ge=0, le=20_000),
               no_clan: bool = False) -> dict[str, Any]:
        if services.search_db is None:
            raise HTTPException(503, "Search isn't set up on this server")
        import psycopg

        from .search import search_players

        try:
            with services.search_db() as conn:
                return {"results": search_players(conn, name, clan=clan,
                                                  near_rating=near_rating, no_clan=no_clan)}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except psycopg.OperationalError as exc:  # database down or wrong login
            log.warning("player search database unavailable: %s", type(exc).__name__)
            raise HTTPException(503, "Search is unavailable right now") from None

    def known_clans_for(clan: str) -> list[dict[str, Any]]:
        """Clans with this name that DeckLens has seen (empty if search is off or down)."""
        if services.search_db is None:
            return []
        import psycopg

        from .search import known_clans
        try:
            with services.search_db() as conn:
                return known_clans(conn, clan)
        except psycopg.Error as exc:  # the live check still works without them
            log.warning("known clans unavailable: %s", type(exc).__name__)
            return []

    @app.get("/api/clan-lookup", dependencies=[*signed_in, Depends(limit("clan_lookup"))])
    def clan_lookup(request: Request, clan: str = Query(min_length=3, max_length=50),
                    name: str | None = Query(default=None, max_length=40)) -> dict[str, Any]:
        """Live lookup for players who aren't in the index: recently active
        members of clans with this name, straight from the Clash Royale API."""
        client_host = request.client.host if request.client else "unknown"
        clan = clan.strip()
        if len(clan) < 3:
            raise HTTPException(400, "Type at least 3 characters of the clan name")
        known = known_clans_for(clan)
        try:
            clans = cached_call(("clans", clan.lower()),
                                lambda: services.client.search_clans(clan, limit=CLAN_SEARCH_LIMIT),
                                "No clans found")
        except ValueError as exc:
            if not known:
                raise HTTPException(400, str(exc)) from None
            clans = []
        # Clans DeckLens already knows go first, by tag: they're found even when
        # the name was read slightly wrong. The game's own search fills the rest.
        seen = {c["tag"] for c in known}
        clans = known + [c for c in clans if c.get("tag") not in seen]

        def fetch_members(tag: str) -> list[dict[str, Any]]:
            # Charged only when the API is really asked (inside the cache's compute), so a
            # lookup can't spend more than this client's per-minute share of the API key.
            if services.limiter.check(client_host, "clan_members") is not None:
                raise _OverBudget
            return services.client.get_clan_members(tag)

        def members_of(tag: str) -> list[dict[str, Any]] | None:
            try:
                return cached_call(("members", tag), lambda: fetch_members(tag), "")
            except _OverBudget:
                return None  # not cached: the next lookup may fetch it
            except HTTPException as exc:
                if exc.status_code == 404:
                    return []  # clan disbanded since the search: skip it
                raise

        return live_clan_lookup(clans, members_of, clan, name, datetime.now(timezone.utc))

    # --- screen watcher hand-off ----------------------------------------------

    def watch_key(request: Request) -> str:
        user = current_user(request)
        return user.username if user else "local"  # "local" only when logins are off

    @app.post("/api/watch", dependencies=[*signed_in, Depends(limit("watch"))])
    def watch_report(body: WatchReport, request: Request) -> dict[str, Any]:
        if body.kind != "opponent":  # a battle we couldn't read, or its end: no text
            entry = services.watch.report(watch_key(request), None, None, kind=body.kind)
            return {"id": entry["id"]}
        name, clan = (body.name or "").strip() or None, (body.clan or "").strip() or None
        if not (name or clan):
            raise HTTPException(400, "No name or clan in the report")
        entry = services.watch.report(watch_key(request), name, clan, body.rating)
        return {"id": entry["id"]}

    @app.get("/api/watch", dependencies=[*signed_in, Depends(limit("watch_poll"))])
    def watch_latest(request: Request) -> dict[str, Any]:
        key = watch_key(request)
        return {"latest": services.watch.latest(key), "watcher": services.watch.status(key)}

    @app.post("/api/watch/status", dependencies=[*signed_in, Depends(limit("watch_status"))])
    def watch_status(body: WatchStatus, request: Request) -> dict[str, Any]:
        key = watch_key(request)
        services.watch.set_status(key, body.state, body.detail)
        return {"ok": True, "rescan": services.watch.take_rescan(key)}

    @app.post("/api/watch/rescan", dependencies=[*signed_in, Depends(limit("watch"))])
    def watch_rescan(request: Request) -> dict[str, Any]:
        """Ask the screen watcher to read the current opponent again."""
        services.watch.request_rescan(watch_key(request))
        return {"ok": True}

    @app.post("/api/predict", dependencies=[*signed_in, Depends(limit("predict"))])
    def predict(body: PredictRequest, model: Predictor = Depends(predictor)) -> dict[str, Any]:
        known = model.known_cards()
        try:
            deck_a, deck_b = validate_deck(body.deck_a, known), validate_deck(body.deck_b, known)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return model.predict(deck_a, deck_b)

    def battle_table() -> Any:
        tiers = services.predictor.tiers if services.predictor is not None else None
        table = tiers.table() if tiers is not None else None
        if table is None:
            raise HTTPException(503, "Needs stored battles: set WEB_DATABASE_URL and run the crawl")
        return table

    @app.get("/api/meta", dependencies=[*signed_in, Depends(limit("meta"))])
    def meta_route(top: int = Query(default=1000, ge=200, le=1000)) -> dict[str, Any]:
        if top not in TIERS:
            raise HTTPException(422, "top must be 200 or 1000")
        table = battle_table()
        return services.cache.get_or_set(
            ("meta", top, id(table)),
            lambda: meta(table, services.predictor.archetypes.names, top,
                         vocab=services.predictor.archetypes.vocab))

    @app.post("/api/deck-link", dependencies=[*signed_in, Depends(limit("predict"))])
    def deck_link_route(body: DeckRequest, model: Predictor = Depends(predictor)) -> dict[str, Any]:
        try:
            deck = validate_deck(body.deck, model.known_cards())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        # validate_deck sorts; keep the order the page sent (the game's slot order)
        ordered = [c for c in body.deck if c in deck]
        url = deck_link(ordered)
        return {"url": url, "qr": qr_rows(url)}

    @app.post("/api/tweaks", dependencies=[*signed_in, Depends(limit("tweaks"))])
    def tweaks_route(body: TweakRequest, model: Predictor = Depends(predictor)) -> dict[str, Any]:
        try:
            deck = validate_deck(body.deck, model.known_cards())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        table = battle_table()
        return services.cache.get_or_set(
            ("tweaks", deck, body.band, id(table)),
            lambda: find_tweaks(table, model.archetypes.vocab, deck, body.band))

    @app.get("/cards/{card_id}.png", include_in_schema=False,
             dependencies=[*signed_in, Depends(limit("images"))])
    def card_image(card_id: int, form: Literal["evo", "hero"] | None = None) -> Response:
        if services.images is None or not 0 < card_id < 10**9:
            raise HTTPException(404, "No image")
        try:
            data = services.images.image(card_id, form=form)
        except ApiError:
            data = None  # card list unavailable: the page falls back to card names
        if data is None:
            raise HTTPException(404, "No image")
        # Plain art standing in for an evolution or hero that isn't in the card list
        # yet: cache it briefly, so the real art shows once Supercell adds it.
        exact = services.images.has_art(card_id, form)
        return Response(data, media_type="image/png",
                        headers={"Cache-Control": f"public, max-age={86400 if exact else 600}"})

    # --- logins ---------------------------------------------------------------

    @app.post("/api/login", dependencies=[Depends(limit("login"))])
    def login(body: LoginRequest, request: Request) -> Response:
        if auth is None:
            raise HTTPException(404, "Logins aren't enabled on this server")
        client = request.client.host if request.client else "unknown"
        try:
            user, wait = auth.login(body.username, body.password, client)
        except LoginBusy:
            raise HTTPException(429, "Too many requests, slow down",
                                headers={"Retry-After": "5"}) from None
        if wait:
            log.warning("login refused from %s: username locked after repeated failures", client)
            minutes = int(wait // 60) + 1
            raise HTTPException(429, f"Too many attempts. Try again in {minutes} "
                                     f"minute{'s' if minutes != 1 else ''}.",
                                headers={"Retry-After": str(int(wait) + 1)})
        if user is None:
            # The attempted username isn't logged: people sometimes type a password there.
            log.warning("failed login from %s", client)
            raise HTTPException(401, "Wrong username or password")
        log.info("%s logged in from %s", user.username, client)
        response = JSONResponse({"username": user.username})
        response.headers["set-cookie"] = auth.login_cookie(user)
        return response

    @app.post("/api/logout")
    def logout() -> Response:
        response = JSONResponse({"ok": True})
        if auth is not None:
            response.headers["set-cookie"] = auth.logout_cookie()
        return response

    @app.get("/api/me")
    def me(request: Request) -> dict[str, Any]:
        user = current_user(request)
        if auth is not None and user is None:
            raise HTTPException(401, "Please log in")
        return {"username": user.username if user else None, "login": auth is not None,
                "desktop": services.quit_app is not None, "demo": services.demo_tag}

    @app.post("/api/desktop/quit", dependencies=signed_in)
    def quit_desktop_app() -> dict[str, Any]:
        """Close the desktop app (website and watcher). Only exists inside it."""
        if services.quit_app is None:
            raise HTTPException(404, "Not found")
        log.info("quit requested from the page")
        services.quit_app()
        return {"ok": True}

    # --- pages ------------------------------------------------------------------

    @app.get("/", include_in_schema=False, response_model=None)
    def index(request: Request) -> Response:
        if auth is not None and current_user(request) is None:
            return RedirectResponse("/login", status_code=303)
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> FileResponse:
        return FileResponse(STATIC_DIR / "decklens.ico", media_type="image/x-icon",
                            headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/login", include_in_schema=False, response_model=None)
    def login_page(request: Request) -> Response:
        if auth is None or current_user(request) is not None:
            return RedirectResponse("/", status_code=303)
        return FileResponse(STATIC_DIR / "login.html")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


# --- wiring from the environment ------------------------------------------------


def _latest(model_dir: Path, prefix: str) -> Path | None:
    files = sorted(model_dir.glob(f"{prefix}-*.json"))
    return files[-1] if files else None


def load_predictor(model_dir: Path) -> Predictor | None:
    """Newest trained models from model_dir (plain JSON, safe to load)."""
    archetype_file = _latest(model_dir, "decklens-archetypes")
    if archetype_file is None:
        return None
    trees = None
    trees_file = _latest(model_dir, "decklens-trees")
    if trees_file is not None:
        try:
            trees = TreeMatchupModel.from_json(trees_file.read_text(encoding="utf-8"))
        except (ValueError, KeyError):
            log.warning("ignoring %s: retrain to update it", trees_file.name)
    linear_file = _latest(model_dir, "decklens-linear")
    linear = None
    if linear_file is not None:
        try:
            linear = LinearMatchupModel.from_json(linear_file.read_text(encoding="utf-8"))
        except (ValueError, KeyError):
            log.warning("ignoring %s: retrain to update it", linear_file.name)
    return Predictor(ArchetypeModel.from_json(archetype_file.read_text(encoding="utf-8")), linear,
                     trees=trees)


def _auth_from_env(search_db: Callable[[], Any] | None, https: bool) -> Auth | None:
    """Logins are on unless DECKLENS_LOGIN=off, which is refused over HTTPS."""
    from ..config import ConfigError
    from .auth import MIN_SECRET_LENGTH, database_user_loader

    if os.environ.get("DECKLENS_LOGIN", "on").strip().lower() == "off":
        if https:
            raise ConfigError("DECKLENS_LOGIN=off is only allowed for local use, not over HTTPS")
        log.warning("logins are OFF (DECKLENS_LOGIN=off): only use this on your own computer")
        return None
    secret = os.environ.get("DECKLENS_SECRET_KEY", "").strip()
    if len(secret) < MIN_SECRET_LENGTH or "replace-me" in secret:
        raise ConfigError(
            "DECKLENS_SECRET_KEY must be a random string of at least "
            f"{MIN_SECRET_LENGTH} characters. Make one with:\n"
            '  python -c "import secrets; print(secrets.token_urlsafe(48))"\n'
            "and put it in .env (never in git).")
    if search_db is None:
        raise ConfigError("logins need the database: set WEB_DATABASE_URL in .env")
    return Auth(database_user_loader(search_db), secret, secure_cookie=https)


def create_demo_app() -> FastAPI:
    """The app on sample data: no API key, database or login (see demo.py)."""
    from ..config import ConfigError
    from .demo import YOU, DemoClient, demo_predictor

    if os.environ.get("DECKLENS_HTTPS") == "1":
        raise ConfigError("--demo has no login, so it is for this computer only: "
                          "it can't be combined with DECKLENS_HTTPS=1")
    return create_app(Services(client=DemoClient(), predictor=demo_predictor(), demo_tag=YOU))


def _hosts_from_env(https: bool) -> frozenset[str]:
    """This computer's names, plus the public hostname(s) in DECKLENS_HOSTS."""
    from ..config import ConfigError
    from .security import request_hostname

    extra = {request_hostname(h) for h in os.environ.get("DECKLENS_HOSTS", "").split(",")}
    extra.discard("")
    if https and not extra:
        raise ConfigError("DECKLENS_HTTPS=1 needs the site's hostname: set "
                          "DECKLENS_HOSTS=decklens.example.com in .env")
    return LOCAL_HOSTS | extra


def create_app_from_env() -> FastAPI:
    from ..config import load_settings

    settings = load_settings(require_database=False)
    search_url = os.environ.get("WEB_DATABASE_URL") or settings.database_url
    if search_url and "replace-me" in search_url:
        log.warning("database URL still has the replace-me placeholder: search is off")
        search_url = None
    search_db = None
    if search_url:
        import psycopg

        @contextmanager
        def connect() -> Iterator[Any]:
            with psycopg.connect(search_url, connect_timeout=5) as conn:
                conn.read_only = True  # belt and braces on top of the read-only role
                yield conn

        search_db = connect
        try:  # say so now, not as a slow search in the middle of a match
            from .search import has_read_indexes

            with connect() as conn:
                if not has_read_indexes(conn):
                    log.warning("player search will be slow: run "
                                "db/migrations/007_read_keys.sql once (see the README)")
        except psycopg.Error as exc:  # database not up yet: search says so when it's used
            log.info("couldn't check the search indexes: %s", type(exc).__name__)

    model_dir = Path(os.environ.get("DECKLENS_MODEL_DIR", "models"))
    predictor = load_predictor(model_dir)
    if predictor is None:
        log.warning("no trained models in %s: predictions are off until you train", model_dir)
    elif search_db is not None:
        from .tiers import TierStats, load_rows

        def rows() -> list[tuple]:
            with search_db() as conn:
                return load_rows(conn)

        predictor.tiers = TierStats(predictor.archetypes, rows, background=True)
        predictor.tiers.warm()  # the first build starts now, not on someone's first click

    from .cards import CardImages

    https = os.environ.get("DECKLENS_HTTPS") == "1"
    hosts = _hosts_from_env(https)
    auth = _auth_from_env(search_db, https)
    # Someone is waiting on the page: one quick retry, then say so. (The crawler keeps
    # the client's patient defaults: four retries, waits of up to a minute.)
    client = ClashRoyaleClient(settings.api_token, timeout=settings.request_timeout,
                               max_retries=1, max_backoff=2.0)
    return create_app(Services(client=client, predictor=predictor, search_db=search_db,
                               images=CardImages(client), auth=auth), hsts=https, hosts=hosts)
