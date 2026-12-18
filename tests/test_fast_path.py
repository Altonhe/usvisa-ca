"""The pieces that make a match turn into a booking quickly.

Three separate concerns, all verified against behaviour observed on the live
host: conditional requests (the site answers If-None-Match with a 304), the
pre-warmed booking form (the appointment page serves #appointment-form directly
with a populated authenticity_token), and the adaptive poll interval.
"""

from datetime import date
from threading import Barrier, Event

import pytest

from app import httpclient as http
from app.ais_client import AisClient, PrewarmedForm, SessionExpired, Slot
from app.config import Config, DashboardConfig, TelegramConfig
from app.htmlutil import Page
from app.notifier import TelegramNotifier
from app.store import Store
from app.worker import Worker

ETAG = 'W/"604aa90315c8ca4e3fa894aa08a678fe"'


def client():
    return AisClient("a@example.com", "p", logger=lambda m: None)


class Resp:
    def __init__(self, status, payload=None, etag=None, text=""):
        self.status_code = status
        self._payload = payload
        self.headers = {"ETag": etag} if etag else {}
        self.text = text
        self.url = "https://ais.usvisa-info.com/x"

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


# ---------------------------------------------------------------------------
# Conditional requests
# ---------------------------------------------------------------------------

def test_first_call_sends_no_conditional_header_and_caches_the_etag(monkeypatch):
    c = client()
    seen = []

    def fake_get(url, headers=None, **kwargs):
        seen.append(headers or {})
        return Resp(200, [{"date": "2027-07-29", "business_day": True}], etag=ETAG)

    monkeypatch.setattr(c.session, "get", fake_get)
    days, etag = c.get_available_days_meta("111", 94)

    assert "If-None-Match" not in seen[0]
    assert days == [date(2027, 7, 29)]
    assert etag == ETAG


def test_second_call_revalidates_and_a_304_replays_the_cached_body(monkeypatch):
    """A 304 carries no body, so the previous parse has to stand in for it."""
    c = client()
    seen = []
    responses = [
        Resp(200, [{"date": "2027-07-29", "business_day": False}], etag=ETAG),
        Resp(304, etag=ETAG),
    ]

    def fake_get(url, headers=None, **kwargs):
        seen.append(headers or {})
        return responses.pop(0)

    monkeypatch.setattr(c.session, "get", fake_get)
    first, _ = c.get_available_days_meta("111", 94)
    second, etag = c.get_available_days_meta("111", 94)

    assert seen[1]["If-None-Match"] == ETAG, "must revalidate once an ETag is known"
    assert second == first == [date(2027, 7, 29)], "304 must not look like no data"
    assert etag == ETAG
    assert first.business_day_label(first[0]) == second.business_day_label(second[0]) == "false"


def test_a_304_with_nothing_cached_is_not_invented_as_data(monkeypatch):
    c = client()
    monkeypatch.setattr(c.session, "get",
                        lambda url, **kwargs: Resp(304))
    days, etag = c.get_available_days_meta("111", 94)
    assert days is None and etag is None


def test_empty_calendar_is_data_not_an_error(monkeypatch):
    """A valid empty calendar ends the poll on the first route."""
    logs, routes = [], []
    c = AisClient("a@example.com", "p", logger=logs.append)
    c.session.poll_gateway = http.Gateway("https://gateway.invalid", "key")

    def fake_get(url, **kwargs):
        routes.append(kwargs.get("gateway"))
        return Resp(200, [], etag=ETAG)

    monkeypatch.setattr(c.session, "get", fake_get)
    days, etag = c.get_available_days_meta("111", 91)
    assert days == [] and etag == ETAG
    assert routes == [None], "a valid empty result must not fall back to the gateway"
    assert len(logs) == 1 and "route=direct HTTP 200: 0 date(s) (" in logs[0]


def test_non_200_is_reported_as_failure(monkeypatch):
    c = client()
    monkeypatch.setattr(c.session, "get",
                        lambda url, **kwargs: Resp(503))
    days, etag = c.get_available_days_meta("111", 94)
    assert days is None and etag is None


@pytest.mark.parametrize("direct_response, detail", [
    pytest.param(http.Timeout("timed out"), "HTTP n/a: Timeout", id="timeout"),
    pytest.param(Resp(503), "HTTP 503: request failed", id="http-error"),
    pytest.param(Resp(401), "HTTP 401: session no longer valid", id="unauthorized"),
    pytest.param(Resp(200), "HTTP 200: invalid calendar response", id="non-json"),
    pytest.param(Resp(200, {"error": "unavailable"}), "HTTP 200: invalid calendar response",
                 id="bad-shape"),
    pytest.param(Resp(200, [{"date": "bad-date"}]), "HTTP 200: invalid calendar response",
                 id="bad-date"),
])
def test_days_falls_back_to_gateway_only_after_direct_fails(monkeypatch, direct_response, detail):
    logs, calls = [], []
    c = AisClient("a@example.com", "p", logger=logs.append)
    gateway = c.session.poll_gateway = http.Gateway("https://gateway.invalid", "key")

    def fake_get(url, headers, timeout, allow_redirects, **kwargs):
        calls.append((url, headers, kwargs))
        if kwargs.get("gateway") is gateway:
            return Resp(200, [{"date": "2027-07-29"}], etag=ETAG)
        if isinstance(direct_response, Exception):
            raise direct_response
        return direct_response

    monkeypatch.setattr(c.session, "get", fake_get)

    assert c.get_available_days_meta("111", 94) == ([date(2027, 7, 29)], ETAG)
    assert [options for _, _, options in calls] == [{"proxies": {"all": ""}, "attempts": 1},
                                                    {"gateway": gateway}]
    assert calls[0][:2] == calls[1][:2]
    assert len(logs) == 2
    assert f"route=direct {detail} (" in logs[0]
    assert "route=gateway HTTP 200: 1 date(s) (" in logs[1]


def test_days_revalidates_a_separate_etag_on_each_route(monkeypatch):
    c = client()
    c.session.poll_gateway = http.Gateway("https://gateway.invalid", "key")
    sent = []
    responses = iter([
        Resp(200, [{"date": "2027-07-29"}], ETAG),
        Resp(503), Resp(200, [], 'W/"gateway"'),
        Resp(503), Resp(304),
        Resp(304),
    ])

    def fake_get(url, headers, **kwargs):
        sent.append(headers.get("If-None-Match"))
        return next(responses)

    monkeypatch.setattr(c.session, "get", fake_get)

    assert c.get_available_days("111", 94) == [date(2027, 7, 29)]
    assert c.get_available_days("111", 94) == []
    assert c.get_available_days("111", 94) == []
    assert c.get_available_days("111", 94) == [date(2027, 7, 29)]
    assert sent == [None, ETAG, None, ETAG, 'W/"gateway"', ETAG]


def test_days_hedges_to_gateway_when_direct_stalls(monkeypatch):
    logs = []
    release_direct = Event()
    direct_started = Event()
    c = AisClient("a@example.com", "p", logger=logs.append)
    c._days_hedge_delay = 0.05
    gateway = c.session.poll_gateway = http.Gateway("https://gateway.invalid", "key")

    def fake_get(url, headers, timeout, allow_redirects, **kwargs):
        if kwargs.get("gateway") is gateway:
            return Resp(200, [{"date": "2027-05-25"}], etag='W/"gw"')
        direct_started.set()
        assert release_direct.wait(timeout=3)
        return Resp(200, [{"date": "2027-07-29"}], etag=ETAG)

    monkeypatch.setattr(c.session, "get", fake_get)
    try:
        days, etag = c.get_available_days_meta("111", 95)
        assert direct_started.is_set()
        assert days == [date(2027, 5, 25)] and etag == 'W/"gw"'
        assert any("hedging via gateway" in line for line in logs)

        # While the stalled direct call is still in flight, the next poll goes straight to gateway.
        days2, etag2 = c.get_available_days_meta("111", 95)
        assert days2 == [date(2027, 5, 25)] and etag2 == 'W/"gw"'
        assert any("route=direct: skipped, previous query still in flight" in line for line in logs)
    finally:
        release_direct.set()


# ---------------------------------------------------------------------------
# Pre-warmed booking
# ---------------------------------------------------------------------------

def _warm(known_times=None):
    import time as _t
    return PrewarmedForm(
        schedule_id="111", action="https://ais.usvisa-info.com/x",
        payload={"authenticity_token": "tok", "confirmed_limit_message": "1"},
        referer="https://ais.usvisa-info.com/ref", csrf_token="tok",
        fetched_at=_t.monotonic(), known_times=known_times or {},
    )


