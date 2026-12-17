"""Chordlyze backend API.

POST /song/request            — request or retrieve a complete song chart.
GET  /song/{id}               — song metadata, chart and processing status.
POST /analysis/submit         — authenticated, leased worker publication.
GET  /analysis/track/{id}     — saved analysis for a track (or its ISRC twin).
GET  /lyrics                  — time-synced lyrics from LRCLIB.
POST /song/{id}/songsterr     — Songsterr chart or tab lined up with the recording.
GET  /song/{id}/tab           — that guitar tab, with each bar's recording time.
GET  /library                 — the caller's songs: requested, saved or practiced.
POST/DELETE /library/{id}     — save or remove one song from the caller's list.
PUT /library/{id}/chords      — correct or restore one personal chord occurrence.
GET  /catalog                 — every chart on the server (charts are global).
POST /practice_take           — score a practice recording against the chart.
GET  /health                  — liveness.

Every endpoint except /health and the worker's /internal routes needs the
caller's Spotify access token as a Bearer header; the backend verifies it
with Spotify (see auth.py). Charts are shared; song lists are per user.

Analyses are JSON files under CACHE_DIR: track-<id>.json, isrc-<ISRC>.json,
lyrics5-<digest>.json, songsterr1-<id>.json and leased job records.
"""
from __future__ import annotations

import hashlib
import copy
import json
import math
import logging
import hmac
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Annotated, Literal

import anyio.to_thread
from fastapi import Depends, FastAPI, Form, Header, HTTPException, UploadFile, Request
from pydantic import BaseModel, Field

from .analysis.beats import track_beats, validate_tempo
from .analysis.rhythm import worker as rhythm_worker
from .analysis.difficulty import difficulty
from .analysis.chord import parse_label, parse_display
from . import corrections, tabs
from .synchronization import Sample as SyncSample, UncertainSync, align as align_samples
from .analysis.engine import AudioDecodeError, ChordSegment, merge_adjacent, recognize_audio
from .analysis.ismir import RecognitionUnavailable, close as close_recognizer
from .analysis.provenance import (ANALYSIS_VERSION, MODEL_QUALITIES, MODEL_RANK,
                                  MODEL_REVISIONS, is_current, is_playable, quality)
from .analysis.keyfinder import analyze
from .auth import current_user
from .request_limits import RequestLimits
from .song_jobs import PROVIDER_LIMIT_PAUSE, SongJobs, generation, library_lock
from .users import UserLibrary
from .lyrics_repair import repaired_entry
from .song_jobs import lyrics_fingerprint
from .lyrics_validation import has_measured_words, preserves_lyric_text, lyric_text_sha256, reviewed_lyric_catalog
from .reanalysis import (analysis_info, matches_original as reanalysis_matches, publish as publish_reanalysis,
                         recover_publication)

CACHE_DIR = Path(os.environ.get("CHORDLYZE_CACHE",
                                str(Path(__file__).resolve().parent.parent / "analysis_cache")))
CACHE_DIR.mkdir(parents=True, exist_ok=True)

@asynccontextmanager
async def lifespan(_app):
    yield
    await anyio.to_thread.run_sync(close_recognizer)
    await anyio.to_thread.run_sync(rhythm_worker.close)


app = FastAPI(title="Chordlyze", version="0.5.1", lifespan=lifespan)
app.add_middleware(RequestLimits)
logger = logging.getLogger(__name__)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "api_version": app.version,
            "release": os.environ.get("CHORDLYZE_RELEASE", "development"),
            "analysis_version": ANALYSIS_VERSION, "library_generation": generation(CACHE_DIR),
            "song_worker_online": SongJobs(CACHE_DIR).worker_online()}




def _recognize_locked(path: Path):
    """Legacy preview recognizer (internally serialized) plus beat times."""
    result = recognize_audio(path, model="madmom")
    return result, track_beats(path)


# MARK: - Saved analyses

# Both become cache file names. A Spotify track id is base-62; an ISRC is
# twelve letters and digits, sometimes written with hyphens.
TrackId = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9]+$")]
Isrc = Annotated[str, Field(max_length=15, pattern=r"^[A-Za-z0-9-]+$")]

def _track_cache_path(track_id: str) -> Path:
    safe = "".join(c for c in track_id if c.isalnum())
    return CACHE_DIR / f"track-{safe}.json"


def _isrc_cache_path(isrc: str) -> Path:
    return CACHE_DIR / f"isrc-{isrc.upper()}.json"


# Recognizers by how much of the harmony they can name. Entries saved before
# the field existed are madmom's.
_MODEL_RANK = MODEL_RANK


_quality = quality


def _read_analysis(path: Path) -> dict:
    entry = json.loads(path.read_text())
    return {**entry, "analysis_stale": not is_current(entry)}


def _write_analysis(path: Path, entry: dict) -> None:
    """Readers see either complete revision, never a partially written file."""
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        pending = Path(tmp.name)
        try:
            json.dump(entry, tmp, allow_nan=False)
            tmp.flush()
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def _save_track(track_id: str, result: dict, title: str | None, artist: str | None,
                isrc: str | None = None, artwork: str | None = None) -> bool:
    """Save under the track id (and its ISRC, when known). False when a better
    analysis is already stored: a preview never replaces a whole song, and a
    maj/min chart never replaces a large-vocabulary one."""
    with library_lock(CACHE_DIR):
        entry = dict(result)
        entry.pop("analysis_stale", None)
        entry["track_id"] = track_id
        for name, value in (("title", title), ("artist", artist), ("artwork", artwork), ("isrc", isrc)):
            if value:
                entry[name] = value
        track_path = _track_cache_path(track_id)
        if track_path.exists() and _quality(_read_analysis(track_path)) > _quality(entry):
            return False
        _write_analysis(track_path, entry)
        if isrc:
            path = _isrc_cache_path(isrc)
            if not path.exists() or _quality(_read_analysis(path)) <= _quality(entry):
                _write_analysis(path, entry)
        return True


def _cached_by_isrc(track_id: str, isrc: str | None,
                    title: str | None, artist: str | None) -> dict | None:
    """Analysis saved under the same ISRC by another track id, if any;
    re-saves it under this track_id for future direct hits."""
    if not isrc:
        return None
    path = _isrc_cache_path(isrc)
    if not path.exists():
        return None
    entry = json.loads(path.read_text())
    _save_track(track_id, entry, title or entry.get("title"),
                artist or entry.get("artist"), isrc)
    return _read_analysis(_track_cache_path(track_id))


# MARK: - iTunes preview analysis

# MARK: - Off-server submission

class SubmittedSegment(BaseModel):
    start: float = Field(ge=0, allow_inf_nan=False)
    end: float = Field(gt=0, allow_inf_nan=False)
    label: str


from .analysis.review import ChordReview, matching_review


class SubmittedAnalysis(BaseModel):
    """Chords recognized off-server (the ingest worker runs the
    large-vocabulary model on its own machine) for the server to key, score
    and store like any other analysis."""
    track_id: str
    model: str
    segments: list[SubmittedSegment]
    chord_review: list[ChordReview] | None = Field(default=None, max_length=20000)
    source: str = "youtube"
    title: str | None = None
    artist: str | None = None
    isrc: Isrc | None = None
    artwork: str | None = None
    tempo: dict | None = None
    genre: str | None = Field(default=None, max_length=100)
    analysis_version: int = Field(default=0, ge=0, le=ANALYSIS_VERSION)
    model_revision: str | None = None
    audio_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    audio_duration: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    album: str | None = None
    song_duration: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    audio_source: dict | None = None
    job_id: str | None = None
    lease: str | None = None
    library_generation: str | None = None
    prepare_lyrics: bool = False


@app.post("/analysis/submit")
def submit_analysis(body: SubmittedAnalysis, authorization: str | None = Header(default=None)) -> dict:
    # Legacy direct submissions remain available in unconfigured development
    # environments. Production only accepts a current worker lease.
    if os.environ.get("CHORDLYZE_WORKER_TOKEN"):
        _worker_authorized(authorization)
        with library_lock(CACHE_DIR):
            return _submit_analysis(body, require_lease=True)
    return _submit_analysis(body)


