"""Starlette app: pages, the security layer per listener, and `serve`.

All pages are GET and server-rendered with Jinja2 (autoescape on). Pages read run folders and SQLite and never
change them. Writes are POST routes (feedback, mute, settings, provider tests, starting and cancelling jobs),
and every one passes the checks of `security.py` (Host, Origin, token) before it reaches a handler here. JSON
writes need `Content-Type: application/json`; forms are `application/x-www-form-urlencoded` (the job forms of the
run page work without JS).

`serve` runs one uvicorn process with one worker (per listener, all in one event loop), so one `JobRunner` and
one `Scheduler` exist and every listener shares them.
"""

import asyncio
import contextlib
import dataclasses
import datetime as dt
import json
import logging
import signal
import sqlite3
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import uvicorn
from jinja2 import Environment, PackageLoader, select_autoescape
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from news_digest import __version__, keystore
from news_digest import config_edit as ce
from news_digest import init as init_files
from news_digest import model_lists as ml
from news_digest.accounts import REAUTH_S, Accounts, accounts_db_path
from news_digest.config import API_TEXT_METHODS, Config, ConfigError, TtsConfig, ensure_data_dir, load_config_file
from news_digest.finder import estimate as finder_estimate
from news_digest.finder import proposals as finder_proposals
from news_digest.finder.sources_edit import AcceptError, add_feed
from news_digest.jobs import (
    KIND_LABELS,
    SHUTDOWN_WAIT_S,
    EventReader,
    Job,
    JobError,
    JobRunner,
    event_text,
    read_events,
    stage_states,
)
from news_digest.pipeline.collect import source_errors
from news_digest.pipeline.reddit import SETUP_URL as REDDIT_SETUP_URL
from news_digest.pipeline.refs import REF
from news_digest.radio import RadioError
from news_digest.radio import episode as radio
from news_digest.radio import music as music_lib
from news_digest.resources import examples_dir
from news_digest.scheduler import Scheduler
from news_digest.search import estimate as search_estimate
from news_digest.search.estimate import SearchEstimate
from news_digest.store import db, source_failures
from news_digest.store import feedback as fb
from news_digest.store import prefs as prefs_store
from news_digest.store.runs import is_current
from news_digest.tts.base import TtsError
from news_digest.tts.quota import QuotaCounter
from news_digest.web import providers as pv
from news_digest.web import settings as st
from news_digest.web import setup as su
from news_digest.web import views
from news_digest.web.auth import CSRF_SCOPE_KEY, AuthPages, Gate, parse_networks, request_session
from news_digest.web.runs import RunStore
from news_digest.web.security import (
    MAX_FORM_BODY,
    RUN_ID,
    SLUG,
    Listener,
    SecurityMiddleware,
    TailscaleInfo,
    build_listeners,
    check_feedback_id,
    check_job_id,
    check_proposal_id,
    check_run_id,
    check_section_id,
    check_slug,
    detect_tailscale,
    is_login_mode,
    is_remote,
    new_token,
)

MAX_QUERY = 200
MAX_TERMS = 10
RECENT_RUNS = 5
RECENT_JOB_RUNS = 20  # runs offered by the run page's "Make radio"
RECENT_FEEDBACK = 60
RESOLVED_JOBS = 10  # jobs searched for the model the Claude CLI resolved (Refresh list of a claude_cli block)
MAX_JSON_BODY = 16 * 1024
SAVED_NOTES = {
    "prefs": "Preferences saved",
    "mutes": "Muted sources and topics saved; the next run uses them",
    "profile": "Profile saved",
    "sources": "Sources saved",
    "providers": "Providers saved and in use (a running job keeps the config it started with)",
    "providers-same": "No provider setting changed, nothing was written",
    "providers-keys": "Providers saved and in use. Saved keys are encrypted and never shown again",
    "providers-keys-removed": (
        "Providers saved and in use. A saved key was removed (you removed it, or its block now uses another "
        "server): enter it again where needed"
    ),
    "source-muted": "Source muted; the next run skips it",
    "source-unmuted": "Source unmuted; the next run reads it again",
    "accepted": "Feed added to sources.json; the next run reads it",
    "rejected": "Proposal rejected; it will not be proposed again",
}
CONFIRM_PROVIDERS = "Confirm your password (in the last 10 minutes) before you save providers"
SETUP_NOTES = {
    "profile": "Profile saved",
    "provider": "Provider saved. Now test it and pick a model",
    "provider-same": "No provider setting changed, nothing was written",
    "model": "Model saved",
    "model-same": "This model was already saved, nothing was written",
}
SSE_POLL_S = 0.4
SSE_KEEPALIVE_S = 15.0

log = logging.getLogger("news_digest.web")


@dataclass(frozen=True)
class NavLink:
    id: str
    title: str
    href: str
    icon: str


NAV = (
    NavLink("home", "Home", "/", "house"),
    NavLink("archive", "Archive", "/archive", "archive"),
    NavLink("stories", "Stories", "/stories", "layers"),
    NavLink("radio", "Radio", "/radio", "radio"),
    NavLink("run", "Run", "/run", "zap"),
    NavLink("settings", "Settings", "/settings", "settings"),
)


@dataclass(frozen=True)
class SettingsTab:
    id: str
    title: str
    href: str


# The settings sub-pages (spec section 6): one URL and one template (settings_<id>.html) each.
SETTINGS_TABS = (
    SettingsTab("general", "General", "/settings"),
    SettingsTab("profile", "Profile", "/settings/profile"),
    SettingsTab("sources", "Sources", "/settings/sources"),
    SettingsTab("feedback", "Feedback", "/settings/feedback"),
    SettingsTab("providers", "AI providers", "/settings/providers"),
    SettingsTab("server", "Server", "/settings/server"),
)
SETTINGS_TAB_IDS = {t.id for t in SETTINGS_TABS}
# The tab that shows a refused form again.
FORM_TABS = {
    "prefs": "general",
    "mutes": "feedback",
    "profile": "profile",
    "sources": "sources",
    "source_mute": "sources",
    "proposals": "sources",
    "providers": "providers",
}