def test_prewarmed_form_expires_on_its_ttl():
    import time as _t
    stale = _warm()
    stale.fetched_at = _t.monotonic() - 500
    assert not stale.is_fresh(120)
    assert _warm().is_fresh(120)


def test_peek_returns_nothing_once_stale():
    import time as _t
    c = client()
    warm = _warm()
    c._prewarmed["111"] = warm
    assert c.peek_prewarmed("111", 120) is warm
    warm.fetched_at = _t.monotonic() - 500
    assert c.peek_prewarmed("111", 120) is None


def test_dry_run_prewarmed_booking_sends_nothing(monkeypatch):
    c = client()
    posted = []
    monkeypatch.setattr(c, "get_available_times", lambda s, f, d: ["07:15"])
    monkeypatch.setattr(c.session, "post",
                        lambda *a, **k: posted.append(a) or Resp(200))
    slot = Slot("111", 94, date(2027, 7, 29))

    assert c.book_prewarmed(slot, _warm(), dry_run=True) is False
    assert posted == [], "test_mode must never submit"
    assert slot.time == "07:15", "but it should still resolve the slot it would take"


def test_prewarmed_booking_posts_the_expected_payload(monkeypatch):
    c = client()
    captured = {}
    logs = []
    monkeypatch.setattr(c, "_log", logs.append)

    def fake_post(url, data=None, headers=None, timeout=None, allow_redirects=None):
        captured["url"] = url
        captured["data"] = data
        captured["headers"] = headers
        return Resp(200, text="successfully scheduled")

    monkeypatch.setattr(c, "get_available_times", lambda s, f, d: ["07:15", "08:00"])
    monkeypatch.setattr(c.session, "post", fake_post)

    slot = Slot("111", 94, date(2027, 7, 29))
    assert c.book_prewarmed(slot, _warm(), dry_run=False) is True

    data = captured["data"]
    assert data["appointments[consulate_appointment][facility_id]"] == "94"
    assert data["appointments[consulate_appointment][date]"] == "2027-07-29"
    assert data["appointments[consulate_appointment][time]"] == "07:15"
    assert data["authenticity_token"] == "tok"
    assert captured["headers"]["X-CSRF-Token"] == "tok"
    assert any("booking POST for schedule 111 took " in line for line in logs)
    assert any("booking confirmation for schedule 111 took " in line for line in logs)
    # A consumed token must not be reused.
    assert c.peek_prewarmed("111", 120) is None


@pytest.mark.parametrize("prewarmed", [True, False], ids=["prewarmed", "fresh-form"])
@pytest.mark.parametrize("response, outcome", [
    pytest.param(Resp(200, {"available_times": [None]}), "no time slots", id="empty"),
    pytest.param(Resp(503), "request failed", id="http-error"),
    pytest.param(Resp(200, {"error": "unavailable"}), "request failed", id="bad-payload"),
])
def test_booking_distinguishes_empty_times_from_failed_lookups(
    monkeypatch, prewarmed, response, outcome
):
    logs = []
    c = AisClient("a@example.com", "p", logger=logs.append)
    page = Page('<form id="appointment-form" action="/submit"></form>')
    monkeypatch.setattr(c, "_get_page", lambda url, referer="": page)
    monkeypatch.setattr(c.session, "get", lambda url, **kwargs: response)
    monkeypatch.setattr(c.session, "post",
                        lambda *a, **k: pytest.fail("must not POST without a time"))
    slot = Slot("111", 94, date(2027, 7, 29))

    if prewarmed:
        assert c.book_prewarmed(slot, _warm(), dry_run=False) is False
        assert logs[0].startswith("booking with prewarmed form for schedule 111 (form age ")
    else:
        assert c.book(slot, dry_run=False, retry_attempts=2) is False
        assert logs[0] == "booking without prewarmed form for schedule 111"
        assert any("booking appointment form" in line for line in logs)
        assert any("booking wait before times.json attempt 2/2" in line for line in logs)

    lookups = [line for line in logs if line.startswith("times.json for schedule 111")]
    assert len(lookups) == (1 if prewarmed else 2)
    assert all(f": {outcome} (" in line and line.endswith("s)") for line in lookups)


@pytest.mark.parametrize("proxy", ["", "socks5h://proxy.invalid:1080"], ids=["single", "dual"])
def test_prewarmed_booking_rechecks_times_before_giving_up(monkeypatch, proxy):
    logs = []
    waits = []
    lookups = []
    c = AisClient("a@example.com", "p", logger=logs.append, times_socks_proxy=proxy)
    results = iter(([], None, ["07:15"]))

    def times(schedule_id, facility_id, day):
        lookups.append(day)
        return next(results)

    monkeypatch.setattr(c, "get_available_times", times)
    monkeypatch.setattr(c, "open_appointment_page", lambda schedule_id: Page(
        '<form id="appointment-form" action="/submit"></form>'
    ))
    monkeypatch.setattr("app.ais_client.time.sleep", waits.append)
    monkeypatch.setattr(http.Session, "post", lambda *a, **kw: pytest.fail("dry run must not POST"))
    slot = Slot("111", 94, date(2027, 7, 29))

    assert c.book_prewarmed(slot, _warm(), dry_run=True, retry_attempts=3, retry_delay=2) is False
    assert lookups == [slot.day] * 3
    assert waits == [2, 2]
    assert slot.time == "07:15" and not slot.post_attempted and not slot.no_time_slots


def test_unreadable_date_does_not_confirm_a_rejected_booking(monkeypatch):
    c = client()
    monkeypatch.setattr(c, "current_appointment", lambda schedule_id: "unreadable date")
    resp = Resp(422, text="invalid appointment")
    slot = Slot("111", 94, date(2027, 7, 29), "07:15")

    assert c._confirm_booking(slot, resp, Page(resp.text)) is False


@pytest.mark.parametrize("winner", ["direct", "socks5h"])
def test_both_routes_submit_the_first_valid_time_while_other_lookup_runs(monkeypatch, winner):
    logs = []
    both_lookup = Barrier(2)
    both_post = Barrier(2)
    release_loser = Event()
    loser_logged = Event()
    posts = []
    forms = []
    proxy_url = "socks5h://proxy.invalid:1080"
    loser = "socks5h" if winner == "direct" else "direct"
    winning_time = "07:15" if winner == "direct" else "08:30"

    def log(line):
        logs.append(line)
        if line.startswith("times.json race") and f"route={loser}: " in line:
            loser_logged.set()

    c = AisClient("a@example.com", "p", logger=log, times_socks_proxy=proxy_url)
    c.session.cookies.set("_yatri_session", "signed-in", domain="ais.usvisa-info.com")

    def route_of(session):
        return "socks5h" if session.proxies else "direct"

    def times(schedule_id, facility_id, day, session, **kwargs):
        route = route_of(session)
        if route == loser:
            session.cookies.set("_yatri_session", "losing-cookie", domain="ais.usvisa-info.com")
        both_lookup.wait(timeout=3)
        if route == loser:
            assert release_loser.wait(timeout=3)
            return ["09:00"]
        return [winning_time]

    def open_form(schedule_id):
        route = route_of(c._page_session)
        forms.append(route)
        return Page(
            f'<form id="appointment-form" action="/submit">'
            f'<input type="hidden" name="authenticity_token" value="{route}-token"></form>',
            base_url="https://ais.usvisa-info.com/appointment", used_proxy=(route != "direct"),
        )

    def post(session, url, data, **kwargs):
        route = route_of(session)
        assert session is not c.session
        assert session.cookies.get("_yatri_session") == "signed-in"
        assert not loser_logged.is_set()
        assert not kwargs["allow_redirects"]
        posts.append((route, data["authenticity_token"], data["appointments[consulate_appointment][time]"]))
        both_post.wait(timeout=3)
        return Resp(200, text="successfully scheduled") if route == winner else Resp(403, text="invalid")

    monkeypatch.setattr(c, "_read_available_times", times)
    monkeypatch.setattr(c, "open_appointment_page", open_form)
    monkeypatch.setattr(c, "current_appointment", lambda schedule_id: None)
    monkeypatch.setattr(http.Session, "post", post)
    warmed = c.prewarm_booking("111")
    warmed.known_times = {94: ["06:30"]}
    slot = Slot("111", 94, date(2027, 7, 29))
    try:
        assert c.book_prewarmed(slot, warmed, dry_run=False, speculative=True)
        assert slot.time == winning_time
        assert any(f"winner={winner}" in line for line in logs)
    finally:
        release_loser.set()
        assert loser_logged.wait(timeout=3)

    assert forms == ["direct"], "both routes must reuse the prewarmed form without re-fetching"
    assert c.session.cookies.get("_yatri_session") == "signed-in"
    assert sorted(posts) == [("direct", "direct-token", winning_time),
                             ("socks5h", "direct-token", winning_time)]
    assert [line for line in logs if "booking prewarm miss" in line] == []


