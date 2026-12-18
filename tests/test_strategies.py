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
    # 16:59:44.5 local -> 15s before 16:59:59.5 burst start (0.5s before 17:00:00).
    now = van_utc(2026, 12, 9, 16, 59, 44, 500_000)
    plan = sniper.plan_next(now, base_interval=10, exclusive=True)
    assert plan.phase == "align-5m"
    assert plan.sleep_seconds == pytest.approx(15.0)
    assert plan.target_utc == van_utc(2026, 12, 9, 16, 59, 59, 500_000)
    assert plan.force_prewarm is True
    assert plan.days_hedge_delay == 0.0
    assert plan.urgent_poll is True

    # 16:59:59.6 local -> already inside pre-boundary burst window.
    plan_pre = sniper.plan_next(van_utc(2026, 12, 9, 16, 59, 59, 600_000), base_interval=10, exclusive=True)
    assert plan_pre.phase == "5m-burst"
    assert plan_pre.sleep_seconds == pytest.approx(1.0)
    assert plan_pre.urgent_poll is True


def test_vancouver_sniper_aligns_pre_mark_burst_start_with_prewarm_and_instant_race():
    sniper = VancouverFiveMinuteSniper()
    # 20:44:44.5 local -> 15s before 20:44:59.5 burst start (0.5s before 20:45:00).
    now = van_utc(2026, 12, 9, 20, 44, 44, 500_000)
    plan = sniper.plan_next(now, base_interval=10, exclusive=True)
    assert plan.phase == "align-5m"
    assert plan.sleep_seconds == pytest.approx(15.0)
    assert plan.target_utc == van_utc(2026, 12, 9, 20, 44, 59, 500_000)
    assert plan.force_prewarm is True
    assert plan.days_hedge_delay == 0.0
    assert plan.urgent_poll is True


def test_vancouver_sniper_bursts_every_second_straddling_5m_mark_with_relaxed_tps():
    sniper = VancouverFiveMinuteSniper()
    # 20:44:59.5 -> 0.5s BEFORE 20:45:00, already bursting at 1.0s with relaxed TPS.
    plan_before = sniper.plan_next(van_utc(2026, 12, 9, 20, 44, 59, 500_000), base_interval=10, exclusive=True)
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
    # 20:44:10 -> 34.5s until 20:44:44.5 prewarm checkpoint (< 60s off-mark step).
    plan = sniper.plan_next(van_utc(2026, 12, 9, 20, 44, 10), base_interval=10, exclusive=True)
    assert plan.phase == "wait-prewarm"
    assert plan.sleep_seconds == pytest.approx(34.5)
    assert plan.force_prewarm is False


def test_vancouver_checkpoint_is_a_background_ticket_and_burst_tickets_precede_the_mark():
    sniper = VancouverFiveMinuteSniper()
    # The wake at the checkpoint only launches a background ticket (12-17 18:50:
    # a blocking checkpoint sweep was held 34s and the burst never ran).
    checkpoint = sniper.plan_next(van_utc(2026, 12, 9, 20, 44, 10), base_interval=10, exclusive=True)
    assert checkpoint.phase == "wait-prewarm"
    assert checkpoint.early_ticket is True
    # The pre-mark burst spaces its three tickets 0.15s apart, all before the mark.
    align = sniper.plan_next(van_utc(2026, 12, 9, 20, 44, 44, 500_000), base_interval=10, exclusive=True)
    assert align.phase == "align-5m"
    assert align.days_hedge_interval == pytest.approx(0.15)
    assert align.early_ticket is False
    # Later burst sweeps keep the client's default hedge spacing.
    burst = sniper.plan_next(van_utc(2026, 12, 9, 20, 45, 0, 500_000), base_interval=10, exclusive=True)
    assert burst.phase == "5m-burst"
    assert burst.days_hedge_interval is None
    off = sniper.plan_next(van_utc(2026, 12, 9, 20, 46, 0), base_interval=10, exclusive=True)
    assert off.phase == "off-mark"
    assert off.early_ticket is False
    # Same for the first mark of the day, coming out of quiet hours.
    assert sniper.plan_next(van_utc(2026, 12, 9, 16, 59, 20), base_interval=10, exclusive=True).early_ticket
    assert not sniper.plan_next(van_utc(2026, 12, 9, 10, 15, 0), base_interval=10, exclusive=True).early_ticket