class App:
    """Page handlers with their shared state (config, token, run store, templates)."""

    def __init__(self, cfg: Config, token: str, runner: JobRunner | None = None, gate: Gate | None = None):
        self.cfg = cfg
        self.token = token
        self.gate = gate  # login mode only
        self.runner = runner if runner is not None else JobRunner(cfg)
        self.store = RunStore(cfg.data_dir)
        self.views = views.Builder(cfg, self.store)
        self.checks = st.ProviderChecks(cfg)
        self.model_lists = ml.ModelLists()  # kept across config reloads: the cache is keyed by provider target
        self.tz = ZoneInfo(cfg.timezone)
        env = Environment(
            loader=PackageLoader("news_digest.web", "templates"),
            autoescape=select_autoescape(default=True, default_for_string=True),
            trim_blocks=True,
            lstrip_blocks=True,
        )
        self.templates = Jinja2Templates(env=env)

    def apply_config(self, cfg: Config) -> list[str]:
        """Use a reloaded config from now on: pages, provider checks and the job runner (the scheduler reads the
        runner's). `[server]`, `data_dir` and `timezone` are kept from the start; returns those that differ."""
        restart = pv.restart_keys(self.cfg, cfg)
        cfg = dataclasses.replace(cfg, server=self.cfg.server, data_dir=self.cfg.data_dir, timezone=self.cfg.timezone)
        self.runner.set_config(cfg)
        self.cfg = cfg
        self.views = views.Builder(cfg, self.store)
        self.checks = st.ProviderChecks(cfg)
        return restart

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
            "token": request.scope.get(CSRF_SCOPE_KEY) or self.token,
            "version": __version__,
            "mode": self.cfg.server.remote_access if self.cfg.server.remote_access != "off" else "local",
            "account": request_session(request),
            "lang": self.cfg.language,
            "timezone": self.cfg.timezone,
            "radio_enabled": self.cfg.radio.enabled,
            "window_choices": window_choices(self.runner.default_window()),
            "default_window": self.runner.default_window(),
            "dir": "rtl" if self.cfg.language.split("-")[0] in RTL_LANGUAGES else "ltr",
            **ctx,
        }
        return self.templates.TemplateResponse(request, name, context, status_code=status)

    @contextlib.contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        """A read-write connection for one write (runs pending migrations on the first open)."""
        conn = db.connect(self.store.db_path)
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def _read_db(self) -> Iterator[sqlite3.Connection | None]:
        """A read-only connection for a page, or None when there is no database yet (a page never creates it)."""
        if not self.store.db_path.is_file():
            yield None
            return
        conn = sqlite3.connect(f"file:{self.store.db_path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _search_estimate(self) -> SearchEstimate:
        """The web search worst case, with the measured cost of the last run's search stages and the saved muted
        topics (search_plan reads them; without the database: the most there can be)."""
        run_id = self.store.latest_id()
        with self._read_db() as conn:
            topics = _safe(lambda: prefs_store.muted_list(conn, "topic"), None) if conn else None
        return search_estimate.estimate(self.cfg, self.store.digest(run_id) if run_id else None, topics)

    def _latest_digest(self) -> views.Digest | None:
        run_id = self.store.latest_id()
        files = self.store.files(run_id) if run_id else None
        return self.views.digest(files) if files else None

    def _archive_rows(self) -> list[dict]:
        tz = self.views.tz
        rows: dict[str, dict] = {}
        for run_id in self.store.run_ids():
            d = self.store.digest(run_id)
            if d is None:
                continue
            current = is_current(d)  # an older digest is listed (its page says so) but its fields are not read
            stats = d.get("stats") if current and isinstance(d.get("stats"), dict) else {}
            usage = d.get("usage") if current and isinstance(d.get("usage"), dict) else {}
            method = d.get("method") if current and isinstance(d.get("method"), dict) else {}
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
            }
        for run_id, row in self.store.db_runs().items():
            base = rows.get(run_id, {"run_id": run_id, "has_digest": False, "has_radio": False})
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
            if not su.setup_state(self.cfg, decrypt=False).done:
                return RedirectResponse("/setup", status_code=303)
            return self.render(request, "first_run.html", "home", "Home")
        return self.render(
            request,
            "home.html",
            "home",
            "Home",
            digest=digest,
            episode=self._episode(digest.run_id),
            runs=self._archive_rows()[:RECENT_RUNS],
        )

    async def digest(self, request: Request) -> Response:
        run_id = check_run_id(request.path_params["run_id"])
        files = self.store.files(run_id)
        if files is None:
            if self.store.digest(run_id) is None:
                raise HTTPException(404, "No digest for this run")
            title = views.run_title(run_id, self.tz)
            return self.render(request, "old_digest.html", "archive", "Digest", run_id=run_id, run_title=title)
        digest = self.views.digest(files)
        with self._read_db() as conn:
            state = _safe(lambda: fb.run_state(conn, run_id), {}) if conn else {}
            muted = _safe(lambda: prefs_store.muted_sources(conn), set()) if conn else set()
        return self.render(
            request,
            "digest.html",
            "archive",
            "Digest",
            digest=digest,
            doc_title=digest.title,
            fb_state=state,
            muted_sources=muted,
        )

    async def archive(self, request: Request) -> Response:
        rows = self._archive_rows()
        months: dict[str, list[dict]] = {}
        for row in rows:
            months.setdefault(row["month"], []).append(row)
        return self.render(request, "archive.html", "archive", "Archive", months=months, total=len(rows))

    async def feed_errors(self, request: Request) -> Response:
        """The feed errors of one run, from its raw.json (also for a run that failed before its digest)."""
        run_id = check_run_id(request.path_params["run_id"])
        if not self.store.run_dir(run_id).is_dir() and run_id not in self.store.db_runs():
            raise HTTPException(404, "No such run")
        raw = self.store.raw(run_id)
        return self.render(
            request,
            "feed_errors.html",
            "archive",
            "Feed errors",
            run_id=run_id,
            run_title=views.run_title(run_id, self.tz),
            errors=source_errors(raw) if raw is not None else None,
            has_digest=self.store.digest(run_id) is not None,
        )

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
        tab = request.path_params.get("tab")
        if tab is not None and (tab not in SETTINGS_TAB_IDS or tab == "general"):  # General is /settings
            raise HTTPException(404, "No such settings page")
        saved = request.query_params.get("saved")
        return self._settings_page(request, tab=tab or "general", saved=SAVED_NOTES.get(saved or ""))

    def _settings_page(
        self,
        request: Request,
        *,
        tab: str | None = None,
        status: int = 200,
        saved: str | None = None,
        form: str | None = None,
        errors: tuple[str, ...] = (),
        prefs: prefs_store.Prefs | None = None,
        profile: str | None = None,
        sources: str | None = None,
        provider_values: dict[str, str] | None = None,
        config_sha: str | None = None,
        provider_note: str = "",
        provider_job: str | None = None,
        edit_job: str | None = None,
        backup_off: bool = False,
        provider_errors: list[pv.FormError] | None = None,
    ) -> Response:
        """A settings tab (`tab`, or the tab of `form`). After a refused form, `form` names it and its fields keep
        the submitted values. `provider_job`: the AI providers card the errors or the Apply note belong to (its
        form starts open). `edit_job`: a card whose form is shown even though the page is read only (a save
        refused because the password must be confirmed again keeps what was typed). `backup_off`: the backup voice
        switch shows off although `provider_values` keep its fields (a refused "backup off", `pv.card_values`).
        `provider_errors`: the errors of a refused provider card by field (`errors` holds their text)."""
        tab = tab or FORM_TABS.get(form or "", "general")
        profile_file = _read_text(self.cfg.data_dir / "profile.md")
        sources_file = _read_text(self.cfg.data_dir / "sources.json")
        with self._read_db() as conn:
            current = prefs if prefs is not None else _safe(lambda: prefs_store.load_prefs(conn, self.cfg), None)
            if current is None:
                current = prefs_store.load_prefs(None, self.cfg)
            events = _safe(lambda: fb.recent(conn, RECENT_FEEDBACK), []) if conn else []
            quota = self._quota(conn, self.cfg.tts)
            fallback_quota = self._quota(conn, self.cfg.tts.fallback) if self.cfg.tts.fallback else None
            pending = _safe(lambda: finder_proposals.pending(conn), []) if conn else []
            muted = _safe(lambda: prefs_store.muted_sources(conn), set()) if conn else set()
            failures = _safe(lambda: source_failures.failing(conn, 1), []) if conn else []  # any streak
        profile_text = profile if profile is not None else profile_file
        sources_text = sources if sources is not None else sources_file
        profile_note = st.area_note(profile_file, self.cfg) if profile_file and form != "profile" else None
        sources_check = st.check_sources(sources_file) if sources_file is not None and form != "sources" else None
        last_raw = self.store.latest_raw() if tab == "sources" else None  # the source list only
        return self.render(
            request,
            f"settings_{tab}.html",
            "settings",
            "Settings",
            status=status,
            settings_tabs=SETTINGS_TABS,
            settings_tab=tab,
            master_source=keystore.master_source(keystore.default_master_path(self.cfg.path)).describe(),
            is_admin=self._is_admin(request),
            cfg=self.cfg,
            prefs=current,
            profile=profile_text,
            profile_missing=profile_file is None,
            sources=sources_text,
            sources_missing=sources_file is None,
            profile_note=profile_note,
            sources_check=sources_check,
            reddit_note=st.reddit_note(sources_file, self.cfg),
            failing_sources=st.failing_sources(
                [f for f in failures if f.streak >= source_failures.FAILING_RUNS], sources_file, muted
            ),
            source_list=st.source_list(sources_file, muted, failures, last_raw) if tab == "sources" else None,
            has_run=last_raw is not None,
            failing_runs=source_failures.FAILING_RUNS,
            proposals=pending,
            source_sections=st.source_sections(sources_file),
            reddit_setup_url=REDDIT_SETUP_URL,
            saved=saved,
            form=form,
            errors=errors,
            events=[self._event_row(e) for e in events],
            quota=quota,
            fallback_quota=fallback_quota,
            worst_case=st.worst_case(self.cfg),
            search_estimate=self._search_estimate(),
            music_choices=music_lib.choices(self.cfg),
            providers=self._provider_form(
                provider_values,
                config_sha,
                read_only=self._providers_locked(request),
                note=provider_note,
                job=provider_job,
                edit_job=edit_job,
                admin=self._is_admin(request),
                backup_off=backup_off,
                errors=provider_errors or [],
            ),
            provider_jobs=pv.JOBS,
            edit_until=self._edit_until(request),
            provider_label=lambda section: pv.provider_label(section, pv.config_values(self.cfg, section)),
        )

    @staticmethod
    def _is_admin(request: Request) -> bool:
        """Login mode: whether the signed-in account is an admin. Without login mode everyone who reaches the app
        is its owner (this computer, or an allowed Tailscale login)."""
        if not is_login_mode(request.scope):
            return True
        session = request_session(request)
        return session is not None and session.is_admin

    def _edit_until(self, request: Request) -> str | None:
        """Login mode, an admin who confirmed the password: until when (HH:MM, local time) providers can be saved.
        None in every other case."""
        if not is_login_mode(request.scope) or self._providers_locked(request) is not None:
            return None
        session = request_session(request)
        try:
            confirmed = dt.datetime.fromisoformat(session.reauth_at)
        except (AttributeError, TypeError, ValueError):
            return None
        return (confirmed + dt.timedelta(seconds=REAUTH_S)).astimezone(self.tz).strftime("%H:%M")

    def _providers_locked(self, request: Request) -> str | None:
        """Why this request may not edit providers ("tailscale", "not_admin" or "confirm"), or None when it may.
        Login mode: an admin who entered the password in the last 10 minutes. Tailscale listener: never."""
        if is_login_mode(request.scope):
            session = request_session(request)
            if session is None or not session.is_admin or self.gate is None:
                return "not_admin"
            return None if self.gate.accounts.recently_confirmed(session) else "confirm"
        return "tailscale" if is_remote(request.scope) else None

    def _provider_form(
        self,
        values: dict[str, str] | None,
        sha: str | None,
        *,
        read_only: str | None,
        note: str = "",
        job: str | None = None,
        edit_job: str | None = None,
        admin: bool = True,
        backup_off: bool = False,
        errors: list[pv.FormError] | None = None,
    ) -> dict:
        """The provider form: fields from the file as written (or the refused form's values), placeholders from
        the running config, key file warnings, and what needs a restart. A value that looks like a key is never
        shown, even one written by hand in a file that fails the checks. `read_only`: why this request may not
        save providers (see `_providers_locked`), or None. `note`: said above the card (the Apply button).
        `admin`: False for a login-mode user who is not an admin, who never gets a server path (key files, config
        file, master key), the same rule as the Server tab. `backup_off`: see `_settings_page`.
        `errors`: the errors of a refused card (`pv.label_errors`), shown next to their fields."""
        out: dict[str, Any] = {
            "sections": pv.SECTIONS,
            "text_sections": pv.TEXT_SECTIONS,
            "tts_sections": pv.TTS_SECTIONS,
            "tts_fallback_sections": pv.TTS_FALLBACK_SECTIONS,
            "finder_sections": pv.FINDER_SECTIONS,
            "placeholders": pv.placeholders(self.cfg),
            "sha_field": pv.SHA_FIELD,
            "path": self.cfg.path,
            "error": None,
            "restart": [],
            "file_errors": [],
            # `edit_job`: the one card shown as a form although the page is read only (see `_settings_page`)
            "read_only": bool(read_only) and not edit_job,
            "locked": read_only,
            "job": job,
            "edit_job": edit_job,
            "local_port": self.cfg.server.local_port,
            "model_notes": {},
            "model_choices": {},
            "providers": pv.PROVIDERS,
            "provider_ids": {},  # the Provider choice each block shows (from its values)
            "file_providers": {},  # ... and the one of the file, to tell a change that is not saved yet
            "choice_labels": pv.CHOICE_LABELS,
            "claude_aliases": ml.CLAUDE_ALIASES,
            "test_urls": {s: f"/settings/providers/{pv.job_of(s)}/test" for s in pv.PROVIDER_SECTIONS},
            "provider_note": note,
            "backup_off": backup_off,
            "errors": errors or [],
            "field_errors": {e.field: e for e in errors or [] if e.field},
            "saved_keys": {},
            "master_note": None,
        }
        if not admin:
            out.update(path=None, placeholders=pv.without_paths(out["placeholders"]))
        try:
            raw, doc = ce.read_document(self.cfg.path)
        except ce.EditError as e:
            error = str(e) if admin else pv.short_error(str(e), self.cfg.path)
            out.update(error=error, values={}, notes={}, sha="", open=set(), open_advanced=set(), file_keys=set())
            out.update(step_names={}, own_provider_steps=set(), step_choices={}, price_summaries={})
            return out
        shown = pv.safe_to_show(values if values is not None else pv.file_values(doc))
        out.update(values=shown, notes=pv.key_file_notes(shown), sha=sha or ce.file_sha(raw), open=pv.filled(shown))
        # a key file warning or an error is in there: the fold starts open
        wrong = {name.rsplit(".", 1)[0] for name in out["field_errors"]}
        out["open_advanced"] = {name.rsplit(".", 1)[0] for name in out["notes"]} | wrong
        out["open"] |= wrong
        master = keystore.default_master_path(self.cfg.path)
        out["saved_keys"] = pv.saved_keys(shown, keystore.store_path(self.cfg.data_dir), master)
        out["master_note"] = keystore.master_note(master, self.cfg.data_dir)
        out["model_choices"], out["model_notes"] = self._model_hints(shown)
        in_file = pv.file_values(doc)
        out["provider_ids"] = {s: pv.provider_of(s, shown) for s in pv.PROVIDER_SECTIONS}
        out["file_providers"] = {s: pv.provider_of(s, in_file) for s in pv.PROVIDER_SECTIONS}
        out["file_keys"] = {s for s in pv.PROVIDER_SECTIONS if in_file.get(f"{s}.api_key_name", "").strip()}
        for section, chosen in out["provider_ids"].items():
            if chosen != out["file_providers"][section]:  # the list belongs to the provider of the file
                out["model_choices"].pop(section, None)
            if chosen == "claude_cli" and section not in out["model_choices"]:
                out["model_choices"][section] = ml.CLAUDE_ALIASES  # known without a call
        out["step_names"] = {f"text.tasks.{t}": name for t, name in pv.STEP_NAMES.items()}
        out["own_provider_steps"] = pv.own_provider_steps(shown)
        out["step_choices"] = {
            step: out["model_choices"].get(step if step in out["own_provider_steps"] else "text", ())
            for step in out["step_names"]
        }
        out["price_summaries"] = {job.id: pv.price_summary(job, shown) for job in pv.JOBS}
        if not admin:
            out.update(values=pv.without_paths(shown), notes={}, master_note=None)
        try:
            loaded = load_config_file(self.cfg.path)
        except ConfigError as e:
            out["file_errors"] = [pv.short_error(m, self.cfg.path) for m in e.errors]
        else:
            out["restart"] = pv.restart_keys(self.cfg, loaded)
        return out

    def _model_hints(self, shown: dict[str, str]) -> tuple[dict[str, tuple[str, ...]], dict[str, str]]:
        """From the lists fetched in the last minutes (no network call): the choices of each model field, and a
        warning for a saved model that its list does not name (spec section 3, "Model lists"). Only fields that
        hold a value get a warning; an empty task field uses [text], which has its own."""
        choices: dict[str, tuple[str, ...]] = {}
        notes: dict[str, str] = {}
        for section in ml.SECTIONS:
            found = ml.section_target(self.cfg, section)
            cached = self.model_lists.get(found[0]) if found else None
            if found is None or cached is None:
                continue
            choices[section] = cached.ids
            missing = ml.unknown(found[1], cached)
            when = dt.datetime.fromtimestamp(cached.fetched_at, self.tz).strftime("%H:%M")
            fields = [f"{section}.model"] + (["text.models"] if section == "text" else [])
            for name in fields:
                typed = {line.strip() for line in shown.get(name, "").splitlines() if line.strip()}
                bad = [m for m in missing if m in typed]
                if bad:
                    notes[name] = (
                        f"Not in the list of {cached.source} fetched at {when}: {', '.join(bad)}. "
                        "Lists can be incomplete, so this is only a warning: check the id."
                    )
        return choices, notes

    def _claude_resolved(self) -> dict[str, str]:
        """What the CLI resolved each requested model to, from the newest job that called it (its init event)."""
        for job in _safe(lambda: self.runner.recent(RESOLVED_JOBS), []):
            try:
                events = read_events(self.cfg.data_dir, job)
            except (OSError, ValueError):
                continue
            found = ml.claude_resolved(event for _, event in events)
            if found:
                return found
        return {}

    def _event_row(self, e: fb.Event) -> dict:
        return {
            "id": e.id,
            "kind": e.kind,
            "label": {"up": "More", "down": "Less", "done": "Done"}[e.kind],
            "icon": {"up": "thumbs-up", "down": "thumbs-down", "done": "check"}[e.kind],
            "headline": e.headline or e.item_key,
            "meta": [x for x in (e.source, views.run_title(e.run_id, self.tz)) if x],
            "href": f"/r/{e.run_id}" if RUN_ID.fullmatch(e.run_id) else None,
        }

    def _quota(self, conn: sqlite3.Connection | None, t: TtsConfig) -> dict:
        """TTS requests used today on one provider ([tts] or [tts.fallback]) by the local count (no network call)."""
        used, resets = 0, None
        if conn is not None:  # no database yet: nothing was used, and the reset time is left out
            counter = QuotaCounter(
                conn, provider=t.provider, model=t.model, cap=t.daily_request_cap, reset_zone=t.quota_reset
            )
            status = _safe(counter.status, None)
            if status is not None:
                used, resets = status.used, status.resets_at
        cap = t.daily_request_cap
        return {
            "used": min(used, cap),
            "cap": cap,
            "step": round(10 * min(used, cap) / cap) * 10,
            "resets": resets.astimezone(self.tz).strftime("%H:%M") if resets else "",
        }

    # --- writes (every one already passed Host, Origin and token in SecurityMiddleware)

    async def feedback(self, request: Request) -> Response:
        """`{run_id, item_key, kind}`: press one feedback button. Area, headline and source come from the digest
        file, not from the request."""
        body = await _json_body(request)
        run_id, item_key, kind = body.get("run_id"), body.get("item_key"), body.get("kind")
        if kind not in fb.KINDS:
            raise HTTPException(400, "kind must be up, down or done")
        if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
            raise HTTPException(400, "bad run_id")
        if not isinstance(item_key, str) or not (SLUG.fullmatch(item_key) or REF.fullmatch(item_key)):
            raise HTTPException(400, "bad item_key")
        files = self.store.files(run_id)
        found = _find_item(self.views.digest(files), item_key) if files else None
        if found is None:
            raise HTTPException(404, "No item with this key in this run")
        area, headline, source = found
        with self._db() as conn:
            state = fb.toggle(conn, run_id, item_key, kind, area=area, headline=headline, source=source or None)
        return JSONResponse({"state": state})

    async def feedback_undo(self, request: Request) -> Response:
        event_id = check_feedback_id(request.path_params["event_id"])
        with self._db() as conn:
            event = fb.undo(conn, event_id)
            if event is None:
                raise HTTPException(404, "No active feedback event with this id")
            state = fb.state(conn, event.run_id, event.item_key)
        return JSONResponse({"id": event.id, "run_id": event.run_id, "item_key": event.item_key, "state": state})

    async def mute(self, request: Request) -> Response:
        """`{kind: "source" or "topic", value}`: add one entry to the muted list (the "Mute" button)."""
        body = await _json_body(request)
        kind = body.get("kind")
        if kind not in prefs_store.MUTE_KINDS:
            raise HTTPException(400, "kind must be source or topic")
        value = prefs_store.clean_entry(body.get("value"))
        if value is None:
            raise HTTPException(400, f"value must be text of 1 to {prefs_store.MAX_MUTE_CHARS} characters")
        with self._db() as conn:
            muted = prefs_store.add_muted(conn, kind, value)
        return JSONResponse({"kind": kind, "value": value, "muted": muted})

    async def provider_test(self, request: Request) -> Response:
        """`{kind: "text", "tts", "tts_fallback", "source_finder" or "search"}`: check login or key without using quota
        (architecture 3.5)."""
        body = await _json_body(request)
        kind = body.get("kind")
        if kind not in ("text", "tts", "tts_fallback", "source_finder", "search"):
            raise HTTPException(400, "kind must be text, tts, tts_fallback, source_finder or search")
        result = await run_in_threadpool(self.checks.run, kind)
        return JSONResponse({"ok": result.ok, "message": result.message, "checked_at": st.checked_at(self.tz)})

    async def provider_models(self, request: Request) -> Response:
        """`{section}`: the free model list of one provider block's saved config (spec section 3, "Model lists").
        No model call, no quota. The key goes only in a request header and never in the answer."""
        body = await _json_body(request)
        section = body.get("section")
        if section not in ml.SECTIONS:
            raise HTTPException(400, "section must be one of " + ", ".join(ml.SECTIONS))
        found = ml.section_target(self.cfg, section)
        if found is None:
            return JSONResponse({"ok": False, "message": f"No [{section}] table in the saved config"})
        target, models = found
        try:
            result = await run_in_threadpool(self.model_lists.fetch, target)
        except ml.ListError as e:
            return JSONResponse({"ok": False, "message": str(e)})
        resolved = await run_in_threadpool(self._claude_resolved) if target.method == "claude_cli" else {}
        return JSONResponse(
            {
                "ok": True,
                "models": list(result.ids),
                "source": result.source,
                "listed": result.listed,
                "note": result.note,
                "unknown": ml.unknown(models, result),
                "resolved": resolved,
                "fetched_at": dt.datetime.fromtimestamp(result.fetched_at, self.tz).strftime("%H:%M"),
            }
        )

    async def save_prefs(self, request: Request) -> Response:
        form = await _form(request)
        windows = tuple(value for value, _ in window_choices(self.cfg.digest.window))
        current = self._current_prefs()
        prefs, errors = st.parse_prefs(form, self.cfg, windows, current)
        if prefs is None:
            submitted = _submitted_prefs(form, current)
            return self._settings_page(request, status=400, form="prefs", errors=tuple(errors), prefs=submitted)
        with self._db() as conn:
            prefs_store.save_prefs(conn, prefs)
        return RedirectResponse("/settings?saved=prefs", status_code=303)

    async def save_mutes(self, request: Request) -> Response:
        """The muted sources and topics (Settings > Feedback)."""
        form = await _form(request)
        sources, topics, errors = st.parse_mutes(form)
        if errors:
            current = self._current_prefs()
            submitted = dataclasses.replace(
                current,
                muted_sources=_form_lines(form, "muted_sources"),
                muted_topics=_form_lines(form, "muted_topics"),
            )
            return self._settings_page(request, status=400, form="mutes", errors=tuple(errors), prefs=submitted)
        with self._db() as conn:
            prefs_store.save_mutes(conn, sources, topics)
        return RedirectResponse("/settings/feedback?saved=mutes", status_code=303)

    async def save_profile(self, request: Request) -> Response:
        text = _field(await _form(request), "profile")
        result = st.check_profile(text, self.cfg)
        if result.errors:
            return self._settings_page(request, status=400, form="profile", errors=result.errors, profile=text)
        st.write_text(self.cfg.data_dir / "profile.md", text)
        return RedirectResponse("/settings/profile?saved=profile", status_code=303)

    def _provider_edit_lock(self, request: Request) -> str | None:
        """Refuse (403) a provider write from a request that may never edit providers; returns "confirm" when an
        admin must enter the password again first, else None (see `_providers_locked`)."""
        locked = self._providers_locked(request)
        if locked == "tailscale":
            raise HTTPException(403, "Edit providers from this machine (the local listener), not through Tailscale")
        if locked == "not_admin":
            raise HTTPException(403, "Only an admin can edit providers")
        return locked

    def _write_providers(
        self, sha: str, values: dict[str, str], form: Mapping[str, list[str]], job: str, errors: Sequence[str] = ()
    ) -> tuple[list[str], list[str], pv.KeyPlan]:
        """Check the provider values with the load rules, save the typed keys (the write-only fields of `form` for
        the tables of the card `job`, `pv.plan_keys`), back up and write config.toml, then reload the config. `sha`
        is the hash of the file the page showed: a file changed since then is refused. `errors`: those of the
        form's own checks (`pv.card_values`); the key and load checks still run, so every error shows in one round
        (F26). Returns (errors, changed config keys, key plan); nothing is written when there are errors."""
        path = self.cfg.path
        keys = pv.KeyPlan()
        try:
            raw, doc = ce.read_document(path)
        except ce.EditError as e:
            return [str(e)], [], keys
        if not sha or sha != ce.file_sha(raw):
            return [f"{path.name} changed on disk since this page was opened; reload the page"], [], keys
        keys = pv.plan_keys(form, values, pv.file_values(doc), pv.JOB_IDS[job].sections)
        result = pv.build(doc, keys.values, path)
        errors = [*errors, *keys.errors, *result.errors]
        if errors or result.text is None:
            return errors, [], keys
        if not result.changed and not keys:
            return [], [], keys
        store = keystore.store_path(self.cfg.data_dir)
        try:
            # the keys first, so the config never names a key that is not saved yet; no await between the hash
            # check and the write, so two saves cannot both pass the check
            for name, server, value in keys.save:
                keystore.save_key(store, keystore.default_master_path(path), name, server, value)
        except (keystore.KeyStoreError, OSError) as e:
            log.warning("saving a provider key failed: %s", type(e).__name__)
            message = str(e) if isinstance(e, keystore.KeyStoreError) else f"cannot write {store.name}"
            return [f"The key was not saved: {message}"], [], keys
        try:
            backup = ce.save_config(path, result.text) if result.changed else None
            loaded = load_config_file(path)
        except (OSError, ce.EditError) as e:
            log.warning("saving the provider settings failed: %s", type(e).__name__)
            return [f"{path.name} could not be written ({getattr(e, 'strerror', None) or e})"], [], keys
        except ConfigError as e:  # changed between the check and the reload (a hand edit): it is on disk now
            return [pv.short_error(m, path) for m in e.errors], [], keys
        for name in keys.remove:
            try:
                keystore.remove_key(store, name)
            except (keystore.KeyStoreError, OSError) as e:  # the config no longer names it: only a leftover
                log.warning("removing the saved key %s failed: %s", name, type(e).__name__)
        self.apply_config(loaded)
        log.info(
            "provider settings saved (%s); keys saved: %s; keys removed: %s; backup %s",
            ", ".join(result.changed) or "none",
            ", ".join(n for n, _, _ in keys.save) or "none",
            ", ".join(keys.remove) or "none",
            backup.name if backup else "none",
        )
        return [], result.changed, keys

    async def save_sources(self, request: Request) -> Response:
        text = _field(await _form(request), "sources")
        result = st.check_sources(text)
        if result.errors:
            return self._settings_page(request, status=400, form="sources", errors=result.errors, sources=text)
        st.write_text(self.cfg.data_dir / "sources.json", text)
        return RedirectResponse("/settings/sources?saved=sources", status_code=303)

    async def mute_source(self, request: Request) -> Response:
        """The Mute button of a row in Settings > Sources: add the source to the muted list. Only a name of
        sources.json is taken, so a typo cannot mute nothing (an outlet is muted from a digest item)."""
        name = _field(await _form(request), "source")
        names = st.source_names(_read_text(self.cfg.data_dir / "sources.json"))
        if names is None:
            errors: tuple[str, ...] = ("Fix sources.json first: it is missing or does not pass the checks",)
            return self._settings_page(request, status=400, form="source_mute", errors=errors)
        if name not in names:
            errors = ("No source with this name in sources.json (it may have changed); reload the page",)
            return self._settings_page(request, status=400, form="source_mute", errors=errors)
        if len(name) > prefs_store.MAX_MUTE_CHARS:  # the limit of every muted entry
            errors = (f"A muted name has at most {prefs_store.MAX_MUTE_CHARS} characters; shorten it in sources.json",)
            return self._settings_page(request, status=400, form="source_mute", errors=errors)
        with self._db() as conn:
            prefs_store.add_muted(conn, "source", name)
        return RedirectResponse("/settings/sources?saved=source-muted", status_code=303)

    async def unmute_source(self, request: Request) -> Response:
        """The Unmute button of a muted row in Settings > Sources: remove the name from the muted list."""
        name = _field(await _form(request), "source")
        if not name.strip():
            raise HTTPException(400, "The form needs a source name")
        with self._db() as conn:
            prefs_store.remove_muted(conn, "source", name)
        return RedirectResponse("/settings/sources?saved=source-unmuted", status_code=303)

    async def save_providers(self, request: Request) -> Response:
        """The form of one AI providers card (`POST /settings/providers/<job>`, spec section 3, "Edited in
        Settings"): the card's tables only, the other tables as written. The Provider choice of a block sets its
        method and server (`pv.card_values`). Check the new file with the load rules, back up and write it, then
        reload the config. Nothing is written when a check fails.

        The "Apply" button next to a Provider select (for a browser without JS; `action=apply`) sends the same form:
        the card comes back with the fields of the chosen provider and nothing is written."""
        # A page user could point base_url and the key source at a server of theirs, and Test would send the key
        # there: providers are edited only from this machine, or in login mode by an admin who just entered the
        # password again (architecture section 7).
        job = self._provider_job(request)
        locked = self._provider_edit_lock(request)
        form = await _form(request)
        sha = (form.get(pv.SHA_FIELD) or [""])[0]
        apply = (form.get("action") or [""])[0] == "apply"
        result = pv.card_values(form, job, self._file_values(), check=not apply)
        values = result.values

        def page(errors: list[str], status: int = 400, edit_job: str | None = None, note: str = "") -> Response:
            labelled = pv.label_errors(errors, pv.placeholders(self.cfg))
            return self._settings_page(
                request,
                status=status,
                form="providers",
                errors=tuple(e.text for e in labelled),
                provider_errors=labelled,
                provider_values=pv.safe_to_show(values),
                config_sha=sha,
                provider_job=job,
                edit_job=edit_job,
                provider_note=note,
                backup_off=result.backup_off,
            )

        if locked == "confirm":  # the form comes back with what was typed (never a key) and the confirm button
            return page([CONFIRM_PROVIDERS], status=403, edit_job=job)
        if apply:
            note = "Showing the fields of the chosen provider. Nothing is saved yet."
            if result.changed:
                note += " Choose a model for it, then Save."
            return page([], status=200, note=" ".join(filter(None, [note, result.note])))
        errors, changed, keys = self._write_providers(sha, values, form, job, result.errors)
        if errors:
            return page(errors)
        if not changed and not keys:
            return RedirectResponse("/settings/providers?saved=providers-same", status_code=303)
        note = "providers-keys-removed" if keys.notes else "providers-keys" if keys.save else "providers"
        return RedirectResponse(f"/settings/providers?saved={note}", status_code=303)

    async def test_provider_form(self, request: Request) -> Response:
        """The "Test" button inside a card's form (`POST /settings/providers/<job>/test`, spec section 3, "Test
        before save"): the free check of one block (`section`) with the values in the form, not the file. The same
        rules as a save: who may save may test (403 otherwise, also for an admin whose password window ended), the
        page token and Origin, and the values pass `card_values`, `plan_keys` and the config load rules before
        anything is called. A typed key is used once, in memory (`api_key_typed`), and never written, logged or
        sent back; a saved key is used only for the server it was saved for (keystore.py). Nothing is written."""
        job = self._provider_job(request)
        locked = self._provider_edit_lock(request)
        form = await _form(request)
        if locked == "confirm":
            return JSONResponse({"ok": False, "message": CONFIRM_PROVIDERS}, status_code=403)
        section = (form.get("section") or [""])[0]
        if section not in pv.TEST_KINDS or pv.job_of(section) != job:
            raise HTTPException(400, "section must be a block of this card with a Provider choice")

        def answer(ok: bool, message: str) -> Response:
            return JSONResponse({"ok": ok, "message": message, "checked_at": st.checked_at(self.tz)})

        try:
            _, doc = ce.read_document(self.cfg.path)
        except ce.EditError as e:
            return answer(False, str(e))
        current = pv.file_values(doc)
        values = pv.card_values(form, job, current, require_model=False, keep_missing=True)
        if pv.provider_of(section, values.values) == pv.NO_BACKUP:
            return answer(False, "No backup voice is chosen")
        keys = pv.plan_keys(form, values.values, current, pv.JOB_IDS[job].sections)
        errors = values.errors + keys.errors
        if not errors:
            cfg, errors = pv.test_config(doc, keys.values, self.cfg.path)
        if errors:
            return answer(False, "Not tested. Fix these first: " + "; ".join(self._labelled(errors)))
        typed = next((value for name, _, value in keys.save if name == section), None)
        checks = self.checks.with_config(pv.with_typed_key(cfg, section, typed))
        result = await run_in_threadpool(checks.run, pv.TEST_KINDS[section])
        return answer(result.ok, result.message)

    def _labelled(self, errors: list[str]) -> list[str]:
        """The texts of provider errors by field label, with the fix (`pv.label_errors`), for a page or answer that
        shows them as a list."""
        return [e.text for e in pv.label_errors(errors, pv.placeholders(self.cfg))]

    def _provider_job(self, request: Request) -> str:
        job = request.path_params["job"]
        if job not in pv.JOB_IDS:
            raise HTTPException(404, "No such provider card")
        return job

    def _file_values(self) -> dict[str, str]:
        """The provider fields of config.toml as written ({} when it cannot be read: the save reports why)."""
        try:
            _, doc = ce.read_document(self.cfg.path)
        except ce.EditError:
            return {}
        return pv.file_values(doc)

    # --- first-run setup (A2, web/setup.py): the same write rules as Settings

    async def setup(self, request: Request) -> Response:
        saved = SETUP_NOTES.get(request.query_params.get("saved") or "")
        example = request.query_params.get("example")
        return self._setup_page(request, saved=saved, example=example if example in init_files.EXAMPLE_SETS else None)

    def _setup_page(
        self,
        request: Request,
        *,
        status: int = 200,
        saved: str | None = None,
        form: str | None = None,
        errors: tuple[str, ...] | list[str] = (),
        example: str | None = None,
        copied: list[str] | None = None,
        profile: str | None = None,
        check: dict | None = None,
        provider_values: dict[str, str] | None = None,
    ) -> Response:
        """The setup page. `check` is the result of "Test and list models"; `provider_values` keeps a refused
        provider form (without any value that looks like a key)."""
        state = su.setup_state(self.cfg)
        profile_file = _read_text(self.cfg.data_dir / "profile.md")
        example = example or "generic"
        prefilled = False
        if profile is None:
            profile = profile_file
            if profile is None:  # no profile yet: the chosen example, saved only when the user saves it
                name = init_files.EXAMPLE_SETS[example][0]
                profile = _read_text(examples_dir() / name) or ""
                prefilled = True
        try:
            raw, doc = ce.read_document(self.cfg.path)
        except ce.EditError as e:
            config_error, sha, values = str(e), "", {}
        else:
            config_error, sha, values = None, ce.file_sha(raw), pv.safe_to_show(pv.file_values(doc))
        return self.render(
            request,
            "setup.html",
            "settings",
            "Set up",
            status=status,
            state=state,
            saved=saved,
            form=form,
            errors=tuple(errors),
            examples=su.EXAMPLES,
            example=example,
            copied=copied,
            has_profile=profile_file is not None,
            has_sources=(self.cfg.data_dir / "sources.json").exists(),
            profile=profile,
            prefilled=prefilled,
            areas=[a.id for a in self.cfg.digest.areas],
            config_error=config_error,
            sha=sha,
            sha_field=pv.SHA_FIELD,
            text=self.cfg.text,
            values=values,
            providers=self._provider_form(
                provider_values,
                sha,
                read_only=self._providers_locked(request),
                admin=self._is_admin(request),
            ),
            setup_fields=su.SETUP_FIELDS,
            provider_label=pv.provider_label("text", pv.config_values(self.cfg, "text")),
            uses_api=self.cfg.text.method in API_TEXT_METHODS,
            task_models=su.own_task_models(self.cfg),
            locked=self._providers_locked(request),
            local_port=self.cfg.server.local_port,
            check=check,
        )

    async def setup_example(self, request: Request) -> Response:
        """Copy the chosen example profile and sources into the data folder (the copy step of `init`: a file that
        exists is kept, never overwritten)."""
        example = _field(await _form(request), "example")
        if example not in init_files.EXAMPLE_SETS:
            raise HTTPException(400, "example must be one of " + ", ".join(init_files.EXAMPLE_SETS))
        try:
            report = init_files.copy_examples(ensure_data_dir(self.cfg), example, examples_dir())
        except (init_files.InitError, OSError) as e:
            errors = e.errors if isinstance(e, init_files.InitError) else [f"could not copy ({e.strerror or e})"]
            return self._setup_page(request, status=500, form="example", errors=errors, example=example)
        copied = [f"Copied {p.name}" for p in report.written] + [
            f"Kept {p.name}: it already exists (edit it below or in Settings)" for p in report.kept
        ]
        return self._setup_page(request, example=example, copied=copied)

    async def setup_profile(self, request: Request) -> Response:
        text = _field(await _form(request), "profile")
        result = st.check_profile(text, self.cfg)
        if result.errors:
            return self._setup_page(request, status=400, form="profile", errors=result.errors, profile=text)
        st.write_text(self.cfg.data_dir / "profile.md", text)
        return RedirectResponse("/setup?saved=profile#profile-h", status_code=303)

    async def setup_provider(self, request: Request) -> Response:
        """Save `[text]` from the Provider block of Settings (`su.provider_values`: the provider, its server and the
        key) with the same write rules. The main path is the write-only API key field (`secret.text`, saved encrypted
        for the provider's server); a key file or key variable is under Advanced. The model is picked in the next
        step, from the provider's list. The "Apply" button (`action=apply`, no JS) shows the fields of the chosen
        provider and writes nothing."""
        locked = self._provider_edit_lock(request)
        form = await _form(request)
        sha = (form.get(pv.SHA_FIELD) or [""])[0]
        apply = (form.get("action") or [""])[0] == "apply"
        try:
            _, doc = ce.read_document(self.cfg.path)
        except ce.EditError as e:
            return self._setup_page(request, status=400, form="provider", errors=[str(e)])
        values, key_form, errors = su.provider_values(form, pv.file_values(doc), check=not apply)

        def page(errors: list[str], status: int = 400) -> Response:
            return self._setup_page(
                request,
                status=status,
                form="provider",
                errors=self._labelled(errors),
                provider_values=pv.safe_to_show(values),
            )

        if locked == "confirm":
            return page([CONFIRM_PROVIDERS], status=403)
        if apply:
            return page([], status=200)
        # called on the event loop like the Settings save: no await between its hash check and its write
        errors, changed, keys = self._write_providers(sha, values, key_form, "text", errors)
        if errors:
            return page(errors)
        note = "provider" if changed or keys else "provider-same"
        return RedirectResponse(f"/setup?saved={note}#model-h", status_code=303)

    async def setup_check(self, request: Request) -> Response:
        """The provider "Test" and the model list of the saved `[text]` together (both free: no model call, no
        quota). The key goes only in a request header and is never shown."""
        await _form(request)  # a form with the token, like the other setup forms
        result = await run_in_threadpool(self.checks.run, "text")
        check: dict[str, Any] = {"ok": result.ok, "message": result.message, "models": None, "list_error": None}
        target, _ = ml.section_target(self.cfg, "text") or (None, ())
        if target is not None:
            try:
                found = await run_in_threadpool(self.model_lists.fetch, target)
            except ml.ListError as e:
                check["list_error"] = str(e)
            else:
                check.update(models=list(found.ids), source=found.source, note=found.note)
        return self._setup_page(request, check=check)

    async def setup_model(self, request: Request) -> Response:
        """Save the `[text]` model. It must be in the provider's list; only when the list cannot be fetched is a
        typed model taken (the run then says if it is wrong)."""
        locked = self._provider_edit_lock(request)
        form = await _form(request)
        model = _field(form, "model").strip()
        sha = (form.get(pv.SHA_FIELD) or [""])[0]
        if locked == "confirm":
            return self._setup_page(request, status=403, form="model", errors=[CONFIRM_PROVIDERS])
        if not model:
            return self._setup_page(request, status=400, form="model", errors=["Choose a model"])
        target, _ = ml.section_target(self.cfg, "text") or (None, ())
        ids: tuple[str, ...] = ()
        if target is not None:
            try:
                ids = (await run_in_threadpool(self.model_lists.fetch, target)).ids
            except ml.ListError:
                ids = ()  # no list: the typed model is taken
        if ids and model not in ids:
            return self._setup_page(
                request, status=400, form="model", errors=[f"{model} is not in the provider's list; choose one"]
            )
        try:
            _, doc = ce.read_document(self.cfg.path)
        except ce.EditError as e:
            return self._setup_page(request, status=400, form="model", errors=[str(e)])
        values = pv.file_values(doc)
        others = [m.strip() for m in values["text.models"].splitlines() if m.strip() and m.strip() != model]
        values["text.model"] = model
        # with a list, keep only the models it names; without one (the fetch failed), keep the others as they are
        values["text.models"] = "\n".join([model, *(m for m in others if not ids or m in ids)])
        errors, changed, _ = self._write_providers(sha, values, {}, "text")  # on the event loop, like the Settings save
        if errors:
            return self._setup_page(request, status=400, form="model", errors=self._labelled(errors))
        return RedirectResponse(f"/setup?saved={'model' if changed else 'model-same'}#model-h", status_code=303)

    # --- source finder (spec section 10)

    async def find_sources(self, request: Request) -> Response:
        """The "Find sources" confirm page: what is sent, the worst case, and the start form."""
        sources_file = _read_text(self.cfg.data_dir / "sources.json")
        with self._read_db() as conn:
            known = _safe(lambda: len(finder_proposals.known(conn)), 0) if conn else 0
        return self.render(
            request,
            "find_sources.html",
            "settings",
            "Find sources",
            finder=self.cfg.source_finder,
            estimate=finder_estimate.estimate(self.cfg.source_finder),
            sources_check=st.check_sources(sources_file) if sources_file is not None else None,
            profile_missing=not (_read_text(self.cfg.data_dir / "profile.md") or "").strip(),
            known_proposals=known,
            running=self.runner.running(),
        )

    async def search_estimate(self, request: Request) -> Response:
        """`GET /api/search/estimate`: the worst case of the web searches of one digest run (local, no network)."""
        return JSONResponse(self._search_estimate().as_dict())

    async def sources_estimate(self, request: Request) -> Response:
        """`GET /api/sources/estimate`: the worst case of one source finder job (local, no network call)."""
        return JSONResponse(finder_estimate.estimate(self.cfg.source_finder).as_dict())

    async def accept_proposal(self, request: Request) -> Response:
        """Add a pending proposal's feed to sources.json in the chosen section, then mark it accepted."""
        proposal_id = check_proposal_id(request.path_params["proposal_id"])
        section = _field(await _form(request), "section")
        with self._db() as conn:
            proposal = finder_proposals.get(conn, proposal_id)
            if proposal is None or proposal.status != "proposed" or not proposal.feed_url:
                raise HTTPException(404, "No pending proposal with this id")
            try:
                add_feed(self.cfg.data_dir / "sources.json", url=proposal.feed_url, name=proposal.name, section=section)
            except AcceptError as e:
                return self._settings_page(request, status=400, form="proposals", errors=(str(e),))
            finder_proposals.decide(conn, proposal_id, "accepted", self._stamp())
        return RedirectResponse("/settings/sources?saved=accepted#proposals", status_code=303)

    async def reject_proposal(self, request: Request) -> Response:
        """Mark a pending proposal rejected: its URL is never proposed again."""
        proposal_id = check_proposal_id(request.path_params["proposal_id"])
        await _form(request)  # a form with the token, like the other settings forms
        with self._db() as conn:
            if not finder_proposals.decide(conn, proposal_id, "rejected", self._stamp()):
                raise HTTPException(404, "No pending proposal with this id")
        return RedirectResponse("/settings/sources?saved=rejected#proposals", status_code=303)

    def _stamp(self) -> str:
        return dt.datetime.now(self.tz).isoformat(timespec="seconds")

    def _current_prefs(self) -> prefs_store.Prefs:
        with self._read_db() as conn:
            return _safe(lambda: prefs_store.load_prefs(conn, self.cfg), None) or prefs_store.load_prefs(None, self.cfg)

    async def about(self, request: Request) -> Response:
        return self.render(request, "about.html", "about", "About", tracks=music_lib.BUNDLED)

    # --- radio (spec 5, 6 and 7: player, episode audio, estimate)

    def _episode(self, run_id: str) -> views.Episode | None:
        data = self.store.episode(run_id)
        if data is None:
            return None
        script = _read_json(self.store.run_dir(run_id) / "radio" / "script.json")
        return views.episode(run_id, data, script if isinstance(script, dict) else None, self.tz)

    @contextlib.contextmanager
    def _quota_db(self) -> Iterator[sqlite3.Connection]:
        """A connection the TTS quota counter can read: the database read-only, or an empty one in memory when
        there is no database yet (nothing was used then, and a page never creates app.db)."""
        with self._read_db() as conn:
            if conn is not None:
                yield conn
                return
        mem = db.connect(Path(":memory:"))
        try:
            yield mem
        finally:
            mem.close()

    def radio_estimate_for(
        self, run_id: str, *, rewrite_script: bool = False, section: str | None = None
    ) -> tuple[radio.RadioEstimate | None, str | None]:
        """The estimate of a radio job on this run, or None and the reason it cannot be made. No network call."""
        try:
            with self._quota_db() as conn:
                provider = self.runner.tts_provider(self.cfg, conn)
                return radio.estimate(self.cfg, run_id, provider, rewrite_script=rewrite_script, section=section), None
        except (RadioError, TtsError) as e:
            return None, str(e)
        except sqlite3.Error as e:
            log.warning("quota read failed: %s", e)
            return None, "the TTS quota cannot be read"

    async def radio_estimate(self, request: Request) -> Response:
        """`GET /api/radio/estimate?run_id=&rewrite_script=1&section=`: requests, minutes, cost, quota left."""
        q = request.query_params
        run_id = q.get("run_id") or ""
        if not RUN_ID.fullmatch(run_id):
            raise HTTPException(400, "bad run_id")
        if self.store.digest(run_id) is None:
            raise HTTPException(404, "No digest for this run")
        section = q.get("section") or None
        if section is not None:
            section = check_section_id(section, status=400)
        rewrite = _flag(q.get("rewrite_script"))
        if not self.cfg.radio.enabled:
            return JSONResponse({"error": radio.RADIO_OFF}, status_code=400)
        est, error = await run_in_threadpool(self.radio_estimate_for, run_id, rewrite_script=rewrite, section=section)
        if est is None:
            return JSONResponse({"error": error}, status_code=400)
        return JSONResponse(est.as_dict())

    async def radio_index(self, request: Request) -> Response:
        """The "Radio" page: every episode, and the runs that can get one. `?run=<id>` opens that run's player
        (the "Make radio" form of the run page)."""
        wanted = request.query_params.get("run")
        if wanted:
            return RedirectResponse(f"/r/{check_run_id(wanted)}/radio", status_code=303)
        episodes, candidates = [], []
        for run_id in self.store.run_ids():  # an older run keeps its episode, but cannot get a new one
            ep = self._episode(run_id)
            if ep is not None:
                episodes.append(ep)
            elif is_current(self.store.digest(run_id)):
                candidates.append({"run_id": run_id, "title": views.run_title(run_id, self.tz)})
        return self.render(
            request, "radio.html", "radio", "Radio", episodes=episodes, candidates=candidates[:RECENT_RUNS]
        )

    async def player(self, request: Request) -> Response:
        """The radio player of one run (spec 6): the episode, its chapters and script, the music credit, the
        dropped text warning with "Regenerate section", and the estimates the job buttons show first."""
        run_id = check_run_id(request.path_params["run_id"])
        if self.store.digest(run_id) is None:
            raise HTTPException(404, "No digest for this run")
        current = self.store.files(run_id) is not None  # an older run keeps its episode, but cannot get a new one
        ep = self._episode(run_id)
        script = _read_json(self.store.run_dir(run_id) / "radio" / "script.json")
        has_script = isinstance(script, dict)
        estimates: dict[str, Any] = {}
        error = None
        if current and self.cfg.radio.enabled:
            main, error = await run_in_threadpool(self.radio_estimate_for, run_id)
            estimates["main"] = main
            if has_script:
                estimates["rewrite"], _ = await run_in_threadpool(self.radio_estimate_for, run_id, rewrite_script=True)
            for chapter in ep.dropped if ep else ():
                found, _ = await run_in_threadpool(self.radio_estimate_for, run_id, section=chapter.id)
                estimates[f"section:{chapter.id}"] = found
        # Try again also when every section is cached: it then only joins and mixes again, which costs no quota
        # (a Rewrite script that failed in join or mix).
        show_retry = (
            ep is not None
            and has_script
            and _newer(
                self.store.run_dir(run_id) / "radio" / "script.json",
                self.store.run_dir(run_id) / "radio" / "episode.json",
            )
        )
        return self.render(
            request,
            "player.html",
            "radio",
            "Radio",
            run_id=run_id,
            heading=views.day_heading(views.run_datetime(run_id, self.tz)),
            current=current,
            episode=ep,
            has_script=has_script,
            show_retry=show_retry,
            estimates=estimates,
            estimate_error=error,
            running=self.runner.running(),
            doc_title=f"{ep.title if ep else 'Radio'} · News Digest",
        )

    async def media(self, request: Request) -> Response:
        """`GET /media/{run_id}/episode.mp3`, with HTTP Range support (seeking in the player)."""
        run_id = check_run_id(request.path_params["run_id"])
        path = self.store.run_dir(run_id) / "radio" / "episode.mp3"
        if not path.is_file():
            raise HTTPException(404, "No episode for this run")
        return FileResponse(path, media_type="audio/mpeg", headers={"cache-control": "no-cache"})

    # --- jobs (spec 5 and 6: run page, start, state, SSE log, cancel)

    async def jobs_page(self, request: Request, error: str | None = None, status: int = 200) -> Response:
        running = self.runner.running()  # first: it marks a stale `running` row failed
        jobs = self.runner.recent()
        shown: Job | None = None
        wanted = request.query_params.get("job")
        if wanted:
            shown = self.runner.get(check_job_id(wanted))
            if shown is None:
                raise HTTPException(404, "No such job")
        shown = shown or running or (jobs[0] if jobs else None)
        current = self._job_view(shown) if shown else None
        return self.render(
            request,
            "jobs.html",
            "run",
            "Run",
            status=status,
            error=error,
            shown_job=current,  # not "current": that name is the active sidebar item (render)
            running=running,
            jobs=[self._job_row(j) for j in jobs],
            models=self.cfg.text.models,
            default_model=self.runner.default_model(),
            search_estimate=self._search_estimate(),
            radio_runs=[
                {"run_id": run_id, "title": views.run_title(run_id, self.tz)}
                for run_id, _ in self.store.digests()[:RECENT_JOB_RUNS]
            ],
        )

    async def start_job(self, request: Request) -> Response:
        form = _is_form(request)
        try:
            body = await _job_body(request, form)
            kind = body.get("kind")
            if not isinstance(kind, str):
                raise JobError("kind is required", 400)
            if kind == "radio":
                job = self.runner.start(kind, "manual", **_radio_fields(body, form))
            elif kind == "source_finder":
                confirm = body.get("confirm")
                if not (confirm is True or (form and _flag(confirm))):
                    raise JobError("confirm the estimate first (confirm: true); the Find sources page shows it", 400)
                job = self.runner.start(kind, "manual")
            else:
                window, model = body.get("window"), body.get("model")
                if not all(v is None or isinstance(v, str) for v in (window, model)):
                    raise JobError("window and model must be strings", 400)
                job = self.runner.start(kind, "manual", window=window or None, model=model or None)
        except JobError as e:
            if form:
                return await self.jobs_page(request, error=str(e), status=e.status)
            return JSONResponse({"error": str(e)}, status_code=e.status)
        if form:
            return RedirectResponse(f"/run?job={job.id}", status_code=303)
        return JSONResponse(self._job_json(job), status_code=201)

    async def job_state(self, request: Request) -> Response:
        job = self._job_or_404(request)
        return JSONResponse(self._job_json(job))

    async def cancel_job(self, request: Request) -> Response:
        job = self._job_or_404(request)
        form = _is_form(request)
        try:
            job = self.runner.cancel(job.id)
        except JobError as e:
            if form:
                return await self.jobs_page(request, error=str(e), status=e.status)
            return JSONResponse({"error": str(e)}, status_code=e.status)
        if form:
            return RedirectResponse(f"/run?job={job.id}", status_code=303)
        return JSONResponse(self._job_json(job), status_code=202)

    async def job_events(self, request: Request) -> Response:
        """SSE stream of the job's event file. Each message has `id` = its line number, so a reconnect
        (`Last-Event-ID`) or `?after=N` (the lines the page already shows) goes on from there. The stream ends
        with an `end` event that carries the job state."""
        job = self._job_or_404(request)
        after = _int_or_zero(request.headers.get("last-event-id") or request.query_params.get("after"))
        reader = EventReader(self.runner.events_file(job), after=after)

        async def stream():
            quiet = 0.0
            yield "retry: 2000\n\n"
            while True:
                state = self.runner.get(job.id) or job
                lines = await asyncio.to_thread(reader.read_new)
                for n, event in lines:
                    yield _sse(json.dumps(_event_json(event), ensure_ascii=False), event_id=n)
                if state.final:
                    yield _sse(json.dumps(self._job_json(state)), event="end")
                    return
                if self.runner.stopping.is_set():  # the app stops: uvicorn waits for open responses
                    return
                if lines:
                    quiet = 0.0
                elif quiet >= SSE_KEEPALIVE_S:
                    quiet = 0.0
                    yield ": keep-alive\n\n"
                await asyncio.sleep(SSE_POLL_S)
                quiet += SSE_POLL_S

        headers = {"cache-control": "no-store", "x-accel-buffering": "no"}
        return StreamingResponse(stream(), media_type="text/event-stream", headers=headers)

    def _job_or_404(self, request: Request) -> Job:
        job = self.runner.get(check_job_id(request.path_params["job_id"]))
        if job is None:
            raise HTTPException(404, "No such job")
        return job

    def _job_json(self, job: Job) -> dict:
        return {**job.as_dict(), "events_url": f"/api/jobs/{job.id}/events"}

    def _job_row(self, job: Job) -> dict:
        tz = self.views.tz
        label = KIND_LABELS.get(job.kind, job.kind.capitalize())
        title = label + (f" · {views.run_title(job.run_id, tz)}" if job.run_id else "")
        meta = [TRIGGER_LABELS.get(job.trigger, job.trigger)]
        took = _duration(job.started_at, job.ended_at)
        if took:
            meta.append(took)
        return {"job": job, "title": title, "meta": meta}

    def _job_view(self, job: Job) -> dict:
        events = [e for _, e in read_events(self.cfg.data_dir, job)]
        lines = [_event_json(e) for e in events]
        has_digest = job.status == "ok" and job.run_id is not None and self.store.digest(job.run_id) is not None
        has_episode = job.kind == "radio" and job.run_id is not None and self._episode(job.run_id) is not None
        return {
            **self._job_row(job),
            "stages": stage_states(job.kind, job.status, events),
            "lines": lines,
            "line_count": len(events),
            "live": job.status == "running",
            "can_cancel": self.runner.is_active(job.id),
            "has_digest": has_digest,
            "has_episode": has_episode,
            "has_proposals": job.kind == "source_finder" and job.status == "ok",
        }

    async def error(self, request: Request, exc: Exception) -> Response:
        status = exc.status_code if isinstance(exc, HTTPException) else 500
        detail = exc.detail if isinstance(exc, HTTPException) else "Something went wrong"
        if status == 500:
            log.exception("error on %s", request.url.path, exc_info=exc)
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": detail}, status_code=status)
        if is_login_mode(request.scope) and request_session(request) is None:
            # the error page shows the menu and the latest digest's areas: not for a visitor who is not logged in
            return PlainTextResponse(f"{detail}\n", status_code=status)
        return self.render(request, "error.html", "", "Error", status=status, code=status, detail=detail)


