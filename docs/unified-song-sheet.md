# Unified song sheets and live follow

Search, saved songs, the home song sheet, Live and recorded Practice use one `SongSheetStore` and one `ChordSheetView`. Chords with supported word anchors appear above those words; uncertain associations use a separate chronological chord line. The first vocal passage, or a return after a measured chord-bearing instrumental break of at least three seconds, may show the sounding chord above its first word as plain notation. Ordinary following lyric rows and screen-width wraps do not repeat it. This is display context only: it creates no new playback or practice event. Timestamped blank lines retain instrumental chord rows. A long lyric line remains intact instead of turning into empty eight-second continuation rows. Hebrew and Arabic use the same token layout in right-to-left order.

When analysis is unavailable, lyric-only rows do not reserve an empty chord slot or repeat dash placeholders. Rows with neither lyrics nor chords remain in the timing model for playback, but take no space in the sheet. The status panel explains the missing analysis once; instrumental rows with actual chords stay visible.

Live follows Spotify playback automatically. Search and Library show the static sheet; Practice uses the same rows with the take's clock. This does not turn Spotify Live into microphone-based song identification. On-device chord drills remain a separate instrument exercise.

Song and Live pages expose **Diagrams** and **Simple version** immediately below
the header. Diagrams are closed on a fresh page and open only by choice, including
when lyric timing is incomplete. The same button closes them during playback.
Simple version uses the existing suggested capo shapes, displays the required
fret, and is the first toggle in Song settings. Turning it off restores the displayed
chords without changing manual transposition, timing calibration or scoring key.

## Accounts and libraries

Every app request to the backend carries the account's Spotify access token as
a Bearer header. The backend verifies it once with Spotify's `/v1/me`
(`chordlyze_backend/auth.py`), caches the verified id per token for ten minutes,
and rejects anything else with 401; `/health` and the worker's `/internal`
routes are the only exceptions. The app sets `BackendClient.tokenProvider`
whenever the Spotify session changes; signed out, backend calls fail explicitly.

Charts are global: one per track, because a song's chords are the same for
everyone, and the second account that opens a song gets the chart instantly.
Which songs belong to an account is separate (`chordlyze_backend/users.py`,
one JSON file per account under `users/`): requesting analysis, saving from a
sheet's bookmark, or uploading a practice take adds the song; the bookmark
removes it without touching the chart. `/library` lists the account's songs
that have charts; `/catalog` lists every chart. The app uses the library for
Home stats and "Saved songs", the catalog for "has a chart" badges, Search
browse and the Library tab's "All charts". Charts carry no account data.

The Library tab's Browse scope arranges the catalog by difficulty, genre, key,
tempo band and chord count, with a search field and the newest charts. Genre
comes from the iTunes catalog's `primaryGenreName` (`chordlyze_backend/genre.py`):
an ISRC lookup when exact, otherwise the best title/artist/duration match with
the same scoring as song search. The worker records it at publish time;
`python scripts/backfill_genres.py` fills earlier charts on the server, at
iTunes' rate limit. `/catalog` and `/library` items carry `genre`, `tempo_bpm`
and `chord_count` alongside the recomputed difficulty.

Charts that predate accounts belong to nobody until
`python scripts/claim_library.py <spotify-user-id>` is run once on the server.
Tests stand in for Spotify with `tests/fake_spotify.py` through
`CHORDLYZE_SPOTIFY_ME_URL`.

In the song sheet, Live and Practice, lyrics keep a constant readable brightness.
Only the sounding chord lights bright green. There is no moving cursor, word
glow or pulsing lyric line. Chord events retain their measured starts and ends;
the beat grid is for navigation and the metronome, not retiming playback.
Both display and scoring use the calibrated recording clock without a global
"show chords ahead" offset. Negative chart time remains before the first chord.
Automatic lyric scrolling requires measured vocal intervals; untimed lyrics
remain readable without claiming that their guessed position is being sung.
Completely unsynchronized lyrics retain separate current/next guidance during playback and an optional timestamped chord timeline. Partly timed sheets do not gain a duplicate top chord display. **Sync lyrics** requests a recoverable recording alignment when timing is incomplete.
Opening or refreshing a saved song does not automatically request new analysis.
Launch with `--open-live` in Debug to open Live follow for checking a real song. Chart
time comes from Spotify's position through the song's timing calibration
(`TimingMap`, spotify = scale × chart + offset). The chart was measured on a
different recording, so the two can start at different moments or run at
slightly different speeds; no playback engine can know by how much. **Calibrate
by ear** in Song settings replays two chord changes far apart, the listener taps
Now and nudges until the highlight and the sound coincide, the map is fitted
(offset only when the anchors are under twenty seconds apart), then a third
change not used for the fit is replayed as a check and its remaining nudge is
saved as the verified error. The calibration is saved per account with the
chart's audio hash and the Spotify track that played, since it absorbs the
listener's own output delay; the sheet marks it stale when the chart changes.
Spotify's audio-analysis endpoint, which would have given beat times on its
master, returns 403 for this app. Measured sung-word intervals can guide following. Guessed or line-only word positions cannot move the lyric playhead.