def _submit_analysis(body: SubmittedAnalysis, require_lease: bool = False) -> dict:
    jobs = SongJobs(CACHE_DIR)
    if require_lease and not jobs.valid_lease(body.track_id, body.job_id or "", body.lease or "",
                                            body.library_generation or ""):
        raise HTTPException(409, "analysis job was reset, expired or replaced")
    if require_lease and jobs.get(body.track_id).get('kind', 'analysis') != 'analysis':
        raise HTTPException(409, "This job cannot publish a full-song chart.")
    if body.model not in _MODEL_RANK:
        raise HTTPException(422, f"unknown model {body.model!r}")
    if body.prepare_lyrics and not body.audio_sha256:
        raise HTTPException(422, 'Lyric alignment requires the analyzed recording identity.')
    if body.analysis_version == ANALYSIS_VERSION and (
            body.model_revision != MODEL_REVISIONS[body.model]
            or body.audio_sha256 is None or body.audio_duration is None):
        raise HTTPException(422, "current analyses require matching model revision, audio hash and duration")
    if not body.segments:
        raise HTTPException(422, "no segments")
    segments: list[ChordSegment] = []
    for seg in body.segments:
        if seg.end <= seg.start:
            raise HTTPException(422, f"empty segment at {seg.start}")
        if segments and seg.start < segments[-1].end - 1e-6:
            raise HTTPException(422, f"segments overlap or are unordered at {seg.start}")
        if body.audio_duration is not None and seg.end > body.audio_duration + 1e-6:
            raise HTTPException(422, "segment extends past the analyzed audio")
        try:
            chord = parse_label(seg.label)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        segments.append(ChordSegment(seg.start, seg.end, chord.label if chord else "N"))
    result = analyze(merge_adjacent(segments))
    if body.chord_review is not None:
        try:
            result['chord_review'] = matching_review([r.model_dump() for r in body.chord_review], result['chords'])
        except ValueError as error:
            raise HTTPException(422, str(error))
    try:
        result["tempo"] = validate_tempo(body.tempo, body.audio_duration or segments[-1].end)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if body.genre:
        result["genre"] = body.genre
    result["source"] = body.source
    result["model"] = body.model
    result.update(analysis_version=body.analysis_version, model_revision=body.model_revision,
                  audio_sha256=body.audio_sha256, audio_duration=body.audio_duration)
    result.update(album=body.album, song_duration=body.song_duration or body.audio_duration,
                  audio_source=body.audio_source, library_generation=generation(CACHE_DIR))
    job = jobs.get(body.track_id) if require_lease else None
    if job and job.get('reanalysis'):
        if not body.prepare_lyrics or body.source == 'itunes_preview' or not is_current(result, 'ismir2019'):
            raise HTTPException(422, 'Reanalysis requires current full-song recognition and lyric completion.')
        path = _track_cache_path(body.track_id)
        before = json.loads(path.read_bytes()) if path.exists() else None
        if before is None or not reanalysis_matches(job, before):
            raise HTTPException(409, 'The chart or lyrics changed during reanalysis.')
        if type(before.get('analysis_version')) is int and before['analysis_version'] > ANALYSIS_VERSION:
            raise HTTPException(409, 'This chart was analyzed by a newer service version and cannot be downgraded.')
        if (segments[0].start > .1 or body.audio_duration - segments[-1].end > .1
                or any(abs(a.end - b.start) > 1e-5 for a, b in zip(segments, segments[1:]))):
            raise HTTPException(422, 'Reanalysis requires continuous coverage of the complete recording.')
        candidate = {**copy.deepcopy(before), **result}
        for name in ('track_id', 'title', 'artist', 'album', 'isrc', 'artwork', 'song_duration'):
            if name in before:
                candidate[name] = before[name]
        candidate.pop('analyzed_at', None)
        candidate.pop('analysis_stale', None)
        if reviewed_lyric_catalog(before):
            if (candidate.get('source') != 'bandcamp' or not body.audio_source
                    or body.audio_source.get('provider') != 'bandcamp'
                    or body.audio_source.get('url') != before['audio_source']['url']):
                raise HTTPException(409, 'Could not retain the reviewed artist recording and lyric source.')
            candidate['lyrics']['audio_sha256'] = candidate['audio_sha256']
            candidate['lyrics']['audio_duration'] = candidate['audio_duration']
            candidate['lyrics']['text_source']['audio_sha256'] = candidate['audio_sha256']
            if reviewed_lyric_catalog(candidate) is None:
                raise HTTPException(422, 'The reviewed artist source could not be verified for this recording.')
        staged = jobs.stage_reanalysis(body.track_id, body.job_id, body.lease, body.library_generation, candidate)
        if staged is None:
            raise HTTPException(409, 'The reanalysis lease expired before lyric alignment.')
        catalog = reviewed_lyric_catalog(candidate)
        if catalog:
            staged = {**staged, 'lyric_catalog': catalog}
        return {**candidate, 'lyrics_job': staged}
    result['analyzed_at'] = time.time()
    if not _save_track(body.track_id, result, body.title, body.artist, body.isrc,
                       artwork=body.artwork):
        raise HTTPException(409, "a better analysis is already stored for this track")
    entry = _read_analysis(_track_cache_path(body.track_id))
    if require_lease:
        if body.prepare_lyrics:
            lyric_job = jobs.begin_lyrics(body.track_id, body.job_id, body.lease, body.library_generation,
                                         entry['audio_sha256'], lyrics_fingerprint(entry.get('lyrics')))
            # Worker-only response: reuse the exact downloaded audio and lease.
            return {**entry, 'lyrics_job': lyric_job}
        jobs.finish(body.track_id, body.job_id, body.lease, body.library_generation, "ready")
    return entry


# MARK: - Complete song sheets and on-demand analysis

class SongRequest(BaseModel):
    track_id: TrackId
    title: str = Field(min_length=1, max_length=500)
    artist: str = Field(default="", max_length=500)
    album: str | None = Field(default=None, max_length=500)
    duration: float | None = Field(default=None, gt=0, le=1200, allow_inf_nan=False)
    isrc: Isrc | None = None
    artwork: str | None = None
    itunes_id: int | None = Field(default=None, gt=0)
    retry: bool = False


def _song_status(track_id: str, isrc: str | None = None, user: str | None = None) -> dict:
    jobs = SongJobs(CACHE_DIR)
    path = _track_cache_path(track_id)
    chart = _read_analysis(path) if path.exists() else _cached_by_isrc(track_id, isrc, None, None)
    # Older full-song chart shapes remain playable while fresh analysis runs.
    info = analysis_info(chart)
    ready = is_playable(chart)
    if ready:
        # Repair old malformed transcript spans on read as well as publication.
        # This leaves persisted charts, revisions and personal edits untouched.
        chart = repaired_entry(chart, CACHE_DIR) or chart
        chart = {**chart, "difficulty": difficulty(chart.get("chords") or [])}
    job = jobs.get(track_id)
    song = job["song"] if job else None
    if ready:
        song = {"track_id": track_id, "title": chart.get("title"), "artist": chart.get("artist"),
                "album": chart.get("album"), "duration": chart.get("song_duration") or chart.get("audio_duration"),
                "isrc": chart.get("isrc"), "artwork": chart.get("artwork")}
    mine = UserLibrary(CACHE_DIR, user) if user else None
    # Without an analyzed chart, a Songsterr chart lined up with this
    # recording serves instead: same chart shape, with its own lyric timing.
    entry = _songsterr_entry(track_id)
    songsterr = entry if not ready and entry is not None and "analysis" in entry else None
    if songsterr is not None:
        chart, song = {**songsterr["analysis"], "analysis_stale": False}, songsterr["song"]
        ready = True
    if ready:
        chart = corrections.apply(chart, mine.corrections(track_id) if mine else None)
    lyrics_job = None
    if songsterr is not None:
        lyrics_job = {"state": "ready", "worker_online": jobs.worker_online()}
    elif ready:
        lyrics_job = (jobs.public(job) if job and job.get('kind') == 'lyrics' else
            {"state": "ready" if chart.get('lyrics') else "missing", "worker_online": jobs.worker_online()})
    return {"song": song, "analysis": chart if ready else None,
            'analysis_info': info,
            'analysis_job': jobs.public(job) if job and (job.get('kind', 'analysis') == 'analysis' or job.get('reanalysis')) else None,
            "lyrics": (songsterr["lyrics"] if songsterr is not None else chart.get("lyrics")) if ready else None,
            "job": {"state": "ready", "worker_online": jobs.worker_online()} if ready else jobs.public(job),
            "lyrics_job": lyrics_job,
            "tab_available": _tab_fits(entry, info.get("chart_revision") if songsterr is None else None),
            "library_generation": generation(CACHE_DIR),
            "saved": mine.contains(track_id) if mine else False,
            "timing": mine.timing(track_id) if mine else None,
            "timing_revision": _timing_revision(mine.timing(track_id) if mine else None)}


