from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest
import requests

from lorcana.jobs.repository import JobRepository
from lorcana.playhub.client import PlayHubClient, PlayHubClientError, PlayHubEventNotFound

NOW = datetime(2026, 12, 24, tzinfo=timezone.utc)


def _row(kind):
    return dict(job_id=uuid4(), status="queued", attempt_count=0, kind=kind,
                max_attempts=3, available_at=NOW, payload={}, resource_key=None)


def _claim(repo, conn):
    return repo.claim(conn, worker_id="test", lease_token=uuid4(), now=NOW,
                      lease_expires_at=NOW + timedelta(minutes=5))


def test_every_eighth_success_uses_oldest_even_after_empty_poll(monkeypatch):
    repo, conn = JobRepository(), Mock()
    monkeypatch.setattr(repo, "expire_exhausted_leases", Mock())
    pick = Mock(side_effect=[_row("import") for _ in range(7)] + [None, _row("cleanup"), _row("import")])
    monkeypatch.setattr(repo, "_pick", pick)
    for _ in range(10):
        _claim(repo, conn)
    assert [call.kwargs["oldest"] for call in pick.call_args_list] == [False]*7 + [True, True, False]


@pytest.mark.parametrize("kind", ["ratings.build_publish", "maintenance.prune_jobs", "catalog.refresh_lorcast"])
@pytest.mark.parametrize("admitted,busy", [(False, False), (True, True), (True, False)])
def test_heavy_admission_falls_back_without_losing_attempts(monkeypatch, admitted, busy, kind):
    repo, conn = JobRepository(), Mock()
    conn.scalar.return_value = admitted
    monkeypatch.setattr(repo, "expire_exhausted_leases", Mock())
    monkeypatch.setattr(repo, "_heavy_running", Mock(return_value=busy))
    pick = Mock(side_effect=[_row(kind), _row("playhub.import_event")])
    monkeypatch.setattr(repo, "_pick", pick)
    result = _claim(repo, conn)
    if admitted and not busy:
        assert result["kind"] == kind
        assert pick.call_count == 1
    else:
        assert result["kind"] == "playhub.import_event"
        assert pick.call_args.kwargs["exclude_heavy"]
    assert conn.execute.call_count == 2  # one job update and one attempt


def test_only_event_page_404_is_deferred():
    session = Mock()
    response = requests.Response()
    session.get.return_value = response
    response.status_code = 404
    client = PlayHubClient(session=session, max_attempts=1)
    with pytest.raises(PlayHubEventNotFound):
        client.fetch_event_html(42)
    with pytest.raises(PlayHubClientError) as other:
        client._get("https://example.invalid/round")
    assert not isinstance(other.value, PlayHubEventNotFound)
    response.status_code = 503
    with pytest.raises(PlayHubClientError) as other:
        client.fetch_event_html(42)
    assert not isinstance(other.value, PlayHubEventNotFound)
