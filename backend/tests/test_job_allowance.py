"""An account starts a bounded number of analysis and lyric-timing jobs a day."""
from fastapi import HTTPException
import pytest

from chordlyze_backend import main
from chordlyze_backend.song_jobs import SongJobs
from chordlyze_backend.users import UserLibrary


@pytest.fixture(autouse=True)
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(main, 'CACHE_DIR', tmp_path)
    monkeypatch.setattr(main, 'DAILY_JOBS', 3)
    return tmp_path


@pytest.fixture
def clock(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(main.time, 'time', lambda: now[0])
    return now


def ask(track, user='ann', **extra):
    return main.request_song(main.SongRequest(track_id=track, title=track, artist='Band', duration=200, **extra), user=user)


def test_requests_past_the_allowance_are_refused_until_the_day_rolls_over(cache, clock):
    for index in range(3):
        clock[0] += 60
        assert ask(f'song{index}')['job']['state'] == 'queued'
    with pytest.raises(HTTPException) as refused:
        ask('song3')
    assert refused.value.status_code == 429
    assert refused.value.detail == "You've started 3 songs in the last 24 hours. Try again later."
    assert refused.value.headers['Retry-After'] == str(86400 - 120 + 1), 'until the oldest start is a day old'
    assert SongJobs(cache).get('song3') is None, 'a refused request queues nothing'
    assert UserLibrary(cache, 'ann').contains('song3'), 'the song is still bookmarked'

    assert ask('song0')['job']['state'] == 'queued', 'asking again for a song already queued starts nothing'
    assert ask('other', user='bob')['job']['state'] == 'queued', 'each account has its own allowance'

    clock[0] += 86400 - 120 + 1
    assert ask('song3')['job']['state'] == 'queued'
    with pytest.raises(HTTPException):
        ask('song4')


def test_a_repeated_request_for_the_same_song_spends_nothing(cache, clock):
    for _ in range(10):
        ask('song')
    assert len(UserLibrary(cache, 'ann').jobs_started(0)) == 1


def test_a_retry_of_a_failed_song_counts(cache, clock):
    ask('song')
    jobs = SongJobs(cache)
    job = jobs.claim()
    assert jobs.finish('song', job['id'], job['lease'], job['generation'], 'failed')
    ask('song', retry=True)
    assert len(UserLibrary(cache, 'ann').jobs_started(0)) == 2
