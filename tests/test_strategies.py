"""Pluggable consulate polling strategies (starting with Vancouver 5-min sniper)."""

from datetime import datetime, timezone
from threading import Barrier, Event
from zoneinfo import ZoneInfo

import pytest

from app import httpclient as http
from app.ais_client import AisClient, days_hedge_delay
from app.config import Account, Config, DashboardConfig, Target, TelegramConfig
from app.notifier import TelegramNotifier
from app.store import Store
from app.strategies import (
    CONSULATE_STRATEGIES,
    VANCOUVER,
    SweepPlan,
    VancouverFiveMinuteSniper,
    describe_strategies,
    plan_next_sweep,
    resolve_strategies,
)
from app.worker import Worker

TRT = 94
VAN = VANCOUVER
VAN_TZ = ZoneInfo("America/Vancouver")


def van_utc(year, month, day, hour, minute, second=0, microsecond=0) -> datetime:
    return datetime(year, month, day, hour, minute, second, microsecond, tzinfo=VAN_TZ).astimezone(timezone.utc)


def _worker(tmp_path, consulates, **cfg) -> Worker:
    target = Target(consulates=list(consulates), earliest=None, latest=None,
                    exclusions=[], prefer_earliest=True)
    accounts = [Account(name="A", email="a@e.com", password="p", target=target)]
    config = Config(accounts=accounts, telegram=TelegramConfig(),
                    dashboard=DashboardConfig(), data_dir=tmp_path, **cfg)
    store = Store(path=config.store_file)
    return Worker(config, store, TelegramNotifier(config.telegram, logger=lambda m: None))


# ---------------------------------------------------------------------------
# Strategy resolution & plugin registry
# ---------------------------------------------------------------------------

def test_vancouver_strategy_is_automatically_plugged_in_when_watching_vancouver():
    active = resolve_strategies([VAN])
    assert [s.name for s in active] == ["vancouver-5m-sniper"]
    assert "vancouver-5m-sniper (Vancouver)" in describe_strategies(active)


def test_non_vancouver_consulates_keep_default_polling():
    assert resolve_strategies([TRT]) == []
    plan = plan_next_sweep([], [TRT], van_utc(2026, 12, 9, 20, 44, 50), base_interval=10)
    assert plan == SweepPlan(sleep_seconds=10.0)


def test_strategies_can_be_disabled_via_flag():
    assert resolve_strategies([VAN], enabled=False) == []


# ---------------------------------------------------------------------------
# VancouverFiveMinuteSniper timing & phases
# ---------------------------------------------------------------------------

def test_vancouver_sniper_relaxes_during_quiet_hours_when_exclusive():
    sniper = VancouverFiveMinuteSniper()
    # 10:15 local is inside 02:00..16:59 quiet hours.
    plan = sniper.plan_next(van_utc(2026, 12, 9, 10, 15, 0), base_interval=10, exclusive=True)
    assert plan.strategy == "vancouver-5m-sniper"
    assert plan.phase == "quiet"
    assert plan.sleep_seconds == pytest.approx(120.0)
    assert plan.days_hedge_delay is None
    assert plan.force_prewarm is False


def test_vancouver_sniper_does_not_starve_other_consulates_during_quiet_hours():
    sniper = VancouverFiveMinuteSniper()
    plan = sniper.plan_next(van_utc(2026, 12, 9, 10, 15, 0), base_interval=10, exclusive=False)
    assert plan.sleep_seconds == pytest.approx(10.0)
    assert plan.phase == "shared-quiet"


def test_vancouver_sniper_wakes_and_aligns_right_before_active_window_opens():
    sniper = VancouverFiveMinuteSniper()
    # 16:59:42 local -> 15s before 16:59:57 burst start (3s before 17:00:00).
    now = van_utc(2026, 12, 9, 16, 59, 42)
    plan = sniper.plan_next(now, base_interval=10, exclusive=True)
    assert plan.phase == "align-5m"
    assert plan.sleep_seconds == pytest.approx(15.0)
    assert plan.target_utc == van_utc(2026, 12, 9, 16, 59, 57)
    assert plan.force_prewarm is True
    assert plan.days_hedge_delay == 0.0
    assert plan.urgent_poll is True

    # 16:59:58 local -> already inside pre-boundary burst window.
    plan_pre = sniper.plan_next(van_utc(2026, 12, 9, 16, 59, 58), base_interval=10, exclusive=True)
    assert plan_pre.phase == "5m-burst"
    assert plan_pre.sleep_seconds == pytest.approx(1.0)
    assert plan_pre.urgent_poll is True


def test_vancouver_sniper_aligns_pre_mark_burst_start_with_prewarm_and_instant_race():
    sniper = VancouverFiveMinuteSniper()
    # 20:44:42 local -> 15s before 20:44:57 burst start (3s before 20:45:00).
    now = van_utc(2026, 12, 9, 20, 44, 42)
    plan = sniper.plan_next(now, base_interval=10, exclusive=True)
    assert plan.phase == "align-5m"
    assert plan.sleep_seconds == pytest.approx(15.0)
    assert plan.target_utc == van_utc(2026, 12, 9, 20, 44, 57)
    assert plan.force_prewarm is True
    assert plan.days_hedge_delay == 0.0
    assert plan.urgent_poll is True