@app.post("/song/request")
def request_song(body: SongRequest, user: str = Depends(current_user)) -> dict:
    """Asking for a song puts it in the caller's library, ready or not."""
    with library_lock(CACHE_DIR):
        UserLibrary(CACHE_DIR, user).add(body.track_id)
        status = _song_status(body.track_id, body.isrc, user)
        if status["analysis"] is not None and not status["analysis"]["analysis_stale"]:
            return status
        # Only an explicit request upgrades a stale chart. Keep serving it
        # throughout the upgrade, including if a recording cannot be fetched.
        SongJobs(CACHE_DIR).request(body.model_dump(exclude={"retry"}),
                                   retry=body.retry or status["analysis"] is not None)
        return _song_status(body.track_id, user=user)


@app.get("/song/{track_id}")
def song_status(track_id: str, user: str = Depends(current_user)) -> dict:
    with library_lock(CACHE_DIR):
        return _song_status(track_id, user=user)


class ReanalyzeRequest(BaseModel):
    expected_chart_revision: str = Field(pattern=r'^[0-9a-f]{64}$')


@app.post('/song/{track_id}/reanalyze')
def reanalyze_song(track_id: str, body: ReanalyzeRequest, user: str = Depends(current_user)) -> dict:
    """An explicit developer action: fresh whole-song work, retaining the old chart."""
    with library_lock(CACHE_DIR):
        path = _track_cache_path(track_id)
        if not path.exists():
            raise HTTPException(404, 'No saved chart for this song.')
        entry = json.loads(path.read_bytes())
        base = corrections.revision(entry)
        presented = corrections.apply(entry, UserLibrary(CACHE_DIR, user).corrections(track_id))['chart_revision']
        if body.expected_chart_revision not in (base, presented):
            raise HTTPException(409, 'The chart changed. Refresh the song before reanalyzing.')
        if type(entry.get('analysis_version')) is int and entry['analysis_version'] > ANALYSIS_VERSION:
            raise HTTPException(409, 'This chart was analyzed by a newer service version and cannot be downgraded.')
        jobs = SongJobs(CACHE_DIR)
        previous = jobs.get(track_id)
        if previous and previous['state'] in ('queued', 'processing'):
            return _song_status(track_id, user=user)
        song = {'track_id': track_id, 'title': entry.get('title'), 'artist': entry.get('artist') or '',
                'album': entry.get('album'), 'duration': entry.get('song_duration') or entry.get('audio_duration'),
                'isrc': entry.get('isrc'), 'artwork': entry.get('artwork')}
        if (not song['title'] or not song['artist'] or type(song['duration']) not in (float, int)
                or not math.isfinite(song['duration']) or not 0 < song['duration'] <= 1200):
            raise HTTPException(409, 'Complete song metadata is required before reanalysis.')
        jobs.request(song, retry=True, reanalysis={'chart_revision': base,
                     'lyrics_sha256': lyrics_fingerprint(entry.get('lyrics'))})
        return _song_status(track_id, user=user)


class LyricsRequest(BaseModel):
    retry: bool = False


@app.post('/song/{track_id}/lyrics/request')
def request_lyrics(track_id: str, body: LyricsRequest, user: str = Depends(current_user)) -> dict:
    """Explicit, deduplicated alignment; status reads never start provider work."""
    with library_lock(CACHE_DIR):
        path = _track_cache_path(track_id)
        if not path.exists():
            raise HTTPException(404, 'No chart for this song.')
        entry = _read_analysis(path)
        if not is_playable(entry):
            raise HTTPException(409, 'Reanalyze this song to create a compatible full chart before timing its lyrics.')
        if not entry.get('audio_sha256'):
            raise HTTPException(409, 'The original recording identity is unavailable.')
        jobs = SongJobs(CACHE_DIR)
        previous = jobs.get(track_id)
        if previous and (previous['state'] in ('queued', 'processing') or
                (previous.get('kind') == 'lyrics' and not body.retry)):
            return _song_status(track_id, user=user)
        if entry.get('lyrics') and entry['lyrics'].get('synced') and not body.retry:
            return _song_status(track_id, user=user)
        song = {'track_id': track_id, 'title': entry.get('title'), 'artist': entry.get('artist') or '',
                'album': entry.get('album'), 'duration': entry.get('song_duration') or entry.get('audio_duration'),
                'isrc': entry.get('isrc'), 'artwork': entry.get('artwork')}
        if not song['title'] or not song['duration']:
            raise HTTPException(409, 'Recording metadata is incomplete.')
        jobs.request(song, kind='lyrics', audio_sha256=entry['audio_sha256'],
                     lyrics_sha256=lyrics_fingerprint(entry.get('lyrics')),
                     download_checkpoint=previous.get('download_checkpoint') if previous else None)
        return _song_status(track_id, user=user)


def _worker_authorized(authorization: str | None) -> None:
    token = os.environ.get("CHORDLYZE_WORKER_TOKEN")
    if not token:
        raise HTTPException(503, "song worker is not configured")
    if not isinstance(authorization, str) or not hmac.compare_digest(authorization, "Bearer " + token):
        raise HTTPException(401, "worker authorization required")


@app.post("/internal/jobs/claim")
def claim_song(authorization: str | None = Header(default=None)) -> dict:
    _worker_authorized(authorization)
    with library_lock(CACHE_DIR):
        jobs = SongJobs(CACHE_DIR)
        job = jobs.claim()
        if job and job.get('reanalysis'):
            path = _track_cache_path(job['song']['track_id'])
            original = json.loads(path.read_bytes()) if path.exists() else None
            if job.get('publication'):
                if original is not None and recover_publication(CACHE_DIR, job, original):
                    return {'job': None}
                jobs.finish(job['song']['track_id'], job['id'], job['lease'], job['generation'],
                            'failed', 'An interrupted publication could not safely resume. Newer saved data was kept.')
                return {'job': None}
            if original is None or not reanalysis_matches(job, original):
                jobs.finish(job['song']['track_id'], job['id'], job['lease'], job['generation'],
                            'failed', 'The chart changed during reanalysis. Request a fresh analysis.')
                return {'job': None}
            if job.get('kind') == 'analysis' and reviewed_lyric_catalog(original):
                # Re-extract this verified artist page; no old hash/checkpoint is pinned.
                job = {**job, 'preferred_recording_source': original['audio_source']}
        # Administrative jobs queued by older tools gain recording guards when
        # first claimed. Reclaimed jobs retain their original expectations.
        if job and job.get('kind') == 'lyrics':
            path = _track_cache_path(job['song']['track_id'])
            if path.exists():
                entry = job.get('pending_chart') if job.get('reanalysis') else _read_analysis(path)
                if not isinstance(entry, dict):
                    jobs.finish(job['song']['track_id'], job['id'], job['lease'], job['generation'],
                                'failed', 'The staged reanalysis is unavailable. Request a fresh analysis.')
                    return {'job': None}
                if not job.get('expected_audio_sha256') and entry.get('audio_sha256'):
                    job = jobs.begin_lyrics(job['song']['track_id'], job['id'], job['lease'], job['generation'],
                                            entry['audio_sha256'], lyrics_fingerprint(entry.get('lyrics')))
                # Source provenance belongs to this chart, not durable job state.
                # A chart replaced after queuing must not redirect the old job.
                if (job and entry.get('audio_sha256')
                        and entry['audio_sha256'] == job.get('expected_audio_sha256')
                        and isinstance(entry.get('audio_source'), dict)):
                    job = {**job, 'recording_source': entry['audio_source']}
                    catalog = reviewed_lyric_catalog(entry)
                    if catalog and lyrics_fingerprint(entry.get('lyrics')) == job.get('expected_lyrics_sha256'):
                        job['lyric_catalog'] = catalog
        return {"job": job}


