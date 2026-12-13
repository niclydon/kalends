from datetime import datetime, timezone

from kalends.model import Actual, Instance, Series
from kalends.projector import project

NOW = datetime(2026, 10, 30, 0, 0, tzinfo=timezone.utc)


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def daily_series(**kw) -> Series:
    base = dict(
        series_id="test:daily",
        source_id="test",
        source_native_id="daily",
        title="Daily job",
        owner_kind="system",
        plane="host-a",
        cadence_dialect="cron",
        cadence_expr="0 3 * * *",
        rrule="FREQ=DAILY;BYHOUR=3;BYMINUTE=0;BYSECOND=0",
    )
    base.update(kw)
    return Series(**base)


def test_recurring_expansion_count_frozen_now():
    out = project([daily_series()], now=NOW)
    # Horizon Oct 23 .. Nov 13; 03:00 occurrences Oct 23 .. Nov 12.
    assert len(out.instances) == 21
    assert all(i.status == "scheduled" for i in out.instances)


def test_self_chain_exactly_one_instance_from_queue():
    chain = Series(
        series_id="test:chain",
        source_id="test",
        source_native_id="chain",
        title="Chain job",
        owner_kind="worker",
        plane="platform",
        cadence_dialect="self-chain",
        cadence_expr="idle_delay_seconds=900",
        rrule=None,
    )
    queued = Instance(
        instance_id="test:queue:1",
        series_id="test:chain",
        source_id="test",
        source_native_id="1",
        title="Chain job",
        planned_start=utc("2026-10-30T06:15:00Z"),
        status="scheduled",
    )
    later = Instance(
        instance_id="test:queue:2",
        series_id="test:chain",
        source_id="test",
        source_native_id="2",
        title="Chain job",
        planned_start=utc("2026-10-30T09:00:00Z"),
        status="scheduled",
    )
    out = project([chain], provided_instances=[later, queued], now=NOW)
    assert len(out.instances) == 1
    assert out.instances[0].instance_id == "test:queue:1"
    assert out.instances[0].planned_start == utc("2026-10-30T06:15:00Z")


def test_self_chain_without_queue_row_projects_nothing():
    chain = Series(
        series_id="test:chain",
        source_id="test",
        source_native_id="chain",
        title="Chain job",
        cadence_dialect="self-chain",
        rrule=None,
    )
    out = project([chain], now=NOW)
    assert out.instances == []


def test_one_off_passes_through_and_horizon_filters():
    inside = Instance(
        instance_id="test:once:1",
        source_id="test",
        source_native_id="once-1",
        title="Certificate renewal",
        shape="one-off",
        planned_start=utc("2026-11-05T12:00:00Z"),
        status="scheduled",
    )
    outside = Instance(
        instance_id="test:once:2",
        source_id="test",
        source_native_id="once-2",
        title="Far future thing",
        shape="one-off",
        planned_start=utc("2027-01-01T00:00:00Z"),
        status="scheduled",
    )
    out = project([], provided_instances=[inside, outside], now=NOW)
    assert [i.instance_id for i in out.instances] == ["test:once:1"]


def test_retired_and_dormant_series_project_nothing():
    retired = daily_series(series_id="test:retired", lifecycle_state="retired")
    dormant = daily_series(series_id="test:dormant", lifecycle_state="dormant")
    disabled = daily_series(series_id="test:disabled", enabled=False)
    out = project([retired, dormant, disabled], now=NOW)
    assert out.instances == []
    assert len(out.series) == 3  # definitions stay visible


def test_provided_instance_supersedes_expanded_occurrence():
    queued = Instance(
        instance_id="test:queue:99",
        series_id="test:daily",
        source_id="test",
        source_native_id="99",
        title="Daily job",
        planned_start=utc("2026-10-31T03:00:00Z"),
        status="scheduled",
    )
    out = project([daily_series()], provided_instances=[queued], now=NOW)
    assert len(out.instances) == 21  # replaced, not duplicated
    ids = [i.instance_id for i in out.instances]
    assert "test:queue:99" in ids


