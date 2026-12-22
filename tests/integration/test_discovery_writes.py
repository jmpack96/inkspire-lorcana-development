"""Run against the disposable PostgreSQL database used by integration tests."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from lorcana.db.schema.playhub import playhub_event_sync_state as sync, playhub_stores
from lorcana.jobs.repository import JobRepository
from lorcana.playhub.repository import PlayHubRepository
from lorcana.playhub.types import EventBundle, PlayHubEvent, PlayHubStore


@pytest.mark.integration
def test_discovery_replay_cooldown_and_sweep_deduplication(db_engine):
    now = datetime.now(timezone.utc)
    store_id = str(uuid4())
    first = uuid4().int % (10**15)
    ids = tuple(range(first, first + 5))
    repo = PlayHubRepository()
    queue = JobRepository()

    def bundle(i):
        store = PlayHubStore(store_id, "Store", city="Tampa" if i == first else None)
        event = PlayHubEvent(
            i, store_id, "Example", start_datetime=now - timedelta(days=3),
            end_datetime=now - timedelta(days=2), event_status="LIVE" if i == first + 3 else None,
        )
        return EventBundle(store, event, (), ())

    with db_engine.connect() as conn:
        def due():
            return set(repo.due_event_import_ids(
                conn, now=now, lookback_start=now - timedelta(days=14),
                retry_before=now - timedelta(hours=1), recent_complete_after=now - timedelta(days=7),
                limit=5000,
            )).intersection(ids)

        batches = tuple(map(bundle, ids))
        repo.write_discovery_batch(conn, batches)
        for i, state in enumerate(("complete", "partial", "no_results", "no_results")):
            conn.execute(sync.update().where(sync.c.event_id == ids[i]).values(
                state=state, last_attempt_at=now - timedelta(hours=2),
            ))
        repo.write_discovery_batch(conn, batches)
        assert conn.scalar(select(playhub_stores.c.city).where(playhub_stores.c.store_id == store_id)) == "Tampa"
        assert conn.scalar(select(sync.c.state).where(sync.c.event_id == first)) == "complete"
        assert due() == {ids[1], ids[3], ids[4]}
        conn.execute(sync.update().where(sync.c.event_id == ids[2]).values(
            last_attempt_at=now - timedelta(hours=7),
        ))
        assert due() == set(ids[1:])
        for generation, expected in (("a", 5), ("a", 0), ("b", 0)):
            assert queue.enqueue_import_batch(
                conn, entries=[(uuid4(), i) for i in ids], generation=generation, now=now,
            ) == expected
        assert due() == set()