TRIGGER_LABELS = {"manual": "Started here", "schedule": "Scheduled", "cli": "news-digest run"}


def _is_form(request: Request) -> bool:
    ctype = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return ctype == "application/x-www-form-urlencoded"


async def _job_body(request: Request, form: bool) -> dict:
    """The fields of a job request: a JSON object, or a form (the run page works without JS)."""
    body = await request.body()
    if len(body) > MAX_JSON_BODY:
        raise JobError("request body too large", 413)
    if form:
        fields = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
        return {k: v[0] for k, v in fields.items() if len(v) == 1 and k != "token"}
    try:
        data = json.loads(body or b"null")
    except ValueError as e:
        raise JobError("the body must be a JSON object", 400) from e
    if not isinstance(data, dict):
        raise JobError("the body must be a JSON object", 400)
    return data


def _flag(value: Any) -> bool:
    """A true/false job option from JSON (a boolean) or a form ("1", "true" or "on")."""
    if isinstance(value, bool):
        return value
    return isinstance(value, str) and value.lower() in ("1", "true", "on")


def _radio_fields(body: dict, form: bool) -> dict:
    """The options of a radio job: `run_id`, `rewrite_script` and `section` (Regenerate section)."""
    run_id, section, rewrite = body.get("run_id"), body.get("section"), body.get("rewrite_script", False)
    if not isinstance(run_id, str) or not run_id:
        raise JobError("a radio job needs the run_id of a run", 400)
    if section is not None and not isinstance(section, str):
        raise JobError("section must be a section id", 400)
    if not form and not isinstance(rewrite, bool):
        raise JobError("rewrite_script must be true or false", 400)
    return {"run_id": run_id, "rewrite_script": _flag(rewrite), "section": section or None}