def test_dual_booking_does_not_share_a_single_use_captcha_form_across_routes(monkeypatch):
    logs, forms, posts = [], [], []
    proxy_url = "socks5h://proxy.invalid:1080"
    c = AisClient("a@example.com", "p", logger=logs.append, times_socks_proxy=proxy_url)

    def route_of(session):
        return "socks5h" if session.proxies else "direct"

    def open_form(schedule_id):
        route = route_of(c._page_session)
        forms.append(route)
        return Page(
            f'<form id="appointment-form" action="/submit">'
            f'<input type="hidden" name="authenticity_token" value="{route}-token"></form>',
            base_url="https://ais.usvisa-info.com/appointment", used_proxy=(route != "direct"),
        )

    def post(session, url, data, **kwargs):
        route = route_of(session)
        posts.append((route, data["authenticity_token"]))
        return Resp(200, text="successfully scheduled")

    monkeypatch.setattr(c, "open_appointment_page", open_form)
    monkeypatch.setattr(http.Session, "post", post)
    warmed = c.prewarm_booking("111")
    warmed.payload["g-recaptcha-response"] = "one-time-captcha"

    assert c.book_prewarmed(Slot("111", 94, date(2027, 7, 29), "08:00"), warmed, dry_run=False)
    assert forms == ["direct", "socks5h"]
    assert sorted(posts) == [("direct", "direct-token"), ("socks5h", "socks5h-token")]
    assert any(
        "booking prewarm miss for schedule 111 route=socks5h: form was fetched on a different route" in line
        for line in logs
    )


def test_cookie_rotation_does_not_invalidate_prewarmed_aggressive_or_dual_booking(monkeypatch):
    logs, posted_cookies = [], []
    c = AisClient("a@example.com", "p", logger=logs.append,
                  times_socks_proxy="socks5h://proxy.invalid:1080")
    c.session.cookies.set("_yatri_session", "initial-cookie", domain="ais.usvisa-info.com")

    monkeypatch.setattr(c, "open_appointment_page", lambda sid: Page(
        '<form id="appointment-form" action="https://ais.usvisa-info.com/submit">'
        '<input type="hidden" name="authenticity_token" value="warm-tok"></form>',
        base_url="https://ais.usvisa-info.com/appointment", used_proxy=False,
    ))
    warmed = c.prewarm_booking("111")
    assert warmed is not None

    # Simulate AIS rotating _yatri_session and WAF setting a cookie during days.json.
    c.session.cookies.set("_yatri_session", "rotated-cookie", domain="ais.usvisa-info.com")
    c.session.cookies.set("__cf_bm", "cf-token", domain="ais.usvisa-info.com")

    def fake_post(session, url, *, data, **kwargs):
        posted_cookies.append((session.cookies.get("_yatri_session"), data["authenticity_token"]))
        return Resp(302)

    monkeypatch.setattr(c, "get_available_times", lambda *a: None)
    monkeypatch.setattr(c, "current_appointment", lambda sid: "29 July, 2027")
    monkeypatch.setattr(http.Session, "post", fake_post)
    monkeypatch.setattr(http.limiter, "acquire_booking", lambda *a: True)

    slot = Slot("111", 94, date(2027, 7, 29))
    assert c.book_prewarmed(slot, warmed, dry_run=False, aggressive=True) is True
    assert posted_cookies and all(entry == ("rotated-cookie", "warm-tok") for entry in posted_cookies)
    assert not any("aggressive booking skipped" in line for line in logs)

    # Dual-route non-aggressive booking also reuses the prewarmed form after cookie rotation.
    posted_cookies.clear()
    warmed2 = c.prewarm_booking("111", force=True)
    c.session.cookies.set("_yatri_session", "rotated-cookie-2", domain="ais.usvisa-info.com")
    assert c.book_prewarmed(
        Slot("111", 94, date(2027, 7, 29), "10:00"), warmed2, dry_run=False, aggressive=False
    ) is True
    assert posted_cookies == [("rotated-cookie-2", "warm-tok"), ("rotated-cookie-2", "warm-tok")]
    assert not any("booking prewarm miss" in line for line in logs)


def test_aggressive_booking_follows_current_session_proxy_after_failover(monkeypatch):
    used_proxies = []
    c = client()
    c.session.proxies.update({"http": "socks5h://vpn.invalid:1080", "https": "socks5h://vpn.invalid:1080"})
    monkeypatch.setattr(c, "open_appointment_page", lambda sid: Page(
        '<form id="appointment-form" action="https://ais.usvisa-info.com/submit">'
        '<input type="hidden" name="authenticity_token" value="warm-tok"></form>',
        base_url="https://ais.usvisa-info.com/appointment", used_proxy=True,
    ))
    warmed = c.prewarm_booking("111")
    assert warmed.source_proxy == "socks5h://vpn.invalid:1080"

    # Simulate NetworkGuard falling back to direct.
    c.session.proxies.clear()

    def fake_post(session, url, *, data, **kwargs):
        used_proxies.append(dict(session.proxies))
        return Resp(302)

    monkeypatch.setattr(c, "get_available_times", lambda *a: None)
    monkeypatch.setattr(c, "current_appointment", lambda sid: "29 July, 2027")
    monkeypatch.setattr(http.Session, "post", fake_post)
    monkeypatch.setattr(http.limiter, "acquire_booking", lambda *a: True)

    assert c.book_prewarmed(Slot("111", 94, date(2027, 7, 29)), warmed, dry_run=False, aggressive=True)
    assert used_proxies and all(p == {} for p in used_proxies)


def test_load_cookies_and_relogin_invalidate_previous_prewarmed_form(tmp_path, monkeypatch):
    c = client()
    warmed = _warm()
    warmed.source_proxy = ""
    warmed.source_user_agent = c.session.headers["User-Agent"]
    c._prewarmed["111"] = warmed

    session_file = tmp_path / "session.json"
    c.session.cookies.set("_yatri_session", "v1", domain="ais.usvisa-info.com")
    c.save_cookies(session_file)

    assert c.load_cookies(session_file) is True
    assert c.peek_prewarmed("111", 120) is None
    assert c._prewarm_miss_reason(
        Slot("111", 94, date(2027, 7, 29)), warmed, "", c.session
    ) == "session changed"


def test_worker_prewarm_refreshes_ahead_of_expiry_margin(tmp_path):
    w = _worker(tmp_path, poll_interval=10, http_timeout=30, booking_prewarm_ttl=120)
    # Margin = 10 + 30 + 15 = 55s -> min(60, 65) = 60s refresh threshold.
    assert w._prewarm_refresh_ttl() == 60.0

    w_long = _worker(tmp_path, poll_interval=10, http_timeout=30, booking_prewarm_ttl=300)
    # Margin = 55s -> min(150, 245) = 150s refresh threshold.
    assert w_long._prewarm_refresh_ttl() == 150.0

    seen_ttls = []

    class RecordingClient:
        def prewarm_booking(self, schedule_id, force=False, ttl=120.0):
            seen_ttls.append((schedule_id, ttl))

    from app.ais_client import Schedule
    from app.config import Account, Application, Target, Target
    app = Application(schedule_id="111", label="x", target=Target(consulates=[TRT]))
    sched = Schedule(id="111", action_label="Reschedule Appointment", continue_url="/x")
    w_long._discovery_cache["A"] = (0.0, [(app, sched)])
    w_long._prewarm_bookings(RecordingClient(), w_long.config.accounts[0])
    assert seen_ttls == [("111", 150.0)]