def test_merged_plans_keep_early_ticket_and_tightest_hedge_interval():
    class Fake:
        def __init__(self, name, facility_id, plan):
            self.name, self.facility_id, self._plan = name, facility_id, plan

        def plan_next(self, now_utc, base_interval, *, exclusive):
            return self._plan

    a = Fake("a", 1, SweepPlan(sleep_seconds=5.0, early_ticket=True))
    b = Fake("b", 2, SweepPlan(sleep_seconds=5.1, days_hedge_interval=0.15))
    merged = plan_next_sweep([a, b], [1, 2], van_utc(2026, 12, 9, 20, 0), base_interval=10)
    assert merged.early_ticket is True
    assert merged.days_hedge_interval == pytest.approx(0.15)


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


def test_zero_hedge_delay_races_direct_gateway_and_socks5(monkeypatch):
    from app import ais_client

    logs = []
    seen_gateway = {}
    release_slow = Event()
    all_started = Barrier(3, timeout=3)
    c = AisClient(
        "a@example.com", "p", logger=logs.append,
        times_socks_proxy="socks5h://proxy.invalid:1080",
    )
    gateway = c.session.poll_gateway = http.Gateway("https://gateway.invalid", "key")

    class Resp:
        def __init__(self, payload, etag):
            self.status_code = 200
            self._payload = payload
            self.headers = {"ETag": etag}

        def json(self):
            return self._payload

    def fake_session_get(self, url, headers, timeout, allow_redirects, **kwargs):
        if kwargs.get("gateway") is gateway:
            seen_gateway["timeout"] = timeout
            seen_gateway["attempts"] = kwargs.get("attempts")
            all_started.wait()
            assert release_slow.wait(timeout=3)
            return Resp([{"date": "2027-07-29"}], 'W/"gw"')
        if self.proxies:
            all_started.wait()
            self.site_replies += 1
            return Resp([{"date": "2026-12-18"}], 'W/"socks"')
        all_started.wait()
        assert release_slow.wait(timeout=3)
        return Resp([{"date": "2027-07-29"}], 'W/"dir"')

    monkeypatch.setattr(http.Session, "get", fake_session_get)
    try:
        with http.urgent(), days_hedge_delay(0.0):
            days, etag = c.get_available_days_meta("111", VAN)
        assert [d.isoformat() for d in days] == ["2026-12-18"]
        assert etag == 'W/"socks"'
        assert seen_gateway == {
            "timeout": ais_client.DAYS_BURST_ATTEMPT_TIMEOUT,
            "attempts": 1,
        }
        assert c.session.site_replies >= 1
        assert any("racing direct+gateway+socks5h" in line for line in logs)
    finally:
        release_slow.set()


def test_zero_hedge_delay_starts_deferred_gateway_once_previous_query_finishes(monkeypatch):
    logs = []
    gateway_skipped = Event()
    release_direct = Event()

    def log(line):
        logs.append(line)
        if "route=gateway: skipped, previous query still in flight" in line:
            gateway_skipped.set()

    c = AisClient("a@example.com", "p", logger=log)
    gateway = c.session.poll_gateway = http.Gateway("https://gateway.invalid", "key")

    class Resp:
        def __init__(self, payload, etag):
            self.status_code = 200
            self._payload = payload
            self.headers = {"ETag": etag}

        def json(self):
            return self._payload

    def fake_get(url, headers, timeout, allow_redirects, **kwargs):
        if kwargs.get("gateway") is gateway:
            return Resp([{"date": "2026-12-18"}], 'W/"gw"')
        assert release_direct.wait(timeout=3)
        return Resp([{"date": "2027-07-29"}], 'W/"dir"')

    monkeypatch.setattr(c.session, "get", fake_get)
    # Simulate a previous pre-mark gateway query still holding the lock at :00.
    assert c._days_gateway_lock.acquire(blocking=False)
    released = False

    def release_after_skip():
        nonlocal released
        if gateway_skipped.wait(timeout=3):
            c._days_gateway_lock.release()
            released = True

    import threading
    threading.Thread(target=release_after_skip, daemon=True).start()
    try:
        with http.urgent(), days_hedge_delay(0.0):
            days, etag = c.get_available_days_meta("111", VAN)
        assert [d.isoformat() for d in days] == ["2026-12-18"]
        assert etag == 'W/"gw"'
        assert any("route=gateway: skipped, previous query still in flight" in line for line in logs)
        assert any("route=gateway: started after previous query finished" in line for line in logs)
    finally:
        release_direct.set()
        if not released and c._days_gateway_lock.locked():
            c._days_gateway_lock.release()


