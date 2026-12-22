from contextlib import contextmanager
from datetime import date, datetime, timezone
from unittest.mock import Mock

import pytest

from lorcana.jobs.service import JobQueue
from lorcana.playhub.service import PlayHubDiscoveryService


def test_discovery_commits_bounded_batches_and_can_replay_after_failure():
    client, repo = Mock(), Mock()
    day = date(2026, 12, 18)
    client.fetch_all_discovered_events.return_value = [
        {"id": i, "name": "Event", "start_datetime": "2026-12-18T16:00:00Z"}
        for i in range(1, 53)
    ]
    committed = []

    @contextmanager
    def transaction():
        marker = object()
        yield marker
        committed.append(marker)

    service = PlayHubDiscoveryService(client=client, repository=repo, transaction_factory=transaction)
    repo.write_discovery_batch.side_effect = [None, RuntimeError("interrupted")]
    with pytest.raises(RuntimeError, match="interrupted"):
        service.sync_day(day, force=True)
    first, second = repo.write_discovery_batch.call_args_list
    assert first.args[0] in committed and second.args[0] not in committed
    assert repo.finish_discovery_run.call_args.kwargs["status"] == "failed"

    repo.write_discovery_batch.reset_mock(side_effect=True)
    result = service.sync_day(day, force=True)
    calls = repo.write_discovery_batch.call_args_list
    assert [len(call.args[1]) for call in calls] == [25, 25, 2]
    assert [call.args[0] for call in calls] == committed[-4:-1]
    assert result.persisted_events == 52
    assert repo.finish_discovery_run.call_args.kwargs["status"] == "complete"


def test_sweep_batches_and_counts_insertions_only():
    repo = Mock()
    repo.enqueue_import_batch.side_effect = [100, 98, 1]

    @contextmanager
    def transaction():
        yield object()

    queue = JobQueue(repository=repo, transaction_factory=transaction,
                     clock=lambda: datetime(2026, 12, 18, tzinfo=timezone.utc))
    assert queue.enqueue_event_imports((), generation="sweep:a") == 0
    assert queue.enqueue_event_imports(tuple(range(201)), generation="sweep:a") == 199
    calls = repo.enqueue_import_batch.call_args_list
    assert [len(c.kwargs["entries"]) for c in calls] == [100, 100, 1]
    assert [e for c in calls for _, e in c.kwargs["entries"]] == list(range(201))
    assert all(c.kwargs["generation"] == "sweep:a" for c in calls)