class DownloadCandidate(BaseModel):
    id: str = Field(pattern=r'^[A-Za-z0-9_-]{11}$')
    title: str = Field(max_length=500)
    channel: str = Field(max_length=500)
    duration: float = Field(gt=0, le=1203, allow_inf_nan=False)


class DownloadCheckpoint(BaseModel):
    search_run_id: str | None = Field(default=None, pattern=r'^[A-Za-z0-9_-]{1,100}$')
    run_id: str | None = Field(default=None, pattern=r'^[A-Za-z0-9_-]{1,100}$')
    video_id: str | None = Field(default=None, pattern=r'^[A-Za-z0-9_-]{11}$')
    candidate: DownloadCandidate | None = None


class WorkerUpdate(BaseModel):
    track_id: str | None = None
    job_id: str | None = None
    lease: str | None = None
    library_generation: str | None = None
    stage: str | None = None
    state: str | None = None
    download_checkpoint: DownloadCheckpoint | None = None
    error_code: str | None = None
    message: str | None = Field(default=None, max_length=300)
    instrumental: bool = False


@app.post("/internal/jobs/heartbeat")
def heartbeat_song(body: WorkerUpdate, authorization: str | None = Header(default=None)) -> dict:
    _worker_authorized(authorization)
    checkpoint = body.download_checkpoint.model_dump(exclude_none=True) if body.download_checkpoint else None
    if not SongJobs(CACHE_DIR).heartbeat(body.job_id, body.lease, body.stage, checkpoint):
        raise HTTPException(409, "job lease is no longer active")
    return {"ok": True}


@app.post("/internal/jobs/finish")
def finish_song(body: WorkerUpdate, authorization: str | None = Header(default=None)) -> dict:
    _worker_authorized(authorization)
    jobs = SongJobs(CACHE_DIR)
    current = jobs.get(body.track_id or "")
    if current and current.get('reanalysis') and body.state == 'ready':
        with library_lock(CACHE_DIR):
            current = jobs.get(body.track_id or '')
            if not jobs.valid_lease(body.track_id or '', body.job_id or '', body.lease or '', body.library_generation or ''):
                raise HTTPException(409, 'The reanalysis lease expired.')
            candidate = current.get('pending_chart')
            path = _track_cache_path(body.track_id)
            before = json.loads(path.read_bytes()) if path.exists() else None
            if not body.instrumental or not isinstance(candidate, dict):
                raise HTTPException(422, 'Reanalysis must publish measured lyrics or a verified instrumental result.')
            if before is None or not reanalysis_matches(current, before):
                raise HTTPException(409, 'The chart changed during reanalysis.')
            if any(line.get('text', '').strip() for line in (before.get('lyrics') or {}).get('lines', [])):
                raise HTTPException(422, 'An instrumental result cannot remove existing lyric text.')
            candidate = copy.deepcopy(candidate)
            candidate.update(analyzed_at=time.time(), lyrics={'lines': [], 'synced': True, 'instrumental': True,
                                                            'matched': 'instrumental'})
            publish_reanalysis(CACHE_DIR, current, before, candidate)
            return {'ok': True}
    # "queued" only hands a provider-limited job back to the queue; "ready" only
    # completes a lyrics job, since an analysis becomes ready by being published.
    allowed = {"failed", "unavailable"}
    if body.error_code == "provider_limit":
        allowed.add("queued")
    if current and current.get("kind") == "lyrics":
        allowed.add("ready")
    if body.state not in allowed:
        raise HTTPException(422, "invalid job result")
    message = ("A matching full recording could not be found. Try another edition of this song."
               if body.state == "unavailable" else "Could not finish analyzing this song. Retry to try again.")
    if body.state == "ready":
        message = body.message or "Lyrics timed."
    elif current and current.get('kind') == 'lyrics':
        message = ('Could not verify the sung words in this recording.' if body.state == 'unavailable'
                   else 'Lyric timing could not finish. Retry lyric timing.')
        if body.message:
            message = body.message
    if body.error_code in ('provider_authentication', 'provider_configuration'):
        message = 'The recording service needs attention. Please try again later.'
    elif body.error_code == 'provider_limit':
        message = ('Waiting for the recording service; it has reached its usage limit.' if body.state == "queued"
                   else 'The recording service has reached its usage limit. Please try again later.')
    elif body.error_code == 'passage_recording_mismatch':
        message = 'The recording differs from the one used for this chart. No chords were changed.'
    elif body.error_code == 'lyrics_recording_mismatch':
        message = 'The recording differs from the one used for this chart. Lyric timing was kept.'
    elif body.error_code == 'provider_timeout':
        message = 'The recording download took too long. Retry this song.'
    if not jobs.finish(body.track_id or "", body.job_id or "", body.lease or "",
                       body.library_generation or "", body.state, message,
                       not_before=time.time() + PROVIDER_LIMIT_PAUSE if body.state == "queued" else None):
        raise HTTPException(409, "job lease is no longer active")
    return {"ok": True}


class AlignedWord(BaseModel):
    time: float = Field(ge=0, allow_inf_nan=False)
    text: str = Field(min_length=1, max_length=200)
    # When the word stops sounding; absent for words the transcript did not hear.
    end: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    estimated: bool | None = None


class AlignedLine(BaseModel):
    time: float = Field(ge=0, allow_inf_nan=False)
    text: str = Field(max_length=1000)
    words: list[AlignedWord] | None = Field(default=None, max_length=200)


class AlignedLyrics(BaseModel):
    track_id: str = Field(min_length=1, max_length=200)
    library_generation: str
    lines: list[AlignedLine] = Field(min_length=1, max_length=2000)
    aligner: str = Field(min_length=1, max_length=200)
    timing_note: str | None = Field(default=None, max_length=300)
    # catalog_aligned: catalog text timed to the recording; transcribed: the transcript itself.
    source: str = Field(default="catalog_aligned", pattern=r"^(catalog_aligned|transcribed)$")
    job_id: str | None = None
    lease: str | None = None
    expected_audio_sha256: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    expected_lyrics_sha256: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')