@pytest.mark.parametrize("stale_form", [False, True], ids=["cache-empty", "expired"])
def test_dual_booking_logs_misses_post_status_redirects_and_readback(monkeypatch, stale_form):
    logs, posts, readbacks = [], [], []
    c = AisClient("a@example.com", "p", logger=logs.append,
                  times_socks_proxy="socks5h://proxy.invalid:1080")
    if stale_form:
        warmed = _warm()
        warmed.fetched_at -= 200
        c._prewarmed["111"] = warmed

    def open_form(schedule_id):
        return Page('<form id="appointment-form" action="/submit"></form>',
                    base_url=c.appointment_url(schedule_id))

    def post(session, url, **kwargs):
        assert kwargs["allow_redirects"] is False
        if session.proxies:
            posts.append("socks5h")
            return Resp(422, text='{"error":"Invalid authenticity token."}')
        posts.append("direct")
        response = Resp(302, text="")
        response.headers["Location"] = "/en-ca/niv/schedule/111/appointment?token=secret-query"
        response.headers["Set-Cookie"] = "_yatri_session=secret-cookie"
        return response

    def readback(url, referer=""):
        assert url == c.continue_actions_url("111")
        readbacks.append(url)
        return Page(
            '<div role="alert"><div>The selected time slot is no longer available.</div>'
            '<input type="hidden" name="authenticity_token" value="secret-form">'
            '<script>secret-script</script></div><p>Consular Appointment: 1 August, 2027</p>'
        )

    monkeypatch.setattr(c, "open_appointment_page", open_form)
    monkeypatch.setattr(c, "_get_page", readback)
    monkeypatch.setattr(http.Session, "post", post)

    assert c.book(Slot("111", 94, date(2027, 7, 29), "07:15"), dry_run=False) is False
    assert sorted(posts) == ["direct", "socks5h"]
    assert readbacks == [c.continue_actions_url("111")] * 2
    reason = "form expired" if stale_form else "no cached form"
    for route in posts:
        assert any(f"booking prewarm miss for schedule 111 route={route}: {reason}" in line
                   for line in logs)
    assert any('route=direct HTTP 302 redirects=["302 -> https://ais.usvisa-info.com/'
               'en-ca/niv/schedule/111/appointment?[redacted]"] followed=0' in line for line in logs)
    assert any('route=socks5h HTTP 422' in line and
               'site_message=["Invalid authenticity token."]' in line for line in logs)
    assert any('booking readback for schedule 111 route=direct: '
               'site_message=["The selected time slot is no longer available."]' in line for line in logs)
    assert "secret-" not in "\n".join(logs)


@pytest.mark.parametrize("dry_run, times", [(True, ["07:15"]), (False, [])])
def test_dual_booking_preserves_dry_run_and_requires_a_time(monkeypatch, dry_run, times):
    c = AisClient("a@example.com", "p", times_socks_proxy="socks5h://proxy.invalid:1080")
    forms = []

    def open_form(schedule_id):
        forms.append(schedule_id)
        return Page('<form id="appointment-form" action="/submit"></form>')

    monkeypatch.setattr(c, "get_available_times", lambda *args: times)
    monkeypatch.setattr(c, "open_appointment_page", open_form)
    monkeypatch.setattr(http.Session, "post", lambda *a, **kw: pytest.fail("unexpected final POST"))
    assert c.book(Slot("111", 94, date(2027, 7, 29)), dry_run=dry_run) is False
    assert len(forms) == (2 if times else 0)


@pytest.mark.parametrize("direct_result", [[], None, ["invalid"], SessionExpired("401")])
def test_empty_failed_or_invalid_route_waits_for_a_valid_result(monkeypatch, direct_result):
    first_result = Event()
    logs = []

    def log(line):
        logs.append(line)
        if "route=direct: " in line:
            first_result.set()

    c = AisClient("a@example.com", "p", logger=log, times_socks_proxy="socks5://proxy.invalid:1080")

    def times(schedule_id, facility_id, day, session, **kwargs):
        if session.proxies:
            assert first_result.wait(timeout=3)
            return ["08:30"]
        if isinstance(direct_result, Exception):
            raise direct_result
        return direct_result

    monkeypatch.setattr(c, "_read_available_times", times)
    assert c.get_available_times("111", 94, date(2027, 7, 29)) == ["08:30"]
    assert any("winner=socks5" in line for line in logs)


@pytest.mark.parametrize("proxy_result, expected", [([], []), (None, None)])
def test_race_with_no_winner_distinguishes_empty_from_incomplete(monkeypatch, proxy_result, expected):
    c = AisClient("a@example.com", "p", times_socks_proxy="socks5://proxy.invalid:1080")
    monkeypatch.setattr(c, "_read_available_times",
                        lambda s, f, d, session, **kw: proxy_result if session.proxies else [])
    assert c.get_available_times("111", 94, date(2027, 7, 29)) == expected


def test_parallel_times_logs_raw_arrays_and_missing_fields(monkeypatch):
    logs = []
    c = AisClient("a@example.com", "p", logger=logs.append,
                  times_socks_proxy="socks5://proxy.invalid:1080")

    def json_meta(url, referer="", session=None):
        payload = ({"business_times": None} if session.proxies else
                   {"available_times": [None], "business_times": []})
        return payload, None, False

    monkeypatch.setattr(c, "_get_json_meta", json_meta)

    assert c.get_available_times("111", 94, date(2027, 7, 29)) == []
    assert any("direct HTTP payload: available_times=[null] business_times=[]" in line for line in logs)
    assert any("socks5 HTTP payload: available_times=missing business_times=null" in line for line in logs)


def test_speculative_skips_times_json_when_a_roster_is_remembered(monkeypatch):
    """A remembered time lets the POST go out without waiting for times.json."""
    c = client()
    calls = {"times": 0, "posts": []}

    def no_times(s, f, d):
        calls["times"] += 1
        return ["07:15"]

    def fake_post(url, data=None, headers=None, timeout=None, allow_redirects=None):
        calls["posts"].append(data["appointments[consulate_appointment][time]"])
        return Resp(200, text="successfully scheduled")

    monkeypatch.setattr(c, "get_available_times", no_times)
    monkeypatch.setattr(c.session, "post", fake_post)

    slot = Slot("111", 94, date(2027, 7, 29))
    ok = c.book_prewarmed(slot, _warm({94: ["07:15"]}),
                          dry_run=False, speculative=True)
    assert ok is True
    assert calls["times"] == 0, "the whole point is to skip that round trip"
    assert calls["posts"] == ["07:15"]


def test_speculative_falls_back_when_the_guess_is_stale(monkeypatch):
    c = client()
    calls = {"times": 0, "posts": []}

    def fake_post(url, data=None, headers=None, timeout=None, allow_redirects=None):
        t = data["appointments[consulate_appointment][time]"]
        calls["posts"].append(t)
        return Resp(200, text="successfully scheduled" if t == "09:30" else "no luck")

    monkeypatch.setattr(c, "current_appointment", lambda s: None)
    monkeypatch.setattr(c, "get_available_times",
                        lambda s, f, d: (calls.__setitem__("times", calls["times"] + 1),
                                         ["09:30"])[1])
    monkeypatch.setattr(c.session, "post", fake_post)

    slot = Slot("111", 94, date(2027, 7, 29))
    ok = c.book_prewarmed(slot, _warm({94: ["07:15"]}),
                          dry_run=False, speculative=True)
    assert ok is True
    assert calls["posts"] == ["07:15", "09:30"], "guess first, then the real time"
    assert calls["times"] == 1


def test_speculative_is_inert_without_a_remembered_roster(monkeypatch):
    c = client()
    calls = {"times": 0}
    monkeypatch.setattr(c, "get_available_times",
                        lambda s, f, d: (calls.__setitem__("times", 1), ["07:15"])[1])
    monkeypatch.setattr(c.session, "post",
                        lambda *a, **k: Resp(200, text="successfully scheduled"))
    slot = Slot("111", 94, date(2027, 7, 29))
    c.book_prewarmed(slot, _warm(), dry_run=False, speculative=True)
    assert calls["times"] == 1, "no roster means no guess, so times.json is required"