def test_actual_joins_planned_instance():
    actual = Actual(
        source_id="test",
        source_native_id="run-1",
        series_id="test:daily",
        fired_at=utc("2026-10-29T03:01:00Z"),
        would_fire_at=utc("2026-10-29T03:00:00Z"),
        status="completed",
    )
    out = project([daily_series()], actuals=[actual], now=NOW)
    hit = [i for i in out.instances if i.planned_start == utc("2026-10-29T03:00:00Z")]
    assert len(hit) == 1
    assert hit[0].status == "completed"
    assert hit[0].actual_start == utc("2026-10-29T03:01:00Z")


def test_unmatched_actual_becomes_standalone_instance():
    actual = Actual(
        source_id="test",
        source_native_id="run-x",
        series_id="test:unknown",
        fired_at=utc("2026-10-29T10:00:00Z"),
        status="failed",
    )
    out = project([], actuals=[actual], now=NOW)
    assert len(out.instances) == 1
    assert out.instances[0].status == "failed"
    assert out.instances[0].actual_start == utc("2026-10-29T10:00:00Z")


def hourly_series(**kw) -> Series:
    base = dict(
        series_id="test:hourly",
        source_id="test",
        source_native_id="hourly",
        title="Hourly job",
        owner_kind="system",
        plane="host-a",
        cadence_dialect="cron",
        cadence_expr="6 * * * *",
        rrule="FREQ=HOURLY;BYMINUTE=6",
    )
    base.update(kw)
    return Series(**base)


def test_fallback_anchor_seconds_do_not_churn_instance_ids():
    # No anchor_at and no source_updated_at: the projector falls back
    # to the horizon edge, whose seconds are the projection run's own.
    # Two runs landing on different seconds must materialise identical
    # instance ids, or the writer's stale sweep deletes and re-inserts
    # the whole source every cycle (OB-71148).
    early = project([hourly_series()], now=utc("2026-10-30T00:00:11Z"))
    late = project([hourly_series()], now=utc("2026-10-30T00:00:47Z"))
    assert early.instances
    assert [i.instance_id for i in early.instances] == [
        i.instance_id for i in late.instances
    ]
    assert all(i.planned_start.second == 0 for i in early.instances)


def test_fallback_anchor_from_source_updated_at_is_snapped():
    series = hourly_series(source_updated_at=utc("2026-10-29T03:07:37Z"))
    out = project([series], now=NOW)
    assert out.instances
    assert all(i.planned_start.second == 0 for i in out.instances)


def test_reported_anchor_keeps_its_seconds():
    # anchor_at is a reported occurrence: its seconds are data, not
    # an artefact, and the expansion phase must keep them.
    series = hourly_series(anchor_at=utc("2026-10-29T03:06:37Z"))
    out = project([series], now=NOW)
    assert out.instances
    assert all(i.planned_start.second == 37 for i in out.instances)


def _bare_series(rrule: str, **kw) -> Series:
    base = dict(
        series_id="test:bare",
        source_id="test",
        source_native_id="bare",
        title="Bare series",
        owner_kind="system",
        plane="host-a",
        cadence_dialect="rrule",
        cadence_expr=rrule,
        rrule=rrule,
    )
    base.update(kw)
    return Series(**base)


def _ids_at(series, now) -> set:
    return {i.instance_id for i in project([series], now=now).instances}


def test_no_data_daily_series_stable_across_run_times():
    # Neither anchor_at nor source_updated_at: the fallback anchor is
    # the run's own clock. Seconds-only snapping left the phase in
    # run-time hours/minutes (AR finding); the horizon anchor is now
    # floored to the rule's period grid, so two runs hours apart on
    # the same day materialise identical ids.
    s = _bare_series("FREQ=DAILY")
    early = _ids_at(s, utc("2026-10-30T00:00:11Z"))
    assert early
    assert early == _ids_at(s, utc("2026-10-30T05:47:59Z"))


def test_no_data_interval_minutely_stable_across_minute_residues():
    # FREQ=MINUTELY;INTERVAL=5 pins neither BYMINUTE nor BYSECOND:
    # the phase is the anchor minute mod 5, which is run time unless
    # the anchor is floored onto the 5-minute grid.
    s = _bare_series("FREQ=MINUTELY;INTERVAL=5")
    assert _ids_at(s, utc("2026-10-30T00:03:11Z")) == \
        _ids_at(s, utc("2026-10-30T00:04:47Z"))


