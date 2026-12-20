from __future__ import annotations

from app.jobs import JobTracker


def test_job_lifecycle_active_recent_and_counters(tmp_path):
    tracker = JobTracker(str(tmp_path / "jobs.db"), recent_limit=10)
    try:
        job_id = tracker.start("probe")
        snapshot = tracker.snapshot()
        assert snapshot["counters"]["probe"] == {
            "total": 1,
            "succeeded": 0,
            "failed": 0,
        }
        assert len(snapshot["active"]) == 1
        active = snapshot["active"][0]
        assert active["id"] == job_id
        assert active["operation"] == "probe"
        assert active["status"] == "running"
        assert active["elapsed_ms"] >= 0

        tracker.finish(job_id)
        snapshot = tracker.snapshot()
        assert snapshot["active"] == []
        assert snapshot["counters"]["probe"]["succeeded"] == 1
        recent = snapshot["recent"][0]
        assert recent["status"] == "completed"
        assert recent["error"] is None
        assert recent["duration_ms"] >= 0

        failed_id = tracker.start("extract", {"track_index": 2})
        tracker.finish(failed_id, error="no_usable_subtitle_track")
        snapshot = tracker.snapshot()
        assert snapshot["counters"]["extract"] == {
            "total": 1,
            "succeeded": 0,
            "failed": 1,
        }
        recent = snapshot["recent"][0]
        assert recent["status"] == "failed"
        assert recent["error"] == "no_usable_subtitle_track"
        assert recent["track_index"] == 2
    finally:
        tracker.close()


def test_history_and_counters_persist_across_reopen(tmp_path):
    db_path = str(tmp_path / "jobs.db")
    first = JobTracker(db_path, recent_limit=10)
    job_id = first.start("translate", {"target_language": "es", "characters": 12})
    first.finish(job_id)
    first.close()

    second = JobTracker(db_path, recent_limit=10)
    try:
        snapshot = second.snapshot()
        assert snapshot["counters"]["translate"] == {
            "total": 1,
            "succeeded": 1,
            "failed": 0,
        }
        recent = snapshot["recent"]
        assert len(recent) == 1
        assert recent[0]["target_language"] == "es"
        assert recent[0]["characters"] == 12
    finally:
        second.close()


def test_running_jobs_are_marked_interrupted_on_reopen(tmp_path):
    db_path = str(tmp_path / "jobs.db")
    first = JobTracker(db_path, recent_limit=10)
    first.start("probe")
    first.close()

    second = JobTracker(db_path, recent_limit=10)
    try:
        snapshot = second.snapshot()
        assert snapshot["active"] == []
        recent = snapshot["recent"]
        assert len(recent) == 1
        assert recent[0]["status"] == "failed"
        assert recent[0]["error"] == "interrupted"
        assert snapshot["counters"]["probe"] == {
            "total": 1,
            "succeeded": 0,
            "failed": 1,
        }
    finally:
        second.close()


def test_history_limit_prunes_recent_jobs_but_keeps_lifetime_counters(tmp_path):
    tracker = JobTracker(str(tmp_path / "jobs.db"), recent_limit=2)
    try:
        for _ in range(4):
            job_id = tracker.start("probe")
            tracker.finish(job_id)
        snapshot = tracker.snapshot()
        assert len(snapshot["recent"]) == 2
        assert snapshot["counters"]["probe"] == {
            "total": 4,
            "succeeded": 4,
            "failed": 0,
        }
    finally:
        tracker.close()


def test_progress_and_stage_tracked_live_and_persisted(tmp_path):
    tracker = JobTracker(str(tmp_path / "jobs.db"), recent_limit=10)
    try:
        job_id = tracker.start("extract", {"filename": "Movie.mkv"})
        snapshot = tracker.snapshot()
        assert snapshot["active"][0]["filename"] == "Movie.mkv"
        assert snapshot["active"][0]["progress"] == 0.0

        tracker.update(job_id, progress=37.5, stage="extracting")
        active = tracker.snapshot()["active"][0]
        assert active["progress"] == 37.5
        assert active["stage"] == "extracting"

        tracker.finish(job_id)
        recent = tracker.snapshot()["recent"][0]
        assert recent["progress"] == 100.0
        assert recent["stage"] is None
        assert recent["filename"] == "Movie.mkv"

        failed_id = tracker.start("extract", {"filename": "Broken.mkv"})
        tracker.update(failed_id, progress=60.0, stage="extracting")
        tracker.finish(failed_id, error="subtitle_extract_timeout")
        failed = tracker.snapshot()["recent"][0]
        assert failed["status"] == "failed"
        assert failed["progress"] == 60.0
        assert failed["stage"] == "extracting"
        assert failed["filename"] == "Broken.mkv"
    finally:
        tracker.close()


def test_legacy_database_without_progress_columns_is_migrated(tmp_path):
    import sqlite3

    db_path = str(tmp_path / "legacy.db")
    connection = sqlite3.connect(db_path)
    connection.executescript(
        """
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY,
            operation TEXT NOT NULL,
            status TEXT NOT NULL,
            started_at REAL NOT NULL,
            finished_at REAL,
            duration_ms REAL,
            error TEXT,
            context TEXT
        );
        INSERT INTO jobs (id, operation, status, started_at, finished_at, duration_ms, error, context)
        VALUES ('old1', 'probe', 'completed', 1.0, 2.0, 1000.0, NULL, '{"filename":"Legacy.mkv"}');
        """
    )
    connection.commit()
    connection.close()

    tracker = JobTracker(db_path, recent_limit=10)
    try:
        snapshot = tracker.snapshot()
        assert snapshot["recent"][0]["id"] == "old1"
        assert snapshot["recent"][0]["progress"] == 0.0
        assert snapshot["recent"][0]["stage"] is None
        assert snapshot["recent"][0]["filename"] == "Legacy.mkv"
        job_id = tracker.start("probe", {"filename": "New.mkv"})
        tracker.update(job_id, progress=50.0, stage="probing")
        assert tracker.snapshot()["active"][0]["progress"] == 50.0
    finally:
        tracker.close()


def test_clear_history_keeps_running_jobs_and_resets_counters(tmp_path):
    tracker = JobTracker(str(tmp_path / "jobs.db"), recent_limit=10)
    try:
        done = tracker.start("probe")
        tracker.finish(done)
        failed = tracker.start("extract", {"filename": "Movie.mkv"})
        tracker.finish(failed, error="subtitle_extract_failed")
        running = tracker.start("translate", {"target_language": "es"})

        cleared = tracker.clear_history()
        assert cleared == 2

        snapshot = tracker.snapshot()
        assert snapshot["recent"] == []
        assert len(snapshot["active"]) == 1
        assert snapshot["active"][0]["id"] == running
        assert snapshot["counters"]["probe"] == {"total": 0, "succeeded": 0, "failed": 0}
        assert snapshot["counters"]["extract"] == {"total": 0, "succeeded": 0, "failed": 0}
        assert snapshot["counters"]["translate"] == {
            "total": 1,
            "succeeded": 0,
            "failed": 0,
        }

        tracker.finish(running)
        snapshot = tracker.snapshot()
        assert len(snapshot["recent"]) == 1
        assert snapshot["counters"]["translate"] == {
            "total": 1,
            "succeeded": 1,
            "failed": 0,
        }
        assert tracker.clear_history() == 1
        assert tracker.snapshot()["counters"]["translate"] == {
            "total": 0,
            "succeeded": 0,
            "failed": 0,
        }
    finally:
        tracker.close()