def test_zero_hedge_delay_fires_fresh_staggered_hedge_when_wave1_stalls(monkeypatch):
    from app import ais_client

    logs = []
    hedge_timeouts = []
    release_wave1 = Event()
    c = AisClient("a@example.com", "p", logger=logs.append)
    c._days_burst_hedge_interval = 0.05

    class Resp:
        def __init__(self, payload, etag):
            self.status_code = 200
            self._payload = payload
            self.headers = {"ETag": etag}

        def json(self):
            return self._payload

    def fake_session_get(self, url, headers, timeout, allow_redirects, **kwargs):
        if self is c.session:
            assert release_wave1.wait(timeout=3)
            return Resp([{"date": "2027-07-29"}], 'W/"w1"')
        hedge_timeouts.append(timeout)
        return Resp([{"date": "2026-12-18"}], 'W/"w2"')

    monkeypatch.setattr(http.Session, "get", fake_session_get)
    try:
        with http.urgent(), days_hedge_delay(0.0):
            days, etag = c.get_available_days_meta("111", VAN)
        assert [d.isoformat() for d in days] == ["2026-12-18"]
        assert etag == 'W/"w2"'
        assert hedge_timeouts == [ais_client.DAYS_BURST_ATTEMPT_TIMEOUT]
        assert any("hedging fresh direct" in line for line in logs)
        assert any("route=direct(hedge) HTTP 200" in line for line in logs)
    finally:
        release_wave1.set()


def test_days_json_logs_http_attempt_trace_only_when_slow_or_failed(monkeypatch):
    from app import ais_client

    logs = []
    c = AisClient("a@example.com", "p", logger=logs.append)
    c.session.attempts = 1

    class RawResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload
            self.headers = {}
            self.infos = {http.CurlInfo.USED_PROXY: 0, http.CurlInfo.NUM_CONNECTS: 1}
            self.redirect_count = 0

        def json(self):
            return self._payload

    statuses = iter([200, 503])
    monkeypatch.setattr(
        http._curl.Session, "request",
        lambda self, method, *a, **kw: RawResp(next(statuses), [{"date": "2026-12-18"}]),
    )

    # Fast 200 stays concise (no HTTP attempt trace spam).
    monkeypatch.setattr(ais_client, "DAYS_SLOW_TRACE_THRESHOLD", 60.0)
    assert c.get_available_days("111", VAN) == [__import__("datetime").date(2026, 12, 18)]
    assert not any("route=direct HTTP attempt" in line for line in logs)

    # Failed response (or slow response) emits the full HTTP attempt breakdown.
    assert c.get_available_days("111", VAN) is None
    assert any("route=direct HTTP attempt 1/1:" in line for line in logs)
    assert any("route=direct HTTP summary:" in line for line in logs)


def test_zero_hedge_delay_forwards_late_nonempty_hit_from_previous_sweep(monkeypatch):
    """A previous burst's trailing route returning a non-empty date wakes the active sweep."""
    logs = []
    sweep2_waiting = Event()
    release_sweep2_direct = Event()
    release_sweep1_gw = Event()
    direct_calls = 0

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
        nonlocal direct_calls
        if kwargs.get("gateway") is gateway:
            assert release_sweep1_gw.wait(timeout=3)
            return Resp([{"date": "2027-01-05"}], 'W/"gw-hit"')
        direct_calls += 1
        if direct_calls == 1:
            return Resp([], 'W/"empty"')
        sweep2_waiting.set()
        release_sweep1_gw.set()
        assert release_sweep2_direct.wait(timeout=3)
        return Resp([], 'W/"empty"')

    monkeypatch.setattr(c.session, "get", fake_get)
    try:
        with http.urgent(), days_hedge_delay(0.0):
            # Sweep 1 returns empty via direct while gateway stays in flight.
            days1, _ = c.get_available_days_meta("111", VAN)
            assert days1 == []
            # Sweep 2 starts while Sweep 1's gateway is still in flight; Sweep 1's
            # late HTTP 200 hit must be forwarded straight to Sweep 2.
            days2, etag2 = c.get_available_days_meta("111", VAN)
        assert sweep2_waiting.is_set()
        assert [d.isoformat() for d in days2] == ["2027-01-05"]
        assert etag2 == 'W/"gw-hit"'
        assert any("forwarding late hit (1 date(s)) to active sweep" in line for line in logs)
    finally:
        release_sweep1_gw.set()
        release_sweep2_direct.set()


