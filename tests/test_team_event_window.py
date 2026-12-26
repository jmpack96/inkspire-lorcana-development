from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine

from lorcana.interfaces.discord.views import team_leaderboard_view
from lorcana.playhub.query_service import PlayHubQueryService


@pytest.mark.parametrize("day", ["2026-12-26", "2026-03-14", "2026-11-07"])
def test_last_seven_days_are_168_hours_including_both_endpoints(day):
    now = datetime.fromisoformat(day + "T09:00").replace(tzinfo=ZoneInfo("America/New_York"))
    end = now.astimezone(timezone.utc)
    start = end - timedelta(hours=168)
    tick = timedelta(microseconds=1)
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE playhub_events (event_id INTEGER, name TEXT, "
                             "start_datetime DATETIME, format TEXT, source_url TEXT)")
        conn.exec_driver_sql("CREATE TABLE playhub_matches (event_id INTEGER, player1_id INTEGER, player2_id INTEGER)")
        for i, t in enumerate((start - tick, start, start + timedelta(hours=4), end, end + tick)):
            conn.exec_driver_sql("INSERT INTO playhub_events VALUES (?, 'Team game', ?, NULL, NULL)",
                                 (i, t.strftime("%Y-%m-%d %H:%M:%S.%f")))
            conn.exec_driver_sql("INSERT INTO playhub_matches VALUES (?, 42, 17)", (i,))
    events = PlayHubQueryService.from_engine(engine).recent_events_for_players([42], now=now)
    assert [event.event_id for event in events] == [3, 2, 1]


def test_discord_discloses_truncated_team_events():
    event = SimpleNamespace(start_datetime=datetime.now(timezone.utc), name="Team game", player_ids=(42,))
    board = SimpleNamespace(team_name="Team", members=(), recent_event_days=7, recent_events=(event,) * 14,
                            publication=SimpleNamespace(algorithm_version="v1", policy_version="v1", rating_run_id=1))
    assert "newest 12 of 14" in team_leaderboard_view(board).fields[0].name