def test_vancouver_sniper_bursts_every_second_straddling_5m_mark_with_relaxed_tps():
    sniper = VancouverFiveMinuteSniper()
    # 20:44:57.0 -> 3s BEFORE 20:45:00, already bursting at 1.0s with relaxed TPS.
    plan_before = sniper.plan_next(van_utc(2026, 12, 9, 20, 44, 57), base_interval=10, exclusive=True)
    assert plan_before.phase == "5m-burst"
    assert plan_before.sleep_seconds == pytest.approx(1.0)
    assert plan_before.days_hedge_delay == 0.0
    assert plan_before.urgent_poll is True
    assert plan_before.force_prewarm is False

    # 20:45:00.5 -> inside 0..10s post-mark burst window.
    plan_after = sniper.plan_next(van_utc(2026, 12, 9, 20, 45, 0, 500_000), base_interval=10, exclusive=True)
    assert plan_after.phase == "5m-burst"
    assert plan_after.sleep_seconds == pytest.approx(1.0)
    assert plan_after.days_hedge_delay == 0.0
    assert plan_after.urgent_poll is True

    # 00:45:08.5 -> 8.5 + 1.0 = 9.5 < 10.0, still bursts.
    plan_late = sniper.plan_next(van_utc(2026, 12, 10, 0, 45, 8, 500_000), base_interval=10, exclusive=True)
    assert plan_late.phase == "5m-burst"

    # 00:45:09.0 -> 9.0 + 1.0 = 10.0 >= 10.0, exits burst into off-mark.
    plan_done = sniper.plan_next(van_utc(2026, 12, 10, 0, 45, 9), base_interval=10, exclusive=True)
    assert plan_done.phase == "off-mark"
    assert plan_done.sleep_seconds == pytest.approx(60.0)


def test_vancouver_sniper_lands_cleanly_on_prewarm_checkpoint_between_marks():
    sniper = VancouverFiveMinuteSniper()
    # 20:44:10 -> 32s until 20:44:42 prewarm checkpoint (< 60s off-mark step).
    plan = sniper.plan_next(van_utc(2026, 12, 9, 20, 44, 10), base_interval=10, exclusive=True)
    assert plan.phase == "wait-prewarm"
    assert plan.sleep_seconds == pytest.approx(32.0)
    assert plan.force_prewarm is False


def test_worker_plugs_in_vancouver_strategy_and_exposes_it_in_dashboard(tmp_path):
    w_van = _worker(tmp_path, [VAN], poll_interval=10, consulate_strategies=True)
    assert w_van.dashboard_context()["strategies"] == ["vancouver-5m-sniper"]
    plan = w_van._next_sweep_plan(van_utc(2026, 12, 9, 20, 44, 50))
    assert plan.strategy == "vancouver-5m-sniper"
    assert plan.phase == "align-5m"
    assert plan.days_hedge_delay == 0.0

    w_off = _worker(tmp_path, [VAN], poll_interval=10, consulate_strategies=False)
    assert w_off.dashboard_context()["strategies"] == []
    assert w_off._next_sweep_plan(van_utc(2026, 12, 9, 20, 44, 50)).sleep_seconds == 10.0

    w_trt = _worker(tmp_path, [TRT], poll_interval=10, consulate_strategies=True)
    assert w_trt.dashboard_context()["strategies"] == []
    assert w_trt._next_sweep_plan(van_utc(2026, 12, 9, 20, 44, 50)).sleep_seconds == 10.0


# ---------------------------------------------------------------------------
# Immediate direct + gateway race when days_hedge_delay(0.0) is active
# ---------------------------------------------------------------------------

def test_zero_hedge_delay_races_direct_and_gateway_immediately(monkeypatch):
    logs = []
    both_started = Barrier(2, timeout=3)
    release_direct = Event()
    c = AisClient("a@example.com", "p", logger=logs.append)
    gateway = c.session.poll_gateway = http.Gateway("https://gateway.invalid", "key")

    class Resp:
        def __init__(self, payload, etag):
            self.status_code = 200
            self._payload = payload
            self.headers = {"ETag": etag}

        def json(self):
            return self._payload

    def fake_get(url, headers, timeout, allow_redirects, **kwargs):
        assert getattr(http._urgent, "depth", 0) > 0, "sniper burst must relax rate limiter in worker threads"
        both_started.wait()
        if kwargs.get("gateway") is gateway:
            return Resp([{"date": "2026-12-14"}], 'W/"gw"')
        assert release_direct.wait(timeout=3)
        return Resp([{"date": "2027-07-29"}], 'W/"dir"')

    monkeypatch.setattr(c.session, "get", fake_get)
    try:
        with http.urgent(), days_hedge_delay(0.0):
            days, etag = c.get_available_days_meta("111", VAN)
        assert [d.isoformat() for d in days] == ["2026-12-14"]
        assert etag == 'W/"gw"'
        assert any("racing direct+gateway" in line for line in logs)
    finally:
        release_direct.set()