@pytest.mark.parametrize("shown,confirmed", [("29 July, 2027", True), ("1 August, 2027", False), ("unknown", False)])
def test_aggressive_booking_posts_each_candidate_in_parallel_then_reads_back(monkeypatch, shown, confirmed):
    c = client()
    logs = []
    posted = []
    routes_seen = []
    readbacks = []
    c._times_socks_proxy = "socks5h://other.example:1080"
    warmed = _warm()
    warmed.source_proxy = ""
    warmed.source_user_agent = c.session.headers["User-Agent"]
    c._prewarmed["111"] = warmed
    expected = [
        "07:30", "07:45", "08:00", "08:15", "08:30", "08:45", "09:00", "09:15", "09:30",
        "09:45", "10:00", "10:15", "10:30", "10:45", "11:00", "11:15", "11:30",
    ]
    failed_once = Event()

    def fake_post(session, url, *, data, headers, allow_redirects, **kwargs):
        assert allow_redirects is False
        route_name, transport_session = c._booking_transport.get()
        assert transport_session is session
        assert route_name in ("direct", "socks5h")
        assert headers["X-CSRF-Token"] == "tok"
        assert data["appointments[consulate_appointment][date]"] == "2027-07-29"
        assert data["appointments[consulate_appointment][facility_id]"] == "94"
        candidate = data["appointments[consulate_appointment][time]"]
        posted.append(candidate)
        routes_seen.append(route_name)
        if candidate == "07:30" and not failed_once.is_set():
            failed_once.set()
            raise http.Timeout("POST response lost")
        return Resp(422, text='<div role="alert">Time no longer available</div>')

    def readback(url):
        assert set(posted) == set(expected)
        readbacks.append(url)
        return Page(f"<p>Consular Appointment: {shown}</p>", base_url=url)

    monkeypatch.setattr(c, "_log", logs.append)
    monkeypatch.setattr(c, "_get_page", readback)
    monkeypatch.setattr(c, "get_available_times", lambda *a: None)
    monkeypatch.setattr(http.Session, "post", fake_post)
    monkeypatch.setattr(http.limiter, "acquire_booking", lambda *a: True)
    slot = Slot("111", 94, date(2027, 7, 29))

    assert c.book_prewarmed(slot, warmed, aggressive=True, dry_run=False) is confirmed
    assert set(posted) == set(expected)
    assert set(routes_seen) == {"direct", "socks5h"}
    assert readbacks == [c.continue_actions_url("111")]
    assert slot.post_attempted
    # 17 blind candidates, with no blind retry storm after the Timeout on 07:30.
    assert slot.aggressive_posts == 17
    assert slot.confirmed_appointment == (shown if confirmed else None)
    assert slot.time == ""
    assert c.peek_prewarmed("111", 120) is None
    responses = [line for line in logs if "booking POST response" in line]
    assert len(responses) == 17
    assert any("HTTP n/a error=Timeout" in line and line.endswith("07:30") for line in responses)
    assert not any("retrying 07:30" in line for line in logs)
    assert any('HTTP 422' in line and 'site_message=["Time no longer available"]' in line
               and line.endswith("11:30") for line in responses)
    assert any("booking_tps=1 POST(s)/s" in line for line in logs)
    assert any("posted=17/17" in line for line in logs)


def test_aggressive_booking_tps_zero_puts_every_candidate_in_flight_at_once(monkeypatch):
    """booking_tps=0: no limiter, no in-flight cap, no 15s give-up on blind POSTs.

    12-16 sent 2 of 17 candidates (one route x cap 2, each hung 15s); here the
    barrier only opens once all 17 POSTs are in flight together.
    """
    c = client()
    warmed = _warm()
    warmed.source_proxy = ""
    warmed.source_user_agent = c.session.headers["User-Agent"]
    expected = c._aggressive_candidates(warmed, 95)
    all_in_flight = Barrier(len(expected), timeout=3)
    timeouts, logs = [], []

    def fake_post(session, url, *, data, timeout=None, **kwargs):
        timeouts.append(timeout)
        all_in_flight.wait()
        return Resp(422)

    def no_pacing(*a):
        raise AssertionError("booking_tps=0 must not pace blind POSTs")

    monkeypatch.setattr(c, "_log", logs.append)
    monkeypatch.setattr(c, "get_available_times", lambda *a: None)
    monkeypatch.setattr(c, "current_appointment", lambda sid: "1 November, 2027")
    monkeypatch.setattr(http.Session, "post", fake_post)
    monkeypatch.setattr(http.limiter, "acquire_booking", no_pacing)

    slot = Slot("111", 95, date(2027, 7, 29))
    c._note_days_answer("111", 95, "direct(early)", [date(2027, 7, 29)])
    assert c.book_prewarmed(slot, warmed, aggressive=True, dry_run=False, booking_tps=0) is False
    assert slot.aggressive_posts == len(expected) == 17
    assert set(timeouts) == {c.timeout}
    assert any("all at once" in line for line in logs)
    # One audit line separates our own delay from the site's.
    audit = [line for line in logs if line.startswith("speed audit for schedule 111")]
    assert len(audit) == 1
    assert "route=direct(early)" in audit[0]
    assert "17 blind POST(s) on the wire +" in audit[0]
    assert "site/network time per POST" in audit[0]
    worst_ms = int(audit[0].rsplit("client-side worst ", 1)[1].removesuffix("ms"))
    assert 0 <= worst_ms < 2000


def test_aggressive_booking_retries_502_on_alternate_route(monkeypatch):
    from app import ais_client

    logs, attempts = [], []
    direct_first_done = Event()
    c = client()
    c._times_socks_proxy = "socks5h://other.example:1080"
    c.session.proxies.update({"http": c._times_socks_proxy, "https": c._times_socks_proxy})
    warmed = _warm()
    warmed.source_proxy = c._times_socks_proxy
    warmed.source_user_agent = c.session.headers["User-Agent"]

    def fake_post(session, url, *, data, **kwargs):
        route_name, _ = c._booking_transport.get()
        candidate = data["appointments[consulate_appointment][time]"]
        attempts.append((candidate, route_name))
        if candidate == "10:00" and route_name == "direct":
            if not direct_first_done.is_set():
                direct_first_done.set()
                return Resp(422)
            return Resp(302)
        if candidate == "10:00" and route_name == "socks5h":
            assert direct_first_done.wait(timeout=3)
            return Resp(502)
        return Resp(422)

    monkeypatch.setattr(ais_client, "AGGRESSIVE_EXACT_RETRY_DELAY", 0.0)
    monkeypatch.setattr(c, "_log", logs.append)
    monkeypatch.setattr(c, "get_available_times", lambda *a: ["10:00"])
    monkeypatch.setattr(c, "current_appointment", lambda sid: "29 July, 2027")
    monkeypatch.setattr(http.Session, "post", fake_post)
    monkeypatch.setattr(http.limiter, "acquire_booking", lambda booking_tps, stop: not stop.wait(timeout=3))

    assert c.book_prewarmed(Slot("111", 94, date(2027, 7, 29)), warmed, aggressive=True, dry_run=False)
    assert ("10:00", "socks5h") in attempts
    assert ("10:00", "direct") in attempts
    assert any("retrying 10:00 on route=direct after HTTP 502" in line for line in logs)


def test_aggressive_booking_prioritizes_exact_times_from_parallel_times_json(monkeypatch):
    logs, posted, reservations = [], [], []
    first_blind_started = Event()
    release_times = Event()
    both_exact = Barrier(2, timeout=3)
    c = client()
    c._times_socks_proxy = "socks5h://other.example:1080"
    warmed = _warm()
    warmed.source_proxy = ""
    warmed.source_user_agent = c.session.headers["User-Agent"]

    def fake_times(schedule_id, facility_id, day):
        assert first_blind_started.wait(timeout=3)
        assert release_times.wait(timeout=3)
        return ["13:15"]

    def reserve(booking_tps, stop):
        reservations.append(1)
        if len(reservations) == 1:
            return True
        release_times.set()
        assert stop.wait(timeout=3)
        return False

    def fake_post(session, url, *, data, **kwargs):
        route_name, _ = c._booking_transport.get()
        candidate = data["appointments[consulate_appointment][time]"]
        posted.append((candidate, route_name))
        first_blind_started.set()
        if candidate == "13:15":
            both_exact.wait()
            return Resp(302)
        return Resp(422)

    monkeypatch.setattr(c, "_log", logs.append)
    monkeypatch.setattr(c, "get_available_times", fake_times)
    monkeypatch.setattr(c, "current_appointment", lambda sid: "29 July, 2027")
    monkeypatch.setattr(http.Session, "post", fake_post)
    monkeypatch.setattr(http.limiter, "acquire_booking", reserve)

    slot = Slot("111", 94, date(2027, 7, 29))
    assert c.book_prewarmed(slot, warmed, aggressive=True, dry_run=False) is True
    assert slot.time == "13:15"
    assert ("13:15", "direct") in posted
    assert ("13:15", "socks5h") in posted
    # Blind guessing stopped after the first candidate instead of firing all 17.
    assert len([t for t, _ in posted if t != "13:15"]) == 1
    assert c._known_times[94] == ["13:15"]


def test_aggressive_booking_stops_blind_posts_when_times_json_is_empty(monkeypatch):
    logs, posted = [], []
    times_returned = Event()
    c = client()
    warmed = _warm()
    warmed.source_proxy = ""
    warmed.source_user_agent = c.session.headers["User-Agent"]

    def fake_times(*args):
        times_returned.set()
        return []

    def reserve(booking_tps, stop):
        assert times_returned.wait(timeout=3)
        return not stop.wait(timeout=0.5)

    monkeypatch.setattr(c, "_log", logs.append)
    monkeypatch.setattr(c, "get_available_times", fake_times)
    monkeypatch.setattr(http.Session, "post", lambda *a, **kw: posted.append(1) or Resp(422))
    monkeypatch.setattr(http.limiter, "acquire_booking", reserve)

    slot = Slot("111", 94, date(2027, 7, 29))
    assert c.book_prewarmed(slot, warmed, aggressive=True, dry_run=False) is False
    assert posted == []
    assert slot.no_time_slots is True
    assert any("times.json returned no slots; stopping blind POSTs" in line for line in logs)


