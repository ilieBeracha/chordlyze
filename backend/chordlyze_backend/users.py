"""Per-user song lists, timing calibration and chord corrections.
Original analyses remain global; corrections overlay them for one account.

Each user is one JSON file under CACHE_DIR/users, written atomically, plus
the times they started jobs under CACHE_DIR/usage. Callers hold the library
lock.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path


class UserLibrary:
    def __init__(self, cache_dir: Path, user_id: str):
        if not user_id:
            raise ValueError("user id required")
        self.user_id = user_id
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", user_id)[:64]
        digest = hashlib.sha256(user_id.encode()).hexdigest()[:10]
        self.path = cache_dir / "users" / f"{safe}-{digest}.json"
        self.usage_path = cache_dir / "usage" / f"{safe}-{digest}.json"

    def _read(self) -> dict:
        if not self.path.exists():
            return {"user_id": self.user_id, "songs": {}}
        return json.loads(self.path.read_text())

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False) as tmp:
            pending = Path(tmp.name)
            try:
                json.dump(data, tmp)
                tmp.flush()
                os.replace(pending, self.path)
            finally:
                pending.unlink(missing_ok=True)

    def track_ids(self) -> list[str]:
        """Newest addition first."""
        songs = self._read()["songs"]
        return sorted(songs, key=lambda track: songs[track]["added_at"], reverse=True)

    def contains(self, track_id: str) -> bool:
        return track_id in self._read()["songs"]

    def add(self, track_id: str, now: float | None = None) -> bool:
        """True when the song was not there before."""
        data = self._read()
        if track_id in data["songs"]:
            return False
        data["songs"][track_id] = {"added_at": now if now is not None else time.time()}
        self._write(data)
        return True

    def jobs_started(self, since: float) -> list[float]:
        """When this account started analysis or lyric-timing jobs after `since`, oldest first."""
        if not self.usage_path.exists():
            return []
        return sorted(at for at in json.loads(self.usage_path.read_text())["jobs_started"] if at > since)

    def record_job(self, now: float, since: float) -> None:
        """Kept apart from the library file, which only the account's own edits change."""
        self.usage_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=self.usage_path.parent, delete=False) as tmp:
            pending = Path(tmp.name)
            try:
                json.dump({"user_id": self.user_id, "jobs_started": self.jobs_started(since) + [now]}, tmp)
                tmp.flush()
                os.replace(pending, self.usage_path)
            finally:
                pending.unlink(missing_ok=True)

    def timing(self, track_id: str) -> dict | None:
        """This account's calibration of the chart's timeline to the Spotify
        recording it hears, or None. Personal: it absorbs the account's own
        output delay, so it is never shared between accounts."""
        return self._read()["songs"].get(track_id, {}).get("timing")

    def set_timing(self, track_id: str, timing: dict | None) -> None:
        data = self._read()
        entry = data["songs"].setdefault(track_id, {"added_at": time.time()})
        if timing is None:
            entry.pop("timing", None)
        else:
            entry["timing"] = timing
        self._write(data)

    def remove(self, track_id: str) -> bool:
        data = self._read()
        if data["songs"].pop(track_id, None) is None:
            return False
        self._write(data)
        return True

    def corrections(self, track_id: str) -> dict | None:
        return self._read()["songs"].get(track_id, {}).get("corrections")

    def set_corrections(self, track_id: str, corrections: dict) -> None:
        data = self._read()
        entry = data["songs"].setdefault(track_id, {"added_at": time.time()})
        entry["corrections"] = corrections
        self._write(data)