def test_zero_hedge_delay_fires_second_hedge_wave_with_40s_timeout(monkeypatch):
    """When wave 1 and hedge wave 1 both stall, a second hedge wave fires with 40s timeout."""
    from app import ais_client

    logs = []
    timeouts = []
    release_earlier = Event()
    c = AisClient("a@example.com", "p", logger=logs.append)
    c._days_burst_hedge_interval = 0.05

    class Resp:
        def __init__(self, payload, etag):
            self.status_code = 200
            self._payload = payload
            self.headers = {"ETag": etag}

        def json(self):
            return self._payload

    calls = 0

    def fake_session_get(self, url, headers, timeout, allow_redirects, **kwargs):
        nonlocal calls
        calls += 1
        timeouts.append(timeout)
        if calls < 3:
            assert release_earlier.wait(timeout=3)
            return Resp([{"date": "2027-07-29"}], 'W/"early"')
        return Resp([{"date": "2027-01-05"}], 'W/"wave3"')

    monkeypatch.setattr(http.Session, "get", fake_session_get)
    try:
        with http.urgent(), days_hedge_delay(0.0):
            days, etag = c.get_available_days_meta("111", VAN)
        assert [d.isoformat() for d in days] == ["2027-01-05"]
        assert etag == 'W/"wave3"'
        assert timeouts == [ais_client.DAYS_BURST_ATTEMPT_TIMEOUT] * 3
        assert ais_client.DAYS_BURST_ATTEMPT_TIMEOUT == 40.0
        assert any("route=direct(hedge-2) HTTP 200" in line for line in logs)
    finally:
        release_earlier.set()


class _DaysResp:
    def __init__(self, payload, etag):
        self.status_code = 200
        self._payload = payload
        self.headers = {"ETag": etag}

    def json(self):
        return self._payload


def test_checkpoint_ticket_never_blocks_and_hands_its_answer_to_the_burst(monkeypatch):
    """12-17 18:50: a request sent at T-16 was held until T+18 and carried the drop.

    launch_days_ticket returns at once; the burst that is running when the
    site finally answers waits for that ticket and takes its answer.
    """
    import threading

    from datetime import date

    logs = []
    burst_waiting = Event()
    release_early = Event()
    release_burst = Event()
    c = AisClient("a@example.com", "p", logger=logs.append)
    c._days_burst_hedge_interval = 0.0  # no hedges: the only fresh session is the ticket
    c._note_days_answer("111", VAN, "direct", [date(2027, 11, 3)])  # pre-release calendar

    def fake_session_get(self, url, headers, timeout, allow_redirects, **kwargs):
        if self is c.session:  # the burst's own direct ticket, held by the "site"
            burst_waiting.set()
            assert release_burst.wait(timeout=5)
            return _DaysResp([], 'W/"burst"')
        assert release_early.wait(timeout=5)
        return _DaysResp([{"date": "2027-01-05"}], 'W/"early"')

    monkeypatch.setattr(http.Session, "get", fake_session_get)
    try:
        assert c.launch_days_ticket("111", VAN) is True  # returns immediately

        def site_answers_ticket():
            assert burst_waiting.wait(timeout=5)
            release_early.set()

        threading.Thread(target=site_answers_ticket, daemon=True).start()
        with http.urgent(), days_hedge_delay(0.0):
            days, etag = c.get_available_days_meta("111", VAN)
        assert [d.isoformat() for d in days] == ["2027-01-05"]
        assert etag == 'W/"early"'
        assert any("checkpoint ticket still held by the server" in line for line in logs)
        assert any("handed to the running burst" in line for line in logs)
    finally:
        release_early.set()
        release_burst.set()