def test_aggressive_booking_uses_remembered_times_first(monkeypatch):
    c = client()
    c.remember_times("111", 95, ["10:00", "10:15"])
    warmed = _warm()
    candidates = c._aggressive_candidates(warmed, 95)
    assert candidates[:2] == ("10:00", "10:15")
    assert len(candidates) == 17


@pytest.mark.parametrize("status", [302, 429])
def test_aggressive_booking_uses_rate_limit_and_stops_pending_posts(monkeypatch, status):
    c = client()
    warmed = _warm()
    warmed.source_proxy = ""
    warmed.source_user_agent = c.session.headers["User-Agent"]
    posts, reservations, readbacks = [], [], []

    def reserve(booking_tps, stop):
        assert booking_tps == 1.0
        reservations.append(1)
        if len(reservations) > 1:
            assert stop.wait(5)
        return not stop.is_set()

    def post(session, url, *, data, **kwargs):
        posts.append(data["appointments[consulate_appointment][time]"])
        return Resp(status)

    def current_appointment(schedule_id):
        readbacks.append(schedule_id)
        return "29 July, 2027" if status == 302 else "1 August, 2027"

    monkeypatch.setattr(c, "get_available_times", lambda *a: None)
    monkeypatch.setattr(http.limiter, "acquire_booking", reserve)
    monkeypatch.setattr(http.Session, "post", post)
    monkeypatch.setattr(c, "current_appointment", current_appointment)
    slot = Slot("111", 94, date(2027, 7, 29))

    with http.urgent():
        assert c.book_prewarmed(slot, warmed, aggressive=True, dry_run=False) is (status == 302)
    assert 1 <= len(reservations) <= 2
    assert posts == ["08:00"]
    assert slot.aggressive_posts == 1
    assert readbacks == ["111"]


def test_aggressive_booking_dry_run_sends_no_requests(monkeypatch):
    c = client()
    warmed = _warm()
    warmed.source_proxy = ""
    warmed.source_user_agent = c.session.headers["User-Agent"]
    monkeypatch.setattr(c, "_route_session", lambda *a: pytest.fail("unexpected route request"))
    monkeypatch.setattr(c, "get_available_times", lambda *a: pytest.fail("unexpected times.json"))
    slot = Slot("111", 94, date(2027, 7, 29))

    assert not c.book_prewarmed(slot, warmed, aggressive=True, dry_run=True)
    assert not slot.post_attempted


def test_aggressive_booking_falls_back_when_prewarm_route_is_unknown(monkeypatch):
    c = client()
    slot = Slot("111", 94, date(2027, 7, 29))
    monkeypatch.setattr(c, "get_available_times", lambda *a: ["08:00"])

    assert not c.book_prewarmed(slot, _warm(), aggressive=True, dry_run=True)
    assert slot.time == "08:00"
    assert not slot.post_attempted


def test_remember_times_records_the_roster_for_later():
    c = client()
    c._prewarmed["111"] = _warm()
    c.remember_times("111", 94, ["07:15", "08:00"])
    assert c._prewarmed["111"].known_times[94] == ["07:15", "08:00"]
    # An empty roster teaches nothing and must not erase what is known.
    c.remember_times("111", 94, [])
    assert c._prewarmed["111"].known_times[94] == ["07:15", "08:00"]


def test_aggressive_booking_dispatches_trailing_times_json_route_slots(monkeypatch):
    """If the trailing times.json route discovers a new slot (e.g. 10:30), POST it too."""
    logs, posted = [], []
    first_exact_seen = Event()
    confirmed_slot = Event()
    c = client()
    c._times_socks_proxy = "socks5h://other.example:1080"
    warmed = _warm()
    warmed.source_proxy = ""
    warmed.source_user_agent = c.session.headers["User-Agent"]

    def fake_read_times(schedule_id, facility_id, day, session=None, **kwargs):
        if session is not None and session.proxies:
            assert first_exact_seen.wait(timeout=3)
            return ["10:30"]
        return ["10:15"]

    def fake_post(session, url, *, data, **kwargs):
        route_name, _ = c._booking_transport.get()
        candidate = data["appointments[consulate_appointment][time]"]
        posted.append((candidate, route_name))
        if candidate == "10:15":
            first_exact_seen.set()
            return Resp(302)
        if candidate == "10:30":
            confirmed_slot.set()
            return Resp(302)
        return Resp(422)

    def fake_current(sid):
        # Hold the first readback briefly so the trailing route arrives cleanly.
        if not confirmed_slot.is_set():
            confirmed_slot.wait(timeout=1.0)
        return "29 July, 2027" if confirmed_slot.is_set() else "1 November, 2027"

    monkeypatch.setattr(c, "_log", logs.append)
    monkeypatch.setattr(c, "_read_available_times", fake_read_times)
    monkeypatch.setattr(c, "current_appointment", fake_current)
    monkeypatch.setattr(http.Session, "post", fake_post)
    monkeypatch.setattr(http.limiter, "acquire_booking", lambda booking_tps, stop: not stop.wait(timeout=3))

    slot = Slot("111", 95, date(2027, 7, 29))
    assert c.book_prewarmed(slot, warmed, aggressive=True, dry_run=False) is True
    assert any(t == "10:15" for t, _ in posted)
    assert any(t == "10:30" for t, _ in posted)
    assert "10:15" in c._known_times[95] and "10:30" in c._known_times[95]
    assert any("trailing times.json (route=socks5h)" in line and "10:30" in line for line in logs)


def test_aggressive_exact_post_retries_multiple_502s_until_success(monkeypatch):
    """Exact POSTs should retry transient 502s more than once before giving up."""
    from app import ais_client

    logs, attempts = [], []
    c = client()
    c._times_socks_proxy = "socks5h://other.example:1080"
    warmed = _warm()
    warmed.source_proxy = ""
    warmed.source_user_agent = c.session.headers["User-Agent"]

    def fake_post(session, url, *, data, **kwargs):
        route_name, _ = c._booking_transport.get()
        candidate = data["appointments[consulate_appointment][time]"]
        attempts.append((candidate, route_name))
        if candidate == "10:15":
            # Fail the first 5 exact attempts across both routes with HTTP 502;
            # by pigeonhole principle at least one worker must reach retry (2/3)
            # before the 6th attempt succeeds.
            exact_count = sum(1 for t, _ in attempts if t == "10:15")
            if exact_count <= 5:
                return Resp(502)
            return Resp(302)
        return Resp(422)

    monkeypatch.setattr(ais_client, "AGGRESSIVE_EXACT_RETRY_DELAY", 0.0)
    monkeypatch.setattr(c, "_log", logs.append)
    monkeypatch.setattr(c, "get_available_times", lambda *a: ["10:15"])
    monkeypatch.setattr(c, "current_appointment", lambda sid: "29 July, 2027")
    monkeypatch.setattr(http.Session, "post", fake_post)
    monkeypatch.setattr(http.limiter, "acquire_booking", lambda booking_tps, stop: not stop.wait(timeout=3))

    slot = Slot("111", 95, date(2027, 7, 29))
    assert c.book_prewarmed(slot, warmed, aggressive=True, dry_run=False) is True
    assert slot.time == "10:15"
    assert sum(1 for t, _ in attempts if t == "10:15") >= 6
    assert any("retrying 10:15" in line and "(2/3)" in line for line in logs)