def _newer(a: Path, b: Path) -> bool:
    """Was file `a` changed after file `b`?"""
    try:
        return a.stat().st_mtime_ns > b.stat().st_mtime_ns
    except OSError:
        return False


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _event_json(event: dict) -> dict:
    """What the page gets for one event: its kind, time, log text and (for a stage) the stage id."""
    out = {"type": str(event.get("type", "")), "ts": str(event.get("ts", "")), "text": event_text(event)}
    for key in ("stage", "status"):
        if isinstance(event.get(key), str):
            out[key] = event[key]
    out["time"] = out["ts"][11:19]
    return out


def _sse(data: str, *, event: str | None = None, event_id: int | None = None) -> str:
    head = (f"id: {event_id}\n" if event_id is not None else "") + (f"event: {event}\n" if event else "")
    return head + "".join(f"data: {line}\n" for line in data.splitlines() or [""]) + "\n"


def _int_or_zero(value: str | None) -> int:
    return int(value) if value and value.isdigit() and len(value) < 10 else 0


def _duration(start: str | None, end: str | None) -> str:
    try:
        seconds = int((dt.datetime.fromisoformat(end) - dt.datetime.fromisoformat(start)).total_seconds())
    except (TypeError, ValueError):
        return ""
    if seconds < 0:
        return ""
    return f"{seconds // 60} min {seconds % 60} s" if seconds >= 60 else f"{seconds} s"


