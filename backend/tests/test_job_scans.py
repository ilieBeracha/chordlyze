"""Queue and catalog requests read only what changed since the last one."""
import json
from pathlib import Path

import pytest

from chordlyze_backend import main, song_jobs
from chordlyze_backend.analysis.provenance import model_metadata
from chordlyze_backend.song_jobs import SongJobs


@pytest.fixture(autouse=True)
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(main, 'CACHE_DIR', tmp_path)
    return tmp_path


@pytest.fixture
def reads(monkeypatch):
    """Names of the JSON files read from here on."""
    seen = []
    read_text = Path.read_text

    def counting(self, *args, **kwargs):
        if self.suffix == '.json':
            seen.append(self.name)
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'read_text', counting)
    return seen


def song(track):
    return {'track_id': track, 'title': track, 'artist': 'Band', 'duration': 200}


def finished(jobs, track):
    jobs.request(song(track))
    job = jobs.claim()
    assert job['song']['track_id'] == track
    assert jobs.finish(track, job['id'], job['lease'], job['generation'], 'failed')
    return job


def test_finished_jobs_are_not_read_again_by_the_queue(cache, reads):
    jobs = SongJobs(cache)
    for index in range(5):
        finished(jobs, f'done{index}')
    assert jobs.claim() is None  # every finished job is read once here
    del reads[:]
    jobs.request(song('waiting'))
    del reads[:]
    for _ in range(3):
        assert not jobs.heartbeat('unknown-job', 'lease')
    waiting = jobs.claim()
    assert waiting['song']['track_id'] == 'waiting'
    assert jobs.ahead(waiting) == 0
    assert set(reads) == {jobs.path('waiting').name}, 'only the job still in the queue is read'


def test_a_retried_job_returns_to_the_queue(cache):
    jobs = SongJobs(cache)
    first = finished(jobs, 'song')
    assert jobs.claim() is None
    jobs.request(song('song'), retry=True)
    again = jobs.claim()
    assert again is not None and again['id'] != first['id']


def test_a_job_file_changed_by_another_process_is_read_again(cache):
    jobs = SongJobs(cache)
    finished(jobs, 'song')
    assert jobs.claim() is None
    path = jobs.path('song')
    job = json.loads(path.read_text())
    job.update(state='queued', attempts=0)
    path.write_text(json.dumps(job, indent=1))  # not through this process's writer
    assert jobs.claim()['song']['track_id'] == 'song'


def publish(track, labels=('C:maj', 'G:maj')):
    span = 8 / len(labels)
    main._submit_analysis(main.SubmittedAnalysis(
        track_id=track, title=track, artist='Band', audio_duration=8, audio_sha256='a' * 64, source='youtube',
        segments=[main.SubmittedSegment(start=index * span, end=(index + 1) * span, label=label)
                  for index, label in enumerate(labels)],
        **model_metadata('ismir2019')))


def test_the_catalog_parses_only_new_or_rewritten_charts(cache, reads):
    for track in ('one', 'two', 'three'):
        publish(track)
    first = main.catalog(user='tester')
    assert {item['track_id'] for item in first['items']} == {'one', 'two', 'three'}
    del reads[:]
    assert main.catalog(user='tester') == first
    assert not [name for name in reads if name.startswith('track-')], 'unchanged charts are not parsed again'

    publish('two', labels=('C:maj', 'G:maj', 'A:min', 'F:maj'))
    publish('four')
    del reads[:]
    rows = {item['track_id']: item for item in main.catalog(user='tester')['items']}
    assert sorted(name for name in reads if name.startswith('track-')) == ['track-four.json', 'track-two.json']
    assert set(rows) == {'one', 'two', 'three', 'four'}
    assert rows['two']['chord_count'] == 4, 'a rewritten chart is listed as rewritten'
    assert rows['one']['chord_count'] == 2

    main._track_cache_path('one').unlink()
    assert {item['track_id'] for item in main.catalog(user='tester')['items']} == {'two', 'three', 'four'}
