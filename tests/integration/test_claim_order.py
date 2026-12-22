"""Exercise both indexed paths of the worker claim query on PostgreSQL."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from lorcana.jobs.repository import JobRepository

pytestmark = pytest.mark.integration


def test_claim_orders_expired_and_queued_together(db_engine):
    repo = JobRepository()
    now = datetime.now(timezone.utc)
    minute = timedelta(minutes=1)
    with db_engine.connect() as conn:
        # Everything rolls back when this connection closes.
        def enqueue(priority, available):
            job_id = uuid4()
            repo.enqueue(
                conn, job_id=job_id, kind="test.claim", payload={}, resource_key=None,
                idempotency_key=None, priority=priority, max_attempts=3,
                available_at=available, created_at=now,
            )
            return job_id

        def take(at):
            return repo.claim(
                conn, worker_id="test", lease_token=uuid4(), now=at,
                lease_expires_at=at + minute,
            )

        expired = enqueue(10001, now)
        assert take(now)["job_id"] == expired
        enqueue(10003, now + 5 * minute)
        urgent = enqueue(10002, now + minute)
        later = enqueue(10001, now + minute)
        when = now + 2 * minute
        assert take(when)["job_id"] == urgent
        recovered = take(when)
        assert recovered["job_id"] == expired
        assert recovered["attempt_number"] == 2
        assert take(when)["job_id"] == later


def test_claim_skips_another_workers_lock(db_engine):
    repo = JobRepository()
    now = datetime.now(timezone.utc)
    with db_engine.begin() as conn:
        ids = [uuid4(), uuid4()]
        for i, job_id in enumerate(ids):
            repo.enqueue(
                conn, job_id=job_id, kind="test.claim", payload={}, resource_key=None,
                idempotency_key=None, priority=10005 - i, max_attempts=3,
                available_at=now, created_at=now,
            )
    try:
        with db_engine.connect() as first, db_engine.connect() as second:
            for conn, expected in zip((first, second), ids):
                conn.exec_driver_sql("SET LOCAL lock_timeout = '2s'")
                claim = repo.claim(
                    conn, worker_id=str(expected), lease_token=uuid4(), now=now,
                    lease_expires_at=now + timedelta(minutes=1),
                )
                assert claim["job_id"] == expected
    finally:
        from lorcana.db.schema.jobs import jobs

        with db_engine.begin() as conn:
            conn.execute(jobs.delete().where(jobs.c.job_id.in_(ids)))
