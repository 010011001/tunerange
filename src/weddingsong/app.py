"""HTTP surface.

Transposition is computed per request from stored pitch classes - cheap, and
it means no derived chart is ever stale. Audio renders are cached on disk,
because those are not cheap.
"""
from __future__ import annotations

import hmac
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, PositiveInt

from . import db, ingest
from .config import Settings, settings as default_settings
from .ingest import IngestError
from .jobs import JobQueue, QueueFullError
from .render import RenderError, render_shifted, shift_quality_warning
from .theory.chords import format_chord
from .theory.notes import Key, format_key, parse_key
from .theory.sheet import parse_sheet, render_sheet
from .theory.transpose import transposed_chart

PACKAGE_DIR = Path(__file__).parent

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


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or default_settings
    settings.ensure_dirs()

    # Starlette spools a multipart part over 1MB to a real file in the system
    # temp dir, which here is /tmp on the near-full NVMe. Spec section 11 says
    # scratch lives on the external disk; point Python's temp dir there so the
    # spill cannot fill the root filesystem.
    tempfile.tempdir = str(settings.work_dir)

    conn = db.connect(settings.db_path)
    db.init_schema(conn)
    jobs = JobQueue(conn, settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # lifespan rather than on_event: the latter is deprecated and warns.
        jobs.start()
        yield
        # Only close the connection once the worker has actually stopped; an
        # analysis still running would otherwise lose the database underneath
        # it. stop() reports whether the join succeeded.
        if jobs.stop():
            conn.close()

    # No /docs, /redoc or /openapi.json: on a public link they listed every
    # write endpoint with a form to call it.
    app = FastAPI(title="WeddingSong", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
    app.mount("/static", StaticFiles(directory=str(PACKAGE_DIR / "static")), name="static")

    app.state.settings = settings
    app.state.conn = conn
    app.state.jobs = jobs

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
        # The public page is read-only (the owner's choice, 2026-10-06):
        # anyone with the link can read, change key and listen, but every
        # change to the set list needs the owner key.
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

    def _song_or_404(song_id: int):
        row = db.get_song(conn, song_id)
        if row is None:
            raise HTTPException(404, "No such song.")
        return row

    def _has_drumless(row) -> bool:
        path = row["drumless_path"]
        return bool(path) and Path(path).exists()

    def asset_version() -> str:
        """A token that changes whenever the page's assets change.

        Without it a browser keeps serving the app.js it cached before the
        last deploy, and the person sees an old interface with no clue why.
        """
        newest = max(
            (p.stat().st_mtime for p in (PACKAGE_DIR / "static").glob("app.*")),
            default=0.0,
        )
        return f"{int(newest):x}"

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        return templates.TemplateResponse(
            request, "index.html",
            {"max_semitones": settings.max_semitones,
             "asset_version": asset_version()},
        )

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
        return {"job_id": job_id}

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
        return {"job_id": job_id}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str):
        row = db.get_job(conn, job_id)
        if row is None:
            raise HTTPException(404, "No such job.")
        return {
            "job_id": row["id"], "song_id": row["song_id"], "status": row["status"],
            "stage": row["stage"], "progress": row["progress"], "error": row["error"],
        }

    @app.get("/api/songs")
    def list_songs():
        return {"songs": [
            {"id": r["id"], "title": r["title"], "status": r["status"],
             "duration_s": r["duration_s"], "position": r["position"],
             "detected_key": r["detected_key"], "key_override": r["key_override"]}
            for r in db.list_songs(conn)
        ]}

    @app.get("/api/songs/{song_id}")
    def get_song(song_id: int):
        row = _song_or_404(song_id)
        effective = db.effective_key(conn, song_id)
        return {
            "id": row["id"], "title": row["title"], "status": row["status"],
            "duration_s": row["duration_s"], "position": row["position"],
            "detected_key": row["detected_key"],
            "key_confidence": row["key_confidence"],
            "key_override": row["key_override"],
            "effective_key": format_key(effective) if effective else None,
            "has_sheet": db.get_sheet(conn, song_id) is not None,
            "drumless": _has_drumless(row),
            "chart": _chart_payload(conn, song_id, effective, None, None,
                                    settings.max_semitones),
        }

    @app.patch("/api/songs/{song_id}")
    def patch_song(song_id: int, payload: SongPatch):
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
    def get_chords(song_id: int, target_key: str | None = None, semitones: int | None = None):
        _song_or_404(song_id)
        parsed_target = None
        if target_key:
            try:
                parsed_target = parse_key(target_key)
            except ValueError as exc:
                raise HTTPException(400, f"{target_key!r} is not a key.") from exc
        return _chart_payload(conn, song_id, db.effective_key(conn, song_id),
                              parsed_target, semitones, settings.max_semitones)

    @app.put("/api/songs/{song_id}/sheet")
    def put_sheet(song_id: int, payload: SheetBody):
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
    def read_sheet(song_id: int, target_key: str | None = None,
                   semitones: int | None = None):
        _song_or_404(song_id)
        text = db.get_sheet(conn, song_id)
        if text is None:
            raise HTTPException(404, "That song has no chord sheet yet.")

        parsed_target = None
        if target_key:
            try:
                parsed_target = parse_key(target_key)
            except ValueError as exc:
                raise HTTPException(400, f"{target_key!r} is not a key.") from exc

        source = db.effective_key(conn, song_id)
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
    def remove_sheet(song_id: int):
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
    def get_audio(song_id: int, semitones: int = 0, drums: str = "on"):
        row = _song_or_404(song_id)
        if drums not in ("on", "off"):
            raise HTTPException(400, "drums must be on or off.")
        if abs(semitones) > settings.max_semitones:
            raise HTTPException(
                400,
                f"Audio can only be shifted by up to {settings.max_semitones} semitones.",
            )
        if not row["original_path"]:
            raise HTTPException(409, "That song has no audio yet.")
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

    @app.post("/api/songs/{song_id}/drumless", status_code=202)
    def queue_drumless(song_id: int):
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
        return {"job_id": job_id}

    @app.delete("/api/songs/{song_id}/drumless")
    def take_down_drumless(song_id: int):
        """Take a drumless version down - say it sounds wrong - so nobody
        rehearses against it. The full mix is untouched."""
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
    def delete_song(song_id: int):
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

    uvicorn loads `weddingsong.app:app`, which lands here once. Importing this
    module - as every test does, for `create_app` - must not open the real
    database, migrate it, or reconcile its jobs.
    """
    if name == "app":
        built = create_app()
        globals()["app"] = built
        return built
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