Charts analyzed before the worker transcribed recordings have no word timing.
`python scripts/refresh_lyrics.py` on the server queues a `lyrics` job for each
such chart: the worker re-fetches the recording (yt-dlp first, the paid
provider only as fallback), runs the same alignment new charts get, attaches
the timed lines, and never re-recognizes chords. Jobs queue behind analysis
requests.

## Loading and timing

Analysis version 3 includes an audio-derived [song map](song-structure.md).
Sheet and Live expose detected sections and inclusive bar ranges for navigation,
manual Spotify seeking and recording setup. Selection uses source-audio boundaries;
seeks apply the saved timing calibration. Only complete detected bars are
selectable. Install `scripts/setup_rhythm.sh` alongside the chord recognizer;
export `CHORDLYZE_RHYTHM_DIR` when using a custom local path. Docker installs it.

Opening a song reads `/song/{track_id}`. Only an explicit Analyze action posts recording metadata to `/song/request`. Lyrics load independently while a complete chart is prepared. Reopening a ready song reuses the chart. Developer tools provide a separate guarded full-song reanalysis action; see [Song developer tools](developer-reanalysis.md). Concurrent views share a document and subscriber count; the last departure cancels work. Reentry starts fresh requests. Old, canceled responses cannot replace the current song.

Full song duration and album information travel from Spotify/iTunes through Search, Library and lyrics lookup. Both exact and search lyric matches are checked against title, artist and duration. A 30-second iTunes preview starts at an unknown offset and is never positioned against the whole song.