def test_checkpoint_ticket_is_single_flight_and_dropped_without_a_burst(monkeypatch):
    import time

    release = Event()
    c = AisClient("a@example.com", "p", logger=lambda m: None)

    def fake_session_get(self, url, headers, timeout, allow_redirects, **kwargs):
        assert release.wait(timeout=5)
        return _DaysResp([{"date": "2027-08-12"}], 'W/"x"')

    monkeypatch.setattr(http.Session, "get", fake_session_get)
    try:
        assert c.launch_days_ticket("111", VAN) is True
        assert c.launch_days_ticket("111", VAN) is False  # one in flight at a time
        release.set()
        deadline = time.monotonic() + 5
        while (c._days_early_pending or c._days_early_lock.locked()) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert c._days_early_pending == {}
        assert c.launch_days_ticket("111", VAN) is True
    finally:
        release.set()


def test_burst_hedge_interval_override_fires_hedges_before_the_mark(monkeypatch):
    from app.ais_client import days_burst_hedge_interval

    logs = []
    release_wave1 = Event()
    c = AisClient("a@example.com", "p", logger=logs.append)
    assert c._days_burst_hedge_interval == 3.0  # client default stays post-mark

    def fake_session_get(self, url, headers, timeout, allow_redirects, **kwargs):
        if self is c.session:
            assert release_wave1.wait(timeout=5)
            return _DaysResp([{"date": "2027-07-29"}], 'W/"w1"')
        return _DaysResp([{"date": "2026-12-18"}], 'W/"w2"')

    monkeypatch.setattr(http.Session, "get", fake_session_get)
    try:
        started = __import__("time").monotonic()
        with http.urgent(), days_hedge_delay(0.0), days_burst_hedge_interval(0.05):
            days, _ = c.get_available_days_meta("111", VAN)
        assert [d.isoformat() for d in days] == ["2026-12-18"]
        assert __import__("time").monotonic() - started < 2.0
        assert any("hedging fresh direct" in line for line in logs)
    finally:
        release_wave1.set()


def test_pre_release_answer_does_not_end_the_burst_while_a_ticket_can_bring_the_drop(monkeypatch):
    """In a jam, an answer that only repeats dates already seen is the old calendar.

    The burst keeps waiting (no later burst sweep would run to catch the
    others); the hedge that comes back later with the new date is returned.
    """
    from datetime import date

    from app.ais_client import days_burst_hedge_interval

    hedge_started = Event()
    burst_kept_waiting = Event()
    logs = []

    def log(line):
        logs.append(line)
        if "no date the last answer lacked" in line:
            burst_kept_waiting.set()

    c = AisClient("a@example.com", "p", logger=log)
    c._days_burst_jam_seconds = 0.0  # every answer counts as jammed (real: >= 3s)
    c._note_days_answer("111", VAN, "direct", [date(2027, 11, 3)])

    def fake_session_get(self, url, headers, timeout, allow_redirects, **kwargs):
        if self is c.session:  # direct ticket: answers first, pre-release
            assert hedge_started.wait(timeout=5)
            return _DaysResp([{"date": "2027-11-03"}], 'W/"pre"')
        hedge_started.set()
        assert burst_kept_waiting.wait(timeout=5)
        return _DaysResp([{"date": "2027-01-05"}, {"date": "2027-11-03"}], 'W/"drop"')

    monkeypatch.setattr(http.Session, "get", fake_session_get)
    try:
        with http.urgent(), days_hedge_delay(0.0), days_burst_hedge_interval(0.01):
            days, etag = c.get_available_days_meta("111", VAN)
        assert [d.isoformat() for d in days] == ["2027-01-05", "2027-11-03"]
        assert etag == 'W/"drop"'
        assert c._days_seen[("111", VAN)] == frozenset({date(2027, 1, 5), date(2027, 11, 3)})
    finally:
        hedge_started.set()
        burst_kept_waiting.set()