RTL_LANGUAGES = frozenset({"ar", "fa", "he", "ur"})
WINDOW_CHOICES = (("24h", "Last 24 hours"), ("48h", "Last 48 hours"), ("7d", "Last 7 days"))


def window_choices(default: str) -> tuple[tuple[str, str], ...]:
    """The usual windows, plus the configured one when it is not among them."""
    if any(value == default for value, _ in WINDOW_CHOICES):
        return WINDOW_CHOICES
    hours = int(default[:-1]) * (24 if default.endswith("d") else 1)
    return (*WINDOW_CHOICES, (default, views.window_label(hours).capitalize()))


def _run_meta(row: dict) -> list[views.Stat]:
    meta = []
    method = " · ".join(str(x) for x in (row.get("method"), row.get("model")) if x)
    if method:
        meta.append(views.Stat(method))
    if isinstance(row.get("items"), int):
        meta.append(views.Stat(views.plural(row["items"], "item")))
    if row.get("feed_errors"):
        meta.append(
            views.Stat(views.plural(row["feed_errors"], "feed error"), href=views.feed_errors_href(row["run_id"]))
        )
    if views.money(row.get("cost_usd")):
        meta.append(views.Stat(views.money(row.get("cost_usd"))))
    return meta


def _safe(read: Any, default: Any) -> Any:
    """A page read from SQLite; a broken or older database shows the default instead of an error page."""
    try:
        return read()
    except sqlite3.Error as e:
        log.warning("database read failed: %s", e)
        return default