def test_aggressive_booking_skips_stale_blind_readback_and_redundant_final_readback(monkeypatch):
    """Stale blind POSTs use a capped timeout and skip readbacks; exact readback isn't repeated."""
    from app import ais_client

    blind_started = Event()
    exact_started = Event()
    times_done = Event()
    timeouts_seen = {}
    readbacks = []
    c = client()
    c.timeout = 30
    warmed = _warm()
    warmed.source_proxy = ""
    warmed.source_user_agent = c.session.headers["User-Agent"]

    def fake_times(*args):
        assert blind_started.wait(timeout=3)
        times_done.set()
        return ["10:15"]

    def reserve(booking_tps, stop):
        if not blind_started.is_set():
            return True
        assert stop.wait(timeout=3)
        return False

    def fake_post(session, url, *, data, timeout=None, **kwargs):
        candidate = data["appointments[consulate_appointment][time]"]
        timeouts_seen[candidate] = timeout
        if candidate != "10:15":
            blind_started.set()
            assert exact_started.wait(timeout=3)
            return Resp(302)
        exact_started.set()
        return Resp(302)

    def fake_current(sid):
        readbacks.append(sid)
        return "1 November, 2027"

    monkeypatch.setattr(c, "get_available_times", fake_times)
    monkeypatch.setattr(c, "current_appointment", fake_current)
    monkeypatch.setattr(http.Session, "post", fake_post)
    monkeypatch.setattr(http.limiter, "acquire_booking", reserve)

    slot = Slot("111", 95, date(2027, 7, 29))
    assert c.book_prewarmed(slot, warmed, aggressive=True, dry_run=False) is False
    assert timeouts_seen["08:00"] == ais_client.AGGRESSIVE_BLIND_POST_TIMEOUT
    assert timeouts_seen["10:15"] == 30
    # Only one readback from the exact 10:15 POST; neither stale blind 08:00 nor final fallback repeats it.
    assert readbacks == ["111"]


def test_aggressive_booking_skips_midflight_blind_readback_after_first_empty_times_route(monkeypatch):
    """Once any times.json route returns [], blind POSTs must not trigger mid-flight readbacks."""
    first_empty_logged = Event()
    blind_finished = Event()
    readbacks = []

    def log(line):
        if "route=socks5h: no time slots" in line:
            first_empty_logged.set()

    c = AisClient(
        "a@example.com", "p", logger=log,
        times_socks_proxy="socks5h://other.example:1080",
    )
    warmed = _warm()
    warmed.source_proxy = ""
    warmed.source_user_agent = c.session.headers["User-Agent"]

    def fake_read_times(schedule_id, facility_id, day, session=None, **kwargs):
        if session is not None and session.proxies:
            return []
        assert blind_finished.wait(timeout=3)
        return []

    reservations = []

    def reserve(booking_tps, stop):
        reservations.append(1)
        if len(reservations) == 1:
            return True
        assert stop.wait(timeout=3)
        return False

    def fake_post(session, url, *, data, **kwargs):
        assert first_empty_logged.wait(timeout=3)
        blind_finished.set()
        return Resp(302)

    def fake_current(sid):
        readbacks.append(sid)
        return "1 November, 2027"

    monkeypatch.setattr(c, "_read_available_times", fake_read_times)
    monkeypatch.setattr(c, "current_appointment", fake_current)
    monkeypatch.setattr(http.Session, "post", fake_post)
    monkeypatch.setattr(http.limiter, "acquire_booking", reserve)

    slot = Slot("111", 95, date(2027, 7, 29))
    assert c.book_prewarmed(slot, warmed, aggressive=True, dry_run=False) is False
    # Mid-flight readback was skipped after socks5h reported []; only one final safety readback ran.
    assert readbacks == ["111"]


def test_known_times_persisted_in_store_and_prioritized_after_restart(tmp_path):
    store_path = tmp_path / "store.json"
    store1 = Store(path=store_path)
    c1 = AisClient(
        "a@example.com", "p",
        known_times=store1.known_times(),
        on_remember_times=store1.record_known_times,
    )
    c1.remember_times("111", 95, ["10:15", "10:30"])
    c1.remember_times("111", 95, ["10:45"])
    assert c1._known_times[95] == ["10:45", "10:15", "10:30"]
    assert store1.save() is True

    # Simulate container restart: new Store + new AisClient restore Vancouver's remembered times.
    store2 = Store(path=store_path)
    assert store2.load() is True
    assert store2.known_times() == {95: ["10:45", "10:15", "10:30"]}
    c2 = AisClient("a@example.com", "p", known_times=store2.known_times())
    candidates = c2._aggressive_candidates(_warm(), 95)
    assert candidates[:3] == ("10:45", "10:15", "10:30")


def test_aggressive_default_candidates_spread_across_morning():
    c = client()
    candidates = c._aggressive_candidates(_warm(), 95)
    assert len(candidates) == 17
    assert candidates[:5] == ("08:00", "09:00", "10:00", "10:15", "10:30")
    assert set(candidates) == {
        f"{m // 60:02d}:{m % 60:02d}" for m in range(7 * 60 + 30, 11 * 60 + 31, 15)
    }


def test_aggressive_booking_does_not_retry_blind_502_and_stops_on_first_empty_times_route(monkeypatch):
    """Blind POSTs never retry 502s, and the first empty times.json route halts further blind POSTs."""
    first_empty = Event()
    release_direct_times = Event()
    posted = []

    c = AisClient(
        "a@example.com", "p",
        times_socks_proxy="socks5h://other.example:1080",
    )
    warmed = _warm()
    warmed.source_proxy = ""
    warmed.source_user_agent = c.session.headers["User-Agent"]

    def fake_read_times(schedule_id, facility_id, day, session=None, **kwargs):
        if session is not None and session.proxies:
            return []
        assert first_empty.wait(timeout=3)
        assert release_direct_times.wait(timeout=3)
        return []

    reservations = []

    def reserve(booking_tps, stop):
        reservations.append(1)
        if len(reservations) == 1:
            return True
        # Second reservation must wake on stop_blind from socks5h returning [] BEFORE direct returns.
        assert stop.wait(timeout=3)
        first_empty.set()
        release_direct_times.set()
        return False

    def fake_post(session, url, *, data, **kwargs):
        posted.append(data["appointments[consulate_appointment][time]"])
        return Resp(502)

    monkeypatch.setattr(c, "_read_available_times", fake_read_times)
    monkeypatch.setattr(c, "current_appointment", lambda sid: "1 November, 2027")
    monkeypatch.setattr(http.Session, "post", fake_post)
    monkeypatch.setattr(http.limiter, "acquire_booking", reserve)

    slot = Slot("111", 95, date(2027, 7, 29))
    assert c.book_prewarmed(slot, warmed, aggressive=True, dry_run=False) is False
    # Only the single pre-empty blind POST ran, with zero 502 retries.
    assert posted == ["08:00"]


def test_times_json_races_gateway_alongside_direct(monkeypatch):
    """When poll_gateway is configured, times.json races gateway in parallel with direct."""
    logs = []
    release_direct = Event()
    both_started = Barrier(2, timeout=3)
    c = AisClient("a@example.com", "p", logger=logs.append)
    gateway = c.session.poll_gateway = http.Gateway("https://gateway.invalid", "key")

    def fake_json_meta(url, referer="", session=None, gateway=None):
        both_started.wait()
        if gateway is not None:
            return {"available_times": ["10:15"], "business_times": ["10:15", "10:30"]}, None, False
        assert release_direct.wait(timeout=3)
        return {"available_times": [], "business_times": []}, None, False

    monkeypatch.setattr(c, "_get_json_meta", fake_json_meta)
    try:
        assert c.get_available_times("111", 95, date(2027, 7, 29)) == ["10:15", "10:30"]
        assert any("winner=gateway" in line for line in logs)
    finally:
        release_direct.set()