def test_no_data_hourly_stable_across_minutes():
    s = _bare_series("FREQ=HOURLY")
    assert _ids_at(s, utc("2026-10-30T00:00:11Z")) == \
        _ids_at(s, utc("2026-10-30T00:41:11Z"))


def test_no_data_monthly_stable_within_the_day():
    s = _bare_series("FREQ=MONTHLY")
    # A now whose horizon contains a 1st (with the default 7/14-day
    # window a bare monthly series is legitimately absent mid-month,
    # exactly like an anchored one).
    ids = _ids_at(s, utc("2026-10-30T00:00:11Z"))
    assert ids
    assert ids == _ids_at(s, utc("2026-10-30T05:00:11Z"))


def test_no_data_daily_new_york_phase_survives_dst():
    # The floor is computed in the series' own wall time: a DAILY
    # no-data series in a DST-observing zone keeps a constant local
    # phase (00:00) across the spring-forward transition, and the
    # occurrences on shared dates are identical between a pre- and
    # a post-transition run. (AR refresh F1: UTC flooring flipped
    # the local phase 19:00 <-> 20:00 and re-churned every id.)
    from zoneinfo import ZoneInfo
    s = _bare_series("FREQ=DAILY", timezone="America/New_York")
    ny = ZoneInfo("America/New_York")

    def shared_ids(now):
        # The intersection of the two runs' horizons: [Mar 13,
        # Mar 15 12:00Z]. Occurrences on shared dates must be
        # identical; dates outside a run's own horizon legitimately
        # differ (that is the window, not churn).
        out = project([s], now=now).instances
        return {i.instance_id for i in out
                if utc("2026-03-14T00:00:00Z") <= i.planned_start
                < utc("2026-03-15T12:00:00Z")}

    winter = project([s], now=utc("2026-03-01T12:00:00Z")).instances
    summer = project([s], now=utc("2026-03-20T12:00:00Z")).instances
    assert winter and summer
    for inst in winter + summer:
        local = inst.planned_start.astimezone(ny)
        assert (local.hour, local.minute) == (0, 0), local
    shared = shared_ids(utc("2026-03-01T12:00:00Z"))
    assert shared
    assert shared == shared_ids(utc("2026-03-20T12:00:00Z"))


def test_no_data_monthly_new_york_fires_on_the_first():
    # AR refresh F2: the MONTHLY floor is the 1st in LOCAL time, so
    # the series stays monthly in its own zone.
    from zoneinfo import ZoneInfo
    s = _bare_series("FREQ=MONTHLY", timezone="America/New_York")
    ny = ZoneInfo("America/New_York")
    # Nows chosen so a 1st falls inside the default 7/14-day
    # horizon (a monthly series outside its window is absent, as
    # for any anchored monthly series).
    for now in (utc("2026-10-30T12:00:00Z"), utc("2026-11-30T12:00:00Z")):
        out = project([s], now=now).instances
        assert out
        for inst in out:
            assert inst.planned_start.astimezone(ny).day == 1


def test_no_data_huge_interval_does_not_crash_projection():
    # AR refresh F3 + targeted re-review B1: an extreme INTERVAL
    # must degrade the series, never abort the whole projection —
    # for every frequency (MONTHLY/YEARLY floored to year 0 before
    # the epoch clamp).
    for freq in ("DAILY", "MONTHLY", "YEARLY", "WEEKLY", "HOURLY"):
        s = _bare_series(f"FREQ={freq};INTERVAL=99999999999999999999")
        out = project([s], now=utc("2026-10-30T00:00:11Z"))
        assert len(out.instances) <= 1, freq
    # A poisoned series must not take the healthy ones with it.
    bad = _bare_series("FREQ=YEARLY;INTERVAL=3000")
    good = hourly_series()
    out = project([bad, good], now=utc("2026-10-30T00:00:11Z"))
    assert any(i.series_id == "test:hourly" for i in out.instances)