async def _json_body(request: Request) -> dict:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(415, "Content-Type must be application/json")
    body = await _body(request, MAX_JSON_BODY)
    try:
        data = json.loads(body)
    except ValueError:
        raise HTTPException(400, "The body is not valid JSON") from None
    if not isinstance(data, dict):
        raise HTTPException(400, "The body must be a JSON object")
    return data


async def _form(request: Request) -> dict[str, list[str]]:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/x-www-form-urlencoded":
        raise HTTPException(415, "Content-Type must be application/x-www-form-urlencoded")
    body = await _body(request, MAX_FORM_BODY)
    try:
        return parse_qs(body.decode("ascii"), keep_blank_values=True, encoding="utf-8", errors="strict")
    except UnicodeError:
        raise HTTPException(400, "The form is not valid UTF-8") from None


async def _body(request: Request, limit: int) -> bytes:
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(413, "Request body too large")
        chunks.append(chunk)
    return b"".join(chunks)


def _field(form: dict[str, list[str]], name: str) -> str:
    values = form.get(name)
    if not values or len(values) != 1:
        raise HTTPException(400, f"The form needs one {name} field")
    return values[0].replace("\r\n", "\n")


def _submitted_prefs(form: dict[str, list[str]], current: prefs_store.Prefs) -> prefs_store.Prefs:
    """The refused form's values as shown again (each one is only displayed, never saved)."""

    def one(name: str, default: str) -> str:
        values = form.get(name) or []
        return values[0] if len(values) == 1 else default

    return prefs_store.Prefs(
        window=one("window", current.window),
        schedule_enabled=one("schedule_enabled", "") == "on",
        schedule_time=one("schedule_time", current.schedule_time),
        radio_auto=one("radio_auto", "") == "on",
        music=one("music", current.music),
        muted_sources=current.muted_sources,
        muted_topics=current.muted_topics,
    )