def test_burst_returns_the_latest_pre_release_answer_once_every_ticket_is_back(monkeypatch):
    from datetime import date

    from app.ais_client import days_burst_hedge_interval

    hedge_on_wire = Event()
    first_back = Event()

    def log(line):
        if "no date the last answer lacked" in line:
            first_back.set()

    c = AisClient("a@example.com", "p", logger=log)
    c._days_burst_hedge_waves = 1
    c._days_burst_jam_seconds = 0.0
    c._note_days_answer("111", VAN, "direct", [date(2027, 11, 3)])
    pre_release = [{"date": "2027-11-03"}]

    def fake_session_get(self, url, headers, timeout, allow_redirects, **kwargs):
        if self is c.session:  # answers first, once the hedge is on the wire
            assert hedge_on_wire.wait(timeout=5)
            return _DaysResp(pre_release, 'W/"direct"')
        hedge_on_wire.set()
        assert first_back.wait(timeout=5)
        return _DaysResp(pre_release, 'W/"hedge"')

    monkeypatch.setattr(http.Session, "get", fake_session_get)
    try:
        with http.urgent(), days_hedge_delay(0.0), days_burst_hedge_interval(0.01):
            days, etag = c.get_available_days_meta("111", VAN)
        assert [d.isoformat() for d in days] == ["2027-11-03"]
        assert etag == 'W/"hedge"'  # the latest view, returned when nothing is left
    finally:
        hedge_on_wire.set()
        first_back.set()


def test_fast_pre_release_answer_still_ends_the_burst_at_once(monkeypatch):
    """No jam: return right away so the next 1s burst sweep sends a fresh ticket.

    A hung hedge must not hold the burst (and the 1s cadence) for its 40s.
    """
    import time
    from datetime import date

    from app.ais_client import days_burst_hedge_interval

    hedge_on_wire = Event()
    release_hedge = Event()
    c = AisClient("a@example.com", "p", logger=lambda m: None)
    c._days_burst_hedge_waves = 1
    assert c._days_burst_jam_seconds == 3.0
    c._note_days_answer("111", VAN, "direct", [date(2027, 11, 3)])

    def fake_session_get(self, url, headers, timeout, allow_redirects, **kwargs):
        if self is c.session:
            assert hedge_on_wire.wait(timeout=5)
            return _DaysResp([{"date": "2027-11-03"}], 'W/"direct"')
        hedge_on_wire.set()
        assert release_hedge.wait(timeout=5)  # hung until the test ends
        return _DaysResp([{"date": "2027-11-03"}], 'W/"hedge"')

    monkeypatch.setattr(http.Session, "get", fake_session_get)
    try:
        started = time.monotonic()
        with http.urgent(), days_hedge_delay(0.0), days_burst_hedge_interval(0.01):
            days, etag = c.get_available_days_meta("111", VAN)
        assert etag == 'W/"direct"'
        assert time.monotonic() - started < 2.0
    finally:
        release_hedge.set()


def test_pre_release_checkpoint_answer_does_not_end_the_burst(monkeypatch):
    from datetime import date

    logs = []
    burst_waiting = Event()
    release_early = Event()
    checkpoint_seen = Event()

    def log(line):
        logs.append(line)
        if "no date the last answer lacked" in line:
            checkpoint_seen.set()

    c = AisClient("a@example.com", "p", logger=log)
    c._days_burst_hedge_interval = 0.0
    c._days_burst_jam_seconds = 0.0  # real: the ticket was out ~16s+ by now
    c._note_days_answer("111", VAN, "direct", [date(2027, 11, 3)])

    def fake_session_get(self, url, headers, timeout, allow_redirects, **kwargs):
        if self is c.session:  # burst ticket: carries the drop, answers last
            burst_waiting.set()
            assert checkpoint_seen.wait(timeout=5)
            return _DaysResp([{"date": "2027-01-05"}, {"date": "2027-11-03"}], 'W/"burst"')
        assert release_early.wait(timeout=5)  # checkpoint ticket: pre-release
        return _DaysResp([{"date": "2027-11-03"}], 'W/"early"')

    monkeypatch.setattr(http.Session, "get", fake_session_get)
    try:
        assert c.launch_days_ticket("111", VAN) is True
        import threading

        def site_answers_ticket():
            assert burst_waiting.wait(timeout=5)
            release_early.set()

        threading.Thread(target=site_answers_ticket, daemon=True).start()
        with http.urgent(), days_hedge_delay(0.0):
            days, etag = c.get_available_days_meta("111", VAN)
        assert [d.isoformat() for d in days] == ["2027-01-05", "2027-11-03"]
        assert etag == 'W/"burst"'
    finally:
        release_early.set()
        checkpoint_seen.set()


