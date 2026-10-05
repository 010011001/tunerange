"""HTTP surface.

Transposition is computed per request from stored pitch classes - cheap, and
it means no derived chart is ever stale. Audio renders are cached on disk,
because those are not cheap.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from . import db
from .config import Settings, settings as default_settings
from .ingest import IngestError
from .jobs import JobQueue, QueueFullError
from .render import RenderError, render_shifted, shift_quality_warning
from .theory.notes import Key, format_key, parse_key
from .theory.transpose import transposed_chart

PACKAGE_DIR = Path(__file__).parent


class UrlSubmission(BaseModel):
    url: str


class KeyPatch(BaseModel):
    key_override: str | None = None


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

    conn = db.connect(settings.db_path)
    db.init_schema(conn)
    jobs = JobQueue(conn, settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # lifespan rather than on_event: the latter is deprecated and warns.
        jobs.start()
        yield
        jobs.stop()
        conn.close()

    app = FastAPI(title="WeddingSong", lifespan=lifespan)
    templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
    app.mount("/static", StaticFiles(directory=str(PACKAGE_DIR / "static")), name="static")

    app.state.settings = settings
    app.state.conn = conn
    app.state.jobs = jobs

    def _song_or_404(song_id: int):
        row = db.get_song(conn, song_id)
        if row is None:
            raise HTTPException(404, "No such song.")
        return row

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        return templates.TemplateResponse(
            request, "index.html", {"max_semitones": settings.max_semitones}
        )

    @app.post("/api/songs", status_code=202)
    async def upload_song(file: UploadFile = File(...)):
        data = await file.read()
        try:
            job_id = jobs.submit_upload(data, file.filename or "upload.mp3")
        except QueueFullError as exc:
            raise HTTPException(429, str(exc)) from exc
        except IngestError as exc:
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
             "duration_s": r["duration_s"],
             "detected_key": r["detected_key"], "key_override": r["key_override"]}
            for r in db.list_songs(conn)
        ]}

    @app.get("/api/songs/{song_id}")
    def get_song(song_id: int):
        row = _song_or_404(song_id)
        effective = db.effective_key(conn, song_id)
        return {
            "id": row["id"], "title": row["title"], "status": row["status"],
            "duration_s": row["duration_s"],
            "detected_key": row["detected_key"],
            "key_confidence": row["key_confidence"],
            "key_override": row["key_override"],
            "effective_key": format_key(effective) if effective else None,
            "chart": _chart_payload(conn, song_id, effective, None, None,
                                    settings.max_semitones),
        }

    @app.patch("/api/songs/{song_id}")
    def patch_song(song_id: int, payload: KeyPatch):
        _song_or_404(song_id)
        if payload.key_override is None:
            db.set_key_override(conn, song_id, None)
        else:
            try:
                db.set_key_override(conn, song_id, parse_key(payload.key_override))
            except ValueError as exc:
                raise HTTPException(400, f"{payload.key_override!r} is not a key.") from exc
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

    @app.get("/api/songs/{song_id}/audio")
    def get_audio(song_id: int, semitones: int = 0):
        row = _song_or_404(song_id)
        if abs(semitones) > settings.max_semitones:
            raise HTTPException(
                400,
                f"Audio can only be shifted by up to {settings.max_semitones} semitones.",
            )
        if not row["original_path"]:
            raise HTTPException(409, "That song has no audio yet.")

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

    @app.delete("/api/songs/{song_id}")
    def delete_song(song_id: int):
        row = _song_or_404(song_id)
        for key in ("original_path", "analysis_path"):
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


app = create_app()