Known lyrics and known chords can load at different times. Missing data is shown explicitly. Instrumentals keep their chords. Unavailable lyrics are not invented. Enhanced LRC supplies word timestamps; ordinary synchronized LRC supplies line timestamps. Changes with no reliable word anchors stay in a separate chronological chord line. A synchronized line onset can identify its opening chord, but cannot position later changes over guessed words. Capo mode and manual transpose live on the song document, so the sheet, Live and Practice name the same chords and show the same "Capo N / +N" note in the header. Lyrics without synchronized timing are presented independently from the chord timeline. Their estimated backend positions never place chords against words, drive vocal auto-follow, or change text brightness. The page shows that the lyrics need synchronization. After a chart is published, the worker transcribes the recording with word timestamps (`CHORDLYZE_TRANSCRIBER`: `groq` sends a 16 kHz mono copy to Groq's hosted whisper-large-v3-turbo, seconds per song, needing the `GROQ_API_KEY` secret; `local` runs faster-whisper, `CHORDLYZE_WHISPER_MODEL`, minutes per song on shared CPUs), matches the catalog text to the transcript, and attaches the timed lines to the chart through `/internal/jobs/lyrics`; `/song/{track_id}` then returns them as `lyrics` and the app prefers them over the catalog lookup. Too few matched words leaves the source text intact and exposes an unavailable lyric job with an explicit retry. New analyses retain their durable job lease while timing lyrics, reusing the same recording; after a restart the worker retries only the lyric stage and verifies the recording hash before attachment. See [lyric alignment recovery](lyric-alignment-recovery.md). Matching source title, artist and duration reduces edition errors but does not prove sample-accurate alignment between services.

Spotify polling starts immediately, runs separately from analysis, and honors rate-limit delays. A monotonic clock advances between polls, freezes on pause and resynchronizes on seeks or song changes. Connection failures retry automatically, and background/foreground transitions restart polling. Extrapolation stops after 15 seconds without a successful playback sample. A view-owned `TimelineView` redraws and scrolls Live; screens do not share a disconnectable timer.

## Songsterr charts and tabs

Opening an analyzed song asks Songsterr once per opening and per chart for a tab (`POST /song/{track_id}/songsterr`). A song without a chart is never looked up by being opened or played: the Analyze button asks Songsterr first, takes its chart when one fits, and requests analysis only otherwise (also after a Songsterr outage, which is shown on the page). The backend places the guitar part's chords, the vocal part's syllables and every bar on the tab's own clock (time signatures, tempo marks including linear ramps, repeats unrolled), then anchors that clock to the recording and warps linearly between anchors:

- **By lyrics:** sung line starts matched to the recording's time-synced LRCLIB lines.
- **By chords** (analyzed songs only, e.g. instrumentals): the tab's chord changes matched to the analyzed chart's after a coarse tempo/offset search. Tabs that do not write chord names use chords worked out from their notes (string tuning, capo and fret per note; the clearest major or minor triad per half bar).

Anchors must agree with their neighbours within 1 s, cover half the song, and imply a tempo within 5% of the recording's; a chord line-up must also agree with the chart for 70% of the overlapping time. A tab that fails is rejected, never shown misplaced. Alternate endings and lyrics that differ between repeats are refused.

Without an analyzed chart, a tab lined up by lyrics becomes the song's chart: `/song/{track_id}` serves it (`source: "songsterr"`) with its own word timing, so the sheet, Live, the diagrams rail, Practice, saving and the library work unchanged. Chord names outside the recognizer's vocabulary are reduced to their triad (`Cadd9` → C), as the recognizer would name them. Corrections, lyric sync and reanalysis apply to analyzed charts only; once a song is analyzed its analysis is the chart. With an analyzed chart, only the tab is kept. `tab_available` on the status says whether a tab fits the current chart (one lined up by chords fits only the chart it was fitted to), and `GET /song/{track_id}/tab` returns it with each played bar's recording time. The sheet's **Tab** control draws those bars under the row they are played in.

Outcomes are cached as `songsterr1-<track_id>.json`; a Songsterr outage is not cached and is shown on the page.

## How to play this

Above the sheet, a song that can be practiced shows a **How to play this** card worked out on the device from the chart and, when there is one, the tab (no request is made for it). It names the chords to learn first and the share of the song they cover (passing chords under 3% of the chord time are left out), the capo and any strings every chord frets the same, the hardest change (most fingers to move, least time, most often) with a **Drill** button into the one-minute-changes drill, and the tab's most common strummed bar with its tempo. With a tab, chord names and shapes are the tab's own, relative to its capo; without one they are the chart's, transposed as the sheet shows them. A line with no data behind it is left out.

## Full-song worker

Before searching YouTube, the worker checks `backend/chordlyze_backend/recording_sources.json` for a reviewed artist-hosted public stream keyed by ISRC. Each entry requires the artist's HTTPS Bandcamp track URL, title, artist and full recording duration. Adding an entry requires checking the artist's release and matching recording metadata; this is a curated registry, not automatic Bandcamp discovery. The extractor revalidates title, artist and duration before and after downloading, and the recognizer independently validates decoded duration before publication. Missing public streams fall through to the existing YouTube search. Downloads have a 100 MiB size cap, a 120-second progress deadline, socket timeouts, cancellation and temporary-file cleanup. Provenance records `source: bandcamp` and the artist URL. The initial entry restores the 317.72-second album recording of [Shadows by Zero 7 and Lou Stone](https://zero7.bandcamp.com/track/shadows), whose shorter official video was correctly rejected by the duration gate.

The Fly API stores a durable request queue on its existing volume. A separate Fly `worker` process searches and downloads a matching full recording through Apify, then runs the pinned five-model recognizer. The worker has no HTTP service and does not participate in Fly proxy autostop. It restarts after exits and operates independently of the development Mac and Codex. The volume is mounted only by the API process; the worker claims jobs over the authenticated API.

The worker first searches YouTube metadata directly with yt-dlp, which is free and takes a few seconds; Apify's maintained `streamers/youtube-scraper` is the fallback when that search is refused or finds no match. Existing title, artist, edition and duration checks select a matching recording. Actor runs get 4096 MB so they receive a full CPU core; pay-per-event Actors do not bill platform usage. The worker loads the recognizer at start-up so the first song does not wait for it. `streamers/youtube-video-downloader` produces an MP3 in Apify storage; the worker downloads the completed file, never the temporary YouTube stream URLs. Both reported duration and decoded audio duration must match the requested recording. Lyrics still come from the backend's timed lyric lookup, using the same recording metadata.

Provider run IDs are saved with the job lease before polling. After a worker restart, another worker can reuse the search/download run instead of paying to start it again. GET failures retry with bounded backoff; an ambiguous POST response is not automatically repeated. Each search is capped at $0.05, each download defaults to a $1 charge cap, each Actor is limited to five minutes, and downloaded audio is capped at 100 MiB. A cost cap limits billed events; it is not a promise that every source is available. Limits are configurable with validated environment settings. Provider failures, usage limits and missing recordings are reported as retryable song states; existing charts continue to load.

Run output audio in this downloader's Apify-owned storage expires after approximately three days. Local worker audio is deleted after inference or failure. Only chart data and source/run provenance are submitted to the API. The provider token is sent in Authorization headers to the fixed Apify API origin and is never forwarded to audio URLs, stored in song documents or included in logs.

The worker only processes requested jobs. It does not sweep or repopulate the old library. It runs `CHORDLYZE_WORKER_CONCURRENCY` songs at once (default 3) so one slow recording download does not hold the others; chord inference is serialized by the recognizer. A queued request reports how many earlier requests are ahead of it. Each job sends heartbeats, renews a three-minute lease while working, cleans downloaded audio, and publishes with a worker token, lease and library generation. Expired jobs can be reclaimed up to three times. Failed/unavailable jobs expose Retry. Requests are limited to 20-minute recordings; source availability and processing time mean a first analysis is not instant. Already analyzed songs load directly.

Production uses Fly secrets `CHORDLYZE_WORKER_TOKEN` and `APIFY_TOKEN`. Configure a dedicated scoped token with Read, Run, List runs and Manage runs on the two named Actors, restricted Actor access, and default-run-storage access. The search Actor also requires the account-level storage **Create** permission to create and manage its own request queue; default-run-storage access alone does not cover that creation. It does not need account-level storage Read or Write permissions. `backend/fly.toml` configures the provider, limits and process groups. The Docker image contains both the API and worker and installs the pinned model. Secrets are excluded from Git and Docker.

For optional local development, use `backend/.env.worker` with mode 600: `CHORDLYZE_API_URL`, `CHORDLYZE_WORKER_TOKEN`, `CHORDLYZE_ISMIR_DIR`, `CHORDLYZE_TORCH_THREADS=2`, and an optional writable `NUMBA_CACHE_DIR`. Set `CHORDLYZE_AUDIO_PROVIDER=apify` and `APIFY_TOKEN` to test the cloud path. The default `yt_dlp` provider is retained for explicit local development. Do not run a local production worker after cloud cutover.

`POST /analysis/submit` accepts a chart only from a worker holding the job's current lease; a server with no `CHORDLYZE_WORKER_TOKEN` answers 503. A worker told to stop (a deploy) hands a job it reaches a stopping point in back to the queue at once, without spending one of its three attempts; a job it cannot hand back still waits for its lease to expire. Recognizer and rhythm subprocess errors, refused heartbeats, refused YouTube searches and unhandled job errors (with the traceback, never song metadata) are written to the worker log.

`GET /health` reports `api_version`, `release`, `analysis_version`, `library_generation`, and `song_worker_online`; no credentials are returned.

## Explicit fresh start

Resetting removes active track analyses, ISRC aliases, lyric caches, request jobs and heartbeat state; it rotates the library generation under the same interprocess lock used for publication. Old job results then return HTTP 409. Old unauthenticated workers return HTTP 401. In-flight lyric lookups cannot restore the old cache. Credentials, recognition weights, benchmark fixtures and source code are untouched.

```bash
cd backend
PYTHONPATH=. .venv/bin/python scripts/reset_song_library.py         # dry run
PYTHONPATH=. .venv/bin/python scripts/reset_song_library.py --apply # explicit local reset
# On Fly, run /app/scripts/reset_song_library.py with PYTHONPATH=/app
# and CHORDLYZE_CACHE=/data/analysis_cache using the installed container Python.
```

Verify `/library` is empty after reset. A currently visible sheet notices the changed generation and drops its old analysis; The explicit Analyze action starts a new analysis. The managed worker does not enqueue anything itself. Historical Fly snapshots follow their existing retention policy and are not used to repopulate the active library.

## Validation and release

```bash
bash scripts/test_song_sheet.sh
bash scripts/test_drill.sh
cd backend
CHORDLYZE_REQUIRE_MODELS=1 PYTHONPATH=. .venv/bin/python -m pytest tests/ -q
```

Song-sheet tests cover plain passage-opening chords without duplicate events or per-line repetition, lyric preservation, instrumental markers, word groups, unknown-offset preview rejection, interval boundaries, cancellation, shared subscriptions, generation reset, automatic chart arrival, playback progression/pause/track change and rate-limit recovery. Backend tests include real HTTP request → claim → heartbeat → publish → ready → reset, stale publication rejection, and installed-model inference.

Build Debug for Simulator and launch with `--song-sheet-preview` for an offline visual fixture. It uses authored sample text and real production views. Check English and Hebrew ordering, chord diagrams, transposition, Live progression/pause/reentry and the Practice entry. The fixture is compiled out of Release builds and never requests a production song.

Deploy the backend explicitly; merging GitHub does not deploy Fly. Include `--build-arg APP_REVISION=<git-commit>` and check `/health`. Push and merge the iOS change into `main`, check Xcode Cloud build and archive results, then confirm the processed build in App Store Connect → TestFlight. An archive succeeding is not itself proof that testers can install it. Version 0.5.0 contains the unified sheets and requires the matching song-request backend.