def test_checkpoint_ticket_posts_its_answer_before_it_stops_counting_as_pending(monkeypatch):
    """No gap where a burst sees no ticket pending and an empty queue, then exits."""
    import time
    from queue import Queue

    c = AisClient("a@example.com", "p", logger=lambda m: None)
    key = ("111", VAN)
    pending_at_put = []

    class Probe(Queue):
        def put(self, item, *args, **kwargs):
            pending_at_put.append(c._days_early_pending.get(key, 0))
            super().put(item, *args, **kwargs)

    probe = Probe()
    c._days_live_queues[key] = probe
    monkeypatch.setattr(
        http.Session, "get",
        lambda self, *a, **kw: _DaysResp([{"date": "2027-01-05"}], 'W/"early"'),
    )
    assert c.launch_days_ticket("111", VAN) is True
    deadline = time.monotonic() + 5
    while (c._days_early_pending or c._days_early_lock.locked()) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert pending_at_put == [1]
    assert probe.get_nowait()[:2] == ("direct(early)", [__import__("datetime").date(2027, 1, 5)])


def test_burst_with_every_route_busy_waits_for_forwarded_answers_not_a_blocking_read(monkeypatch):
    """A burst that starts while the last one's tickets still hold every route.

    Before, it sent a blocking request on the caller's thread, and the earlier
    tickets' answers -- forwarded to its queue -- were never read.
    """
    import threading

    from app.ais_client import days_burst_hedge_interval

    caller = threading.get_ident()
    logs = []
    early_release = Event()
    first_burst_release = Event()
    first_burst_on_wire = Event()
    second_waiting = Event()
    on_wire = []
    on_wire_lock = threading.Lock()

    def log(line):
        logs.append(line)
        if "every route still has a ticket in flight" in line:
            second_waiting.set()

    c = AisClient("a@example.com", "p", logger=log)

    def fake_session_get(self, url, headers, timeout, allow_redirects, **kwargs):
        assert threading.get_ident() != caller, "blocking days.json read on the caller's thread"
        if threading.current_thread().name == "days-early":
            assert early_release.wait(timeout=5)
            return _DaysResp([{"date": "2027-01-05"}], 'W/"early"')
        with on_wire_lock:
            on_wire.append(1)
            if len(on_wire) == 3:
                first_burst_on_wire.set()
        assert first_burst_release.wait(timeout=5)
        return _DaysResp([{"date": "2027-01-05"}, {"date": "2027-02-01"}], 'W/"late"')

    monkeypatch.setattr(http.Session, "get", fake_session_get)
    first = {}

    def first_burst():
        with http.urgent(), days_hedge_delay(0.0), days_burst_hedge_interval(0.01):
            first["result"] = c.get_available_days_meta("111", VAN)

    def release_when_second_waits():
        assert second_waiting.wait(timeout=5)
        first_burst_release.set()

    try:
        assert c.launch_days_ticket("111", VAN) is True
        runner = threading.Thread(target=first_burst, daemon=True)
        runner.start()
        assert first_burst_on_wire.wait(timeout=5)  # direct + 2 hedges hold every route
        early_release.set()  # checkpoint ticket brings the drop and ends burst 1
        runner.join(timeout=5)
        days, etag = first["result"]
        assert etag == 'W/"early"'

        threading.Thread(target=release_when_second_waits, daemon=True).start()
        with http.urgent(), days_hedge_delay(0.0):
            days, etag = c.get_available_days_meta("111", VAN)
        assert [d.isoformat() for d in days] == ["2027-01-05", "2027-02-01"]
        assert etag == 'W/"late"'
        assert any("forwarding late hit" in line for line in logs)
    finally:
        early_release.set()
        first_burst_release.set()


def test_days_json_302_to_sign_in_raises_session_expired(monkeypatch):
    from app.ais_client import SessionExpired

    c = AisClient("a@example.com", "p")

    class RedirectResp:
        def __init__(self, location):
            self.status_code = 302
            self.headers = {"Location": location}

    # Redirect to sign_in immediately raises SessionExpired instead of waiting for 401.
    monkeypatch.setattr(
        c.session, "get",
        lambda *a, **kw: RedirectResp("https://ais.usvisa-info.com/en-ca/niv/users/sign_in"),
    )
    with pytest.raises(SessionExpired):
        c.get_available_days("111", VAN)

    # Unrelated 302 stays a soft failure (None).
    monkeypatch.setattr(
        c.session, "get",
        lambda *a, **kw: RedirectResp("https://ais.usvisa-info.com/en-ca/niv/maintenance"),
    )
    assert c.get_available_days("111", VAN) is None