@app.post("/internal/jobs/lyrics")
def attach_lyrics(body: AlignedLyrics, authorization: str | None = Header(default=None)) -> dict:
    """Word-timed lyrics the worker aligned to the analyzed recording. They
    belong to that chart: a reset or a replaced chart discards them."""
    _worker_authorized(authorization)
    times = [line.time for line in body.lines]
    if times != sorted(times):
        raise HTTPException(422, "lyric lines must be in time order")
    if not any(line.text for line in body.lines):
        raise HTTPException(422, "no lyric text")
    lines = [line.model_dump(exclude_none=True) for line in body.lines]
    with library_lock(CACHE_DIR):
        if body.library_generation != generation(CACHE_DIR):
            raise HTTPException(409, "library was reset")
        path = _track_cache_path(body.track_id)
        if not path.exists():
            raise HTTPException(404, "no chart for this track")
        original_entry = json.loads(path.read_text())
        jobs = SongJobs(CACHE_DIR)
        job = jobs.get(body.track_id)
        staged = bool(job and job.get('reanalysis'))
        if staged:
            if not reanalysis_matches(job, original_entry) or not isinstance(job.get('pending_chart'), dict):
                raise HTTPException(409, 'The chart changed or its staged reanalysis is unavailable.')
            entry = copy.deepcopy(job['pending_chart'])
        else:
            entry = original_entry
        if not is_playable(entry):
            raise HTTPException(409, "lyrics can only be attached to a compatible complete chart")
        guarded = any((body.job_id, body.lease, body.expected_audio_sha256, body.expected_lyrics_sha256))
        if guarded:
            if not jobs.valid_lease(body.track_id, body.job_id or '', body.lease or '', body.library_generation):
                raise HTTPException(409, 'Lyric timing job was reset, expired or replaced.')
            if (job.get('kind') != 'lyrics' or body.expected_audio_sha256 != job.get('expected_audio_sha256')
                    or body.expected_lyrics_sha256 != job.get('expected_lyrics_sha256')
                    or body.expected_audio_sha256 != entry.get('audio_sha256')
                    or body.expected_lyrics_sha256 != lyrics_fingerprint(entry.get('lyrics'))):
                raise HTTPException(409, 'The recording or lyric timing changed during alignment.')
            if not has_measured_words(lines, entry.get('audio_duration') or entry.get('song_duration')):
                raise HTTPException(422, 'No measured sung-word intervals were verified.')
        elif job and job.get('kind') == 'lyrics' and job.get('expected_audio_sha256'):
            raise HTTPException(409, 'This lyric timing job requires its recording identity and lease.')
        original_lyrics = lyrics_fingerprint(entry.get('lyrics'))
        previous_lines = (entry.get('lyrics') or {}).get('lines') or []
        reviewed_catalog = reviewed_lyric_catalog(entry)
        text_source = (entry.get('lyrics') or {}).get('text_source') if reviewed_catalog else None
        if text_source and (body.source != 'catalog_aligned' or lyric_text_sha256(lines) != text_source['text_sha256']):
            raise HTTPException(422, 'Timing retries must preserve the reviewed artist lyric text.')
        entry["lyrics"] = {"lines": lines, "synced": True,
                           "matched": "transcribed" if body.source == "transcribed" else "aligned",
                           "instrumental": False, "aligner": body.aligner}
        if text_source:
            entry['lyrics'].update(text_source=text_source, audio_sha256=entry['audio_sha256'],
                                   audio_duration=entry['audio_duration'])
        if body.timing_note:
            entry["lyrics"]["timing_note"] = body.timing_note
        entry = repaired_entry(entry, CACHE_DIR) or entry
        if guarded:
            final_lines = entry['lyrics']['lines']
            if not has_measured_words(final_lines, entry.get('audio_duration') or entry.get('song_duration')):
                raise HTTPException(422, 'Final lyric reconciliation has no measured sung-word intervals.')
            if not preserves_lyric_text(previous_lines, final_lines):
                raise HTTPException(422, 'Lyric timing could not preserve all existing lyric text.')
        if staged:
            entry['analyzed_at'] = time.time()
            publish_reanalysis(CACHE_DIR, job, original_entry, entry)
            return {'ok': True, 'lines': len(entry['lyrics']['lines'])}
        _write_analysis(path, entry)
        isrc = entry.get("isrc")
        if isrc:
            alias = _isrc_cache_path(isrc)
            if alias.exists():
                aliased = json.loads(alias.read_text())
                if (aliased.get('audio_sha256') == entry.get('audio_sha256')
                        and lyrics_fingerprint(aliased.get('lyrics')) == original_lyrics):
                    _write_analysis(alias, {**aliased, 'lyrics': entry['lyrics']})
        if guarded:
            # Publication and completion are one transaction. A lost response
            # cannot cause a second download/transcription after a worker restart.
            jobs.finish(body.track_id, body.job_id, body.lease, body.library_generation,
                        'ready', 'Lyrics timed from the recording.')
    return {"ok": True, "lines": len(entry["lyrics"]["lines"])}


# MARK: - Lyrics

_LRC_LINE = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\]\s?(.*)")
# Enhanced LRC (A2) word timestamps inside a line: <mm:ss.xx>word
_LRC_WORD = re.compile(r"<(\d+):(\d+(?:\.\d+)?)>")


def parse_synced_lyrics(synced: str) -> list[dict]:
    """LRC -> [{time, text, words?}]. Word-level times included when the file
    uses enhanced LRC (<mm:ss.xx> tags); plain lines get just time+text."""
    lines = []
    for raw in synced.splitlines():
        m = _LRC_LINE.match(raw.strip())
        if not m:
            continue
        body = m.group(3).strip()
        words = []
        # Split "…<t1>w1 <t2>w2…" into (stamp, following-text) pairs.
        parts = _LRC_WORD.split(body)
        if len(parts) > 1:
            # parts = [prefix, min, sec, text, min, sec, text, ...]
            for i in range(1, len(parts) - 2, 3):
                t = int(parts[i]) * 60 + float(parts[i + 1])
                text = parts[i + 2].strip()
                if text:
                    words.append({"time": round(t, 3), "text": text})
        clean = " ".join(w["text"] for w in words) if words else body
        # A timestamp with no words marks a real instrumental break.
        line = {"time": int(m.group(1)) * 60 + float(m.group(2)), "text": clean}
        if words:
            line["words"] = words
        lines.append(line)
    by_time = {}
    for line in lines:
        old = by_time.get(line["time"])
        if old is None or line["text"]:
            by_time[line["time"]] = line
    return sorted(by_time.values(), key=lambda line: line["time"])


