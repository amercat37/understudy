"""The run's CURRENT TIME line: the agent's own clock is the container's (UTC, date
only), so the runner tells it the local date AND time in the scheduler's zone."""
from __future__ import annotations

import dataclasses
import json
from datetime import datetime, timezone

from understudy.runner import _time_context, run_task


def _at(settings, tz, when):
    return _time_context(dataclasses.replace(settings, timezone=tz), now=when)


def test_winter_evening_is_still_today_locally(settings):
    """03:00 UTC Wednesday = 10 pm Tuesday in New York (EST): the agent must hear Tuesday."""
    line = _at(settings, "America/New_York", datetime(2026, 12, 16, 3, 0, tzinfo=timezone.utc))
    assert line.startswith("CURRENT TIME: Tuesday 2026-12-15 22:00 EST ")
    assert "(America/New_York, UTC-05:00; ISO 2026-12-15T22:00-05:00)" in line
    assert "authoritative" in line and line.endswith("\n")


def test_summer_uses_daylight_time(settings):
    line = _at(settings, "America/New_York", datetime(2026, 7, 1, 20, 15, tzinfo=timezone.utc))
    assert line.startswith("CURRENT TIME: Wednesday 2026-07-01 16:15 EDT ")
    assert "UTC-04:00; ISO 2026-07-01T16:15-04:00" in line


def test_utc_zone(settings):
    line = _at(settings, "UTC", datetime(2026, 12, 15, 21, 0, tzinfo=timezone.utc))
    assert line.startswith("CURRENT TIME: Tuesday 2026-12-15 21:00 UTC (UTC, UTC+00:00;")


def test_unknown_zone_falls_back_to_utc(settings):
    """A bad TZ setting must not fail the run — the agent gets UTC, clearly labelled."""
    line = _at(settings, "Not/AZone", datetime(2026, 12, 15, 21, 0, tzinfo=timezone.utc))
    assert line.startswith("CURRENT TIME: Tuesday 2026-12-15 21:00 UTC (UTC, UTC+00:00;")


def test_default_now_is_current_time(settings):
    before = datetime.now(timezone.utc)
    line = _time_context(dataclasses.replace(settings, timezone="UTC"))
    stamp = line.split("ISO ")[1][:16]
    got = datetime.strptime(stamp, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
    assert abs((got - before.replace(second=0, microsecond=0)).total_seconds()) <= 60


def test_run_prompt_carries_time_before_task_prompt(settings, synced_task):
    """End to end through run_task: the -p prompt holds the CURRENT TIME line, in the
    configured zone, ahead of the task's own instructions."""
    captured = {}

    def cli(argv, env, timeout):
        captured["prompt"] = argv[2]
        return 0, json.dumps({"result": json.dumps({"outcome": "no_change", "summary": "s"}),
                              "total_cost_usd": 0.0}), ""

    s = dataclasses.replace(settings, timezone="America/New_York")
    run_task(s, synced_task, run_cli=cli, slack=None)
    p = captured["prompt"]
    assert "CURRENT TIME: " in p and "(America/New_York, UTC-0" in p
    assert p.index("CURRENT TIME: ") < p.index(synced_task.prompt)