def _form_lines(form: dict[str, list[str]], name: str) -> tuple[str, ...]:
    """A refused textarea's lines as shown again (only displayed, never saved)."""
    values = form.get(name) or []
    text = values[0] if len(values) == 1 else ""
    return tuple(x for x in text.splitlines() if x.strip())


def _find_item(digest: views.Digest, key: str) -> tuple[str, str, str] | None:
    """(area id, headline, source) of the section item with this feedback key."""
    for section in digest.sections:
        for item in section.items:
            if item.feedback_key == key:
                return section.id, item.headline, item.source
    return None


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


# Page URLs that were renamed: the old ones answer with a permanent redirect, so phone bookmarks still work.
MOVED_PAGES = {"/runs": "/archive", "/jobs": "/run"}


def _moved(new: str) -> Callable[[Request], Any]:
    """A handler that sends a renamed page to its new URL with the same query string (308, permanent)."""

    async def redirect(request: Request) -> Response:
        query = request.url.query
        return RedirectResponse(new + (f"?{query}" if query else ""), status_code=308)

    return redirect


def static_dir() -> Path:
    return Path(str(resources.files("news_digest.web") / "static"))


MANIFEST_TYPE = "application/manifest+json"


async def manifest(request: Request) -> Response:
    """`GET /manifest.webmanifest`: the web app manifest (add to home screen, spec 6). It is served by this route,
    not from /static, so its content type is always `application/manifest+json` (a guess from the file name
    depends on the system's MIME tables). It passes the security layer like every other request."""
    path = Path(str(resources.files("news_digest.web") / "manifest.webmanifest"))
    return FileResponse(path, media_type=MANIFEST_TYPE)


