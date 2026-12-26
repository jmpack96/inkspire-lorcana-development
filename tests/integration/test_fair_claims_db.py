from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from lorcana.db.schema.playhub import playhub_event_sync_state as sync
from lorcana.jobs.repository import JobRepository
from lorcana.playhub.repository import PlayHubRepository
from lorcana.playhub.types import PlayHubEvent

pytestmark = pytest.mark.integration


def test_oldest_ready_advances_while_priority_imports_continue(db_engine):
    now, repo = datetime.now(timezone.utc), JobRepository()
    with db_engine.connect() as conn:
        # Isolate the queue without modifying rows belonging to other tests.
        conn.exec_driver_sql("CREATE TEMP TABLE jobs (LIKE public.jobs INCLUDING ALL) ON COMMIT DROP")
        conn.exec_driver_sql("CREATE TEMP TABLE job_attempts (LIKE public.job_attempts INCLUDING ALL) ON COMMIT DROP")

        def enqueue(kind, priority, offset):
            key = uuid4()
            repo.enqueue(conn, job_id=key, kind=kind, payload={}, resource_key=None,
                         priority=priority, idempotency_key=None, max_attempts=3,
                         available_at=now + timedelta(seconds=offset), created_at=now)
            return key

        def claim():
            return repo.claim(conn, worker_id="test", lease_token=uuid4(), now=now,
                              lease_expires_at=now + timedelta(minutes=5))

        enqueue("future", 20, 60)
        overdue = enqueue("ratings.build_publish", 5, -600)
        enqueue("maintenance.prune_jobs", 9, -300)
        for _ in range(16):
            enqueue("test.import", 10, -60)
        for _ in range(7):
            assert claim()["kind"] == "test.import"
        assert claim()["job_id"] == overdue
        for _ in range(8):
            assert claim()["kind"] == "test.import"  # prune waits for the active rating lease


def test_cooldowns_preserve_previous_results(db_engine):
    repo = PlayHubRepository()
    now = datetime.now(timezone.utc)
    key = uuid4().int % (10**15)
    with db_engine.connect() as conn:
        def due(at):
            return key in repo.due_event_import_ids(
                conn, now=at, lookback_start=at-timedelta(days=14),
                retry_before=at-timedelta(hours=1), recent_complete_after=at-timedelta(days=7),
                limit=5000,
            )
        repo.upsert_event(conn, PlayHubEvent(key, None, "Example", start_datetime=now-timedelta(days=4)))
        repo.set_event_sync_state(conn, event_id=key, state="no_results", last_attempt_at=now)
        assert not due(now+timedelta(hours=23))
        assert due(now+timedelta(days=1))
        repo.set_event_sync_state(conn, event_id=key, state="complete", last_success_at=now)
        repo.note_missing_page(conn, key, now+timedelta(minutes=1))
        state = conn.execute(select(sync).where(sync.c.event_id == key)).mappings().one()
        assert state["state"] == "complete"
        assert state["last_success_at"] == now
        assert not due(now+timedelta(hours=23))
        assert due(now+timedelta(days=1, minutes=1))


def test_two_sessions_cannot_admit_heavy_jobs_together(db_engine):
    # Independent temp queues model both sessions seeing different unlocked jobs
    # before either commits. Only the advisory admission lock is shared.
    now = datetime.now(timezone.utc)
    with db_engine.connect() as first, db_engine.connect() as second:
        def claim(conn, kind):
            conn.exec_driver_sql("CREATE TEMP TABLE jobs (LIKE public.jobs INCLUDING ALL) ON COMMIT DROP")
            conn.exec_driver_sql("CREATE TEMP TABLE job_attempts (LIKE public.job_attempts INCLUDING ALL) ON COMMIT DROP")
            repo = JobRepository()
            for name, priority in [(kind, 20), ("test.import", 10)]:
                repo.enqueue(conn, job_id=uuid4(), kind=name, payload={}, resource_key=None,
                             priority=priority, idempotency_key=None, max_attempts=3,
                             available_at=now, created_at=now)
            return repo.claim(conn, worker_id=str(uuid4()), lease_token=uuid4(), now=now,
                              lease_expires_at=now + timedelta(minutes=5))

        assert claim(first, "ratings.build_publish")["kind"] == "ratings.build_publish"
        assert claim(second, "maintenance.prune_jobs")["kind"] == "test.import"
