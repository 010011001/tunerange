"""HTTP surface.

Transposition is computed per request from stored pitch classes - cheap, and
it means no derived chart is ever stale. Audio renders are cached on disk,
because those are not cheap.
"""
from __future__ import annotations

import hmac
import logging
import tempfile
import asyncio
import os
from urllib.parse import unquote
from dotenv import dotenv_values
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, PositiveInt

from . import db, ingest, alignment, lyrics
from .auth import AuthConfig, UserSessions, install_auth, ORIGIN
from .private_pipeline import PrivatePipeline, PipelineError
from .cloud_metadata import CloudWriter, CloudConfig, CloudUnavailable
from .storage import R2Store, R2Config, StorageError, MAX_MEDIA_BYTES
from .config import Settings, settings as default_settings
from .ingest import IngestError
from .jobs import JobQueue, QueueFullError
from .concurrency import queued_message
from .render import (
    RenderError,
    configure_heavy_concurrency,
    render_shifted,
    shift_quality_warning,
)
from .theory.chords import format_chord
from .theory.notes import Key, format_key, parse_key
from .theory.sheet import parse_sheet, render_sheet
from .theory.transpose import transposed_chart

PACKAGE_DIR = Path(__file__).parent
logger = logging.getLogger("tunerange.app")

UPLOAD_CHUNK = 1024 * 1024
# Multipart framing adds a little to the body beyond the file itself; allow for
# it so a legitimate upload at exactly the limit is not refused on its headers.
UPLOAD_HEADROOM = 1024 * 1024


class UrlSubmission(BaseModel):
    url: str


class SongPatch(BaseModel):
    """Only the fields a request sends are applied: key_override=None means
    "clear the correction", so it must never be sent by omission."""
    key_override: str | None = None
    title: str | None = None
    position: PositiveInt | None = None


class SheetBody(BaseModel):
    text: str


class LyricsBody(BaseModel):
    text: str
    # Legacy callers may still send an LRCLIB id; explicit provider saves
    # normally happen server-side through /lyrics/find instead.
    lrclib_id: PositiveInt | None = None


class LyricsFindBody(BaseModel):
    pass


class PrivateUrlImportBody(BaseModel):
    url: str
    request_id: UUID
    rights: bool = False


class AlignmentBody(BaseModel):
    text: str
    language: str
    rights: bool = False


class PrivateRenderBody(BaseModel):
    song_id: UUID
    request_id: UUID
    semitones: int
    vocals: str = "on"


MAX_SHEET_BYTES = 64 * 1024
# A full-size sheet as JSON, escapes included, with room to spare.
MAX_JSON_BYTES = 256 * 1024


def _chart_payload(conn, song_id: int, source_key: Key | None,
                   target_key: Key | None, semitones: int | None,
                   max_semitones: int) -> dict:
    segments = db.load_chords(conn, song_id)
    if source_key is None:
        # No key means nothing to transpose from: show the chart as detected,
        # spelled in C, and say so rather than guessing.
        chart = transposed_chart(segments, Key("C", "major"))
        return {
            "target_key": None,
            "semitones": 0,
            "entries": [vars(e) for e in chart.entries],
            "audio_available": True,
            "audio_warning": None,
            "note": ("No key was detected, so the chart cannot be transposed yet. "
                     "Set the key to enable it."),
        }

    chart = transposed_chart(segments, source_key, target_key=target_key, semitones=semitones)
    audio_available = abs(chart.semitones) <= max_semitones
    return {
        "target_key": format_key(chart.target_key),
        "semitones": chart.semitones,
        "entries": [vars(e) for e in chart.entries],
        "audio_available": audio_available,
        "audio_warning": shift_quality_warning(chart.semitones) if audio_available else None,
        "note": None,
    }


def _reconcile_song_metadata(song, resolved) -> tuple[str, str]:
    """Apply the lyric resolver's cleaned orientation to stored metadata.

    The resolver matched base title/artist after stripping qualifiers and
    channel noise. If the stored pair was simply reversed, swap the display
    values so qualifiers like "(Acoustic)" stay attached to the title. Keep
    display spellings when a side already matches; only fill or correct the
    side the provider resolved.
    """
    artist = (song["artist"] or "").strip()
    track = (song["track"] or "").strip()
    query_artist = (resolved.query_artist or "").strip()
    query_title = (resolved.query_title or "").strip()
    clean_artist = ingest.clean_artist(artist).casefold()
    clean_track = ingest.clean_title(track).casefold()
    wanted_artist = query_artist.casefold()
    wanted_title = query_title.casefold()

    shown_artist = ingest.display_artist(artist) if artist else ""
    if clean_artist == wanted_artist and clean_track == wanted_title:
        return (shown_artist or query_artist), (track or query_title)
    if clean_artist == wanted_title and clean_track == wanted_artist:
        return (ingest.display_artist(track) or query_artist), (artist or query_title)
    if clean_artist == wanted_artist:
        return (shown_artist or query_artist), query_title
    if clean_track == wanted_title:
        return query_artist, (track or query_title)
    return query_artist, query_title