async def healthz(request: Request) -> Response:
    """`GET /healthz`: "ok" for a container health check. No login needed, and it says nothing else."""
    return PlainTextResponse("ok\n")


def make_gate(cfg: Config) -> Gate:
    """The login-mode state: the accounts store in its one place, cookie settings and trusted proxies."""
    return Gate(
        Accounts(accounts_db_path(cfg.data_dir)),
        secure_cookies=cfg.server.secure_cookies,
        trusted_proxies=parse_networks(cfg.server.trusted_proxies),
    )


def create_app(cfg: Config, token: str, runner: JobRunner | None = None, gate: Gate | None = None) -> Starlette:
    """The page routes (without the security layer: wrap it with `SecurityMiddleware` per listener). In login mode
    the login and account routes are added; `gate` is made from the config when not given."""
    if cfg.server.remote_access == "login" and gate is None:
        gate = make_gate(cfg)
    handlers = App(cfg, token, runner, gate if cfg.server.remote_access == "login" else None)
    routes = [
        Route("/", handlers.home),
        Route("/archive", handlers.archive),
        Route("/r/{run_id}", handlers.digest),
        Route("/r/{run_id}/radio", handlers.player),
        Route("/r/{run_id}/feed-errors", handlers.feed_errors),
        Route("/radio", handlers.radio_index),
        Route("/media/{run_id}/episode.mp3", handlers.media),
        Route("/api/radio/estimate", handlers.radio_estimate),
        Route("/stories", handlers.stories),
        Route("/story/{slug}", handlers.story),
        Route("/search", handlers.search),
        Route("/settings", handlers.settings),
        Route("/settings/{tab}", handlers.settings),
        Route("/setup", handlers.setup),
        Route("/setup/example", handlers.setup_example, methods=["POST"]),
        Route("/setup/profile", handlers.setup_profile, methods=["POST"]),
        Route("/setup/provider", handlers.setup_provider, methods=["POST"]),
        Route("/setup/check", handlers.setup_check, methods=["POST"]),
        Route("/setup/model", handlers.setup_model, methods=["POST"]),
        Route("/settings/prefs", handlers.save_prefs, methods=["POST"]),
        Route("/settings/mutes", handlers.save_mutes, methods=["POST"]),
        Route("/settings/profile", handlers.save_profile, methods=["POST"]),
        Route("/settings/sources", handlers.save_sources, methods=["POST"]),
        Route("/settings/sources/mute", handlers.mute_source, methods=["POST"]),
        Route("/settings/sources/unmute", handlers.unmute_source, methods=["POST"]),
        Route("/settings/providers/{job}", handlers.save_providers, methods=["POST"]),
        Route("/settings/providers/{job}/test", handlers.test_provider_form, methods=["POST"]),
        Route("/settings/sources/find", handlers.find_sources),
        Route("/settings/sources/proposals/{proposal_id}/accept", handlers.accept_proposal, methods=["POST"]),
        Route("/settings/sources/proposals/{proposal_id}/reject", handlers.reject_proposal, methods=["POST"]),
        Route("/api/sources/estimate", handlers.sources_estimate),
        Route("/api/search/estimate", handlers.search_estimate),
        Route("/api/feedback", handlers.feedback, methods=["POST"]),
        Route("/api/feedback/{event_id}/undo", handlers.feedback_undo, methods=["POST"]),
        Route("/api/prefs/mute", handlers.mute, methods=["POST"]),
        Route("/api/providers/test", handlers.provider_test, methods=["POST"]),
        Route("/api/providers/models", handlers.provider_models, methods=["POST"]),
        Route("/about", handlers.about),
        Route("/run", handlers.jobs_page),
        Route("/api/jobs", handlers.start_job, methods=["POST"]),
        Route("/api/jobs/{job_id}", handlers.job_state),
        Route("/api/jobs/{job_id}/events", handlers.job_events),
        Route("/api/jobs/{job_id}/cancel", handlers.cancel_job, methods=["POST"]),
        Route("/manifest.webmanifest", manifest),
        Route("/healthz", healthz),
        Mount("/static", app=StaticFiles(directory=static_dir()), name="static"),
        *(Route(old, _moved(new)) for old, new in MOVED_PAGES.items()),
    ]
    if handlers.gate is not None:
        auth = AuthPages(handlers, handlers.gate)
        routes += [
            Route("/login", auth.login_form, methods=["GET"]),
            Route("/login", auth.login, methods=["POST"]),
            Route("/logout", auth.logout, methods=["POST"]),
            Route("/account", auth.account),
            Route("/account/password", auth.change_password, methods=["POST"]),
            Route("/account/sessions/revoke-others", auth.revoke_others, methods=["POST"]),
            Route("/account/confirm", auth.confirm_form, methods=["GET"]),
            Route("/account/confirm", auth.confirm, methods=["POST"]),
        ]
    app = Starlette(routes=routes, exception_handlers={HTTPException: handlers.error, Exception: handlers.error})
    app.state.handlers = handlers
    return app


def listener_apps(
    cfg: Config,
    token: str,
    tailscale: TailscaleInfo | None = None,
    runner: JobRunner | None = None,
    gate: Gate | None = None,
) -> list[tuple[Listener, SecurityMiddleware]]:
    """One app wrapped in the security layer of each listener. Raises StartupError (tailscale mode, no login)."""
    if cfg.server.remote_access == "login" and gate is None:
        gate = make_gate(cfg)
    app = create_app(cfg, token, runner, gate)
    return [(lis, SecurityMiddleware(app, lis, token, gate=gate)) for lis in build_listeners(cfg.server, tailscale)]


# --- serve -------------------------------------------------------------------------------------------------


class _ListenerServer(uvicorn.Server):
    """A uvicorn server that leaves signals to `_run_servers`, which stops every listener together."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        yield


async def _run_servers(servers: list[_ListenerServer], on_stop: Callable[[], Any] | None = None) -> None:
    """Serve until SIGINT or SIGTERM. `on_stop` runs at the first signal, before the servers stop: uvicorn
    waits for open responses (a live job log), so the job must be cancelled and the logs ended first."""
    loop = asyncio.get_running_loop()

    def stop() -> None:
        if on_stop is not None and not any(server.should_exit for server in servers):
            try:
                on_stop()
            except Exception:
                log.exception("stopping the jobs failed")
        for server in servers:
            if server.should_exit:
                server.force_exit = True
            server.should_exit = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop)
    await asyncio.gather(*(server.serve() for server in servers))


def serve(cfg: Config, tailscale: TailscaleInfo | None = None, runner: JobRunner | None = None) -> None:
    """Prepare the data folder and database, then serve every listener until stopped (127.0.0.1, or `[server]
    bind` in login mode).

    Before serving, jobs left `running` by an ended app become `failed` (`JobRunner.recover`), then the
    scheduler starts (its first check is the catch-up). On stop, a running job is cancelled and waited for.
    `runner` replaces the job runner (the FakeText demo script); the command line never passes one.
    """
    if cfg.server.remote_access == "tailscale" and tailscale is None:
        tailscale = detect_tailscale(cfg.server.port)
        if not tailscale.serve_hosts:
            log.warning(
                "tailscale serve does not point to port %d; run: tailscale serve --bg %d",
                cfg.server.port,
                cfg.server.port,
            )
    token = new_token()
    runner = runner if runner is not None else JobRunner(cfg)
    apps = listener_apps(cfg, token, tailscale, runner)  # raises StartupError before anything is written
    ensure_data_dir(cfg)
    db.connect(cfg.data_dir / db.DB_NAME).close()  # runs pending migrations
    runner.recover()
    if cfg.server.remote_access == "login" and not Accounts(accounts_db_path(cfg.data_dir)).has_active_admin():
        print(
            "news-digest: login mode has no active admin yet; add one with: news-digest user add --email "
            "you@example.com --admin",
            flush=True,
        )
    servers = []
    for lis, app in apps:
        config = uvicorn.Config(
            app,
            host=lis.bind,
            port=lis.port,
            lifespan="off",
            proxy_headers=False,
            server_header=False,
            workers=1,
            log_level="info",
        )
        servers.append(_ListenerServer(config))
        if lis.require_session:
            where = "login required"
        elif lis.name == "local" or not lis.require_login:
            where = "this machine only"
        else:
            where = "Tailscale logins"
        print(f"news-digest {lis.name} listener on http://{lis.bind}:{lis.port} ({where})", flush=True)
    scheduler = Scheduler(cfg, runner)
    scheduler.start()
    try:
        asyncio.run(_run_servers(servers, on_stop=runner.shutdown))
    finally:
        scheduler.stop()
        job = runner.shutdown()
        if job is not None:
            print(f"news-digest: cancelling job {job.id} before stopping", flush=True)
            runner.wait(job.id, SHUTDOWN_WAIT_S)