def test_worker_proactively_renews_aging_session_and_prewarms(tmp_path):
    from app.ais_client import SESSION_PROACTIVE_RENEW_SECONDS, Schedule
    from app.config import Application

    w = _worker(tmp_path, [VAN], booking_prewarm_ttl=300)
    account = w.config.accounts[0]
    account.applications = [Application(schedule_id="111", label="Test", target=account.target)]

    events = []

    class FakeClient:
        def __init__(self, age):
            self._age = age

        def session_age(self):
            return self._age

        def login(self):
            events.append("login")
            self._age = 0.0

        def save_cookies(self, path):
            events.append("save_cookies")

        def prewarm_booking(self, schedule_id, ttl=120.0):
            events.append(("prewarm", schedule_id, ttl))

    sched = Schedule(id="111", action_label="Reschedule Appointment", continue_url="/x")
    w._discovery_cache[account.name] = (0.0, [(account.applications[0], sched)])

    # Fresh session (30m) is untouched.
    w._clients[account.name] = FakeClient(30 * 60)
    w._renew_aging_sessions()
    assert events == []

    # Aging session (>= 52m) proactively re-signs in, saves cookies, and refreshes prewarm.
    w._clients[account.name] = FakeClient(SESSION_PROACTIVE_RENEW_SECONDS + 5)
    w._renew_aging_sessions()
    assert events == ["login", "save_cookies", ("prewarm", "111", 0.0)]


def test_worker_keeps_discovery_and_vpn_probe_off_the_release_window(tmp_path):
    """12-15: discovery ran inside four burst sweeps and delayed the race 2-41s."""
    from app.ais_client import Schedule
    from app.config import Application

    w = _worker(tmp_path, [VAN], discovery_interval=900)
    account = w.config.accounts[0]
    account.applications = [Application(schedule_id="111", label="Test", target=account.target)]
    sched = Schedule(id="111", action_label="Reschedule Appointment", continue_url="/x")
    stale = [(account.applications[0], sched)]
    w._discovery_cache[account.name] = (-10_000.0, stale)  # far past discovery_interval
    discovered = []
    w._discover_applications = lambda acc, client: discovered.append(acc.name) or stale

    for plan in (SweepPlan(sleep_seconds=1.0, urgent_poll=True),
                 SweepPlan(sleep_seconds=15.0, early_ticket=True)):
        w._active_sweep_plan = plan
        assert w._protected_phase() is True
        assert w._resolve_applications(account, None, allow_stale=w._protected_phase()) == stale
    assert discovered == []

    w._active_sweep_plan = SweepPlan(sleep_seconds=60.0, phase="off-mark")
    assert w._protected_phase() is False
    w._resolve_applications(account, None, allow_stale=w._protected_phase())
    assert discovered == ["A"]


def test_worker_checkpoint_launches_background_tickets_from_last_polls(tmp_path):
    from app.planner import Poll, Poller

    w = _worker(tmp_path, [VAN])
    launched = []

    class FakeClient:
        def launch_days_ticket(self, schedule_id, facility_id):
            launched.append((schedule_id, facility_id))
            return True

    assert w._launch_early_tickets() is False  # nothing to replay -> regular sweep
    w._clients["A"] = FakeClient()
    w._last_polls = [
        Poll(facility_id=VAN, candidates=[Poller("A", "111")], covers=("111",)),
        Poll(facility_id=TRT, candidates=[Poller("A", "222")], covers=("222",)),
    ]
    assert w._launch_early_tickets() is True
    assert launched == [("111", VAN)]  # only the strategy-covered consulate


def test_worker_prewarm_before_burst_runs_in_background(tmp_path):
    w = _worker(tmp_path, [VAN])
    entered, release = Event(), Event()

    def slow_prewarm(max_age):
        entered.set()
        assert release.wait(timeout=5)

    w._prewarm_all_accounts = slow_prewarm
    try:
        w._prewarm_in_background(60.0)  # returns while the prewarm is still running
        assert entered.wait(timeout=5)
        w._prewarm_in_background(60.0)  # a second one is not stacked on top
        assert w._prewarm_thread.is_alive()
    finally:
        release.set()
    w._prewarm_thread.join(timeout=5)
    assert not w._prewarm_thread.is_alive()