def create_app(settings: Settings | None = None, auth_config: AuthConfig | None = None, *, private_enabled: bool | None = None, r2_store=None) -> FastAPI:
    settings = settings or default_settings
    settings.ensure_dirs()
    configure_heavy_concurrency(settings.max_concurrency)

    # Starlette spools a multipart part over 1MB to a real file in the system
    # temp dir, which here is /tmp on the near-full NVMe. Spec section 11 says
    # scratch lives on the external disk; point Python's temp dir there so the
    # spill cannot fill the root filesystem.
    tempfile.tempdir = str(settings.work_dir)

    conn = db.connect(settings.db_path)
    db.init_schema(conn)
    db.backfill_song_metadata(conn, ingest.parse_artist_title)
    jobs = JobQueue(conn, settings)
    # The feature stays disabled until storage, privacy and queue validation
    # are complete. Explicit test instances inject a fake store.
    if private_enabled is None:
        env = dotenv_values(PACKAGE_DIR.parents[1]/'.env', interpolate=False)
        private_enabled = os.environ.get('SINGERIST_PRIVATE_UPLOADS_ENABLED',env.get('SINGERIST_PRIVATE_UPLOADS_ENABLED') or '0').lower() in ('1','true','yes')
    if r2_store is None and (private_enabled or settings.data_dir == default_settings.data_dir):
        conf=R2Config.load()
        if conf.ready: r2_store=R2Store(conf)
    live_directory=settings.data_dir.resolve()==default_settings.data_dir.resolve()
    cloud=None
    if live_directory:
        cc=CloudConfig.load()
        if cc.ready:
            candidate=CloudWriter(conn,cc)
            try:
                candidate.verify();cloud=candidate
            except CloudUnavailable:
                # The public website and existing sessions still work. The
                # new media feature cannot open without verified account checks.
                cloud=None
        if cloud is None: private_enabled=False
    allowed_users=None
    if live_directory:
        launch_env=dotenv_values(PACKAGE_DIR.parents[1]/'.env',interpolate=False)
        public=os.environ.get('SINGERIST_PRIVATE_UPLOADS_PUBLIC',launch_env.get('SINGERIST_PRIVATE_UPLOADS_PUBLIC') or '0').lower() in ('1','true','yes')
        if not public:
            allowed_users=set()
            for candidate in os.environ.get('SINGERIST_PRIVATE_UPLOADS_PILOT_USER_IDS',launch_env.get('SINGERIST_PRIVATE_UPLOADS_PILOT_USER_IDS') or '').split(','):
                try: allowed_users.add(str(UUID(candidate.strip())))
                except ValueError: pass
            if not allowed_users: private_enabled=False
    pipeline=PrivatePipeline(conn,settings,r2_store,private_enabled,cloud=cloud,allowed_users=allowed_users)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # lifespan rather than on_event: the latter is deprecated and warns.
        jobs.start()
        pipeline.start()
        if cloud: cloud.start()
        yield
        # Only close the connection once the worker has actually stopped; an
        # analysis still running would otherwise lose the database underneath
        # it. stop() reports whether the join succeeded.
        private_stopped = pipeline.stop()
        cloud_stopped = cloud.stop() if cloud else True
        if jobs.stop() and private_stopped and cloud_stopped:
            conn.close()

    # No /docs, /redoc or /openapi.json: on a public link they listed every
    # write endpoint with a form to call it.
    app = FastAPI(title="Singerist", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
    app.mount("/static", StaticFiles(directory=str(PACKAGE_DIR / "static")), name="static")

    app.state.settings = settings
    app.state.conn = conn
    app.state.jobs = jobs
    app.state.private_pipeline = pipeline
    app.state.cloud_writer = cloud
    sessions = UserSessions(settings.data_dir / "auth-sessions.db", auth_config or AuthConfig.load())
    install_auth(app, sessions)
    app.state.user_sessions = sessions

    def _is_owner(request: Request) -> bool:
        key = settings.owner_key
        given = request.headers.get("x-owner-key", "")
        return bool(key) and hmac.compare_digest(given.encode(), key.encode())

    @app.middleware("http")
    async def guard_writes(request: Request, call_next):
        """Refuse a change that is not the owner's, or a body that is too big,
        from the headers alone - before anything reads the body.

        This has to be middleware: FastAPI resolves `UploadFile = File(...)`
        as a dependency, so by the time the handler runs the multipart parser
        has already consumed the body and spooled it to disk.
        """
        if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
            return await call_next(request)
        # Signed-in users may read and transpose the existing set, but
        # every change to the set list still needs the owner key.
        if request.method == "POST" and request.url.path == "/auth/logout":
            return await call_next(request)  # dedicated route validates the canonical Origin
        if request.url.path.startswith('/api/private/'):
            if not sessions.user(request):
                return JSONResponse(status_code=401,content={'detail':'Sign in first.'})
            if request.headers.get('origin') != ORIGIN or request.url.hostname != 'singerist.com':
                return JSONResponse(status_code=403,content={'detail':'Invalid request origin.'})
            if not pipeline.can_use(sessions.user(request)) and not request.url.path.endswith('/delete'):
                return JSONResponse(status_code=503,content={'detail':'Private uploads are not enabled yet.'})
            length=request.headers.get('content-length','')
            limit=MAX_MEDIA_BYTES if request.url.path=='/api/private/imports' else MAX_JSON_BYTES
            if not length.isdigit(): return JSONResponse(status_code=411,content={'detail':'Content-Length required.'})
            if int(length)>limit: return JSONResponse(status_code=413,content={'detail':'Request too large.'})
            return await call_next(request)
        if not _is_owner(request):
            return JSONResponse(status_code=403,
                                content={"detail": "Changing the set list needs the owner key."})
        if request.method == "DELETE":
            return await call_next(request)
        declared = request.headers.get("content-length")
        if request.method == "POST" and request.url.path == "/api/songs":
            limit = settings.max_upload_bytes
            if declared and declared.isdigit() and int(declared) > limit + UPLOAD_HEADROOM:
                return JSONResponse(
                    status_code=413,
                    content={"detail": f"That upload is larger than "
                                       f"{limit // (1024 * 1024)} MB."},
                )
            return await call_next(request)

        # Every other body is JSON, which is read whole into memory, so it is
        # refused from its declared length - and refused outright when it
        # declares none, since then nothing can be checked before reading.
        if not (declared and declared.isdigit()):
            return JSONResponse(status_code=411,
                                content={"detail": "A request body needs a Content-Length."})
        if int(declared) > MAX_JSON_BYTES:
            return JSONResponse(status_code=413,
                                content={"detail": "That request is too large."})
        return await call_next(request)

    @app.middleware("http")
    async def guard_workspace(request: Request, call_next):
        # The guest page is a marketing page, not a public render API.
        # Retain key-authenticated owner maintenance, but never make a new
        # Google account an owner. Fail closed if auth is unavailable.
        path = request.url.path.rstrip("/")
        protected = any(path == prefix or path.startswith(prefix + "/")
                        for prefix in ("/api/songs", "/api/jobs", "/api/transpositions", "/api/private"))
        if not protected:
            return await call_next(request)
        if request.method in ("GET", "HEAD") and not _is_owner(request) and not sessions.user(request):
            response = JSONResponse(status_code=401, content={"detail": "Sign in to access your workspace."})
        else:
            response = await call_next(request)
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["CDN-Cache-Control"] = "no-store"
        response.headers["Cloudflare-CDN-Cache-Control"] = "no-store"
        response.headers["Vary"] = "Cookie, X-Owner-Key"
        return response

    def _song_or_404(song_id: int):
        row = db.get_song(conn, song_id)
        if row is None:
            raise HTTPException(404, "No such song.")
        return row

    def _resolve_song(request: Request, external_id: str) -> int:
        # The owner key remains a separate maintenance credential. Ordinary
        # accounts can resolve only UUIDs actually linked to their session.
        if _is_owner(request):
            if external_id.isascii() and external_id.isdecimal() and len(external_id) <= 18:
                return _song_or_404(int(external_id))["id"]
        uid = sessions.user(request)
        try:
            public_id = str(UUID(external_id))
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(404, "No such song.") from None
        row = db.get_private_song(conn, uid, public_id) if uid else None
        if row is None or row["status"] == "deleted":
            raise HTTPException(404, "No such song.")
        return row["id"]

    def _external_id(request: Request, song_id: int):
        if _is_owner(request):
            return song_id
        record = db.song_ownership(conn, song_id)
        if record is None or record["user_id"] != sessions.user(request):
            raise HTTPException(404, "No such song.")
        return record["public_id"]

    def _instrumental(song_id: int, drums: str) -> Path:
        name = "instrumental.mp3" if drums == "on" else "instrumental.drumless.mp3"
        return settings.render_dir / str(song_id) / name

    def _has_drumless(row) -> bool:
        path = row["drumless_path"]
        return bool(path) and Path(path).exists()

    def asset_version() -> str:
        """A token that changes whenever the page's assets change.

        Without it a browser keeps serving the app.js it cached before the
        last deploy, and the person sees an old interface with no clue why.
        """
        newest = max(
            (p.stat().st_mtime for p in (PACKAGE_DIR / "static").glob("app*.*")),
            default=0.0,
        )
        return f"{int(newest):x}"

    # The former Singerist karaoke PWA registered /sw.js at root scope.
    # Serve a pass-through replacement at the *same* URL so stale offline
    # shells can update instead of keeping a failed (404) update forever.
    @app.get("/sw.js", include_in_schema=False)
    @app.head("/sw.js", include_in_schema=False)
    def retire_legacy_service_worker():
        return FileResponse(
            PACKAGE_DIR / "static" / "retire-legacy-sw.js",
            media_type="application/javascript",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "CDN-Cache-Control": "no-store",
                "Cloudflare-CDN-Cache-Control": "no-store",
                "Service-Worker-Allowed": "/",
            },
        )

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        response = templates.TemplateResponse(
            request, "index.html",
            {"max_semitones": settings.max_semitones,
             "asset_version": asset_version(),
             "auth_enabled": sessions.config.ready,
             "signed_in": bool(sessions.user(request)),
             "private_enabled": pipeline.can_use(sessions.user(request)),
             "auth_error": request.query_params.get("auth") in ("failed", "unavailable")},
        )
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["CDN-Cache-Control"] = "no-store"
        response.headers["Cloudflare-CDN-Cache-Control"] = "no-store"
        response.headers["Vary"] = "Cookie"
        return response

    def _accepted_job(job_id: str) -> dict:
        row = db.get_job(conn, job_id)
        status = row["status"] if row else "pending"
        result = {"job_id": job_id, "status": status, "queued": status == "pending"}
        if status == "pending":
            result["message"] = queued_message()
        return result

    @app.post("/api/songs", status_code=202)
    async def upload_song(request: Request, file: UploadFile = File(...)):
        limit = settings.max_upload_bytes
        limit_mb = limit // (1024 * 1024)

        # Refuse from the header before touching the body. Starlette's
        # multipart parser has no size limit of its own, so without this a
        # multi-gigabyte POST is written to disk before anyone checks it.
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > limit + UPLOAD_HEADROOM:
            raise HTTPException(413, f"That upload is larger than {limit_mb} MB.")

        try:
            staged = ingest.staged_upload_path(file.filename or "upload.mp3",
                                               settings.upload_dir)
        except IngestError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc

        # Stream the body to disk, counting as we go, so a single request can
        # never hold more than one chunk in memory.
        written = 0
        try:
            with staged.open("wb") as out:
                while chunk := await file.read(UPLOAD_CHUNK):
                    written += len(chunk)
                    if written > limit:
                        raise HTTPException(
                            413, f"That upload is larger than {limit_mb} MB."
                        )
                    out.write(chunk)
        except BaseException:
            staged.unlink(missing_ok=True)
            raise

        try:
            job_id = jobs.submit_staged_upload(staged, file.filename or "upload.mp3")
        except QueueFullError as exc:
            staged.unlink(missing_ok=True)
            raise HTTPException(429, str(exc)) from exc
        except IngestError as exc:
            staged.unlink(missing_ok=True)
            raise HTTPException(exc.status_code, str(exc)) from exc
        return _accepted_job(job_id)

    @app.post("/api/songs/url", status_code=202)
    def submit_url(payload: UrlSubmission):
        if not payload.url.strip():
            raise HTTPException(400, "No URL given.")
        try:
            job_id = jobs.submit_url(payload.url.strip())
        except QueueFullError as exc:
            raise HTTPException(429, str(exc)) from exc
        except IngestError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc
        return _accepted_job(job_id)

    @app.get("/api/jobs/{job_id}")
    def get_job(request: Request, job_id: str):
        row = db.get_job(conn, job_id)
        if row is None:
            raise HTTPException(404, "No such job.")
        try:
            external_id = _external_id(request, row["song_id"])
        except HTTPException:
            raise HTTPException(404, "No such job.") from None
        body = {
            "job_id": row["id"], "song_id": external_id, "status": row["status"],
            "stage": row["stage"], "progress": row["progress"], "error": row["error"],
            "queued": row["status"] == "pending",
        }
        if row["status"] == "pending":
            body["message"] = queued_message()
        return body

    @app.get("/api/songs")
    def list_songs(request: Request):
        owner = _is_owner(request)
        rows = db.list_songs(conn) if owner else [r for r in db.list_private_songs(conn, sessions.user(request)) if r["status"] != "deleted"]
        return {"songs": [
            {"id": r["id"] if owner else r["public_id"], "title": r["title"], "status": r["status"],
             "artist": r["artist"] if "artist" in r.keys() else None,
             "track": r["track"] if "track" in r.keys() else None,
             "duration_s": r["duration_s"], "position": r["position"],
             "detected_key": r["detected_key"], "key_override": r["key_override"]}
            for r in rows
        ]}

    @app.get("/api/songs/{song_id}")
    def get_song(request: Request, song_id: str):
        song_id = _resolve_song(request, song_id)
        row = _song_or_404(song_id)
        effective = db.effective_key(conn, song_id)
        private_media = bool(db.song_ownership(conn, song_id))
        instrumental = all(_instrumental(song_id, d).is_file() for d in ("on", "off"))
        if private_media:
            instrumental = pipeline.instrumental_available(song_id) or instrumental
        return {
            "id": _external_id(request, song_id), "title": row["title"], "status": row["status"],
            "artist": row["artist"] if "artist" in row.keys() else None,
            "track": row["track"] if "track" in row.keys() else None,
            "duration_s": row["duration_s"], "position": row["position"],
            "detected_key": row["detected_key"],
            "key_confidence": row["key_confidence"],
            "key_override": row["key_override"],
            "effective_key": format_key(effective) if effective else None,
            "lyrics": row["lyrics"] or "",
            "lrclib_id": row["lrclib_id"],
            "lyrics_source": row["lyrics_source"] if "lyrics_source" in row.keys() else None,
            "lyrics_source_id": row["lyrics_source_id"] if "lyrics_source_id" in row.keys() else None,
            "lyrics_confirmed": bool(row["lyrics_confirmed"]) if "lyrics_confirmed" in row.keys() else False,
            "has_sheet": db.get_sheet(conn, song_id) is not None,
            "drumless": _has_drumless(row),
            "instrumental": instrumental,
            "private_media": private_media,
            "chart": _chart_payload(conn, song_id, effective, None, None,
                                    settings.max_semitones),
        }

    @app.patch("/api/songs/{song_id}")
    def patch_song(request: Request, song_id: str, payload: SongPatch):
        song_id = _resolve_song(request, song_id)
        _song_or_404(song_id)
        sent = payload.model_fields_set
        # Check every field before writing any, so a bad one cannot leave the
        # song half-changed.
        title = override = None
        if "title" in sent:
            title = " ".join((payload.title or "").split())
            if not 0 < len(title) <= ingest.MAX_TITLE_CHARS:
                raise HTTPException(
                    400, f"A title needs 1 to {ingest.MAX_TITLE_CHARS} characters.")
        if "key_override" in sent and payload.key_override is not None:
            try:
                override = parse_key(payload.key_override)
            except ValueError as exc:
                raise HTTPException(400, f"{payload.key_override!r} is not a key.") from exc

        if "title" in sent:
            db.set_song_title(conn, song_id, title)
        if "key_override" in sent:
            db.set_key_override(conn, song_id, override)
        if "position" in sent:
            db.set_song_position(conn, song_id, payload.position)
        effective = db.effective_key(conn, song_id)
        return {"effective_key": format_key(effective) if effective else None}

    @app.get("/api/songs/{song_id}/chords")
    def get_chords(request: Request, song_id: str, target_key: str | None = None, semitones: int | None = None):
        song_id = _resolve_song(request, song_id)
        _song_or_404(song_id)
        parsed_target = None
        if target_key:
            try:
                parsed_target = parse_key(target_key)
            except ValueError as exc:
                raise HTTPException(400, f"{target_key!r} is not a key.") from exc
        if not parsed_target and semitones is not None and abs(semitones) > 11:
            raise HTTPException(400, "Choose a shift within 11 semitones.")
        chart = _chart_payload(conn, song_id, db.effective_key(conn, song_id),
                               parsed_target, semitones, settings.max_semitones)
        if chart["semitones"] and chart["target_key"]:
            chart["transposition_id"] = db.transposition_id(conn, song_id, chart["semitones"])
        return chart

    @app.put("/api/songs/{song_id}/sheet")
    def put_sheet(request: Request, song_id: str, payload: SheetBody):
        song_id = _resolve_song(request, song_id)
        _song_or_404(song_id)
        text = payload.text
        if not text.strip():
            raise HTTPException(400, "That sheet is empty.")
        if len(text.encode("utf-8")) > MAX_SHEET_BYTES:
            raise HTTPException(413, "That sheet is larger than 64 KB.")

        db.save_sheet(conn, song_id, text)

        # Cross-check against what the audio said. Two independent sources
        # agreeing is evidence; where they differ is where a human should look.
        # Read from the parse, not the rendering, so a layout bug can never
        # hide a chord from this check.
        key = db.effective_key(conn, song_id) or Key("C", "major")
        rows = parse_sheet(text)
        pasted = {format_chord(pc.chord, key)
                  for row in rows for pc in row.chords if not pc.chord.is_no_chord}
        detected = {
            format_chord(seg.chord, key)
            for seg in db.load_chords(conn, song_id)
            if not seg.chord.is_no_chord
        }
        return {
            "saved": True,
            # Spec 11: a sheet with no line read as chords is accepted, but the
            # response must say so - it will never change key.
            "chord_lines": sum(1 for row in rows if row.chords),
            "sheet_only": sorted(pasted - detected),
            "detected_only": sorted(detected - pasted),
        }

    @app.get("/api/songs/{song_id}/sheet")
    def read_sheet(request: Request, song_id: str, target_key: str | None = None,
                   semitones: int | None = None):
        song_id = _resolve_song(request, song_id)
        _song_or_404(song_id)
        text = db.get_sheet(conn, song_id)
        if text is None:
            aligned = pipeline.aligned_result(song_id)
            if aligned is None:
                raise HTTPException(404, "That song has no chord sheet yet.")

        parsed_target = None
        if target_key:
            try:
                parsed_target = parse_key(target_key)
            except ValueError as exc:
                raise HTTPException(400, f"{target_key!r} is not a key.") from exc

        source = db.effective_key(conn, song_id)
        if text is None:
            chart = _chart_payload(conn, song_id, source, parsed_target, semitones, settings.max_semitones)
            return {"target_key": chart["target_key"], "semitones": chart["semitones"],
                    "rows": alignment.sheet_rows(aligned, chart["entries"]), "aligned": True}
        if source is None:
            # Nothing to transpose from; show it exactly as written.
            sheet = render_sheet(parse_sheet(text), Key("C", "major"))
            target_name, shift = None, 0
        else:
            sheet = render_sheet(parse_sheet(text), source,
                                 target_key=parsed_target, semitones=semitones)
            target_name, shift = format_key(sheet.target_key), sheet.semitones

        return {
            "target_key": target_name,
            "semitones": shift,
            "rows": [
                {"kind": row.kind,
                 "chunks": [{"chord": c.chord, "text": c.text} for c in row.chunks]}
                for row in sheet.rows
            ],
        }

    @app.delete("/api/songs/{song_id}/sheet")
    def remove_sheet(request: Request, song_id: str):
        song_id = _resolve_song(request, song_id)
        _song_or_404(song_id)
        db.delete_sheet(conn, song_id)
        return {"deleted": song_id}

    def _drumless_audio(row, semitones: int):
        """The song without its drums: made from its drumless version exactly
        as a key of the full mix is made from the original."""
        song_id = row["id"]
        if not _has_drumless(row):
            raise HTTPException(409, "No drumless version of this song yet.")
        source = Path(row["drumless_path"])
        name = f"{row['title']} (no drums)"
        if semitones == 0:
            return FileResponse(source, filename=f"{name}.mp3")
        cached = db.find_drumless_render(conn, song_id, semitones)
        if cached and Path(cached).exists():
            return FileResponse(cached, filename=f"{name} {semitones:+d}.mp3")
        try:
            out = render_shifted(source, settings.render_dir / str(song_id), semitones)
        except RenderError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc
        db.cache_drumless_render(conn, song_id, semitones, str(out))
        return FileResponse(out, filename=f"{name} {semitones:+d}.mp3")

    @app.get("/api/songs/{song_id}/audio")
    def get_audio(request: Request, song_id: str, semitones: int = 0, drums: str = "on", vocals: str = "on"):
        internal_id = _resolve_song(request, song_id)
        if db.song_ownership(conn,internal_id) and not _is_owner(request):
            if drums!='on': raise HTTPException(400,'Private mix not available.')
            if vocals not in ('on','off'): raise HTTPException(400,'vocals must be on or off.')
            if abs(semitones)>settings.max_semitones: raise HTTPException(400,'Unsupported key shift.')
            path,variant=pipeline.audio_path(sessions.user(request),song_id,semitones,vocals)
            row=_song_or_404(internal_id)
            suffix=path.suffix
            if vocals=='off':
                shift=f" {semitones:+d}" if semitones else ""
                filename=f"{row['title']} (instrumental){shift}{suffix}"
            elif semitones:
                filename=f"{row['title']} {semitones:+d}{suffix}"
            else:
                filename=f"{row['title']}{suffix}"
            media_type={'mp3':'audio/mpeg','wav':'audio/wav','m4a':'audio/mp4','flac':'audio/flac'}.get(
                suffix.lstrip('.').lower()
            )
            response=FileResponse(path, filename=filename, media_type=media_type,
                                  headers={'Referrer-Policy':'no-referrer'})
            if variant: response.headers['X-Transposition-Id']=variant
            return response
        response = _audio_impl(internal_id, semitones, drums, vocals)
        if semitones:
            variant = db.transposition_id(conn, internal_id, semitones, drums, vocals)
            if variant:
                response.headers["X-Transposition-Id"] = variant
        return response

    def _audio_impl(song_id: int, semitones: int, drums: str, vocals: str):
        row = _song_or_404(song_id)
        if vocals not in ("on", "off"):
            raise HTTPException(400, "vocals must be on or off.")
        if drums not in ("on", "off"):
            raise HTTPException(400, "drums must be on or off.")
        if abs(semitones) > settings.max_semitones:
            raise HTTPException(
                400,
                f"Audio can only be shifted by up to {settings.max_semitones} semitones.",
            )
        if not row["original_path"]:
            raise HTTPException(409, "That song has no audio yet.")
        if vocals == "off":
            source = _instrumental(song_id, drums)
            if not source.is_file() or (drums == "off" and not _has_drumless(row)):
                raise HTTPException(409, "No instrumental version for this mix yet.")
            # render_shifted caches by source stem, independently of the full mix.
            try:
                audio = render_shifted(source, source.parent, semitones) if semitones else source
            except RenderError as exc:
                raise HTTPException(exc.status_code, str(exc)) from exc
            mix = "instrumental" if drums == "on" else "instrumental, no drums"
            shift = f" {semitones:+d}" if semitones else ""
            return FileResponse(audio, filename=f"{row['title']} ({mix}){shift}.mp3")
        if drums == "off":
            return _drumless_audio(row, semitones)

        if semitones == 0:
            return FileResponse(row["original_path"], filename=f"{row['title']}.mp3")

        cached = db.find_render(conn, song_id, semitones)
        if cached and Path(cached).exists():
            return FileResponse(cached, filename=f"{row['title']} {semitones:+d}.mp3")

        try:
            out = render_shifted(Path(row["original_path"]),
                                 settings.render_dir / str(song_id), semitones)
        except RenderError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc
        db.cache_render(conn, song_id, semitones, str(out))
        return FileResponse(out, filename=f"{row['title']} {semitones:+d}.mp3")

    @app.exception_handler(PipelineError)
    async def handle_pipeline_error(request,exc):
        return JSONResponse(status_code=exc.status,content={'detail':str(exc)})

    @app.exception_handler(StorageError)
    async def handle_storage_error(request,exc):
        return JSONResponse(status_code=503,content={'detail':'Private storage temporarily unavailable.'})

    def _queue_alignment_after_lyrics(user, song, text):
        """Best-effort automatic force-sync after lyrics are saved.

        Lyrics stay usable even when the model, media or quota is unavailable.
        The browser also asks for alignment, and the pipeline de-duplicates a
        same-text request, so either path is safe.
        """
        if not text or not text.strip():
            return None
        # A pasted/imported chord sheet is the source of truth; automatic
        # alignment must not replace or compete with it.
        if db.get_sheet(conn, song["id"]) is not None:
            return None
        try:
            ownership = db.song_ownership(conn, song["id"])
            if not ownership:
                return None
            return pipeline.reserve_alignment(
                user, ownership["public_id"], text, "auto", True
            )
        except (PipelineError, ValueError) as exc:
            logger.info("Automatic alignment was not queued: %s", exc)
            return None

    @app.put("/api/private/songs/{song_id}/lyrics")
    def put_lyrics(request: Request, song_id: UUID, payload: LyricsBody):
        user = sessions.user(request)
        song = db.get_private_song(conn, user, str(song_id))
        if not song or song["status"] == "deleted":
            raise HTTPException(404, "No such song.")
        text = payload.text.strip()
        if len(text.encode("utf-8")) > MAX_SHEET_BYTES:
            raise HTTPException(413, "Lyrics must be 64 KB or less.")
        source = "lrclib" if payload.lrclib_id and text else None
        source_id = str(payload.lrclib_id) if payload.lrclib_id and text else None
        old_text = song["lyrics"] or ""
        if not db.save_lyrics(conn, song["id"], text, payload.lrclib_id,
                              source=source, source_id=source_id, confirmed=True):
            raise HTTPException(409, "Wait until the song is ready.")
        # Changing or removing words invalidates any earlier timing result and
        # cancels its queued work, so stale chords can never be served.
        if text != old_text or not text:
            pipeline.invalidate_alignment(user, song["public_id"],
                                          "Lyrics changed." if text else None)
        if text:
            _queue_alignment_after_lyrics(user, song, text)
        return {"lyrics": text, "lrclib_id": payload.lrclib_id,
                "source": source, "source_id": source_id}

    @app.post("/api/private/songs/{song_id}/lyrics/find")
    def find_lyrics_for_song(request: Request, song_id: UUID,
                             payload: LyricsFindBody | None = None):
        """Find and save validated plain lyrics, cleaning search metadata.

        Provider timestamps are discarded; chord placement remains the local
        aligner's job. Once saved, lyrics are reused without another lookup.
        """
        user = sessions.user(request)
        song = db.get_private_song(conn, user, str(song_id))
        if not song or song["status"] == "deleted":
            raise HTTPException(404, "No such song.")
        if song["lyrics"] and song["lyrics"].strip():
            return {
                "found": True, "reused": True, "lyrics": song["lyrics"],
                "source": song["lyrics_source"] if "lyrics_source" in song.keys() else None,
                "source_id": song["lyrics_source_id"] if "lyrics_source_id" in song.keys() else None,
                "lrclib_id": song["lrclib_id"],
                "artist": song["artist"], "track": song["track"],
            }
        if song["status"] != "ready":
            raise HTTPException(409, "Wait until the song is ready.")
        resolved = lyrics.find_lyrics(
            song["title"] or "", song["artist"] or "", song["track"] or "",
            song["duration_s"],
        )
        if resolved is None:
            return {"found": False, "reused": False, "lyrics": "",
                    "source": None, "source_id": None, "lrclib_id": None,
                    "artist": song["artist"], "track": song["track"]}
        candidate = resolved.candidate
        source = candidate.source
        source_id = candidate.source_id or None
        lrclib_id = (int(source_id)
                     if source == "lrclib" and source_id and source_id.isdigit()
                     else None)
        if not db.save_lyrics(conn, song["id"], candidate.text, lrclib_id,
                              source=source, source_id=source_id, confirmed=True):
            raise HTTPException(409, "Wait until the song is ready.")
        pipeline.invalidate_alignment(user, song["public_id"],
                                      "Lyrics changed.")
        artist, track = _reconcile_song_metadata(song, resolved)
        if artist != (song["artist"] or "") or track != (song["track"] or ""):
            db.set_song_artist_track(conn, song["id"], artist, track)
        _queue_alignment_after_lyrics(user, song, candidate.text)
        return {
            "found": True, "reused": False, "lyrics": candidate.text,
            "source": source, "source_id": source_id, "lrclib_id": lrclib_id,
            "artist": artist, "track": track,
        }

    @app.get("/api/private/songs/{song_id}/alignment")
    def private_alignment_status(request: Request, song_id: UUID):
        return pipeline.alignment_view(sessions.user(request), str(song_id))

    @app.post("/api/private/songs/{song_id}/alignment", status_code=202)
    def private_alignment_start(request: Request, song_id: UUID, payload: AlignmentBody):
        return pipeline.reserve_alignment(sessions.user(request), str(song_id), payload.text, payload.language, payload.rights)

    @app.post("/api/private/songs/{song_id}/alignment/remove")
    def private_alignment_remove(request: Request, song_id: UUID):
        return pipeline.remove_alignment(sessions.user(request), str(song_id))

    @app.post('/api/private/imports',status_code=202)
    async def private_import(request:Request):
        if request.headers.get('x-media-rights')!='confirmed': raise HTTPException(400,'Confirm permission to process this audio.')
        user=sessions.user(request)
        try:
            request_id=str(UUID(request.headers.get('x-request-id','')))
            filename=unquote(request.headers.get('x-file-name',''))
            if len(filename)>255: raise ValueError()
            length=int(request.headers['content-length'])
        except (ValueError,KeyError): raise HTTPException(400,'Invalid upload metadata.') from None
        task,new=pipeline.reserve_import(user,request_id,filename,length)
        if not new: return pipeline.task_view(user,task['id'])
        path=pipeline.stage_path(task);count=0
        try:
            async with asyncio.timeout(180):
                fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
                with os.fdopen(fd,'wb') as out:
                    async for chunk in request.stream():
                        count+=len(chunk)
                        if count>length or count>MAX_MEDIA_BYTES: raise PipelineError('Upload exceeds declared size.',413)
                        out.write(chunk)
            if count!=length: raise PipelineError('Upload incomplete.',400)
            pipeline.queue_import(task)
        except TimeoutError:
            path.unlink(missing_ok=True);pipeline.fail(task,'Upload interrupted. No quota charged.');raise HTTPException(408,'Upload timed out.') from None
        except PipelineError as exc:
            path.unlink(missing_ok=True);pipeline.fail(task,str(exc));raise
        except BaseException:
            path.unlink(missing_ok=True);pipeline.fail(task,'Upload interrupted. No quota charged.');raise
        return pipeline.task_view(user,task['id'])

    @app.post('/api/private/urls',status_code=202)
    def private_url_import(request:Request,payload:PrivateUrlImportBody):
        if not payload.rights and request.headers.get('x-media-rights')!='confirmed':
            raise HTTPException(400,'Confirm permission to process this audio.')
        user=sessions.user(request)
        task,new=pipeline.reserve_url(user,str(payload.request_id),payload.url)
        return pipeline.task_view(user,task['id'])

    @app.post('/api/private/renders',status_code=202)
    def private_render(request:Request,payload:PrivateRenderBody):
        return pipeline.reserve_render(sessions.user(request),str(payload.song_id),payload.semitones,str(payload.request_id),payload.vocals)

    @app.get('/api/private/tasks')
    def private_active_tasks(request:Request):
        return {"tasks":pipeline.active_tasks(sessions.user(request))}

    @app.get('/api/private/tasks/{task_id}')
    def private_task(request:Request,task_id:UUID):
        return pipeline.task_view(sessions.user(request),str(task_id))

    @app.get('/api/private/usage')
    def private_usage(request:Request):
        return pipeline.usage(sessions.user(request))

    @app.post('/api/private/songs/{song_id}/delete')
    def private_delete(request:Request,song_id:UUID):
        return pipeline.delete_private(sessions.user(request),str(song_id))

    # Admin access is intentionally opt-in. A normal user, including the first
    # registrant, never automatically gains operator privileges.
    admin_ids=set()
    admin_env=dotenv_values(PACKAGE_DIR.parents[1]/'.env',interpolate=False)
    for candidate in os.environ.get('SINGERIST_ADMIN_USER_IDS',admin_env.get('SINGERIST_ADMIN_USER_IDS') or '').split(','):
        try:admin_ids.add(str(UUID(candidate.strip())))
        except ValueError:pass

    def _is_admin(request):
        return _is_owner(request) or sessions.user(request) in admin_ids

    @app.get('/admin',response_class=HTMLResponse,include_in_schema=False)
    def admin_dashboard(request:Request):
        if not _is_admin(request): raise HTTPException(404,'Not found.')
        response=templates.TemplateResponse(request,'admin.html',{'metrics':pipeline.metrics(),'enabled':pipeline.enabled,'asset_version':asset_version()})
        response.headers['Cache-Control']='private, no-store';response.headers['Cloudflare-CDN-Cache-Control']='no-store'
        return response

    @app.get('/api/private/admin/metrics')
    def private_metrics(request:Request):
        if not _is_admin(request): raise HTTPException(404,'Not found.')
        return {**pipeline.metrics(),'metadata_connected':cloud is not None,'metadata_schema_ready':bool(cloud and cloud.schema_ready),'metadata_last_sync':cloud.last_ok if cloud else None}

    @app.get("/api/transpositions/{transpose_id}")
    def get_transposition(request: Request, transpose_id: str):
        try:
            transpose_id = str(UUID(transpose_id))
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(404, "No such transposition.") from None
        row = db.get_private_transposition(conn, sessions.user(request), transpose_id)
        if row is None:
            raise HTTPException(404, "No such transposition.")
        return dict(row)

    @app.post("/api/songs/{song_id}/drumless", status_code=202)
    def queue_drumless(request: Request, song_id: str):
        song_id = _resolve_song(request, song_id)
        row = _song_or_404(song_id)
        if db.has_active_drumless_job(conn, song_id):
            raise HTTPException(409, "Drums are already being removed from that song.")
        if _has_drumless(row):
            return JSONResponse({"drumless": True})              # 200: nothing to do
        original = row["original_path"]
        if row["status"] != "ready" or not original or not Path(original).exists():
            raise HTTPException(
                409, "That song has no playable audio to remove the drums from.")
        try:
            job_id = jobs.submit_drumless(song_id)
        except QueueFullError as exc:
            raise HTTPException(429, str(exc)) from exc
        return _accepted_job(job_id)

    @app.delete("/api/songs/{song_id}/drumless")
    def take_down_drumless(request: Request, song_id: str):
        """Take a drumless version down - say it sounds wrong - so nobody
        rehearses against it. The full mix is untouched."""
        song_id = _resolve_song(request, song_id)
        row = _song_or_404(song_id)
        if db.has_active_drumless_job(conn, song_id):
            raise HTTPException(
                409, "Drums are being removed from that song; try again once it is done.")
        for path in db.list_drumless_renders(conn, song_id):
            Path(path).unlink(missing_ok=True)
        if row["drumless_path"]:
            Path(row["drumless_path"]).unlink(missing_ok=True)
        db.set_drumless(conn, song_id, None)
        return {"drumless": False}

    @app.delete("/api/songs/{song_id}")
    def delete_song(request: Request, song_id: str):
        song_id = _resolve_song(request, song_id)
        row = _song_or_404(song_id)
        for key in ("original_path", "analysis_path", "drumless_path"):
            if row[key]:
                Path(row[key]).unlink(missing_ok=True)
        render_dir = settings.render_dir / str(song_id)
        if render_dir.exists():
            for f in render_dir.iterdir():
                f.unlink(missing_ok=True)
            render_dir.rmdir()
        db.delete_song(conn, song_id)
        return {"deleted": song_id}

    return app



def __getattr__(name: str):
    """Build the served app on first use, not at import.

    uvicorn loads `tunerange.app:app`, which lands here once. Importing this
    module - as every test does, for `create_app` - must not open the real
    database, migrate it, or reconcile its jobs.
    """
    if name == "app":
        built = create_app()
        globals()["app"] = built
        return built
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
