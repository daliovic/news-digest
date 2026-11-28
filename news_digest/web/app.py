"""Starlette app: pages, the security layer per listener, and `serve`.

All pages are GET and server-rendered with Jinja2 (autoescape on). The app reads run folders and SQLite and
never changes them here; writes (feedback, settings, jobs) come in later tasks and all pass the checks of
`security.py`.
"""

import asyncio
import contextlib
import logging
import signal
from collections.abc import Generator
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

import uvicorn
from jinja2 import Environment, PackageLoader, select_autoescape
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from news_digest import __version__
from news_digest.config import Config, ensure_data_dir
from news_digest.store import db
from news_digest.web import views
from news_digest.web.runs import RunStore
from news_digest.web.security import (
    Listener,
    SecurityMiddleware,
    TailscaleInfo,
    build_listeners,
    check_run_id,
    check_slug,
    detect_tailscale,
    new_token,
)

HOST = "127.0.0.1"  # never 0.0.0.0 (architecture section 7)
MAX_QUERY = 200
MAX_TERMS = 10
RECENT_RUNS = 5

log = logging.getLogger("news_digest.web")


@dataclass(frozen=True)
class NavLink:
    id: str
    title: str
    href: str
    icon: str


NAV = (
    NavLink("home", "Home", "/", "house"),
    NavLink("archive", "Archive", "/runs", "archive"),
    NavLink("stories", "Stories", "/stories", "layers"),
    NavLink("radio", "Radio", "/radio", "radio"),
    NavLink("run", "Run", "/jobs", "zap"),
    NavLink("settings", "Settings", "/settings", "settings"),
)