def test_facility_roster_learned_offpeak_persists_and_guides_aggressive_candidates(tmp_path):
    """Off-peak roster learning ranks learned slots ahead of the guesses and survives restarts."""
    from app.ais_client import Schedule
    from app.config import Account, Application, Target

    store_path = tmp_path / "store.json"
    store1 = Store(path=store_path)
    target = Target(consulates=[VAN], earliest=date(2026, 9, 1),
                    latest=date(2027, 5, 31), exclusions=[], prefer_earliest=True)
    acc = Account(name="A", email="a@e.com", password="p", target=target,
                  applications=[Application(schedule_id="111", label="L", target=target)])
    cfg = Config(accounts=[acc], telegram=TelegramConfig(), dashboard=DashboardConfig(),
                 data_dir=tmp_path, aggressive_booking=True)
    w = Worker(cfg, store1, TelegramNotifier(cfg.telegram, logger=lambda m: None))
    w.log = lambda m: None

    c1 = AisClient(
        "a@e.com", "p",
        known_times=store1.known_times(),
        on_remember_times=store1.record_known_times,
        facility_rosters=store1.facility_rosters(),
        on_remember_roster=store1.record_facility_roster,
    )
    times_calls = []

    def fake_times(sid, fid, day):
        times_calls.append((sid, fid, day))
        return ["08:00", "08:30", "09:00", "09:30", "10:00", "10:30", "13:00", "13:30"]

    c1.get_available_times = fake_times
    sched = Schedule(id="111", action_label="Reschedule Appointment", continue_url="/x")

    # During an urgent sniper burst, do NOT probe out-of-window dates.
    from app.strategies import SweepPlan
    w._active_sweep_plan = SweepPlan(sleep_seconds=1.0, urgent_poll=True)
    w._maybe_learn_facility_roster(acc, c1, "111", VAN, date(2028, 1, 26))
    assert times_calls == []

    # Off-peak: probes once, learns spread roster (including afternoon 13:00/13:30), skips repeat.
    w._active_sweep_plan = SweepPlan(sleep_seconds=60.0, urgent_poll=False)
    w._maybe_learn_facility_roster(acc, c1, "111", VAN, date(2028, 1, 26))
    w._maybe_learn_facility_roster(acc, c1, "111", VAN, date(2028, 1, 26))
    assert times_calls == [("111", VAN, date(2028, 1, 26))]
    assert store1.save() is True

    # Real-drop remembered time stays ahead of the learned roster after container restart.
    c1.remember_times("111", VAN, ["10:15"])
    assert store1.save() is True

    store2 = Store(path=store_path)
    assert store2.load() is True
    c2 = AisClient(
        "a@e.com", "p",
        known_times=store2.known_times(),
        facility_rosters=store2.facility_rosters(),
    )
    candidates = c2._aggressive_candidates(_warm(), VAN)
    assert candidates[0] == "10:15"
    assert "13:00" in candidates and "13:30" in candidates
    # Learned slots go ahead of the guesses; the guesses stay as a safety net.
    assert candidates.index("13:30") < candidates.index("07:45")


def test_partial_offpeak_roster_never_shrinks_candidates(tmp_path):
    """12-17: a lingering day showed only 07:30, the real drop was 10:30.

    One probe must not replace the 17 guesses with a single candidate, and
    later probes merge into the roster instead of overwriting it.
    """
    store = Store(path=tmp_path / "store.json")
    c = AisClient(
        "a@e.com", "p",
        facility_rosters=store.facility_rosters(),
        on_remember_roster=store.record_facility_roster,
    )
    c.remember_roster("111", VAN, ["07:30"])
    candidates = c._aggressive_candidates(_warm(), VAN)
    assert candidates[0] == "07:30"
    assert "10:30" in candidates
    assert len(candidates) == 17

    c.remember_roster("111", VAN, ["13:00"])
    assert set(c._facility_rosters[VAN]) == {"07:30", "13:00"}
    assert set(store.facility_rosters()[VAN]) == {"07:30", "13:00"}
    assert len(c._aggressive_candidates(_warm(), VAN)) == 18


def test_store_merges_rosters_from_separate_clients(tmp_path):
    store = Store(path=tmp_path / "store.json")
    store.record_facility_roster(VAN, ["07:30"])
    store.record_facility_roster(VAN, ["10:30"])
    assert store.facility_rosters()[VAN] == ["10:30", "07:30"]


# ---------------------------------------------------------------------------
# Adaptive interval, keyed on consulate-local time
# ---------------------------------------------------------------------------

TRT, VAN = 94, 95


def _worker(tmp_path, consulates=(TRT,), **cfg):
    """A worker watching `consulates`, so local-hour lookups have something to read."""
    from app.config import Account, Target

    target = Target(consulates=list(consulates), earliest=None, latest=None,
                    exclusions=[], prefer_earliest=True)
    accounts = [Account(name="A", email="a@e.com", password="p", target=target)]
    config = Config(accounts=accounts, telegram=TelegramConfig(),
                    dashboard=DashboardConfig(), data_dir=tmp_path, **cfg)
    store = Store(path=config.store_file)
    return Worker(config, store,
                  TelegramNotifier(config.telegram, logger=lambda m: None))


def _at(monkeypatch, hours):
    """Pin the local hour reported for each facility id."""
    import app.worker as mod
    monkeypatch.setattr(mod, "consulate_local_hour", lambda fid: hours[fid])


def test_interval_is_unchanged_when_no_active_hours_are_set(tmp_path):
    w = _worker(tmp_path, poll_interval=300, fast_poll_interval=10)
    assert w._current_interval() == 300, "fast interval needs a window to apply in"


def test_interval_is_unchanged_when_fast_interval_is_zero(tmp_path):
    w = _worker(tmp_path, poll_interval=300, fast_poll_interval=0,
                active_hours=[(9, 17)])
    assert w._current_interval() == 300, "0 means the feature is off"


def test_fast_interval_applies_inside_an_active_window(tmp_path, monkeypatch):
    _at(monkeypatch, {TRT: 10})
    w = _worker(tmp_path, poll_interval=300, fast_poll_interval=15,
                active_hours=[(9, 17)])
    assert w._current_interval() == 15


def test_slow_interval_applies_outside_the_window(tmp_path, monkeypatch):
    _at(monkeypatch, {TRT: 3})
    w = _worker(tmp_path, poll_interval=300, fast_poll_interval=15,
                active_hours=[(9, 17)])
    assert w._current_interval() == 300


def test_a_window_that_wraps_midnight_is_handled(tmp_path, monkeypatch):
    for hour, expected in ((23, 15), (2, 15), (12, 300)):
        _at(monkeypatch, {TRT: hour})
        w = _worker(tmp_path, poll_interval=300, fast_poll_interval=15,
                    active_hours=[(22, 6)])
        assert w._current_interval() == expected, f"hour {hour}"


def test_hours_are_read_at_the_consulate_not_on_this_machine(tmp_path, monkeypatch):
    """The whole point: Toronto and Vancouver are three hours apart.

    At 08:00 Eastern it is 05:00 Pacific. A watcher on Vancouver must not be
    told the window is open just because it is open in Toronto.
    """
    # Vancouver only: 05:00 local, outside a 08-18 window.
    _at(monkeypatch, {TRT: 8, VAN: 5})
    w = _worker(tmp_path, consulates=(VAN,), poll_interval=300,
                fast_poll_interval=15, active_hours=[(8, 18)])
    assert w._current_interval() == 300, "05:00 Pacific is not business hours"

    # Toronto only, same instant: 08:00 local, inside the window.
    w = _worker(tmp_path, consulates=(TRT,), poll_interval=300,
                fast_poll_interval=15, active_hours=[(8, 18)])
    assert w._current_interval() == 15


def test_any_watched_consulate_inside_the_window_opens_it(tmp_path, monkeypatch):
    """A sweep is global, so it cannot speed up for one post alone."""
    _at(monkeypatch, {TRT: 8, VAN: 5})
    w = _worker(tmp_path, consulates=(VAN, TRT), poll_interval=300,
                fast_poll_interval=15, active_hours=[(8, 18)])
    assert w._current_interval() == 15, "Toronto is open, so the sweep goes fast"


def test_watched_consulates_covers_applications_and_groups(tmp_path):
    from app.config import Account, Application, Group, Target

    def target(cons):
        return Target(consulates=list(cons), earliest=None, latest=None,
                      exclusions=[], prefer_earliest=True)

    account = Account(name="A", email="a@e.com", password="p", target=target([TRT]),
                      applications=[Application(schedule_id="1", label="x",
                                                target=target([VAN]))])
    account.groups = [Group(members=["1"], consulates=[91], target=target([91]),
                            min_slots=2)]
    config = Config(accounts=[account], telegram=TelegramConfig(),
                    dashboard=DashboardConfig(), data_dir=tmp_path)
    store = Store(path=config.store_file)
    w = Worker(config, store,
               TelegramNotifier(config.telegram, logger=lambda m: None))

    found = w._watched_consulates()
    assert set(found) == {TRT, VAN, 91}
    assert len(found) == len(set(found)), "must not repeat a facility"



@pytest.mark.parametrize("payload, expected", [
    ({"available_times": [None], "business_times": [None]}, []),
    ({"available_times": ["None", "null", ""], "business_times": []}, []),
    ({"available_times": [None, "08:15"], "business_times": []}, ["08:15"]),
    ({"available_times": [], "business_times": ["09:00"]}, ["09:00"]),
    ({"available_times": ["10:15"], "business_times": ["10:15", "10:30"]}, ["10:15", "10:30"]),
])
def test_null_time_slots_are_not_times(monkeypatch, payload, expected):
    """times.json answering [null] must read as 'no slot', never as 'None'."""
    from app.ais_client import AisClient
    c = AisClient("a@e.com", "x")
    monkeypatch.setattr(c, "_get_json", lambda url, referer="": payload)
    assert c.get_available_times("1", 95, __import__("datetime").date(2027, 2, 22)) == expected