def _lrclib(endpoint: str, params: dict):
    """One LRCLIB call. None on 404; 503 to the client when LRCLIB itself is
    down or unreachable, so an outage reads as "try again", never as "no
    lyrics for this song"."""
    q = urllib.parse.urlencode(params)
    req = urllib.request.Request(f"https://lrclib.net/api/{endpoint}?{q}",
                                 headers={"User-Agent": "Chordlyze/0.2"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise HTTPException(503, f"lyrics service returned {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise HTTPException(503, f"lyrics service unreachable: {exc}") from exc


def _lrclib_get(params: dict) -> dict | None:
    return _lrclib("get", params)


_TITLE_NOISE = re.compile(
    r"\s*[\(\[][^\)\]]*[\)\]]|\s+-\s+.*$", re.IGNORECASE)


def normalize_title(title: str) -> str:
    """Strip '(feat. X)', '[Remix]', '- Remastered 2011' style noise."""
    cleaned = _TITLE_NOISE.sub("", title).strip()
    return cleaned or title


def score_candidate(cand: dict, title: str, artist: str,
                    duration: float | None) -> float:
    """0..1 match quality for an LRCLIB search result; 0 = reject."""
    from difflib import SequenceMatcher

    def sim(a: str, b: str) -> float:
        return SequenceMatcher(None, a.lower().strip(), b.lower().strip()).ratio()

    title_score = max(sim(cand.get("trackName") or "", title),
                      sim(cand.get("trackName") or "", normalize_title(title)))
    artist_score = sim(cand.get("artistName") or "", artist) if artist else 0.7
    if title_score < 0.55 or artist_score < 0.45:
        return 0.0
    score = 0.55 * title_score + 0.35 * artist_score
    if duration and cand.get("duration"):
        diff = abs(float(cand["duration"]) - duration)
        # A different edit shifts every timestamp — keep the gate tight.
        if diff > 5:
            return 0.0
        score += 0.10 * max(0.0, 1 - diff / 5)
    elif duration is None:
        # No duration to verify against: only accept near-certain matches.
        if score < 0.75:
            return 0.0
    return score


def _search_lrclib(title: str, artist: str, duration: float | None) -> dict | None:
    """Fuzzy fallback: best-scoring search result that carries lyrics."""
    results = _lrclib("search", {"track_name": normalize_title(title),
                                 "artist_name": artist}) or []
    scored = [(score_candidate(c, title, artist, duration), c)
              for c in results if c.get("syncedLyrics") or c.get("plainLyrics")]
    # Synced beats plain at equal score.
    scored.sort(key=lambda t: (t[0], bool(t[1].get("syncedLyrics"))), reverse=True)
    if scored and scored[0][0] > 0:
        return scored[0][1]
    return None


def synthesize_lines(plain: str, duration: float | None) -> list[dict]:
    """Rough line times for unsynced lyrics: char-weighted spread over the song."""
    texts = [ln.strip() for ln in plain.splitlines() if ln.strip()]
    if not texts:
        return []
    if not duration or duration <= 0:
        return [{"time": round(4.0 * i, 2), "text": t} for i, t in enumerate(texts)]
    start, end = duration * 0.05, duration * 0.93
    weights = [max(len(t), 8) for t in texts]
    total = sum(weights)
    lines, at = [], start
    for text, w in zip(texts, weights):
        lines.append({"time": round(at, 2), "text": text})
        at += (end - start) * w / total
    return lines


def user_or_worker(authorization: str | None = Header(default=None)) -> str:
    """The lyrics lookup serves both the app (Spotify token) and the worker
    (its own token), which asks it before timing a recording's lyrics."""
    token = os.environ.get("CHORDLYZE_WORKER_TOKEN")
    if token and isinstance(authorization, str) and hmac.compare_digest(authorization, "Bearer " + token):
        return "worker"
    return current_user(authorization)


@app.get("/lyrics")
def lyrics(title: str, artist: str = "", duration: float | None = None,
           album: str | None = None, user: str = Depends(user_or_worker)) -> dict:
    """Time-synced lyrics from LRCLIB, cached on disk. Duration/album narrow
    the match to the right version (not a cover/remix) when provided."""
    if duration is not None and (not math.isfinite(duration) or duration <= 0):
        raise HTTPException(422, "duration must be finite and positive")
    epoch = generation(CACHE_DIR)
    digest = hashlib.sha256(
        f"{title}|{artist}|{album or ''}|{round(duration) if duration else ''}"
        .lower().encode()).hexdigest()[:24]
    # v5: validate exact matches too; preserve instrumental timestamps.
    cached = CACHE_DIR / f"lyrics5-{digest}.json"
    with library_lock(CACHE_DIR):
        if cached.exists():
            return json.loads(cached.read_text())

    def save(result):
        with library_lock(CACHE_DIR):
            if generation(CACHE_DIR) == epoch:
                _write_analysis(cached, result)

    params = {"track_name": title, "artist_name": artist}
    matched = "exact"
    data = None
    if duration or album:
        exact = dict(params)
        if album:
            exact["album_name"] = album
        if duration:
            exact["duration"] = round(duration)
        data = _lrclib_get(exact)
    if data is not None and score_candidate(data, title, artist, duration) == 0:
        data = None
    if data is None:
        data = _lrclib_get(params)
        if data is not None and score_candidate(data, title, artist, duration) == 0:
            data = None
    if data is not None and data.get("instrumental"):
        result = {"duration": data.get("duration"), "lines": [], "synced": True,
                  "matched": matched, "instrumental": True}
        save(result)
        return result
    if data is None or not (data.get("syncedLyrics") or data.get("plainLyrics")):
        data = _search_lrclib(title, artist, duration)
        matched = "fuzzy"
    if data is None:
        raise HTTPException(404, "lyrics not found")

    synced = True
    lines = parse_synced_lyrics(data.get("syncedLyrics") or "")
    if not any(line["text"] for line in lines):
        lines = synthesize_lines(data.get("plainLyrics") or "",
                                 duration or data.get("duration"))
        synced = False
    if not any(line["text"] for line in lines):
        raise HTTPException(404, "no lyrics for this song")
    result = {"duration": data.get("duration"), "lines": lines,
              "synced": synced, "matched": matched, "instrumental": False}
    save(result)
    return result


# MARK: - Songsterr

def _songsterr_path(track_id: str) -> Path:
    safe = "".join(c for c in track_id if c.isalnum())
    return CACHE_DIR / f"songsterr1-{safe}.json"


def _songsterr_entry(track_id: str) -> dict | None:
    """The cached Songsterr outcome: a chart, a tab, or why there is none."""
    path = _songsterr_path(track_id)
    return json.loads(path.read_text()) if path.exists() else None


def _tab_fits(entry: dict | None, chart_revision: str | None) -> bool:
    """A tab lined up by lyrics fits any chart of the recording; one lined
    up by chord changes fits only the chart it was fitted to."""
    if entry is None or "tab" not in entry:
        return False
    return entry["basis"] == "lyrics" or entry.get("chart_revision") == chart_revision


class SongsterrRequest(BaseModel):
    title: str = Field(min_length=1, max_length=500)
    artist: str = Field(default="", max_length=500)
    album: str | None = Field(default=None, max_length=500)
    duration: float = Field(gt=0, le=1200, allow_inf_nan=False)
    isrc: Isrc | None = None
    artwork: str | None = None


@app.post("/song/{track_id}/songsterr")
def songsterr_chart(track_id: str, body: SongsterrRequest, user: str = Depends(current_user)) -> dict:
    """Look this recording up on Songsterr. Without an analyzed chart, a tab
    whose sung lines fit the recording's synced lyrics becomes its chart. With
    one, only the tab is kept: lined up by those lyrics, else by the chart's
    chord changes. Outcomes are cached until the chart they depend on
    changes; an outage is not cached."""
    with library_lock(CACHE_DIR):
        status = _song_status(track_id, body.isrc, user)
        analysis = status["analysis"]
        analyzed = analysis if analysis is not None and analysis.get("source") != "songsterr" else None
        revision = status["analysis_info"]["chart_revision"] if analyzed is not None else None
        entry = _songsterr_entry(track_id)
        if entry is not None and (analyzed is None or _tab_fits(entry, revision)
                                  or ("tab" not in entry and entry.get("chart_revision") == revision)):
            return status
    epoch = generation(CACHE_DIR)
    song = {"track_id": track_id, "title": body.title, "artist": body.artist, "album": body.album,
            "duration": body.duration, "isrc": body.isrc, "artwork": body.artwork}
    try:
        synced = lyrics(body.title, body.artist, body.duration, body.album, user=user)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        synced = None
    lines = synced["lines"] if synced and synced["synced"] and any(l["text"] for l in synced["lines"]) else None
    try:
        if analyzed is None:
            if lines is None:
                raise tabs.NotFound("a Songsterr chart needs this recording's time-synced lyrics")
            entry = {"song": song, "basis": "lyrics", **tabs.build(body.title, body.artist, body.duration, lines)}
        else:
            found = tabs.tab_for_chart(body.title, body.artist, body.duration, lines, analyzed["chords"])
            entry = {"song": song, "basis": found["songsterr"]["basis"], "chart_revision": revision, **found}
    except tabs.NotFound as exc:
        entry = {"song": song, "missing": str(exc), "chart_revision": revision}
    except tabs.Unavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    with library_lock(CACHE_DIR):
        if generation(CACHE_DIR) == epoch:
            _write_analysis(_songsterr_path(track_id), entry)
        return _song_status(track_id, body.isrc, user)


@app.get("/song/{track_id}/tab")
def song_tab(track_id: str, user: str = Depends(current_user)) -> dict:
    """The guitar tab lined up with this recording, each played bar with its
    recording time."""
    with library_lock(CACHE_DIR):
        status = _song_status(track_id, user=user)
        entry = _songsterr_entry(track_id)
    if not status["tab_available"]:
        raise HTTPException(404, "This song has no tab.")
    return entry["tab"]


# MARK: - Library

class ChordCorrection(BaseModel):
    chart_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    start: float = Field(ge=0, allow_inf_nan=False)
    end: float = Field(gt=0, allow_inf_nan=False)
    # Display spelling in the recording's original key; null restores analysis.
    name: str | None = Field(default=None, min_length=1, max_length=40)


def _editable_chart(track_id: str, user: str, expected: str):
    path = _track_cache_path(track_id)
    if not path.exists():
        raise HTTPException(404, "No chart to correct yet.")
    chart = _read_analysis(path)
    if chart.get("source") == "itunes_preview":
        raise HTTPException(409, "A full-song chart is required to correct chords.")
    mine = UserLibrary(CACHE_DIR, user)
    overlay = mine.corrections(track_id)
    current = corrections.apply(chart, overlay)
    if expected != current["chart_revision"]:
        raise HTTPException(409, "The chart changed. Reopen the chord and check it before saving again.")
    return mine, chart, overlay, current


def _correction_label(name: str) -> str:
    name = name.strip()
    try:
        parsed = parse_display(name)
        if (name != "N.C." and (parsed is None or parsed.intervals is None)) or name.endswith("/"):
            raise ValueError("unsupported chord")
        return parsed.label if parsed else "N"
    except (ValueError, IndexError):
        raise HTTPException(422, "Enter a chord such as C, F#m7, Bb/D or N.C.")


@app.put("/library/{track_id}/chords")
def correct_chord(track_id: str, body: ChordCorrection, user: str = Depends(current_user)) -> dict:
    with library_lock(CACHE_DIR):
        mine, chart, overlay, current = _editable_chart(track_id, user, body.chart_revision)
        segments = corrections.raw(current["chords"])
        index = next((i for i, s in enumerate(segments) if s["start"] == body.start and s["end"] == body.end), None)
        if index is None:
            raise HTTPException(409, "This chord's timing changed. Reopen the chord to edit it.")
        label = _correction_label(body.name) if body.name is not None else current["chords"][index].get("original_label", segments[index]["label"])
        segments[index]["label"] = label
        mine.set_corrections(track_id, corrections.commit(chart, current, overlay, segments))
        return _song_status(track_id, user=user)


class BoundaryEdit(BaseModel):
    chart_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    operation: Literal["move", "split", "merge", "undo", "restore"]
    start: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    end: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    at: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    edge: Literal["start", "end"] = "end"
    name: str | None = Field(default=None, min_length=1, max_length=40)


@app.patch("/library/{track_id}/chords/boundary")
def edit_boundary(track_id: str, body: BoundaryEdit, user: str = Depends(current_user)) -> dict:
    with library_lock(CACHE_DIR):
        mine, chart, overlay, current = _editable_chart(track_id, user, body.chart_revision)
        if body.operation == "undo":
            if not current["can_undo"]:
                raise HTTPException(409, "There is no edit to undo on this chart.")
            history = overlay["history"]
            review_history = overlay.get("review_history", [None] * len(history))
            restored = {"base_revision": corrections.revision(chart), "segments": history[-1], "history": history[:-1],
                        "review_history": review_history[:-1]}
            if review_history and review_history[-1] is not None: restored["review"] = review_history[-1]
            mine.set_corrections(track_id, restored)
            return _song_status(track_id, user=user)
        segments = corrections.raw(current["chords"])
        if body.operation == "restore":
            segments = corrections.raw(chart["chords"])
        else:
            index = next((i for i, s in enumerate(segments) if s["start"] == body.start and s["end"] == body.end), None)
            if index is None:
                raise HTTPException(409, "This chord's timing changed. Reopen it before editing.")
            if body.operation == "split":
                segment = segments[index]
                if body.at is None or not segment["start"] + .1 <= body.at <= segment["end"] - .1 or body.name is None:
                    raise HTTPException(422, "Choose a split inside the chord, leaving at least 0.1 seconds on each side, and a second chord.")
                segments[index:index+1] = [{**segment, "end": body.at}, {"start": body.at, "end": segment["end"], "label": _correction_label(body.name)}]
            else:
                left_index = index - 1 if body.operation == "move" and body.edge == "start" else index
                if left_index < 0 or left_index + 1 >= len(segments):
                    raise HTTPException(422, "There is no neighboring chord at this boundary.")
                left, right = segments[left_index:left_index+2]
                if abs(left["end"] - right["start"]) > .000001:
                    raise HTTPException(422, "These chords have an unanalyzed gap between them.")
                if body.operation == "move":
                    if body.at is None or not left["start"] + .1 <= body.at <= right["end"] - .1:
                        raise HTTPException(422, "Leave at least 0.1 seconds for each neighboring chord.")
                    left["end"] = right["start"] = body.at
                else:
                    label = _correction_label(body.name) if body.name is not None else left["label"]
                    segments[left_index:left_index+2] = [{"start": left["start"], "end": right["end"], "label": label}]
        mine.set_corrections(track_id, corrections.commit(chart, current, overlay, segments))
        return _song_status(track_id, user=user)


@app.get("/library")
def library(user: str = Depends(current_user)) -> dict:
    """The caller's songs that have a chart, newest addition first: an
    analyzed chart, else a Songsterr one."""
    with library_lock(CACHE_DIR):
        entries = []
        for track in UserLibrary(CACHE_DIR, user).track_ids():
            path = _track_cache_path(track)
            if path.exists():
                entries.append(_library_entry(path))
                continue
            songsterr = _songsterr_entry(track)
            if songsterr is not None and "analysis" in songsterr:
                song = songsterr["song"]
                entries.append({**songsterr["analysis"], "track_id": track, "title": song["title"],
                                "artist": song["artist"], "album": song.get("album"),
                                "artwork": song.get("artwork"), "isrc": song.get("isrc")})
        return _library(entries, user=user)


@app.post("/library/{track_id}")
def save_song(track_id: str, user: str = Depends(current_user)) -> dict:
    """Keep a song whose chart already exists (analyzed by anyone)."""
    with library_lock(CACHE_DIR):
        songsterr = _songsterr_entry(track_id)
        if (not _track_cache_path(track_id).exists() and SongJobs(CACHE_DIR).get(track_id) is None
                and (songsterr is None or "analysis" not in songsterr)):
            raise HTTPException(404, "no chart or analysis request for this track")
        UserLibrary(CACHE_DIR, user).add(track_id)
        return {"track_id": track_id, "saved": True}


def _timing_revision(timing: dict | None) -> str:
    return hashlib.sha256(json.dumps(timing, sort_keys=True).encode()).hexdigest()


class TimingAnchor(BaseModel):
    chart: float = Field(ge=0, allow_inf_nan=False)
    spotify: float = Field(ge=0, allow_inf_nan=False)


class TimingCalibration(BaseModel):
    """spotifyTime = scale * chartTime + offset, fitted from listened anchors.
    The chart is identified by its audio hash and the Spotify recording by the
    id that actually played, so either changing marks the calibration stale."""
    offset: float = Field(ge=-30, le=30, allow_inf_nan=False)
    scale: float = Field(ge=0.9, le=1.1, allow_inf_nan=False)
    anchors: list[TimingAnchor] = Field(default_factory=list, max_length=8)
    verified_error: float | None = Field(default=None, ge=0, le=30, allow_inf_nan=False)
    chart_audio_sha256: str | None = Field(default=None, max_length=64)
    spotify_track_id: str | None = Field(default=None, max_length=200)
    chart_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    method: str | None = Field(default=None, pattern=r"^(automatic|manual)$")
    match_score: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    match_margin: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    drift_measured: bool | None = None


@app.put("/library/{track_id}/timing")
def set_timing(track_id: str, body: TimingCalibration, user: str = Depends(current_user)) -> dict:
    """Saves this account's calibration for the song; the song joins the library."""
    with library_lock(CACHE_DIR):
        if not _track_cache_path(track_id).exists():
            raise HTTPException(404, "no chart for this track")
        current = corrections.apply(_read_analysis(_track_cache_path(track_id)), UserLibrary(CACHE_DIR, user).corrections(track_id))
        if body.chart_revision is not None and current["chart_revision"] != body.chart_revision:
            raise HTTPException(409, "The chart changed. Synchronize again before saving timing.")
        UserLibrary(CACHE_DIR, user).set_timing(track_id, body.model_dump(exclude_none=True))
        return {"track_id": track_id, "timing": body.model_dump(exclude_none=True)}


@app.post("/library/{track_id}/synchronize")
async def synchronize_song(
    track_id: str, files: list[UploadFile], request: Request,
    positions: Annotated[str, Form(max_length=1000)],
    chart_revision: Annotated[str, Form(pattern=r"^[a-f0-9]{64}$")],
    timing_revision: Annotated[str, Form(pattern=r"^[a-f0-9]{64}$")],
    user: str = Depends(current_user),
) -> dict:
    try:
        starts = json.loads(positions)
        if not isinstance(starts, list) or len(starts) != 3 or any(
                isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) or x < 0 for x in starts):
            raise ValueError()
    except (ValueError, TypeError):
        raise HTTPException(422, "Three valid playback positions are required.")
    if any(b - a < 8 for a, b in zip(sorted(starts), sorted(starts)[1:])):
        raise HTTPException(422, "Listen to three separated passages.")
    if len(files) != 3:
        raise HTTPException(422, "Three listening samples are required.")
    def read_current():
        path = _track_cache_path(track_id)
        if not path.exists():
            raise HTTPException(404, "No chart to synchronize yet.")
        mine = UserLibrary(CACHE_DIR, user)
        chart = corrections.apply(_read_analysis(path), mine.corrections(track_id))
        if chart["chart_revision"] != chart_revision or _timing_revision(mine.timing(track_id)) != timing_revision:
            raise HTTPException(409, "The chart or timing changed while listening. Your newer changes were kept; synchronize again.")
        if chart.get("source") == "itunes_preview":
            raise HTTPException(409, "A full-song chart is required to synchronize.")
        return mine, chart
    def locked_read():
        with library_lock(CACHE_DIR):
            return read_current()
    # This handler runs on the event loop; the library lock and file reads do not.
    _, reference = await anyio.to_thread.run_sync(locked_read)
    samples = []
    for upload, start in zip(files, starts):
        with tempfile.NamedTemporaryFile(suffix=Path(upload.filename or "sample.m4a").suffix, delete=False) as tmp:
            path = Path(tmp.name)
        try:
            size = 0
            with path.open("wb") as target:
                while chunk := await upload.read(1024 * 1024):
                    size += len(chunk)
                    if size > 8 * 1024 * 1024:
                        raise HTTPException(413, "Listening sample exceeds 8 MB.")
                    target.write(chunk)
            if size == 0:
                raise HTTPException(422, "The microphone sample is empty. Try again.")
            recognition = await anyio.to_thread.run_sync(lambda: recognize_audio(path, model="ismir2019", max_duration=30))
            samples.append(SyncSample(start, recognition.duration, [s.to_dict() for s in recognition.segments]))
        except AudioDecodeError as exc:
            raise HTTPException(422, str(exc)) from exc
        except RecognitionUnavailable as exc:
            raise HTTPException(503, "Synchronization is temporarily unavailable. Try again.") from exc
        finally:
            path.unlink(missing_ok=True)
            await upload.close()
    try:
        timing = await anyio.to_thread.run_sync(lambda: align_samples(reference["chords"], samples))
    except UncertainSync as exc:
        raise HTTPException(422, str(exc)) from exc
    timing.update(chart_audio_sha256=reference.get("audio_sha256"), spotify_track_id=track_id, chart_revision=chart_revision)
    if await request.is_disconnected():
        raise HTTPException(499, "Synchronization was canceled.")
    def save():
        with library_lock(CACHE_DIR):
            mine, _ = read_current()
            mine.set_timing(track_id, timing)
            return _song_status(track_id, user=user)
    return await anyio.to_thread.run_sync(save)


@app.delete("/library/{track_id}/timing")
def clear_timing(track_id: str, user: str = Depends(current_user)) -> dict:
    with library_lock(CACHE_DIR):
        UserLibrary(CACHE_DIR, user).set_timing(track_id, None)
        return {"track_id": track_id, "timing": None}


@app.delete("/library/{track_id}")
def forget_song(track_id: str, user: str = Depends(current_user)) -> dict:
    """Removes the song from the caller's list; the chart stays for everyone."""
    with library_lock(CACHE_DIR):
        UserLibrary(CACHE_DIR, user).remove(track_id)
        return {"track_id": track_id, "saved": False}


@app.get("/catalog")
def catalog(user: str = Depends(current_user)) -> dict:
    """Every chart on the server, newest first. Charts carry no user data."""
    global _catalog_items
    with library_lock(CACHE_DIR):
        listed, kept = [], {}
        for path in CACHE_DIR.glob("track-*.json"):
            stat = path.stat()
            signature = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
            cached = _catalog_items.get(path)
            if cached is None or cached[0] != signature:
                cached = (signature, _library_item(_library_entry(path)))
            kept[path] = cached
            listed.append((stat.st_mtime, cached[1]))
        _catalog_items = kept
        listed.sort(key=lambda entry: entry[0], reverse=True)
        return {"items": [item for _, item in listed], "library_generation": generation(CACHE_DIR)}


# Catalog rows by chart file, with the inode, modification time and size they
# were read at: a row is a pure function of its chart, so only new or
# rewritten charts are parsed on a catalog request.
_catalog_items: dict[Path, tuple[tuple[int, int, int], dict]] = {}


def _library_entry(path: Path) -> dict:
    """A saved analysis; entries written before track_id was stored take it from the file name."""
    return {"track_id": path.stem.removeprefix("track-"), **json.loads(path.read_text())}


def _library(entries: list[dict], user: str | None = None) -> dict:
    items = []
    for data in entries:
        if user:
            data = corrections.apply(data, UserLibrary(CACHE_DIR, user).corrections(data["track_id"]))
        items.append(_library_item(data))
    return {"items": items, "library_generation": generation(CACHE_DIR)}


def _library_item(data: dict) -> dict:
    return {
        "track_id": data["track_id"],
        "title": data.get("title"),
        "artist": data.get("artist"),
        "key": data.get("key"),
        "artwork": data.get("artwork"),
        # Recomputed on read so the scale can change without re-analysis.
        "difficulty": difficulty(data.get("chords") or []),
        "genre": data.get("genre"),
        "tempo_bpm": (data.get("tempo") or {}).get("bpm"),
        "chord_count": len({c["label"] for c in data.get("chords") or [] if c.get("label") and c["label"] != "N"}),
        "source": data.get("source"),
        "model": data.get("model", "madmom"),
        "isrc": data.get("isrc"),
        "analysis_version": data.get("analysis_version", 0),
        "model_revision": data.get("model_revision"),
        "analysis_stale": not is_current(data),
        "album": data.get("album"),
        "duration": data.get("song_duration") or data.get("audio_duration"),
    }


@app.get("/analysis/track/{track_id}")
def get_track_analysis(track_id: str, isrc: Isrc | None = None, user: str = Depends(current_user)) -> dict:
    with library_lock(CACHE_DIR):
        cached = _track_cache_path(track_id)
        if cached.exists():
            chart = _read_analysis(cached)
            return corrections.apply(repaired_entry(chart, CACHE_DIR) or chart, UserLibrary(CACHE_DIR, user).corrections(track_id))
        if hit := _cached_by_isrc(track_id, isrc, None, None):
            return corrections.apply(repaired_entry(hit, CACHE_DIR) or hit, UserLibrary(CACHE_DIR, user).corrections(track_id))
        raise HTTPException(404, "no analysis for this track yet")


# MARK: - Practice

@app.post("/practice_take")
async def practice_take(
    file: UploadFile,
    track_id: str = Form(...),
    offset: float = Form(default=0.0, allow_inf_nan=False),
    transpose: Annotated[int, Form(ge=-12, le=12)] = 0,
    playback_rate: Annotated[float, Form(ge=0.5, le=1, allow_inf_nan=False)] = 1.0,
    timing_scale: Annotated[float, Form(ge=0.9, le=1.1, allow_inf_nan=False)] = 1.0,
    chart_revision: Annotated[str | None, Form(pattern=r"^[a-f0-9]{64}$")] = None,
    user: str = Depends(current_user),
) -> dict:
    """Score a practice recording (instrument only, song in headphones)
    against the track's reference chart. A practiced song joins the
    caller's library."""
    ref_path = _track_cache_path(track_id)
    if not ref_path.exists():
        raise HTTPException(404, "no analysis for this track yet")
    def read_reference():
        with library_lock(CACHE_DIR):
            UserLibrary(CACHE_DIR, user).add(track_id)
            reference = corrections.apply(json.loads(ref_path.read_text()), UserLibrary(CACHE_DIR, user).corrections(track_id))
            if chart_revision is not None and chart_revision != reference["chart_revision"]:
                raise HTTPException(409, "The chart changed after this take started. Your audio is saved; start a new take with the current chords.")
            return reference
    # This handler runs on the event loop; the library lock, file reads and scoring do not.
    reference = await anyio.to_thread.run_sync(read_reference)
    if reference.get("source") == "itunes_preview":
        raise HTTPException(409, "a full-song chart is required to score a recording")
    suffix = Path(file.filename or "take.m4a").suffix or ".m4a"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        size = 0
        with tmp_path.open("wb") as target:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > 64 * 1024 * 1024:
                    raise HTTPException(413, "recording exceeds 64 MB")
                target.write(chunk)
        if size == 0:
            raise HTTPException(400, "empty upload")
        recognition = await anyio.to_thread.run_sync(
            lambda: recognize_audio(tmp_path, model="ismir2019", max_duration=600))
    except AudioDecodeError as exc:
        raise HTTPException(422, str(exc)) from exc
    except RecognitionUnavailable as exc:
        logger.warning("Practice recognition unavailable: %s", exc)
        raise HTTPException(503, "chord recognition is temporarily unavailable; please retry") from exc
    finally:
        tmp_path.unlink(missing_ok=True)

    from .practice import score_take
    comparison = "major_minor" if reference.get("model", "madmom") == "madmom" else "root_quality"
    try:
        report = await anyio.to_thread.run_sync(lambda: score_take(
            reference.get("chords", []), [s.to_dict() for s in recognition.segments], offset,
            take_duration=recognition.duration, comparison=comparison,
            supported_qualities=MODEL_QUALITIES[recognition.model],
            transpose=transpose, playback_rate=playback_rate, timing_scale=timing_scale))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if "error" in report:
        raise HTTPException(422, report["error"])
    return {"take_id": uuid.uuid4().hex[:12], "track_id": track_id, **report,
            **recognition.metadata(), "reference_analysis_version": reference.get("analysis_version", 0),
            "reference_model_revision": reference.get("model_revision"),
            "reference_chart_revision": reference["chart_revision"]}


from .passages import router as passage_router
app.include_router(passage_router(lambda: CACHE_DIR, _editable_chart, _song_status, _worker_authorized))