class App:
    """Page handlers with their shared state (config, token, run store, templates)."""

    def __init__(self, cfg: Config, token: str):
        self.cfg = cfg
        self.token = token
        self.store = RunStore(cfg.data_dir)
        self.views = views.Builder(cfg, self.store)
        env = Environment(
            loader=PackageLoader("news_digest.web", "templates"),
            autoescape=select_autoescape(default=True, default_for_string=True),
            trim_blocks=True,
            lstrip_blocks=True,
        )
        self.templates = Jinja2Templates(env=env)

    # --- helpers

    def render(self, request: Request, name: str, nav: str, title: str, status: int = 200, **ctx: Any) -> Response:
        latest = self._latest_digest()
        areas = []
        if latest is not None:
            for area in self.views.areas.values():
                href = f"/r/{latest.run_id}#area-{area.id}"
                areas.append((area, href, latest.area_counts.get(area.id, 0)))
        context = {
            "nav": NAV,
            "current": nav,
            "page_title": title,
            "area_links": areas,
            "token": self.token,
            "version": __version__,
            "mode": "tailscale" if self.cfg.server.remote_access == "tailscale" else "local",
            "lang": self.cfg.language,
            "timezone": self.cfg.timezone,
            "window_choices": window_choices(self.cfg.digest.window),
            "default_window": self.cfg.digest.window,
            "dir": "rtl" if self.cfg.language.split("-")[0] in RTL_LANGUAGES else "ltr",
            **ctx,
        }
        return self.templates.TemplateResponse(request, name, context, status_code=status)

    def _latest_digest(self) -> views.Digest | None:
        run_id = self.store.latest_id()
        files = self.store.files(run_id) if run_id else None
        return self.views.digest(files) if files else None

    def _archive_rows(self) -> list[dict]:
        tz = self.views.tz
        rows: dict[str, dict] = {}
        for run_id, d in self.store.digests():
            v2 = d.get("version") == 2
            stats = d.get("stats") if v2 and isinstance(d.get("stats"), dict) else {}
            usage = d.get("usage") if v2 and isinstance(d.get("usage"), dict) else {}
            method = d.get("method") if v2 and isinstance(d.get("method"), dict) else {}
            rows[run_id] = {
                "run_id": run_id,
                "status": "ok",
                "method": views.text(method.get("kind")) or None,
                "model": views.text(method.get("model")) or None,
                "items": views.count(stats.get("items")),
                "feed_errors": views.count(stats.get("feed_errors")),
                "cost_usd": usage.get("cost_usd"),
                "error": None,
                "has_radio": (self.store.run_dir(run_id) / "radio" / "episode.json").is_file(),
                "has_digest": True,
                "v1_stats": [] if v2 else views.texts(d.get("stats"))[:2],
            }
        for run_id, row in self.store.db_runs().items():
            base = rows.get(run_id, {"run_id": run_id, "has_digest": False, "v1_stats": [], "has_radio": False})
            merged = {**base}
            for key in ("status", "method", "model", "items", "feed_errors", "cost_usd", "error"):
                if row.get(key) is not None:
                    merged[key] = row[key]
            merged["has_radio"] = bool(row.get("has_radio")) or base["has_radio"]
            rows[run_id] = merged
        out = []
        for run_id in sorted(rows, reverse=True):
            row = rows[run_id]
            row["title"] = views.run_title(run_id, tz)
            row["month"] = views.run_datetime(run_id, tz).strftime("%B %Y")
            row["meta"] = _run_meta(row)
            out.append(row)
        return out

    # --- pages

    async def home(self, request: Request) -> Response:
        digest = self._latest_digest()
        if digest is None:
            return self.render(request, "first_run.html", "home", "Home")
        return self.render(
            request,
            "home.html",
            "home",
            "Home",
            digest=digest,
            runs=self._archive_rows()[:RECENT_RUNS],
        )

    async def digest(self, request: Request) -> Response:
        run_id = check_run_id(request.path_params["run_id"])
        files = self.store.files(run_id)
        if files is None:
            raise HTTPException(404, "No digest for this run")
        digest = self.views.digest(files)
        return self.render(request, "digest.html", "archive", "Digest", digest=digest, doc_title=digest.title)

    async def archive(self, request: Request) -> Response:
        rows = self._archive_rows()
        months: dict[str, list[dict]] = {}
        for row in rows:
            months.setdefault(row["month"], []).append(row)
        return self.render(request, "archive.html", "archive", "Archive", months=months, total=len(rows))

    async def stories(self, request: Request) -> Response:
        return self.render(request, "stories.html", "stories", "Stories", stories=self.views.developing())

    async def story(self, request: Request) -> Response:
        slug = check_slug(request.path_params["slug"])
        mentions = self.views.mentions(slug)
        if not mentions:
            raise HTTPException(404, "No digest mentions this story")
        return self.render(request, "story.html", "stories", "Story", slug=slug, mentions=mentions)

    async def search(self, request: Request) -> Response:
        q = (request.query_params.get("q") or "").strip()[:MAX_QUERY]
        terms = [t for t in q.casefold().split() if t][:MAX_TERMS]
        hits = self.views.search(terms) if terms else []
        return self.render(request, "search.html", "", "Search", q=q, hits=hits, searched=bool(terms))

    async def settings(self, request: Request) -> Response:
        profile = _read_text(self.cfg.data_dir / "profile.md")
        sources = _read_text(self.cfg.data_dir / "sources.json")
        return self.render(
            request,
            "settings.html",
            "settings",
            "Settings",
            cfg=self.cfg,
            profile=profile,
            sources=sources,
        )

    async def about(self, request: Request) -> Response:
        return self.render(request, "about.html", "about", "About")

    async def error(self, request: Request, exc: Exception) -> Response:
        status = exc.status_code if isinstance(exc, HTTPException) else 500
        detail = exc.detail if isinstance(exc, HTTPException) else "Something went wrong"
        if status == 500:
            log.exception("error on %s", request.url.path, exc_info=exc)
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": detail}, status_code=status)
        return self.render(request, "error.html", "", "Error", status=status, code=status, detail=detail)


RTL_LANGUAGES = frozenset({"ar", "fa", "he", "ur"})
WINDOW_CHOICES = (("24h", "Last 24 hours"), ("48h", "Last 48 hours"), ("7d", "Last 7 days"))


def window_choices(default: str) -> tuple[tuple[str, str], ...]:
    """The usual windows, plus the configured one when it is not among them."""
    if any(value == default for value, _ in WINDOW_CHOICES):
        return WINDOW_CHOICES
    hours = int(default[:-1]) * (24 if default.endswith("d") else 1)
    return (*WINDOW_CHOICES, (default, views.window_label(hours).capitalize()))


def _run_meta(row: dict) -> list[str]:
    meta = []
    method = " · ".join(str(x) for x in (row.get("method"), row.get("model")) if x)
    if method:
        meta.append(method)
    if isinstance(row.get("items"), int):
        meta.append(views.plural(row["items"], "item"))
    if row.get("feed_errors"):
        meta.append(views.plural(row["feed_errors"], "feed error"))
    if views.money(row.get("cost_usd")):
        meta.append(views.money(row.get("cost_usd")))
    meta.extend(row.get("v1_stats") or [])
    return meta


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def static_dir() -> Path:
    return Path(str(resources.files("news_digest.web") / "static"))


def create_app(cfg: Config, token: str) -> Starlette:
    """The page routes (without the security layer: wrap it with `SecurityMiddleware` per listener)."""
    handlers = App(cfg, token)
    routes = [
        Route("/", handlers.home),
        Route("/runs", handlers.archive),
        Route("/r/{run_id}", handlers.digest),
        Route("/stories", handlers.stories),
        Route("/story/{slug}", handlers.story),
        Route("/search", handlers.search),
        Route("/settings", handlers.settings),
        Route("/about", handlers.about),
        Mount("/static", app=StaticFiles(directory=static_dir()), name="static"),
    ]
    app = Starlette(routes=routes, exception_handlers={HTTPException: handlers.error, Exception: handlers.error})
    app.state.handlers = handlers
    return app


def listener_apps(
    cfg: Config, token: str, tailscale: TailscaleInfo | None = None
) -> list[tuple[Listener, SecurityMiddleware]]:
    """One app wrapped in the security layer of each listener. Raises StartupError (tailscale mode, no login)."""
    app = create_app(cfg, token)
    return [(lis, SecurityMiddleware(app, lis, token)) for lis in build_listeners(cfg.server, tailscale)]


# --- serve -------------------------------------------------------------------------------------------------


class _ListenerServer(uvicorn.Server):
    """A uvicorn server that leaves signals to `_run_servers`, which stops every listener together."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        yield


async def _run_servers(servers: list[_ListenerServer]) -> None:
    loop = asyncio.get_running_loop()

    def stop() -> None:
        for server in servers:
            if server.should_exit:
                server.force_exit = True
            server.should_exit = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop)
    await asyncio.gather(*(server.serve() for server in servers))


def serve(cfg: Config, tailscale: TailscaleInfo | None = None) -> None:
    """Prepare the data folder and database, then serve every listener on 127.0.0.1 until stopped."""
    if cfg.server.remote_access == "tailscale" and tailscale is None:
        tailscale = detect_tailscale(cfg.server.port)
        if not tailscale.serve_hosts:
            log.warning(
                "tailscale serve does not point to port %d; run: tailscale serve --bg %d",
                cfg.server.port,
                cfg.server.port,
            )
    token = new_token()
    apps = listener_apps(cfg, token, tailscale)  # raises StartupError before anything is written
    ensure_data_dir(cfg)
    db.connect(cfg.data_dir / db.DB_NAME).close()  # runs pending migrations
    servers = []
    for lis, app in apps:
        config = uvicorn.Config(
            app,
            host=HOST,
            port=lis.port,
            lifespan="off",
            proxy_headers=False,
            server_header=False,
            workers=1,
            log_level="info",
        )
        servers.append(_ListenerServer(config))
        where = "this machine only" if lis.name == "local" or not lis.require_login else "Tailscale logins"
        print(f"news-digest {lis.name} listener on http://{HOST}:{lis.port} ({where})", flush=True)
    asyncio.run(_run_servers(servers))
