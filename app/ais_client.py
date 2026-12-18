"""Pure-HTTP (``curl_cffi``) client for the AIS visa appointment system (Canada).

Everything the old Selenium implementation did by clicking is done here over
HTTP.  Endpoint paths and field names below were all read off the live site:

* ``POST /{locale}/niv/users/sign_in``
      ``user[email]``, ``user[password]``, ``policy_confirmed=1``, plus the CSRF
      token from ``<meta name="csrf-token">`` (the form has no hidden token).
* ``GET  /{locale}/niv/groups/{group_id}``
      landing page listing every application as a ``.../continue_actions`` link.
* ``GET  /{locale}/niv/schedule/{id}/continue_actions``
      offers ``.../continue`` labelled "Schedule Appointment" (never booked) or
      "Reschedule Appointment" (already booked).  Completed applications offer
      neither, which is how they are recognised.
* ``GET  /{locale}/niv/schedule/{id}/appointment/days/{facility}.json``
      ``[{"date": "YYYY-MM-DD", "business_day": true}, ...]``
* ``GET  /{locale}/niv/schedule/{id}/appointment/times/{facility}.json?date=...``
      ``{"available_times": [...], "business_times": [...]}``
* ``POST /{locale}/niv/schedule/{id}/appointment``
      ``authenticity_token``, ``confirmed_limit_message``,
      ``use_consulate_appointment_capacity``,
      ``appointments[consulate_appointment][facility_id]`` (**required** -- the
      date field stays empty until it is set), ``[date]``, ``[time]``, ``commit``.
"""

from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime
from html import unescape
from itertools import count
from pathlib import Path
from queue import Empty, Queue
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlencode, urljoin, urlsplit

from . import httpclient as http

from .capsolver import CapSolver
from .consulates import consulate_name
from .htmlutil import Page

BASE_URL = "https://ais.usvisa-info.com"

SCHEDULE_LINK_RE = re.compile(r"/niv/schedule/(\d+)/continue_actions")
CONSULAR_APPT_RE = re.compile(
    r"Consular Appointment:\s*(\d{1,2}\s+[A-Za-z]+,?\s*\d{4})", re.I
)

FIRST_TIME_LABEL = "schedule appointment"
RESCHEDULE_LABEL = "reschedule appointment"

FACILITY_KEY = "appointments[consulate_appointment][facility_id]"
DATE_KEY = "appointments[consulate_appointment][date]"
TIME_KEY = "appointments[consulate_appointment][time]"
AGGRESSIVE_BOOKING_TIMES = (
    "08:00", "09:00", "10:00", "10:15", "10:30",
    "08:30", "09:30", "11:00", "07:30", "08:45",
    "09:15", "10:45", "07:45", "08:15", "09:45",
    "11:15", "11:30",
)
# Upper bound on blind candidates per drop (real drops + learned roster +
# the guesses above, deduplicated). 12-15 sent up to 31 POSTs per drop.
AGGRESSIVE_MAX_CANDIDATES = 32
AGGRESSIVE_MAX_IN_FLIGHT_PER_ROUTE = 2
AGGRESSIVE_BLIND_POST_TIMEOUT = 15.0
AGGRESSIVE_EXACT_MAX_RETRIES = 3
AGGRESSIVE_EXACT_RETRY_DELAY = 0.25
RETRYABLE_BOOKING_STATUSES = frozenset({502, 503, 504})
DAYS_GATEWAY_HEDGE_DELAY = 3.0
DAYS_BURST_HEDGE_INTERVAL = 3.0
DAYS_BURST_HEDGE_WAVES = 2
DAYS_BURST_ATTEMPT_TIMEOUT = 40.0
# A days.json answer that took this long means the site is jammed at the mark
# (off-mark median 0.41s, jam median 25s). Such an answer showing no new date
# does not end a burst while other tickets are still out: the release may be
# in one of them, and no further burst sweep runs that late to receive it.
# Faster answers end the burst at once, keeping the 1s burst cadence.
DAYS_BURST_JAM_SECONDS = 3.0
DAYS_SLOW_TRACE_THRESHOLD = 3.0
SESSION_PROACTIVE_RENEW_SECONDS = 52 * 60
_days_hedge_override: ContextVar[Optional[float]] = ContextVar(
    "days_hedge_override", default=None,
)
_days_hedge_interval_override: ContextVar[Optional[float]] = ContextVar(
    "days_hedge_interval_override", default=None,
)
_times_update_callback: ContextVar[Optional[Callable[[str, List[str]], None]]] = ContextVar(
    "times_update_callback", default=None,
)


@contextmanager
def days_hedge_delay(seconds: Optional[float]) -> Iterator[None]:
    """Temporarily override the days.json direct->gateway hedge delay."""
    if seconds is None:
        yield
        return
    token = _days_hedge_override.set(max(0.0, float(seconds)))
    try:
        yield
    finally:
        _days_hedge_override.reset(token)


@contextmanager
def days_burst_hedge_interval(seconds: Optional[float]) -> Iterator[None]:
    """Temporarily override the spacing of the burst's fresh hedge waves."""
    if seconds is None:
        yield
        return
    token = _days_hedge_interval_override.set(max(0.0, float(seconds)))
    try:
        yield
    finally:
        _days_hedge_interval_override.reset(token)
SITE_TIME_RE = re.compile(r"(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?", re.ASCII)
BOOKING_HINT_RE = re.compile(
    r"\b(?:no longer available|not available|already taken|no (?:available )?time slots|"
    r"invalid (?:appointment|date|time|session|authenticity token)|session (?:expired|no longer valid)|"
    r"(?:scheduling|rescheduling) limit|too many requests|access denied|"
    r"successfully scheduled|appointment is confirmed)\b", re.I,
)
SENSITIVE_NOTICE_RE = re.compile(
    r"\b(?:authenticity_token|_yatri_session|g-recaptcha-response|csrf[_-]token|"
    r"set-cookie|authorization|password|token)\s*[:=]", re.I,
)
NOTICE_EMAIL_RE = re.compile(r"[\w.+-]+@[\w.-]+\.[a-z]{2,}", re.I)


def _spread_roster(times: Iterable[str]) -> List[str]:
    """Spread a sorted facility time roster across its full span.

    Instead of clustering blind guesses at the earliest 45 minutes, interleave
    quartiles (mid-morning, late-morning, tail, early) so the first few blind
    POSTs sample across the consulate's actual operating hours.
    """
    ordered = sorted(dict.fromkeys(t for t in times if SITE_TIME_RE.fullmatch(t)))
    n = len(ordered)
    if n <= 3:
        return ordered
    q = max(1, n // 4)
    buckets = [
        ordered[q : 2 * q],
        ordered[2 * q : 3 * q],
        ordered[3 * q :],
        ordered[:q],
    ]
    out: List[str] = []
    max_len = max(len(b) for b in buckets)
    for idx in range(max_len):
        for bucket in buckets:
            if idx < len(bucket):
                out.append(bucket[idx])
    return out


def _usable_time(value) -> bool:
    """A real time-of-day string, not a missing one rendered as text."""
    text = "" if value is None else str(value).strip()
    return bool(text) and text.lower() not in ("none", "null")


def _response_page(response: http.Response) -> Page:
    used_proxy = getattr(response, "infos", {}).get(http.CurlInfo.USED_PROXY)
    return Page(response.text, base_url=response.url,
                used_proxy=None if used_proxy is None else bool(used_proxy))


def _booking_site_notices(page: Page) -> List[str]:
    notices = page.site_notices.copy()
    if page.html.lstrip().startswith("{"):
        try:
            data = json.loads(page.html)
        except ValueError:
            data = None
        if isinstance(data, dict):
            for name in ("error", "errors", "message", "alert", "notice"):
                value = data.get(name)
                entries = value if isinstance(value, list) else [value]
                notices.extend(entry for entry in entries if isinstance(entry, str))
    if not notices:
        notices = BOOKING_HINT_RE.findall(page.text)
    safe = []
    for notice in dict.fromkeys(notices):
        line = " ".join(notice.split())
        if not line:
            continue
        if SENSITIVE_NOTICE_RE.search(line):
            safe.append("[redacted notice]")
        else:
            safe.append(NOTICE_EMAIL_RE.sub("[email]", line)[:240])
        if len(safe) == 3:
            break
    return safe


def _booking_redirect_url(base: str, location: str) -> str:
    try:
        parts = urlsplit(urljoin(base, location))
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return "[invalid destination]"
        authority = parts.hostname
        if parts.port is not None:
            authority += f":{parts.port}"
        query = "?[redacted]" if parts.query else ""
        return f"{parts.scheme}://{authority}{parts.path}{query}"
    except ValueError:
        return "[invalid destination]"


@dataclass
class PrewarmedForm:
    """A booking form fetched and parsed ahead of a match.

    The appointment page costs a full round trip (~480ms measured) plus parsing
    before a single useful byte is sent, and on a live site that window is
    exactly when a slot gets taken by somebody else. Holding the parsed payload
    and its ``authenticity_token`` ready collapses the booking path to
    ``times.json`` plus the POST.

    ``fetched_at`` is monotonic, so a clock change cannot make a stale form
    look fresh.
    """

    schedule_id: str
    action: str
    payload: Dict[str, str]
    referer: str
    csrf_token: str
    fetched_at: float
    # Time-slot strings seen at each facility, newest first. Used only by
    # speculative booking to guess a plausible time before times.json answers.
    known_times: Dict[int, List[str]] = None  # type: ignore[assignment]
    source_proxy: Optional[str] = field(default=None, repr=False)
    source_user_agent: str = ""
    source_session_generation: int = 0

    def age(self) -> float:
        return time.monotonic() - self.fetched_at

    def is_fresh(self, ttl: float) -> bool:
        return self.age() < ttl


class AisError(RuntimeError):
    """Base class for AIS client failures."""


class LoginFailed(AisError):
    pass


class CaptchaBlocked(LoginFailed):
    """A challenge was served but no solver is configured."""


class SessionExpired(AisError):
    """The cookie jar is no longer valid; a fresh sign-in is needed."""


class TransientNetworkError(AisError):
    """A timeout or connection error that says nothing about the session.

    Raised so the worker can keep the existing session instead of discarding it:
    re-authenticating on every network hiccup is both wasteful and the pattern
    most likely to get reCAPTCHA armed.
    """


@dataclass
class Schedule:
    """One application (one ``schedule_id``) on an account."""

    id: str
    action_label: str = ""
    continue_url: str = ""
    current_appointment: Optional[str] = None

    @property
    def actionable(self) -> bool:
        return bool(self.continue_url)

    @property
    def is_reschedule(self) -> bool:
        return RESCHEDULE_LABEL in self.action_label.lower()

    @property
    def kind(self) -> str:
        if not self.actionable:
            return "done"
        return "reschedule" if self.is_reschedule else "first_time"

    def describe(self) -> str:
        if not self.actionable:
            return f"schedule {self.id}: no scheduling action (completed or locked)"
        current = f", currently {self.current_appointment}" if self.current_appointment else ""
        return f"schedule {self.id}: {self.kind} ({self.action_label}){current}"


@dataclass
class Slot:
    """A bookable (consulate, day, time) triple."""

    schedule_id: str
    facility_id: int
    day: date
    time: str = ""
    no_time_slots: bool = field(default=False, init=False, repr=False, compare=False)
    post_attempted: bool = field(default=False, init=False, repr=False, compare=False)
    aggressive_posts: int = field(default=0, init=False, repr=False, compare=False)
    confirmed_appointment: Optional[str] = field(default=None, init=False, repr=False, compare=False)

    @property
    def consulate(self) -> str:
        return consulate_name(self.facility_id)

    def __str__(self) -> str:
        stamp = f"{self.day} {self.time}".strip()
        return f"{self.consulate} @ {stamp}"


class CalendarDays(list[date]):
    """Dates with the business_day flags from the same AIS response."""

    def __init__(self, days: Iterable[date], business_days: Dict[date, Any]) -> None:
        super().__init__(days)
        self.business_days = business_days.copy()

    def copy(self) -> CalendarDays:
        return CalendarDays(self, self.business_days)

    def business_day_label(self, day: date) -> str:
        if day not in self.business_days:
            return "missing"
        return json.dumps(self.business_days[day], separators=(",", ":"))


class AisClient:
    def __init__(
        self,
        email: str,
        password: str,
        capsolver: Optional[CapSolver] = None,
        locale: str = "en-ca",
        user_agent: str = "",
        timeout: int = 30,
        request_delay: float = 0.0,
        max_connections: int = 4,
        logger: Optional[Callable[[str], None]] = None,
        times_socks_proxy: str = "",
        booking_prewarm_ttl: float = 120.0,
        known_times: Optional[Dict[int, List[str]]] = None,
        on_remember_times: Optional[Callable[[int, List[str]], None]] = None,
        facility_rosters: Optional[Dict[int, List[str]]] = None,
        on_remember_roster: Optional[Callable[[int, List[str]], None]] = None,
    ):
        if not email or not password:
            raise AisError("account email/password are not configured")
        self.email = email
        self.password = password
        self.capsolver = capsolver
        self.locale = locale
        self.timeout = timeout
        self.request_delay = request_delay
        self._log = logger or (lambda msg: print(msg, flush=True))
        self.landing_url: str = ""
        # Store dates by (route, URL) so a 304 can only revalidate that
        # route's last calendar. Other JSON reads use the URL alone.
        self._etag_cache: Dict[Union[str, Tuple[str, str]], Tuple[str, Any]] = {}
        self._etag_lock = threading.Lock()
        # Pre-warmed booking form state, keyed by schedule_id.
        self._prewarmed: Dict[str, "PrewarmedForm"] = {}
        self._confirmed_appointment_urls: Dict[str, str] = {}
        self._known_times: Dict[int, List[str]] = {
            int(fid): [t for t in dict.fromkeys(ts) if SITE_TIME_RE.fullmatch(t)][:20]
            for fid, ts in (known_times or {}).items()
            if ts
        }
        self._on_remember_times = on_remember_times
        self._facility_rosters: Dict[int, List[str]] = {
            int(fid): [t for t in dict.fromkeys(ts) if SITE_TIME_RE.fullmatch(t)][:40]
            for fid, ts in (facility_rosters or {}).items()
            if ts
        }
        self._on_remember_roster = on_remember_roster
        self._prewarm_lock = threading.Lock()
        self._session_generation = 0
        self.signed_in_at: Optional[float] = None
        self._days_direct_lock = threading.Lock()
        self._days_gateway_lock = threading.Lock()
        self._days_socks_lock = threading.Lock()
        self._days_hedge_direct_locks = [threading.Lock() for _ in range(DAYS_BURST_HEDGE_WAVES)]
        self._days_hedge_socks_locks = [threading.Lock() for _ in range(DAYS_BURST_HEDGE_WAVES)]
        self._days_hedge_direct_lock = self._days_hedge_direct_locks[0]
        self._days_hedge_socks_lock = self._days_hedge_socks_locks[0]
        self._days_live_lock = threading.Lock()
        self._days_live_queues: Dict[Tuple[str, int], Queue] = {}
        # Pre-mark checkpoint tickets (launch_days_ticket): one in flight per
        # client, counted per calendar so a burst can wait for its answer.
        self._days_early_lock = threading.Lock()
        self._days_early_pending: Dict[Tuple[str, int], int] = {}
        # (schedule_id, facility_id) -> (perf_counter, wall time, route) of the
        # days.json answer the caller acted on; the booking speed audit
        # measures client-side delay from here.
        self._days_answers: Dict[Tuple[str, int], Tuple[float, float, str]] = {}
        # (schedule_id, facility_id) -> dates of the last answer handed to the
        # caller. A burst ends early only on an answer showing a date outside
        # this set (slots appear only at release marks, so anything else is
        # the pre-release calendar and the burst keeps waiting).
        self._days_seen: Dict[Tuple[str, int], frozenset] = {}
        self._days_hedge_delay = DAYS_GATEWAY_HEDGE_DELAY
        self._days_burst_hedge_interval = DAYS_BURST_HEDGE_INTERVAL
        self._days_burst_hedge_waves = DAYS_BURST_HEDGE_WAVES
        self._days_burst_jam_seconds = DAYS_BURST_JAM_SECONDS
        proxy_scheme, separator, _ = times_socks_proxy.partition("://")
        self._times_socks_proxy = (
            times_socks_proxy if separator and proxy_scheme.lower() in ("socks5", "socks5h") else ""
        )
        # The losing GET can finish in the background. Keep at most one query
        # per route in flight for this client, including across repeat lookups.
        self._times_route_locks: Dict[str, threading.Lock] = {}
        self._times_locks_guard = threading.Lock()
        self._times_lookup_ids = count(1)
        self._booking_prewarm_ttl = booking_prewarm_ttl
        self._booking_transport: ContextVar[Optional[Tuple[str, http.Session]]] = ContextVar(
            "booking_transport", default=None,
        )
        # curl_cffi with a Chrome TLS fingerprint. The availability sweep fires
        # several days.json calls at once; the session keeps one libcurl handle
        # per thread, so concurrent calls each get their own connection while
        # sharing one cookie jar. ``max_connections`` is kept for API
        # compatibility and no longer needs a pool to be sized.
        self.max_connections = max_connections
        self.session = http.Session()
        self.session.headers.update({
            "User-Agent": user_agent or (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
                      "image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "en-CA,en;q=0.9",
            "Upgrade-Insecure-Requests": "1",
        })

    # -- URLs ------------------------------------------------------------

    @property
    def login_url(self) -> str:
        return f"{BASE_URL}/{self.locale}/niv/users/sign_in"

    @property
    def account_home_url(self) -> str:
        """Stable post-login entry point; redirects to /niv/groups/{group_id}."""
        return f"{BASE_URL}/{self.locale}/niv"

    def continue_actions_url(self, schedule_id: str) -> str:
        return f"{BASE_URL}/{self.locale}/niv/schedule/{schedule_id}/continue_actions"

    def schedule_continue_url(self, schedule_id: str) -> str:
        return f"{BASE_URL}/{self.locale}/niv/schedule/{schedule_id}/continue"

    def appointment_url(self, schedule_id: str) -> str:
        return f"{BASE_URL}/{self.locale}/niv/schedule/{schedule_id}/appointment"

    def days_url(self, schedule_id: str, facility_id: int) -> str:
        return (
            f"{self.appointment_url(schedule_id)}/days/{facility_id}.json"
            "?appointments[expedite]=false"
        )

    def times_url(self, schedule_id: str, facility_id: int, day: date) -> str:
        return (
            f"{self.appointment_url(schedule_id)}/times/{facility_id}.json"
            f"?date={day.isoformat()}&appointments[expedite]=false"
        )

    # -- plumbing --------------------------------------------------------

    @property
    def _page_session(self) -> http.Session:
        transport = self._booking_transport.get()
        return self.session if transport is None else transport[1]

    def _get_page(self, url: str, referer: str = "") -> Page:
        """GET an HTML page, retrying once on a transient network error.

        GETs here are idempotent, so a single retry absorbs the read timeouts the
        site produces occasionally. That matters because the alternative -- giving
        up and forcing a fresh sign-in next sweep -- throws away a perfectly good
        session, and re-authenticating is the action most likely to arm the
        captcha.
        """
        headers = {"Referer": referer} if referer else {}
        last: Optional[Exception] = None
        for attempt in range(2):
            try:
                resp = self._page_session.get(url, headers=headers, timeout=self.timeout)
                resp.raise_for_status()
                return _response_page(resp)
            except (http.Timeout, http.ConnectionError) as exc:
                last = exc
                if attempt == 0:
                    self._log(
                        f"{type(exc).__name__} on {url.rsplit('/', 2)[-2:][0]}鈥? "
                        "retrying once"
                    )
                    time.sleep(2)
        raise TransientNetworkError(
            f"{type(last).__name__} after 2 attempts: {url}"
        ) from last

    def _get_json(self, url: str, referer: str = ""):
        """GET a JSON endpoint.

        Returns the decoded body, or ``None`` if the request itself failed.  A
        successful request yielding an empty list means "no availability", which
        is a normal outcome and must not be reported as an error.
        """
        payload, _etag, _fresh = self._get_json_meta(url, referer=referer)
        return payload

    @staticmethod
    def _json_headers(referer: str) -> Dict[str, str]:
        headers = {
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01",
        }
        if referer:
            headers["Referer"] = referer
        return headers

    def _get_json_meta(
        self, url: str, referer: str = "", session: Optional[http.Session] = None,
        gateway: Optional[http.Gateway] = None,
    ):
        """GET a JSON endpoint, reporting the server's ETag alongside the body.

        Returns ``(payload, etag, from_cache)``. ``payload`` is ``None`` only
        when the request genuinely failed.

        A 304 replays the previously parsed payload. An explicitly supplied
        session has its own route and reads a fresh snapshot.
        """
        headers = self._json_headers(referer)

        # Racing routes fetch independent snapshots. A late response must not
        # modify the main session's cache or replay the other route's result.
        use_cache = session is None and gateway is None
        session = self.session if session is None else session
        cached = None
        if use_cache:
            with self._etag_lock:
                cached = self._etag_cache.get(url)
        if cached:
            headers["If-None-Match"] = cached[0]

        try:
            if gateway is not None:
                resp = session.get(url, headers=headers, timeout=self.timeout, gateway=gateway)
            else:
                resp = session.get(url, headers=headers, timeout=self.timeout)
        except http.RequestException as exc:
            self._log(f"request failed: {exc}")
            return None, None, False
        if resp.status_code == 304:
            if cached:
                return cached[1], cached[0], True
            # 304 without anything cached should not happen; treat as a miss
            # rather than inventing data.
            self._log(f"HTTP 304 from {url} but nothing cached; ignoring")
            return None, None, False

        if resp.status_code == 401 or "sign_in" in (getattr(resp, "url", "") or "").lower():
            # Devise answers an XHR with no valid session with 401, or redirects
            # to /users/sign_in. That is the site talking to us -- the egress
            # works -- and it is fixed by signing in again, not by resting.
            self.invalidate_prewarm()
            self._log(f"HTTP {resp.status_code} from {url}: session no longer valid")
            raise SessionExpired(
                "the AIS session was rejected; re-authenticating on the next sweep"
            )

        if resp.status_code != 200:
            self._log(f"HTTP {resp.status_code} from {url}")
            return None, None, False

        try:
            payload = resp.json()
        except ValueError:
            snippet = resp.text[:160].replace("\n", " ")
            self._log(f"non-JSON response from {url}: {snippet}")
            return None, None, False

        etag = resp.headers.get("ETag")
        if use_cache and etag:
            with self._etag_lock:
                self._etag_cache[url] = (etag, payload)
        return payload, etag, False

    def _post_form(self, url: str, payload: Dict[str, str], page: Page,
                   *, allow_redirects: bool = True) -> http.Response:
        return self._page_session.post(
            url,
            data=payload,
            headers={
                "Referer": page.base_url or url,
                "Origin": BASE_URL,
                "X-CSRF-Token": page.csrf_token(),
                "Content-Type": "application/x-www-form-urlencoded",
            },
            timeout=self.timeout,
            allow_redirects=allow_redirects,
        )

    # -- captcha ---------------------------------------------------------

    def _solve_captcha(self, page: Page, page_url: str) -> Dict[str, str]:
        """Extra POST params needed to satisfy an armed reCAPTCHA.

        Returns ``{}`` when the page carries no challenge, which is the common
        case: the site only injects ``data-sitekey`` / ``data-action`` when it
        decides verification is required.
        """
        challenge = page.captcha_challenge()
        if not challenge:
            return {}

        self._log(
            f"reCAPTCHA v{challenge['version']} armed "
            f"(action={challenge['action'] or 'n/a'})"
        )
        if not self.capsolver:
            raise CaptchaBlocked(
                "the site is asking for reCAPTCHA but no capsolver_api_key is "
                "configured; add it to config.yaml to let the bot solve it"
            )

        solution = self.capsolver.solve(
            website_url=page_url,
            website_key=challenge["sitekey"],
            page_action=challenge["action"],
            invisible=challenge["invisible"],
            version=challenge["version"],
        )
        session = self._page_session
        for cookie in ("recaptcha-ca-t", "recaptcha-ca-e"):
            if solution.get(cookie):
                session.cookies.set(cookie, solution[cookie], domain="ais.usvisa-info.com")
        if solution.get("userAgent"):
            # The token is bound to the UA that solved it.
            session.headers["User-Agent"] = solution["userAgent"]
        return {challenge["response_field"]: solution["gRecaptchaResponse"]}

    # -- authentication --------------------------------------------------

    def login(self) -> None:
        # The account e-mail is deliberately not logged: the worker's log is
        # rendered on the dashboard, which only ever shows a masked address.
        self._log("signing in")
        page = self._get_page(self.login_url)

        form = page.form_by_id("sign_in_form")
        if form is None:
            raise LoginFailed("sign_in_form not found; the login page layout changed")

        csrf = page.csrf_token()
        if not csrf:
            raise LoginFailed("no csrf-token meta tag on the login page")

        payload = {
            "utf8": "\u2713",
            page.metas.get("csrf-param") or "authenticity_token": csrf,
            "user[email]": self.email,
            "user[password]": self.password,
            "policy_confirmed": "1",
            "commit": "Sign In",
        }
        payload.update(self._solve_captcha(page, self.login_url))

        # sign_in_form carries data-remote="true", so the controller answers
        # text/javascript. Asking for text/html makes Rails raise UnknownFormat
        # and return a 404 page, which is why these headers matter.
        self.session.post(
            form.action or self.login_url,
            data=payload,
            headers={
                "Referer": self.login_url,
                "Origin": BASE_URL,
                "X-CSRF-Token": csrf,
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "text/javascript, application/javascript, "
                          "application/ecmascript, application/x-ecmascript, */*; q=0.01",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            },
            timeout=self.timeout,
            allow_redirects=True,
        )

        # Verify against the account home rather than trusting the POST body:
        # the response format varies, but /niv always lands on /niv/groups/{id}
        # when the session is good.
        self._confirm_session()
        self.signed_in_at = time.monotonic()
        self._advance_session_generation()

    def session_age(self) -> Optional[float]:
        """Seconds elapsed since the current session was signed in, if known."""
        if self.signed_in_at is None:
            return None
        return max(0.0, time.monotonic() - self.signed_in_at)

    def _confirm_session(self) -> None:
        resp = self.session.get(
            self.account_home_url,
            headers={"Referer": self.login_url},
            timeout=self.timeout,
            allow_redirects=True,
        )
        landed = Page(resp.text, base_url=resp.url)
        if "/niv/groups/" in resp.url and not landed.form_by_id("sign_in_form"):
            self.landing_url = resp.url
            if self.signed_in_at is None:
                self.signed_in_at = time.monotonic()
            self._log(f"signed in, landed on {resp.url}")
            return

        # Not signed in: re-read the login page for the actual reason.
        try:
            reason = self._login_error_reason(self._get_page(self.login_url))
        except http.RequestException:
            reason = f"landed on {resp.url} (HTTP {resp.status_code})"
        raise LoginFailed(f"sign in rejected ({reason})")

    def signed_in(self) -> bool:
        """Cheap session liveness probe."""
        try:
            resp = self.session.get(
                self.account_home_url, timeout=self.timeout, allow_redirects=True
            )
        except http.RequestException:
            return False
        return "/niv/groups/" in resp.url

    def resume_session(self) -> bool:
        """Try to pick up where a previous process's cookies left off.

        Unlike :meth:`login`, this never raises: failing to resume just means
        the caller should fall back to a normal sign-in. On success
        ``landing_url`` is set exactly as :meth:`_confirm_session` would.
        """
        try:
            resp = self.session.get(
                self.account_home_url, timeout=self.timeout, allow_redirects=True
            )
        except http.RequestException as exc:
            self._log(f"could not verify the saved session: {exc}")
            return False
        landed = Page(resp.text, base_url=resp.url)
        if "/niv/groups/" in resp.url and not landed.form_by_id("sign_in_form"):
            self.landing_url = resp.url
            if self.signed_in_at is None:
                self.signed_in_at = time.monotonic()
            self._log(f"resumed saved session, landed on {resp.url}")
            return True
        return False

    def save_cookies(self, path: Union[str, Path]) -> None:
        """Persist cookies + ``landing_url`` so a restart can skip signing in.

        Best-effort: a write failure is logged and swallowed, never raised,
        since losing the saved session just means the next process signs in
        fresh -- exactly what happens today.
        """
        path = Path(path)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "cookies": self.session.cookies.get_dict(),
                "landing_url": self.landing_url,
            }
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            tmp.replace(path)
        except OSError as exc:
            self._log(f"could not save session cookies: {exc}")

    def load_cookies(self, path: Union[str, Path]) -> bool:
        """Load a previously saved session. Returns False if none was usable."""
        path = Path(path)
        if not path.exists():
            return False
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            cookies = payload.get("cookies") or {}
            if not cookies:
                return False
            self.session.cookies.update(cookies)
            self.landing_url = payload.get("landing_url") or ""
            self._advance_session_generation()
            return True
        except (OSError, ValueError, KeyError, AttributeError) as exc:
            self._log(f"ignoring unreadable saved session {path}: {exc}")
            return False

    @staticmethod
    def _login_error_reason(page: Page) -> str:
        text = page.text.lower()
        for needle in (
            "invalid email or password",
            "you need to sign in or sign up",
            "your account is locked",
            "too many failed attempts",
        ):
            if needle in text:
                return needle
        if page.captcha_challenge():
            return "reCAPTCHA challenge was rejected"
        return f"unexpected page: {page.title.strip()[:60] or 'no title'}"

    # -- discovery -------------------------------------------------------

    def discover_schedules(self, only_ids: Optional[List[str]] = None) -> List[Schedule]:
        """Enumerate the applications on this account, in page order."""
        if not self.landing_url:
            raise AisError("call login() before discover_schedules()")

        page = self._get_page(self.landing_url)
        # The existing appointment is shown on the group page, one card per
        # application -- not on continue_actions, where it used to be.
        appointments = appointments_by_schedule(page.html)
        found: List[str] = []
        for link in page.links:
            m = SCHEDULE_LINK_RE.search(link.href)
            if m and m.group(1) not in found:
                found.append(m.group(1))

        if not found:
            # A lapsed session serves the sign-in page with HTTP 200, which would
            # otherwise be reported as a layout change. Say what it really is so
            # the log does not send you hunting for a parser bug.
            if page.form_by_id("sign_in_form"):
                self.invalidate_prewarm()
                raise SessionExpired(
                    "the AIS session has lapsed; re-authenticating on the next sweep"
                )
            raise AisError(
                f"no applications found on {self.landing_url}; the landing page "
                "layout may have changed"
            )
        self._log(f"account holds {len(found)} application(s): {', '.join(found)}")

        if only_ids:
            for missing in [i for i in only_ids if i not in found]:
                self._log(
                    f"WARNING: configured schedule_id {missing} is not on this account"
                )
            wanted = [i for i in only_ids if i in found]
        else:
            wanted = found

        # One request per application, spaced out: hammering the site during
        # discovery is the kind of pattern that gets a captcha armed.
        schedules: List[Schedule] = []
        for index, sid in enumerate(wanted):
            if index and self.request_delay:
                time.sleep(self.request_delay)
            sched = self.inspect_schedule(sid)
            if not sched.current_appointment and sid in appointments:
                sched.current_appointment = appointments[sid]
            schedules.append(sched)
        return schedules

    def inspect_schedule(self, schedule_id: str) -> Schedule:
        """Classify one application by reading its continue_actions page.

        Verified against the live site:

        * never booked -> a GET link to ``.../continue`` labelled
          "Schedule Appointment";
        * already booked -> a GET link to ``.../appointment`` labelled
          "Reschedule Appointment". It does *not* go through ``/continue``,
          which is why booked applications used to be reported as having no
          scheduling action at all.

        "Cancel Appointment" points at that same ``.../appointment`` href and
        is told apart only by ``data-method="delete"``, so non-GET links are
        never considered, and an ``/appointment`` link must also carry one of
        the two scheduling labels.
        """
        page = self._get_page(
            self.continue_actions_url(schedule_id), referer=self.landing_url
        )
        sched = Schedule(id=schedule_id)
        sched.continue_url, sched.action_label = find_schedule_action(
            page.links, schedule_id
        )
        m = CONSULAR_APPT_RE.search(page.text)
        if m:
            sched.current_appointment = m.group(1)
        return sched

    def current_appointment(self, schedule_id: str) -> Optional[str]:
        """The appointment date the site currently shows, if any.

        Read from the group page (where the site shows it now), falling back
        to continue_actions for the older layout.
        """
        try:
            if self.landing_url:
                found = appointments_by_schedule(
                    self._read_confirmation_page(schedule_id, self.landing_url).html
                ).get(schedule_id)
                if found:
                    return found
            page = self._read_confirmation_page(schedule_id, self.continue_actions_url(schedule_id))
        except (http.RequestException, AisError) as exc:
            self._log(f"could not re-read schedule {schedule_id}: {exc}")
            return None
        m = CONSULAR_APPT_RE.search(page.text)
        return m.group(1) if m else None

    def _read_confirmation_page(self, schedule_id: str, url: str) -> Page:
        page = self._get_page(url)
        transport = self._booking_transport.get()
        if transport is not None:
            notices = _booking_site_notices(page)
            if notices:
                self._log(
                    f"booking readback for schedule {schedule_id} route={transport[0]}: "
                    f"site_message={json.dumps(notices, ensure_ascii=False)}"
                )
        return page


    # -- availability ----------------------------------------------------

    def get_available_days(
        self, schedule_id: str, facility_id: int
    ) -> Optional[List[date]]:
        """Sorted available days; ``[]`` when fully booked, ``None`` on error."""
        days, _etag = self.get_available_days_meta(schedule_id, facility_id)
        return days

    def get_available_days_meta(
        self, schedule_id: str, facility_id: int
    ) -> Tuple[Optional[List[date]], Optional[str]]:
        """As :meth:`get_available_days`, plus the server's ETag for the calendar.

        The ETag identifies the calendar itself rather than who asked for it:
        sibling schedule_ids of the same visa class at the same facility come
        back with an identical ETag. Callers use that to let one request answer
        for several applications instead of asking the same question N times.

        When a poll gateway is configured, ``direct`` is tried first and the
        gateway is hedged in parallel if ``direct`` stalls past
        ``_days_hedge_delay`` (or immediately if ``direct`` fails), returning
        whichever route answers with a valid calendar first.
        """
        gateway = self.session.poll_gateway
        override = _days_hedge_override.get()
        hedge_delay = self._days_hedge_delay if override is None else max(0.0, float(override))
        if gateway is None and hedge_delay > 0.0:
            try:
                days, etag = self._read_calendar(schedule_id, facility_id, gateway=None)
            except SessionExpired:
                self.invalidate_prewarm()
                raise
            if days is not None:
                self._note_days_answer(schedule_id, facility_id, "direct", days)
            return days, etag

        is_urgent = getattr(http._urgent, "depth", 0) > 0
        socks_proxy = self._times_socks_proxy
        socks_name = socks_proxy.partition("://")[0].lower() if socks_proxy else ""
        snapshot = self._session_snapshot() if hedge_delay <= 0.0 else None
        live_key = (schedule_id, facility_id)
        # (route, days, etag, error, forwarded, seconds the ticket was out)
        results: Queue[
            Tuple[str, Optional[List[date]], Optional[str], Optional[Exception], bool, float]
        ] = Queue()

        def query(
            route_gateway: Optional[http.Gateway],
            release: Optional[Callable[[], None]] = None,
            *,
            route_proxy: str = "",
            fresh_session: bool = False,
            timeout: Optional[float] = None,
            attempts: Optional[int] = None,
            route_label: str = "",
        ) -> None:
            name = route_label or (
                "gateway" if route_gateway is not None
                else (socks_name if route_proxy else "direct")
            )
            days: Optional[List[date]] = None
            etag: Optional[str] = None
            error: Optional[Exception] = None
            sent = time.monotonic()
            try:
                def run_read() -> Tuple[Optional[List[date]], Optional[str]]:
                    if fresh_session:
                        assert snapshot is not None
                        with self._route_session(route_proxy, snapshot) as session:
                            try:
                                return self._read_calendar(
                                    schedule_id, facility_id,
                                    gateway=None, proxy=route_proxy, session=session,
                                    timeout=timeout, attempts=attempts, route_label=route_label,
                                )
                            finally:
                                self.session.site_replies += session.site_replies
                    return self._read_calendar(
                        schedule_id, facility_id,
                        gateway=route_gateway, proxy=route_proxy,
                        timeout=timeout, attempts=attempts, route_label=route_label,
                    )

                if is_urgent:
                    with http.urgent():
                        days, etag = run_read()
                else:
                    days, etag = run_read()
            except Exception as exc:
                error = exc
            finally:
                if release is not None:
                    release()
                age = time.monotonic() - sent
                results.put((name, days, etag, error, False, age))
                if days and error is None:
                    with self._days_live_lock:
                        active_queue = self._days_live_queues.get(live_key)
                    if active_queue is not None and active_queue is not results:
                        self._log(
                            f"days.json for schedule {schedule_id}, {consulate_name(facility_id)} "
                            f"route={name}: forwarding late hit ({len(days)} date(s)) to active sweep"
                        )
                        active_queue.put((name, days, etag, None, True, age))

        def start_route(
            route_gateway: Optional[http.Gateway],
            lock: threading.Lock,
            *,
            route_proxy: str = "",
            fresh_session: bool = False,
            timeout: Optional[float] = None,
            attempts: Optional[int] = None,
            route_label: str = "",
        ) -> bool:
            if not lock.acquire(blocking=False):
                return False
            try:
                threading.Thread(
                    target=query,
                    args=(route_gateway, lock.release),
                    kwargs=dict(
                        route_proxy=route_proxy,
                        fresh_session=fresh_session,
                        timeout=timeout,
                        attempts=attempts,
                        route_label=route_label,
                    ),
                    daemon=True,
                ).start()
                return True
            except RuntimeError:
                lock.release()
                return False

        in_flight = 0
        session_error: Optional[SessionExpired] = None

        if hedge_delay <= 0.0:
            # Immediate multi-route race (e.g. sniper burst on a release boundary),
            # plus staggered fresh-connection hedging if wave 1 stalls.
            with self._days_live_lock:
                self._days_live_queues[live_key] = results
                early_at_start = self._days_early_pending.get(live_key, 0)
            if early_at_start:
                self._log(
                    f"days.json for schedule {schedule_id}, {consulate_name(facility_id)}: "
                    "checkpoint ticket still held by the server; the burst takes its answer too"
                )

            def early_pending() -> bool:
                with self._days_live_lock:
                    return self._days_early_pending.get(live_key, 0) > 0

            # Dates the caller already saw. Slots appear only at release
            # marks, so an answer adding none of them is the pre-release
            # calendar. If the site was jammed (the answer took
            # DAYS_BURST_JAM_SECONDS or more), it does not end the burst while
            # another ticket can still bring the release -- no later burst
            # sweep runs to receive it; the latest such answer is returned once
            # nothing else is pending.
            baseline = self._days_seen.get(live_key)
            fallback: Optional[Tuple[str, List[date], Optional[str]]] = None

            def others_pending() -> bool:
                return in_flight > 0 or early_pending() or not results.empty()

            try:
                burst_started = time.monotonic()
                burst_timeout = max(float(self.timeout), DAYS_BURST_ATTEMPT_TIMEOUT)
                route_specs = [
                    ("direct", None, self._days_direct_lock, "", False, burst_timeout, 1),
                ]
                if gateway is not None:
                    route_specs.append(
                        ("gateway", gateway, self._days_gateway_lock, "", False, burst_timeout, 1),
                    )
                if socks_proxy:
                    route_specs.append(
                        (socks_name, None, self._days_socks_lock, socks_proxy, True, burst_timeout, 1),
                    )

                started_names: List[str] = []
                deferred = []
                for spec in route_specs:
                    name, gw, lock, proxy_url, fresh, r_timeout, r_attempts = spec
                    if start_route(
                        gw, lock, route_proxy=proxy_url, fresh_session=fresh,
                        timeout=r_timeout, attempts=r_attempts,
                    ):
                        in_flight += 1
                        started_names.append(name)
                    else:
                        deferred.append(spec)

                if len(started_names) >= 2:
                    self._log(
                        f"days.json for schedule {schedule_id}, {consulate_name(facility_id)}: "
                        f"racing {'+'.join(started_names)}"
                    )
                for spec in deferred:
                    name = spec[0]
                    suffix = f"; using {'+'.join(started_names)}" if started_names else ""
                    self._log(
                        f"days.json for schedule {schedule_id}, {consulate_name(facility_id)} "
                        f"route={name}: skipped, previous query still in flight{suffix}"
                    )

                if in_flight == 0:
                    for wave_idx, hedge_lock in enumerate(self._days_hedge_direct_locks):
                        tag = "hedge" if wave_idx == 0 else f"hedge-{wave_idx + 1}"
                        if start_route(
                            None, hedge_lock, fresh_session=True,
                            timeout=burst_timeout, attempts=1, route_label=f"direct({tag})",
                        ):
                            in_flight += 1
                            break
                    else:
                        # Every route still holds a ticket from an earlier
                        # sweep; their answers are forwarded to this queue.
                        # Wait for them (a route restarts as soon as it
                        # frees) instead of a blocking request that would
                        # drop those answers and queue behind them.
                        self._log(
                            f"days.json for schedule {schedule_id}, {consulate_name(facility_id)}: "
                            "every route still has a ticket in flight; waiting for their answers"
                        )
                waiting_on_earlier = in_flight == 0

                def keep_waiting() -> bool:
                    if others_pending():
                        return True
                    return (
                        waiting_on_earlier
                        and bool(deferred)
                        and time.monotonic() - burst_started < burst_timeout
                    )

                hedge_waves_sent = 0
                max_hedge_waves = min(
                    max(0, int(self._days_burst_hedge_waves)),
                    len(self._days_hedge_direct_locks),
                )
                interval_override = _days_hedge_interval_override.get()
                hedge_interval = max(0.0, float(
                    self._days_burst_hedge_interval if interval_override is None else interval_override
                ))

                while keep_waiting():
                    wait_slice: Optional[float] = None
                    if deferred or in_flight <= 0:
                        # Nothing of ours in flight: only the checkpoint
                        # ticket or earlier sweeps' tickets are left. They
                        # post to this queue when done; re-check anyway.
                        wait_slice = 0.5
                    if hedge_waves_sent < max_hedge_waves and hedge_interval > 0.0:
                        next_due = hedge_interval * (hedge_waves_sent + 1)
                        remaining = next_due - (time.monotonic() - burst_started)
                        if remaining <= 0.0:
                            wait_slice = 0.0
                        else:
                            wait_slice = remaining if wait_slice is None else min(wait_slice, remaining)

                    got_result = False
                    forwarded = False
                    try:
                        _route, days, etag, error, forwarded, age = results.get(timeout=wait_slice)
                        if not forwarded:
                            in_flight -= 1
                        got_result = True
                    except Empty:
                        pass

                    if got_result:
                        if days is not None:
                            news = baseline is None or not baseline.issuperset(days)
                            jammed = age >= self._days_burst_jam_seconds
                            if news or not jammed or not others_pending():
                                self._note_days_answer(schedule_id, facility_id, _route, days)
                                return days, etag
                            if fallback is None:
                                self._log(
                                    f"days.json for schedule {schedule_id}, {consulate_name(facility_id)} "
                                    f"route={_route}: no date the last answer lacked after {age:.1f}s "
                                    "(site jammed); waiting for the tickets still in flight"
                                )
                            fallback = (_route, days, etag)
                        if isinstance(error, SessionExpired) and session_error is None:
                            session_error = error
                        elif error is not None and not isinstance(error, SessionExpired):
                            raise error

                    if deferred:
                        still_deferred = []
                        for spec in deferred:
                            name, gw, lock, proxy_url, fresh, r_timeout, r_attempts = spec
                            if start_route(
                                gw, lock, route_proxy=proxy_url, fresh_session=fresh,
                                timeout=r_timeout, attempts=r_attempts,
                            ):
                                in_flight += 1
                                self._log(
                                    f"days.json for schedule {schedule_id}, {consulate_name(facility_id)} "
                                    f"route={name}: started after previous query finished"
                                )
                            else:
                                still_deferred.append(spec)
                        deferred = still_deferred

                    if (
                        hedge_waves_sent < max_hedge_waves
                        and hedge_interval > 0.0
                        and (time.monotonic() - burst_started) >= hedge_interval * (hedge_waves_sent + 1)
                    ):
                        wave_idx = hedge_waves_sent
                        hedge_waves_sent += 1
                        tag = "hedge" if wave_idx == 0 else f"hedge-{wave_idx + 1}"
                        wave_names: List[str] = []
                        if start_route(
                            None, self._days_hedge_direct_locks[wave_idx], fresh_session=True,
                            timeout=burst_timeout, attempts=1, route_label=f"direct({tag})",
                        ):
                            in_flight += 1
                            wave_names.append("direct")
                        if socks_proxy and start_route(
                            None, self._days_hedge_socks_locks[wave_idx], route_proxy=socks_proxy,
                            fresh_session=True, timeout=burst_timeout, attempts=1,
                            route_label=f"{socks_name}({tag})",
                        ):
                            in_flight += 1
                            wave_names.append(socks_name)
                        if wave_names:
                            elapsed = time.monotonic() - burst_started
                            self._log(
                                f"days.json for schedule {schedule_id}, {consulate_name(facility_id)}: "
                                f"still waiting after {elapsed:.1f}s; hedging fresh {'+'.join(wave_names)}"
                            )

                if fallback is not None:
                    _route, days, etag = fallback
                    self._note_days_answer(schedule_id, facility_id, _route, days)
                    return days, etag
            finally:
                with self._days_live_lock:
                    if self._days_live_queues.get(live_key) is results:
                        self._days_live_queues.pop(live_key, None)
        else:
            if not start_route(None, self._days_direct_lock):
                self._log(
                    f"days.json for schedule {schedule_id}, {consulate_name(facility_id)} "
                    "route=direct: skipped, previous query still in flight; using gateway"
                )
                try:
                    return self._read_calendar(schedule_id, facility_id, gateway=gateway)
                except SessionExpired:
                    self.invalidate_prewarm()
                    raise
            in_flight = 1
            try:
                _route, days, etag, error, _forwarded, _age = results.get(timeout=hedge_delay)
                in_flight -= 1
                if days is not None:
                    self._note_days_answer(schedule_id, facility_id, _route, days)
                    return days, etag
                if isinstance(error, SessionExpired):
                    session_error = error
                elif error is not None:
                    raise error
            except Empty:
                self._log(
                    f"days.json for schedule {schedule_id}, {consulate_name(facility_id)} "
                    f"route=direct still waiting after {hedge_delay:g}s; hedging via gateway"
                )
            if start_route(gateway, self._days_gateway_lock):
                in_flight += 1

            while in_flight > 0:
                _route, days, etag, error, _forwarded, _age = results.get()
                in_flight -= 1
                if days is not None:
                    self._note_days_answer(schedule_id, facility_id, _route, days)
                    return days, etag
                if isinstance(error, SessionExpired) and session_error is None:
                    session_error = error
                elif error is not None and not isinstance(error, SessionExpired):
                    raise error

        if session_error is not None:
            self.invalidate_prewarm()
            raise session_error
        return None, None

    def _note_days_answer(
        self, schedule_id: str, facility_id: int, route: str, days: Sequence[date],
    ) -> None:
        key = (schedule_id, facility_id)
        self._days_answers[key] = (time.perf_counter(), time.time(), route)
        self._days_seen[key] = frozenset(days)

    def launch_days_ticket(self, schedule_id: str, facility_id: int) -> bool:
        """Send one days.json request in the background and return at once.

        Used at the pre-mark checkpoint (~T-15.5s). If the site answers before
        the burst starts, the (pre-release) answer is only logged. If the site
        holds the request through the mark -- 12-17 18:50 held one from T-16 to
        T+18 and it carried the new date -- the burst that is running by then
        waits for it like one of its own tickets and ends on its answer if it
        shows a date the last answer lacked (a pre-release answer that slow
        does not end the burst while the burst's tickets are out). Never
        blocks the caller.
        """
        if not self._days_early_lock.acquire(blocking=False):
            self._log(
                f"days.json for schedule {schedule_id}, {consulate_name(facility_id)} "
                "route=direct(early): skipped, previous checkpoint ticket still in flight"
            )
            return False
        live_key = (schedule_id, facility_id)
        label = "direct(early)"
        timeout = max(float(self.timeout), DAYS_BURST_ATTEMPT_TIMEOUT)
        try:
            snapshot = self._session_snapshot()
            with self._days_live_lock:
                self._days_early_pending[live_key] = self._days_early_pending.get(live_key, 0) + 1
        except Exception:
            self._days_early_lock.release()
            raise

        launched = time.monotonic()

        def run() -> None:
            days: Optional[List[date]] = None
            etag: Optional[str] = None
            try:
                with http.urgent(), self._route_session("", snapshot) as session:
                    try:
                        days, etag = self._read_calendar(
                            schedule_id, facility_id, gateway=None, session=session,
                            timeout=timeout, attempts=1, route_label=label,
                        )
                    finally:
                        self.session.site_replies += session.site_replies
            except Exception as exc:  # the burst's own tickets report errors
                days = None
                self._log(
                    f"days.json for schedule {schedule_id}, {consulate_name(facility_id)} "
                    f"route={label}: {type(exc).__name__}"
                )
            finally:
                self._days_early_lock.release()
                with self._days_live_lock:
                    active_queue = self._days_live_queues.get(live_key)
                    if active_queue is not None:
                        # Post before the pending count drops (same lock), so
                        # a burst that sees no ticket pending finds this answer
                        # queued. Always post (forwarded=True: not one of the
                        # burst's own tickets) so a waiting burst re-checks at
                        # once; the burst's news rule decides if it ends there.
                        active_queue.put(
                            (label, days or None, etag, None, True, time.monotonic() - launched)
                        )
                    left = self._days_early_pending.get(live_key, 1) - 1
                    if left > 0:
                        self._days_early_pending[live_key] = left
                    else:
                        self._days_early_pending.pop(live_key, None)
                if active_queue is not None and days:
                    self._log(
                        f"days.json for schedule {schedule_id}, {consulate_name(facility_id)} "
                        f"route={label}: answer ({len(days)} date(s)) handed to the running burst"
                    )

        try:
            threading.Thread(target=run, daemon=True, name="days-early").start()
        except RuntimeError:
            with self._days_live_lock:
                left = self._days_early_pending.get(live_key, 1) - 1
                if left > 0:
                    self._days_early_pending[live_key] = left
                else:
                    self._days_early_pending.pop(live_key, None)
            self._days_early_lock.release()
            return False
        self._log(
            f"days.json for schedule {schedule_id}, {consulate_name(facility_id)}: "
            "checkpoint ticket sent in the background"
        )
        return True

    def _read_calendar(
        self,
        schedule_id: str,
        facility_id: int,
        *,
        gateway: Optional[http.Gateway],
        proxy: str = "",
        session: Optional[http.Session] = None,
        timeout: Optional[float] = None,
        attempts: Optional[int] = None,
        route_label: str = "",
    ) -> Tuple[Optional[List[date]], Optional[str]]:
        base_route = (
            "gateway" if gateway is not None
            else (proxy.partition("://")[0].lower() if proxy else "direct")
        )
        route = route_label or base_route
        url = self.days_url(schedule_id, facility_id)
        cache_key = (base_route, url)
        headers = self._json_headers(self.appointment_url(schedule_id))
        with self._etag_lock:
            cached = self._etag_cache.get(cache_key)
        if cached is not None:
            headers["If-None-Match"] = cached[0]

        requester = session if session is not None else self.session
        if gateway is not None:
            options: dict = {"gateway": gateway}
            if attempts is not None:
                options["attempts"] = attempts
        elif proxy:
            options = {} if session is not None else {"proxies": {"all": proxy}}
            if attempts is not None:
                options["attempts"] = attempts
        else:
            # An explicitly empty proxy URL suppresses the session's SOCKS
            # proxy and any proxy inherited from the environment.
            options = {} if session is not None else {"proxies": {"all": ""}}
            if attempts is not None:
                options["attempts"] = attempts
            elif self.session.poll_gateway is not None:
                options["attempts"] = 1

        req_timeout = self.timeout if timeout is None else timeout
        trace_lines: List[str] = []
        trace_label = (
            f"days.json for schedule {schedule_id}, {consulate_name(facility_id)} "
            f"route={route} HTTP"
        )
        started = time.perf_counter()
        status = None
        outcome = "request failed"
        try:
            with http.log_attempts(trace_lines.append, trace_label):
                response = requester.get(
                    url, headers=headers, timeout=req_timeout,
                    allow_redirects=False, **options,
                )
            status = response.status_code
            if status == 304:
                if cached is None:
                    outcome = "invalid response: no cached calendar"
                    return None, None
                etag, days = cached
                outcome = f"{len(days)} date(s), revalidated"
                return days.copy(), etag
            if status == 401:
                outcome = "session no longer valid"
                raise SessionExpired(
                    "the AIS session was rejected (HTTP 401); re-authenticating on the next sweep"
                )
            if 300 <= status < 400:
                location = response.headers.get("Location") or response.headers.get("location") or ""
                if "sign_in" in location.lower():
                    outcome = "session redirected to sign_in"
                    raise SessionExpired(
                        f"the AIS session expired (HTTP {status} -> sign_in); "
                        "re-authenticating on the next sweep"
                    )
            if status != 200:
                return None, None

            try:
                data = response.json()
                if not isinstance(data, list) or any(
                    not isinstance(item, dict) or not isinstance(item.get("date"), str)
                    for item in data
                ):
                    raise ValueError("expected a list of dates")
                dates = []
                business_days = {}
                for item in data:
                    day = datetime.strptime(item["date"], "%Y-%m-%d").date()
                    dates.append(day)
                    if "business_day" in item:
                        business_days.setdefault(day, item["business_day"])
                days = CalendarDays(sorted(dates), business_days)
            except ValueError:
                with self._etag_lock:
                    self._etag_cache.pop(cache_key, None)
                outcome = "invalid calendar response"
                return None, None

            etag = response.headers.get("ETag")
            with self._etag_lock:
                if etag:
                    self._etag_cache[cache_key] = (etag, days.copy())
                else:
                    self._etag_cache.pop(cache_key, None)
            outcome = f"{len(days)} date(s)"
            return days, etag
        except http.RequestException as exc:
            status = getattr(exc.response, "status_code", None) or None
            outcome = type(exc).__name__
            return None, None
        finally:
            elapsed = time.perf_counter() - started
            if trace_lines and (elapsed >= DAYS_SLOW_TRACE_THRESHOLD or status not in (200, 304)):
                for line in trace_lines:
                    self._log(line)
            self._log(
                f"days.json for schedule {schedule_id}, {consulate_name(facility_id)} "
                f"route={route} HTTP {status or 'n/a'}: {outcome} ({elapsed:.3f}s)"
            )

    def get_available_times(
        self, schedule_id: str, facility_id: int, day: date
    ) -> Optional[List[str]]:
        """Time slots for one day; ``[]`` when none, ``None`` on error."""
        started = time.perf_counter()
        times = None
        try:
            if self._times_socks_proxy or self.session.poll_gateway is not None:
                times = self._race_available_times(schedule_id, facility_id, day)
            else:
                times = self._read_available_times(schedule_id, facility_id, day)
            return times
        finally:
            self._log(
                f"times.json for schedule {schedule_id}, {consulate_name(facility_id)} "
                f"@ {day}: {self._times_outcome(times)} ({time.perf_counter() - started:.3f}s)"
            )

    @staticmethod
    def _times_outcome(times: Optional[List[str]]) -> str:
        if times is None:
            return "request failed"
        return f"{len(times)} time slot(s) available" if times else "no time slots"

    def _routes(self) -> Tuple[Tuple[str, str], Tuple[str, str]]:
        proxy = self._times_socks_proxy
        return (("direct", ""), (proxy.partition("://")[0].lower(), proxy))

    def _times_routes(self) -> List[Tuple[str, str, Optional[http.Gateway]]]:
        routes: List[Tuple[str, str, Optional[http.Gateway]]] = [("direct", "", None)]
        if self._times_socks_proxy:
            proxy = self._times_socks_proxy
            routes.append((proxy.partition("://")[0].lower(), proxy, None))
        if self.session.poll_gateway is not None:
            routes.append(("gateway", "", self.session.poll_gateway))
        return routes

    def _session_snapshot(self) -> dict:
        return dict(headers=self.session.headers.copy(), cookies=http.Cookies(self.session.cookies),
                    attempts=self.session.attempts, impersonate=self.session.impersonate)

    @staticmethod
    def _route_session(proxy: str, snapshot: dict) -> http.Session:
        return http.Session(proxy=proxy or None, **snapshot,
                            curl_options={http.CurlOpt.NOPROXY: "" if proxy else "*"})

    def _race_available_times(
        self, schedule_id: str, facility_id: int, day: date
    ) -> Optional[List[str]]:
        label = (
            f"times.json race {next(self._times_lookup_ids)} for schedule {schedule_id}, "
            f"{consulate_name(facility_id)} @ {day}"
        )
        routes = self._times_routes()
        # Capture the signed-in state before launching any GET. Each route
        # gets its own cookie jar, including while the winner is being booked.
        snapshot = self._session_snapshot()
        on_times = _times_update_callback.get()
        results: Queue[Tuple[str, Optional[List[str]], Optional[Exception], float]] = Queue()

        def lookup(
            route: str,
            route_proxy: str,
            route_gateway: Optional[http.Gateway],
            release: Callable[[], None],
        ) -> None:
            started = time.perf_counter()
            times = None
            error = None
            try:
                with http.urgent(), self._route_session(route_proxy, snapshot) as session:
                    try:
                        if route_gateway is not None:
                            times = self._read_available_times(
                                schedule_id, facility_id, day, session,
                                trace_label=f"{label} {route} HTTP",
                                gateway=route_gateway,
                            )
                        else:
                            times = self._read_available_times(
                                schedule_id, facility_id, day, session,
                                trace_label=f"{label} {route} HTTP",
                            )
                        if times:
                            times = [value for value in times if SITE_TIME_RE.fullmatch(value)] or None
                    finally:
                        self.session.site_replies += session.site_replies
            except Exception as exc:  # one failed route must not stop the other
                times, error = None, exc
            finally:
                elapsed = time.perf_counter() - started
                release()
                if times is not None and on_times is not None:
                    try:
                        on_times(route, list(times))
                    except Exception:
                        pass
                results.put((route, times, error, elapsed))
                outcome = type(error).__name__ if error else self._times_outcome(times)
                self._log(f"{label} route={route}: {outcome} ({elapsed:.3f}s)")

        active = 0
        for route, route_proxy, route_gateway in routes:
            with self._times_locks_guard:
                lock = self._times_route_locks.setdefault(route, threading.Lock())
            if not lock.acquire(blocking=False):
                self._log(f"{label} route={route}: skipped, previous query still in flight")
                continue
            try:
                threading.Thread(
                    target=lookup,
                    args=(route, route_proxy, route_gateway, lock.release),
                    daemon=True,
                ).start()
            except RuntimeError:
                lock.release()
                self._log(f"{label} route={route}: could not start query")
            else:
                active += 1

        empty = 0
        expired = []
        for _ in range(active):
            route, times, error, elapsed = results.get()
            if times:
                self._log(f"{label} winner={route} ({elapsed:.3f}s)")
                return times
            if times == []:
                empty += 1
            if isinstance(error, SessionExpired):
                expired.append(error)
        self._log(f"{label} winner=none")
        if len(expired) == len(routes):
            raise expired[0]
        return [] if empty == len(routes) else None

    def _read_available_times(
        self, schedule_id: str, facility_id: int, day: date,
        session: Optional[http.Session] = None, trace_label: str = "",
        gateway: Optional[http.Gateway] = None,
    ) -> Optional[List[str]]:
        label = trace_label or (
            f"times.json HTTP for schedule {schedule_id}, {consulate_name(facility_id)} @ {day}"
        )
        with http.log_attempts(self._log, label):
            url = self.times_url(schedule_id, facility_id, day)
            referer = self.appointment_url(schedule_id)
            if session is None and gateway is None:
                data = self._get_json(url, referer=referer)
            elif gateway is not None:
                data, _, _ = self._get_json_meta(
                    url, referer=referer, session=session, gateway=gateway,
                )
            else:
                data, _, _ = self._get_json_meta(url, referer=referer, session=session)
        if data is None:
            return None
        fields = ("available_times", "business_times")
        if isinstance(data, dict):
            values = " ".join(
                f"{field}={json.dumps(data[field], separators=(',', ':')) if field in data else 'missing'}"
                for field in fields
            )
            self._log(f"{label} payload: {values}")
        if (
            not isinstance(data, dict)
            or not any(field in data for field in fields)
            or any(data.get(field) is not None and not isinstance(data[field], list)
                   for field in fields)
        ):
            self._log("unexpected times.json payload: expected time lists")
            return None
        # The site can answer {"available_times": [null], ...} for a day that
        # days.json still lists (the last slot just went). [None] is truthy,
        # so without this filter it became the time "None" and was POSTed.
        def clean(values) -> List[str]:
            out = []
            for t in values or []:
                text = "" if t is None else str(t).strip()
                if text and text.lower() not in ("none", "null"):
                    out.append(text)
            return out

        return list(dict.fromkeys([
            *clean(data.get("available_times")),
            *clean(data.get("business_times")),
        ]))

    # -- booking ---------------------------------------------------------

    @contextmanager
    def _log_booking_step(self, slot: Slot, step: str) -> Iterator[None]:
        started = time.perf_counter()
        try:
            yield
        finally:
            transport = self._booking_transport.get()
            route = f" route={transport[0]}" if transport is not None else ""
            self._log(
                f"booking {step} for schedule {slot.schedule_id}{route} took "
                f"{time.perf_counter() - started:.3f}s"
            )

    def open_appointment_page(self, schedule_id: str) -> Page:
        """Reach the appointment form, clearing any interstitial on the way.

        Entered through ``.../appointment`` directly, which is what the site
        links to for both first-time and reschedule actions. ``.../continue``
        is kept only as a fallback: for an already-booked application it now
        redirects to the instructions page, which has no form at all.

        A reschedule first shows the "Scheduling Limit Warning" (a GET form
        with a ``confirmed_limit_message`` checkbox). Acknowledging it is a
        plain GET and does not use up a reschedule -- only the final POST does.
        Once a confirmed URL succeeds, it is remembered per schedule so later
        refreshes and fallbacks reach the form in a single GET.
        """
        with self._prewarm_lock:
            confirmed_url = self._confirmed_appointment_urls.get(schedule_id)
        if confirmed_url:
            page = self._get_page(
                confirmed_url, referer=self.appointment_url(schedule_id)
            )
            if page.form_by_id("appointment-form") is not None:
                return page
            with self._prewarm_lock:
                self._confirmed_appointment_urls.pop(schedule_id, None)

        for entry in (self.appointment_url(schedule_id),
                      self.schedule_continue_url(schedule_id)):
            page = self._get_page(
                entry, referer=self.continue_actions_url(schedule_id)
            )
            for _ in range(3):
                if page.form_by_id("appointment-form") is not None:
                    return page
                nxt, confirmed = self._clear_interstitial(page)
                if nxt is None:
                    break
                if confirmed and nxt.form_by_id("appointment-form") is not None:
                    with self._prewarm_lock:
                        self._confirmed_appointment_urls[schedule_id] = confirmed
                    return nxt
                page = nxt
        raise AisError(f"could not reach appointment-form for schedule {schedule_id}")

    def _clear_interstitial(self, page: Page) -> Tuple[Optional[Page], Optional[str]]:
        """Acknowledge a consent page and return ``(next_page, confirmed_get_url)``."""
        # The reschedule limit warning: a GET form, acknowledged by GET.
        for form in page.forms:
            if form.method != "get" or not form.action:
                continue
            if not any(f.name == "confirmed_limit_message" for f in form.fields):
                continue
            params = form.payload()
            params["confirmed_limit_message"] = "1"
            confirmed_url = form.action + "?" + urlencode(params)
            self._log("acknowledging scheduling limit warning")
            return self._get_page(
                confirmed_url,
                referer=page.base_url or form.action,
            ), confirmed_url

        target = None
        for form in page.forms:
            if form.method != "post" or not form.action:
                continue
            if "sign_out" in form.action or "search" in form.action:
                continue
            target = form
            break
        if target is None:
            self._log(
                f"no appointment form and no consent form on "
                f"{page.title.strip()[:60]!r}"
            )
            return None, None

        payload = target.payload()
        for f in target.fields:
            if f.type == "checkbox" and f.name:
                payload[f.name] = f.value or "1"
        payload.update(self._solve_captcha(page, target.action))
        self._log("acknowledging interstitial consent page")
        resp = self._post_form(target.action, payload, page)
        return _response_page(resp), None

    def _advance_session_generation(self) -> None:
        """Mark cached forms from a previous login session as invalid."""
        with self._prewarm_lock:
            self._session_generation += 1
            self._prewarmed.clear()
            self._confirmed_appointment_urls.clear()

    def _session_proxy(self, url: str) -> str:
        scheme = urlsplit(url).scheme
        return self.session.proxies.get(scheme) or self.session.proxies.get("all") or ""

    def prewarm_booking(self, schedule_id: str, force: bool = False,
                        ttl: float = 120.0) -> Optional[PrewarmedForm]:
        """Fetch and parse the booking form before there is anything to book.

        Verified against the live site: ``/appointment`` serves
        ``#appointment-form`` directly with a populated ``authenticity_token``,
        and no reCAPTCHA widget is injected while the session is in good
        standing. So everything the POST needs except ``date`` and ``time`` can
        be prepared in advance and kept on hand.

        Returns ``None`` rather than raising -- pre-warming is an optimisation,
        and failing to do it must never take down a sweep. The booking path
        falls back to fetching the page inline.
        """
        if not force:
            existing = self.peek_prewarmed(schedule_id, ttl)
            if (
                existing is not None
                and existing.source_session_generation == self._session_generation
                and (
                    not existing.source_user_agent
                    or existing.source_user_agent == self.session.headers.get("User-Agent", "")
                )
            ):
                return existing
        try:
            session_gen = self._session_generation
            page = self.open_appointment_page(schedule_id)
            form = page.form_by_id("appointment-form")
            if form is None:
                self._log(f"prewarm: no appointment-form for {schedule_id}")
                return None
            payload = form.payload()
            payload.setdefault("commit", "Submit")
            # Solve now, off the hot path, if the site happens to be asking.
            payload.update(self._solve_captcha(page, form.action))
            source_proxy = None
            if page.used_proxy is False:
                source_proxy = ""
            elif page.used_proxy is True:
                source_proxy = self._session_proxy(page.base_url) or None
            warmed = PrewarmedForm(
                schedule_id=schedule_id,
                action=form.action,
                payload=payload,
                referer=page.base_url or self.appointment_url(schedule_id),
                csrf_token=page.csrf_token() or "",
                fetched_at=time.monotonic(),
                known_times={},
                source_proxy=source_proxy,
                source_user_agent=self.session.headers.get("User-Agent", ""),
                source_session_generation=session_gen,
            )
        except (AisError, http.RequestException) as exc:
            self._log(f"prewarm failed for {schedule_id} (ignored): {exc}")
            return None

        with self._prewarm_lock:
            previous = self._prewarmed.get(schedule_id)
            known = dict(self._known_times)
            if previous and previous.known_times:
                known.update(previous.known_times)
            warmed.known_times = known
            self._prewarmed[schedule_id] = warmed
        return warmed

    def peek_prewarmed(self, schedule_id: str, ttl: float) -> Optional[PrewarmedForm]:
        """Return the cached form for ``schedule_id`` while it is still fresh."""
        with self._prewarm_lock:
            warmed = self._prewarmed.get(schedule_id)
        if warmed is not None and warmed.is_fresh(ttl):
            return warmed
        return None

    def remember_times(self, schedule_id: str, facility_id: int,
                       times: List[str]) -> None:
        """Record the time-slot roster seen at a facility.

        Slots come from a small fixed roster per post, so yesterday's list is a
        good predictor of today's. Used by speculative and aggressive booking.
        """
        cleaned = [t for t in dict.fromkeys(times) if SITE_TIME_RE.fullmatch(t)]
        if not cleaned:
            return
        with self._prewarm_lock:
            previous = self._known_times.get(facility_id) or []
            merged = list(dict.fromkeys([*cleaned, *previous]))[:20]
            self._known_times[facility_id] = merged
            warmed = self._prewarmed.get(schedule_id)
            if warmed is not None:
                if warmed.known_times is None:
                    warmed.known_times = {}
                warmed.known_times[facility_id] = list(merged)
        if self._on_remember_times is not None:
            try:
                self._on_remember_times(facility_id, list(merged))
            except Exception:
                pass

    def remember_roster(self, schedule_id: str, facility_id: int,
                        times: List[str]) -> List[str]:
        """Merge time slots seen on an off-peak day into the facility's roster.

        Stored separately from ``_known_times`` (real-drop times) so real
        observed drops keep top priority. One probe only shows what is still
        open on that day -- on 2026-12-17 a lingering Vancouver day showed
        just ``07:30`` while the real drop was ``10:30`` -- so each probe is
        merged into what was learned before and never replaces it, and the
        hard-coded ``AGGRESSIVE_BOOKING_TIMES`` stay behind it as candidates.
        """
        with self._prewarm_lock:
            previous = list(self._facility_rosters.get(facility_id) or [])
            spread = _spread_roster([*previous, *times])
            if not spread:
                return []
            self._facility_rosters[facility_id] = list(spread)
        if self._on_remember_roster is not None:
            try:
                self._on_remember_roster(facility_id, list(spread))
            except Exception:
                pass
        return list(spread)

    def invalidate_prewarm(self, schedule_id: Optional[str] = None) -> None:
        """Drop pre-warmed state, wholly or for one application."""
        lock = getattr(self, "_prewarm_lock", None)
        if lock is None:
            return
        with lock:
            if schedule_id is None:
                self._prewarmed.clear()
            else:
                self._prewarmed.pop(schedule_id, None)

    def book_prewarmed(
        self,
        slot: Slot,
        warmed: PrewarmedForm,
        dry_run: bool = True,
        speculative: bool = False,
        retry_attempts: int = 1,
        retry_delay: float = 0.0,
        *,
        aggressive: bool = False,
        booking_tps: float = 1.0,
    ) -> bool:
        slot.no_time_slots = slot.post_attempted = False
        slot.aggressive_posts = 0
        slot.confirmed_appointment = None
        if aggressive and not slot.time:
            if warmed.source_proxy is None:
                reason = "form source route unknown"
            else:
                proxy = self._session_proxy(warmed.action)
                reason = self._prewarm_miss_reason(slot, warmed, proxy, self.session)
                if reason is None and warmed.payload.get("g-recaptcha-response"):
                    reason = "prewarmed form contains a single-use CAPTCHA token"
            if reason is None:
                return self._book_aggressive(slot, warmed, proxy, dry_run, booking_tps)
            self._log(f"aggressive booking skipped for schedule {slot.schedule_id}: {reason}")
            speculative = False
        if self._times_socks_proxy:
            return self._book_both_routes(
                slot, dry_run, warmed=warmed, retry_attempts=retry_attempts, retry_delay=retry_delay,
            )
        return self._book_prewarmed_form(
            slot, warmed, dry_run, speculative, retry_attempts=retry_attempts, retry_delay=retry_delay,
        )

    def _aggressive_routes(self, primary_proxy: str) -> List[Tuple[str, str]]:
        if self._times_socks_proxy:
            direct = ("direct", "")
            socks = (self._times_socks_proxy.partition("://")[0].lower(), self._times_socks_proxy)
            return [socks, direct] if primary_proxy else [direct, socks]
        route = urlsplit(primary_proxy).scheme if primary_proxy else "direct"
        return [(route, primary_proxy)]

    def _aggressive_candidates(self, warmed: PrewarmedForm, facility_id: int) -> Tuple[str, ...]:
        with self._prewarm_lock:
            persisted = list(self._known_times.get(facility_id) or [])
            roster = list(self._facility_rosters.get(facility_id) or [])
        from_form = list((warmed.known_times or {}).get(facility_id) or [])
        # Real drops first, then the learned roster, then the guesses: a
        # partial roster must never shrink the set (12-17: roster ["07:30"]
        # left a single wrong candidate while the drop was 10:30).
        ordered = [
            t for t in dict.fromkeys([*persisted, *from_form, *roster, *AGGRESSIVE_BOOKING_TIMES])
            if SITE_TIME_RE.fullmatch(t)
        ]
        return tuple(ordered[:AGGRESSIVE_MAX_CANDIDATES])

    def _book_aggressive(
        self, slot: Slot, warmed: PrewarmedForm, proxy: str, dry_run: bool, booking_tps: float,
    ) -> bool:
        routes = self._aggressive_routes(proxy)
        route_desc = "+".join(name for name, _ in routes)
        times = self._aggressive_candidates(warmed, slot.facility_id)
        # booking_tps <= 0: every candidate goes on the wire at once, with no
        # in-flight cap and no client-side give-up before http_timeout. The
        # drop is gone within seconds, so pacing only ever delays the one
        # candidate that matters (12-16: 2 of 17 sent; 12-17: right time 4.5s late).
        unlimited = booking_tps <= 0
        pacing = "all at once" if unlimited else f"booking_tps={booking_tps:g} POST(s)/s"
        self._log(
            f"aggressive booking for schedule {slot.schedule_id} route={route_desc}: {slot}; "
            f"{len(times)} candidates {times[0]}..{times[-1]} + parallel times.json, "
            f"{pacing}"
        )
        if dry_run:
            self._log("TEST MODE: stopping before aggressive booking POSTs")
            return False

        audit_t0 = time.perf_counter()
        # Speed audit: when each request went on the wire and when it came back.
        audit_lock = threading.Lock()
        audit_posts: List[Tuple[bool, float, float]] = []  # (exact, sent, finished)
        audit_times: Dict[str, float] = {}
        snapshot = self._session_snapshot()
        payload = {**warmed.payload, FACILITY_KEY: str(slot.facility_id), DATE_KEY: slot.day.isoformat()}
        stop = threading.Event()
        stop_blind = threading.Event()
        confirmation_lock = threading.Lock()
        state_lock = threading.Lock()
        route_gates: List[Optional[threading.BoundedSemaphore]] = [
            None if unlimited else threading.BoundedSemaphore(AGGRESSIVE_MAX_IN_FLIGHT_PER_ROUTE)
            for _ in routes
        ]
        shown = None
        post_seq = 0
        readback_covered_seq = 0
        readback_runs = 0
        exact_in_flight: Dict[Tuple[str, int], int] = {}
        seen_exact_times: set[str] = set()
        seen_exact_order: List[str] = []

        times_result: List[Optional[List[str]]] = [None]
        times_done = threading.Event()
        times_empty_seen = threading.Event()
        discovered_times: Queue[Tuple[str, List[str]]] = Queue()

        def on_times_update(route_name: str, found: List[str]) -> None:
            if not found:
                times_empty_seen.set()
                stop_blind.set()
                return
            with state_lock:
                for value in found:
                    if value not in seen_exact_times:
                        seen_exact_times.add(value)
                        seen_exact_order.append(value)
            stop_blind.set()
            discovered_times.put((route_name, list(found)))

        def fetch_times() -> None:
            token = _times_update_callback.set(on_times_update)
            audit_times["sent"] = time.perf_counter()
            try:
                with http.urgent():
                    found = self.get_available_times(slot.schedule_id, slot.facility_id, slot.day)
            except Exception:
                found = None
            finally:
                _times_update_callback.reset(token)
                audit_times["answered"] = time.perf_counter()
            times_result[0] = found
            if found is not None:
                if found:
                    with state_lock:
                        for value in found:
                            if value not in seen_exact_times:
                                seen_exact_times.add(value)
                                seen_exact_order.append(value)
                        remembered = list(seen_exact_order)
                    self.remember_times(slot.schedule_id, slot.facility_id, remembered)
                stop_blind.set()
            times_done.set()

        def readback(
            route_name: str,
            route_proxy: str,
            existing_session: Optional[http.Session] = None,
            confirmed_time: str = "",
        ) -> None:
            nonlocal shown, readback_covered_seq, readback_runs
            with state_lock:
                covered = post_seq
            if existing_session is not None:
                with self._log_booking_step(slot, "aggressive confirmation"):
                    current = self.current_appointment(slot.schedule_id)
            else:
                with self._route_session(route_proxy, snapshot) as session:
                    token = self._booking_transport.set((route_name, session))
                    try:
                        with self._log_booking_step(slot, "aggressive confirmation"):
                            current = self.current_appointment(slot.schedule_id)
                    finally:
                        self._booking_transport.reset(token)
            if current is not None:
                with state_lock:
                    shown = current
                    readback_runs += 1
                    readback_covered_seq = max(readback_covered_seq, covered)
            if parse_site_date(current or "") == slot.day:
                slot.confirmed_appointment = current
                if confirmed_time and not slot.time:
                    slot.time = confirmed_time
                stop.set()
                stop_blind.set()

        def send_post(
            candidate: Slot,
            attempt: Dict[str, str],
            route_name: str,
            route_proxy: str,
            step_label: str,
            gate: Optional[threading.BoundedSemaphore],
            confirmed_time: str,
            urgent_exact: bool,
        ) -> Tuple[Optional[http.Response], Optional[Exception]]:
            nonlocal post_seq
            response: Optional[http.Response] = None
            error: Optional[Exception] = None
            post_timeout = (
                None if urgent_exact or unlimited
                else min(self.timeout, AGGRESSIVE_BLIND_POST_TIMEOUT)
            )
            with http.urgent(), self._route_session(route_proxy, snapshot) as session:
                token = self._booking_transport.set((route_name, session))
                try:
                    sent_at = time.perf_counter()
                    try:
                        response, _ = self._post_booking_request(
                            candidate,
                            lambda: self._post_prewarmed(attempt, warmed, timeout=post_timeout),
                            step=step_label,
                        )
                    except http.RequestException as exc:
                        error = exc
                    finally:
                        with audit_lock:
                            audit_posts.append((urgent_exact, sent_at, time.perf_counter()))
                        if gate is not None:
                            gate.release()
                    skip_blind_readback = False
                    with state_lock:
                        if (
                            not urgent_exact
                            and stop_blind.is_set()
                            and candidate.time not in seen_exact_times
                        ):
                            skip_blind_readback = True
                        else:
                            post_seq += 1
                            if not urgent_exact and times_empty_seen.is_set():
                                skip_blind_readback = True
                    if response is not None:
                        if response.status_code == 429:
                            self._log(
                                f"aggressive booking for schedule {slot.schedule_id}: "
                                "HTTP 429; stopping new POSTs"
                            )
                            stop.set()
                            stop_blind.set()
                        elif (
                            not skip_blind_readback
                            and 200 <= response.status_code < 400
                            and not stop.is_set()
                            and confirmation_lock.acquire(blocking=False)
                        ):
                            try:
                                if not stop.is_set():
                                    readback(
                                        route_name, route_proxy,
                                        existing_session=session,
                                        confirmed_time=confirmed_time,
                                    )
                            finally:
                                confirmation_lock.release()
                finally:
                    self._booking_transport.reset(token)
            return response, error

        def submit(candidate_time: str, route_index: int, urgent_exact: bool = False) -> int:
            if stop.is_set() or (not urgent_exact and stop_blind.is_set()):
                return 0
            gate: Optional[threading.BoundedSemaphore] = None
            if not urgent_exact:
                gate = route_gates[route_index]
                if gate is not None:
                    gate.acquire()
                    if stop.is_set() or stop_blind.is_set():
                        gate.release()
                        return 0

            candidate = Slot(slot.schedule_id, slot.facility_id, slot.day, candidate_time)
            attempt = {**payload, TIME_KEY: candidate_time}
            step_prefix = "aggressive exact POST" if urgent_exact else "aggressive POST"
            confirmed_time = candidate_time if urgent_exact else ""
            max_retries = AGGRESSIVE_EXACT_MAX_RETRIES if urgent_exact else 0
            current_route = route_index
            sent = 0

            for retry_num in range(max_retries + 1):
                route_name, route_proxy = routes[current_route]
                step_label = (
                    f"{step_prefix} {candidate_time}"
                    if retry_num == 0 else f"{step_prefix} retry {candidate_time}"
                )
                key = (candidate_time, current_route)
                if urgent_exact:
                    with state_lock:
                        exact_in_flight[key] = exact_in_flight.get(key, 0) + 1
                attempt_started = time.perf_counter()
                try:
                    response, error = send_post(
                        candidate, attempt, route_name, route_proxy,
                        step_label, gate if retry_num == 0 else None,
                        confirmed_time, urgent_exact,
                    )
                finally:
                    if urgent_exact:
                        with state_lock:
                            remaining = exact_in_flight.get(key, 1) - 1
                            if remaining > 0:
                                exact_in_flight[key] = remaining
                            else:
                                exact_in_flight.pop(key, None)
                sent += 1

                retryable = error is not None or (
                    response is not None and response.status_code in RETRYABLE_BOOKING_STATUSES
                )
                if (
                    not retryable
                    or retry_num == max_retries
                    or stop.is_set()
                    or (not urgent_exact and stop_blind.is_set())
                ):
                    break

                alt_index = (current_route + 1) % len(routes)
                if urgent_exact and len(routes) > 1:
                    with state_lock:
                        alt_busy = exact_in_flight.get((candidate_time, alt_index), 0) > 0
                    if alt_busy or (retry_num > 0 and time.perf_counter() - attempt_started < 1.0):
                        if stop.wait(AGGRESSIVE_EXACT_RETRY_DELAY):
                            break
                    with state_lock:
                        alt_busy = exact_in_flight.get((candidate_time, alt_index), 0) > 0
                    next_route = current_route if alt_busy else alt_index
                else:
                    if urgent_exact and time.perf_counter() - attempt_started < 1.0:
                        if stop.wait(AGGRESSIVE_EXACT_RETRY_DELAY):
                            break
                    next_route = alt_index

                current_route = next_route
                next_name = routes[current_route][0]
                reason = type(error).__name__ if error is not None else f"HTTP {response.status_code}"
                retry_tag = f" ({retry_num + 1}/{max_retries})" if urgent_exact and max_retries > 1 else ""
                self._log(
                    f"aggressive booking for schedule {slot.schedule_id}: "
                    f"retrying {candidate_time} on route={next_name} after {reason}{retry_tag}"
                )
            return sent

        threading.Thread(target=fetch_times, daemon=True).start()

        try:
            max_workers = len(times) + len(routes) * 4 + 2
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                submissions = []
                exact_dispatched = False
                empty_logged = False
                dispatched_exact: set[str] = set()

                def submit_exact_batch(found: List[str], source_route: str = "") -> None:
                    nonlocal exact_dispatched
                    new_times = [t for t in found if t not in dispatched_exact]
                    if not new_times:
                        exact_dispatched = True
                        return
                    targets = new_times[:2]
                    if not exact_dispatched:
                        exact_dispatched = True
                        self._log(
                            f"aggressive booking for schedule {slot.schedule_id}: "
                            f"times.json returned {found}; prioritizing {targets} on "
                            f"{len(routes)} route(s)"
                        )
                    else:
                        with state_lock:
                            remembered = list(seen_exact_order)
                        if remembered:
                            self.remember_times(slot.schedule_id, slot.facility_id, remembered)
                        source = f" (route={source_route})" if source_route else ""
                        self._log(
                            f"aggressive booking for schedule {slot.schedule_id}: "
                            f"trailing times.json{source} returned {found}; prioritizing {targets} on "
                            f"{len(routes)} route(s)"
                        )
                    dispatched_exact.update(targets)
                    for target_time in targets:
                        for idx in range(len(routes)):
                            if stop.is_set():
                                break
                            submissions.append(pool.submit(submit, target_time, idx, True))

                def dispatch_exact() -> None:
                    nonlocal exact_dispatched, empty_logged
                    if stop.is_set():
                        return
                    while True:
                        try:
                            source_route, batch = discovered_times.get_nowait()
                        except Empty:
                            break
                        if stop.is_set():
                            return
                        submit_exact_batch(batch, source_route)
                    if times_done.is_set():
                        found = times_result[0]
                        if found:
                            submit_exact_batch(found)
                        elif found == [] and not exact_dispatched and not empty_logged:
                            exact_dispatched = True
                            empty_logged = True
                            self._log(
                                f"aggressive booking for schedule {slot.schedule_id}: "
                                "times.json returned no slots; stopping blind POSTs"
                            )

                def enqueue_new_exact(pending_set: set) -> None:
                    if stop.is_set():
                        return
                    before = len(submissions)
                    dispatch_exact()
                    if len(submissions) > before:
                        pending_set.update(submissions[before:])

                for idx, candidate_time in enumerate(times):
                    if stop.is_set() or stop_blind.is_set():
                        break
                    # Pace blind POSTs separately before using the urgent transport.
                    if not unlimited and (
                        not http.limiter.acquire_booking(booking_tps, stop_blind)
                        or stop.is_set()
                        or stop_blind.is_set()
                    ):
                        break
                    submissions.append(pool.submit(submit, candidate_time, idx % len(routes), False))

                pending = set(submissions)
                enqueue_new_exact(pending)
                active_readback = None
                last_final_readback_seq = -1

                while True:
                    while pending:
                        # 10ms: the exact POST for a time times.json just
                        # revealed must not sit behind a coarse poll.
                        done, pending = wait(pending, timeout=0.01, return_when=FIRST_COMPLETED)
                        if active_readback in done:
                            active_readback.result()
                            active_readback = None
                        enqueue_new_exact(pending)

                    slot.aggressive_posts = sum(submission.result() for submission in submissions)
                    slot.post_attempted = slot.aggressive_posts > 0
                    with state_lock:
                        current_seq = post_seq
                        need_readback = (
                            slot.confirmed_appointment is None
                            and slot.post_attempted
                            and last_final_readback_seq < current_seq
                            and (readback_runs == 0 or readback_covered_seq < current_seq)
                        )
                    if not need_readback:
                        break
                    last_final_readback_seq = current_seq
                    active_readback = pool.submit(readback, routes[0][0], routes[0][1])
                    pending.add(active_readback)

                if not slot.post_attempted and times_result[0] == []:
                    slot.no_time_slots = True
        finally:
            self.invalidate_prewarm(slot.schedule_id)

        with audit_lock:
            posts_seen = list(audit_posts)
        self._log(self._speed_audit(slot, audit_t0, posts_seen, dict(audit_times)))
        confirmed = slot.confirmed_appointment is not None
        self._log(
            f"aggressive booking for schedule {slot.schedule_id} route={route_desc}: "
            f"target {slot.day}, posted={slot.aggressive_posts}/{len(times)}, readback {shown or 'unavailable'}, "
            f"{'confirmed' if confirmed else 'unconfirmed'}"
        )
        return confirmed

    def _speed_audit(
        self, slot: Slot, audit_t0: float,
        posts: List[Tuple[bool, float, float]], times_marks: Dict[str, float],
    ) -> str:
        """One line splitting a booking attempt into client delay and site time.

        Client-side: from the days.json answer the booking acted on to each
        request going on the wire. Everything after that (queueing at the
        site, TCP/TLS setup, the reply) is the site's or the network's.
        """
        parts: List[str] = []
        client: List[float] = []
        base = audit_t0
        answered = self._days_answers.get((slot.schedule_id, slot.facility_id))
        if answered is not None and 0.0 <= audit_t0 - answered[0] < 120.0:
            t_days, wall, route = answered
            base = t_days
            mark = ((wall + 150.0) % 300.0) - 150.0
            stamp = datetime.fromtimestamp(wall).strftime("%H:%M:%S.%f")[:-3]
            parts.append(f"days.json answer {stamp} (5-min mark{mark:+.3f}s, route={route})")
            parts.append(f"booking started +{(audit_t0 - t_days) * 1000:.0f}ms")
            client.append(audit_t0 - t_days)
        blind = sorted(sent for exact, sent, _ in posts if not exact)
        if blind:
            parts.append(
                f"{len(blind)} blind POST(s) on the wire "
                f"+{(blind[0] - base) * 1000:.0f}..+{(blind[-1] - base) * 1000:.0f}ms"
            )
            client.append(blind[-1] - base)
        times_sent = times_marks.get("sent")
        times_answered = times_marks.get("answered")
        if times_sent is not None:
            parts.append(f"times.json on the wire +{(times_sent - base) * 1000:.0f}ms")
            client.append(times_sent - base)
            if times_answered is not None:
                parts.append(f"site answered it in {times_answered - times_sent:.2f}s")
        exact = sorted(sent for is_exact, sent, _ in posts if is_exact)
        if exact and times_answered is not None:
            lag = exact[0] - times_answered
            parts.append(f"exact POST on the wire {lag * 1000:+.0f}ms after that answer")
            client.append(max(0.0, lag))
        waits = [finished - sent for _, sent, finished in posts]
        if waits:
            parts.append(f"site/network time per POST {min(waits):.2f}..{max(waits):.2f}s")
        worst = max(client) if client else 0.0
        return (
            f"speed audit for schedule {slot.schedule_id} @ {slot.day}: "
            + "; ".join(parts)
            + f"; client-side worst {worst * 1000:.0f}ms"
        )

    def _book_both_routes(
        self, slot: Slot, dry_run: bool, *, warmed: Optional[PrewarmedForm] = None,
        retry_attempts: int = 1, retry_delay: float = 0.0,
    ) -> bool:
        if not self._resolve_booking_time(slot, retry_attempts, retry_delay):
            return False

        snapshot = self._session_snapshot()
        routes = self._routes()
        missing_form_reason = "no cached form"
        if warmed is None:
            with self._prewarm_lock:
                cached = self._prewarmed.get(slot.schedule_id)
            if cached is not None:
                missing_form_reason = (
                    "cached form not selected" if cached.is_fresh(self._booking_prewarm_ttl)
                    else self._prewarm_expiry(cached)
                )
        self._log(f"booking for schedule {slot.schedule_id}: target {slot} for both routes")

        def submit(route: str, proxy: str) -> bool:
            started = time.perf_counter()
            outcome = "failed"
            try:
                with http.urgent(), self._route_session(proxy, snapshot) as session:
                    token = self._booking_transport.set((route, session))
                    try:
                        reason = (
                            self._prewarm_miss_reason(slot, warmed, proxy, session)
                            if warmed is not None else missing_form_reason
                        )
                        if reason is None:
                            booked = self._book_prewarmed_form(slot, warmed, dry_run)
                        else:
                            self._log(f"booking prewarm miss for schedule {slot.schedule_id} "
                                      f"route={route}: {reason}")
                            booked = self._book_fresh_form(slot, dry_run, 1, 0.0)
                        outcome = "dry run" if dry_run else "confirmed" if booked else "unconfirmed"
                        return booked
                    finally:
                        self._booking_transport.reset(token)
            except Exception as exc:
                outcome = type(exc).__name__
                return False
            finally:
                self._log(
                    f"booking for schedule {slot.schedule_id} route={route}: {outcome} "
                    f"({time.perf_counter() - started:.3f}s)"
                )

        with ThreadPoolExecutor(max_workers=len(routes)) as pool:
            submissions = [pool.submit(submit, route, proxy) for route, proxy in routes]
            results = [submission.result() for submission in submissions]
        return any(results)

    def _prewarm_expiry(self, warmed: PrewarmedForm) -> str:
        return f"form expired (age {warmed.age():.1f}s, TTL {self._booking_prewarm_ttl:g}s)"

    def _prewarm_miss_reason(
        self, slot: Slot, warmed: PrewarmedForm, proxy: str, session: http.Session,
    ) -> Optional[str]:
        if warmed.schedule_id != slot.schedule_id:
            return "form belongs to a different schedule"
        if not warmed.is_fresh(self._booking_prewarm_ttl):
            return self._prewarm_expiry(warmed)
        if warmed.source_session_generation != self._session_generation:
            return "session changed"
        if warmed.source_user_agent and warmed.source_user_agent != session.headers.get("User-Agent", ""):
            return "user agent changed"
        if warmed.payload.get("g-recaptcha-response"):
            if warmed.source_proxy is None:
                return "form source route unknown"
            if warmed.source_proxy != proxy:
                return "form was fetched on a different route"
        return None

    def _book_prewarmed_form(
        self, slot: Slot, warmed: PrewarmedForm, dry_run: bool, speculative: bool = False,
        *, retry_attempts: int = 1, retry_delay: float = 0.0,
    ) -> bool:
        """Submit a booking using an already-parsed form.

        The hot path is only ``times.json`` (when the time is not already
        known) and the POST itself. Everything else -- the appointment page,
        its hidden fields, its CSRF token -- was paid for in advance.

        With ``speculative`` and a remembered roster for this facility, the
        ``times.json`` round trip is skipped on the first try by guessing the
        most recently seen time. A wrong guess costs one extra POST and then
        proceeds normally. Off by default: what the site does with a POST
        naming an unavailable time cannot be established without sending one.
        Parallel submissions resolve the time first and never try a guess.
        """
        transport = self._booking_transport.get()
        route_label = f" route={transport[0]}" if transport is not None else ""
        self._log(
            f"booking with prewarmed form for schedule {slot.schedule_id} "
            f"(form age {warmed.age():.1f}s){route_label}"
        )
        payload = dict(warmed.payload)
        payload[FACILITY_KEY] = str(slot.facility_id)
        payload[DATE_KEY] = slot.day.isoformat()

        guess = ""
        if speculative and not slot.time and not self._times_socks_proxy:
            roster = (warmed.known_times or {}).get(slot.facility_id) or []
            if roster:
                guess = roster[0]

        if guess and not dry_run:
            self._log(
                f"speculative booking: trying remembered time {guess} at "
                f"{slot.consulate} without waiting for times.json"
            )
            attempt = dict(payload)
            attempt[TIME_KEY] = guess
            resp, page = self._post_booking_request(
                slot, lambda: self._post_prewarmed(attempt, warmed), step="speculative POST",
            )
            slot.time = guess
            with self._log_booking_step(slot, "confirmation"):
                confirmed = self._confirm_booking(slot, resp, page)
            if confirmed:
                self.invalidate_prewarm(slot.schedule_id)
                return True
            slot.time = ""
            self._log("speculative attempt did not take; falling back to times.json")

        if not self._resolve_booking_time(slot, retry_attempts, retry_delay, remember=True):
            return False
        if not warmed.is_fresh(self._booking_prewarm_ttl):
            self._log(f"booking prewarm miss for schedule {slot.schedule_id}{route_label}: "
                      f"{self._prewarm_expiry(warmed)}")
            return self._book_fresh_form(slot, dry_run, retry_attempts, retry_delay)
        payload[TIME_KEY] = slot.time

        redacted = {k: v for k, v in payload.items() if k != "authenticity_token"}
        self._log(
            f"booking payload (prewarmed, form age {warmed.age():.0f}s): "
            f"{json.dumps(redacted, ensure_ascii=False)}"
        )
        if dry_run:
            self._log(
                f"TEST MODE: stopping before submit. Would book {slot} "
                f"for schedule {slot.schedule_id}"
            )
            return False

        return self._submit_booking(slot, lambda: self._post_prewarmed(payload, warmed))

    def _post_prewarmed(self, payload, warmed, *, timeout: Optional[float] = None):
        """POST a booking using the pre-warmed form's token and referer."""
        return self._page_session.post(
            warmed.action,
            data=payload,
            headers={
                "Referer": warmed.referer,
                "Origin": BASE_URL,
                "X-CSRF-Token": warmed.csrf_token,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            timeout=self.timeout if timeout is None else timeout,
            allow_redirects=self._booking_transport.get() is None,
        )


    def book(
        self,
        slot: Slot,
        dry_run: bool = True,
        retry_attempts: int = 1,
        retry_delay: float = 0.0,
    ) -> bool:
        slot.no_time_slots = slot.post_attempted = False
        slot.aggressive_posts = 0
        slot.confirmed_appointment = None
        if self._times_socks_proxy:
            return self._book_both_routes(
                slot, dry_run, retry_attempts=retry_attempts, retry_delay=retry_delay,
            )
        return self._book_fresh_form(slot, dry_run, retry_attempts, retry_delay)

    def _resolve_booking_time(self, slot: Slot, retry_attempts: int, retry_delay: float,
                              *, remember: bool = False) -> bool:
        if not slot.time:
            attempts = max(1, retry_attempts)
            for attempt in range(1, attempts + 1):
                times = self.get_available_times(slot.schedule_id, slot.facility_id, slot.day)
                if times:
                    slot.time = times[0]
                    if remember:
                        self.remember_times(slot.schedule_id, slot.facility_id, times)
                    break
                if attempt < attempts:
                    with self._log_booking_step(
                        slot, f"wait before times.json attempt {attempt + 1}/{attempts}"
                    ):
                        time.sleep(retry_delay)
            else:
                slot.no_time_slots = times == []
                return False
        if not _usable_time(slot.time):
            self._log(f"refusing to book {slot}: no usable time slot ({slot.time!r})")
            return False
        return True

    def _book_fresh_form(
        self, slot: Slot, dry_run: bool, retry_attempts: int, retry_delay: float,
    ) -> bool:
        """Submit the appointment form for ``slot``.

        With ``dry_run`` the request is fully assembled and logged but never
        sent, which is what ``test_mode`` uses.

        ``/days.json`` can list a day that ``/times.json`` then reports as
        empty a few seconds later -- someone else took the last slot in the
        gap between the two requests. When ``slot.time`` is not already
        known, ``retry_attempts`` short, in-place re-checks of ``/times.json``
        are made (spaced ``retry_delay`` seconds apart) before giving up,
        instead of abandoning the match until the next full poll_interval.
        """
        self._log(f"booking without prewarmed form for schedule {slot.schedule_id}")
        with self._log_booking_step(slot, "appointment form"):
            page = self.open_appointment_page(slot.schedule_id)
            form = page.form_by_id("appointment-form")
            payload = form.payload()

        for key in (FACILITY_KEY, DATE_KEY, TIME_KEY):
            if key not in payload:
                self._log(f"WARNING: {key} absent from the form, adding it anyway")

        payload[FACILITY_KEY] = str(slot.facility_id)
        payload[DATE_KEY] = slot.day.isoformat()

        if not self._resolve_booking_time(slot, retry_attempts, retry_delay):
            return False
        payload[TIME_KEY] = slot.time
        payload.setdefault("commit", "Submit")
        with self._log_booking_step(slot, "CAPTCHA check"):
            payload.update(self._solve_captcha(page, form.action))

        redacted = {k: v for k, v in payload.items() if k != "authenticity_token"}
        self._log(f"booking payload: {json.dumps(redacted, ensure_ascii=False)}")

        if dry_run:
            self._log(
                f"TEST MODE: stopping before submit. Would book {slot} "
                f"for schedule {slot.schedule_id}"
            )
            return False

        return self._submit_booking(slot, lambda: self._post_form(
            form.action, payload, page, allow_redirects=self._booking_transport.get() is None,
        ))

    def _post_booking_request(
        self, slot: Slot, post: Callable[[], http.Response], *, step: str = "POST",
    ) -> Tuple[http.Response, Page]:
        try:
            with self._log_booking_step(slot, step):
                slot.post_attempted = True
                response = post()
        except http.RequestException as exc:
            page = _response_page(exc.response) if exc.response is not None else None
            self._log_booking_response(slot, exc.response, page, error=type(exc).__name__)
            raise

        page = _response_page(response)
        self._log_booking_response(slot, response, page)
        return response, page

    def _log_booking_response(
        self, slot: Slot, response: Optional[http.Response], page: Optional[Page], *, error: str = "",
    ) -> None:
        transport = self._booking_transport.get()
        route = transport[0] if transport is not None else "session"
        history = getattr(response, "history", None) or []
        redirects = []
        for hop in [*history, response]:
            status = getattr(hop, "status_code", 0) or 0
            headers = getattr(hop, "headers", None) or {}
            location = headers.get("Location") or headers.get("location")
            if 300 <= status < 400 and location:
                redirects.append(f"{status} -> {_booking_redirect_url(hop.url, location)}")
        status = getattr(response, "status_code", 0) or "n/a"
        followed = getattr(response, "redirect_count", len(history))
        destination = getattr(response, "url", "")
        final_url = _booking_redirect_url("", destination) if destination else "none"
        notices = _booking_site_notices(page) if page is not None else []
        failure = f" error={error}" if error else ""
        self._log(
            f"booking POST response for schedule {slot.schedule_id} route={route} HTTP {status}{failure} "
            f"redirects={json.dumps(redirects)} followed={followed} final_url={final_url} "
            f"site_message={json.dumps(notices, ensure_ascii=False)} target={slot}"
        )

    def _submit_booking(self, slot: Slot, post: Callable[[], http.Response]) -> bool:
        try:
            resp, page = self._post_booking_request(slot, post)
        except http.RequestException:
            if self._booking_transport.get() is not None:
                with self._log_booking_step(slot, "confirmation after POST error"):
                    shown = self.current_appointment(slot.schedule_id)
                if parse_site_date(shown or "") == slot.day:
                    self._log(f"site confirmed the booking after a POST error: {slot}")
                    return True
            raise
        finally:
            self.invalidate_prewarm(slot.schedule_id)
        with self._log_booking_step(slot, "confirmation"):
            return self._confirm_booking(slot, resp, page)

    def _confirm_booking(self, slot: Slot, resp, result: Page) -> bool:
        """Decide whether the POST actually moved the appointment."""
        text = result.text.lower()
        if "successfully scheduled" in text or "appointment is confirmed" in text:
            self._log(f"site confirmed the booking: {slot}")
            return True

        # Authoritative check: re-read the application and compare the date.
        confirmed = self.current_appointment(slot.schedule_id)
        if confirmed:
            self._log(f"application now shows appointment: {confirmed}")
            parsed = parse_site_date(confirmed)
            if parsed is None:
                self._log("could not parse the confirmed date")
            elif parsed == slot.day:
                return True
            else:
                self._log(f"date mismatch: wanted {slot.day}, site shows {parsed}")
                return False

        for needle in ("no longer available", "not available", "invalid", "error"):
            if needle in text:
                self._log(f"booking rejected ({needle}); HTTP {resp.status_code}")
                return False
        self._log(
            f"booking outcome unclear (HTTP {resp.status_code}, landed on "
            f"{_booking_redirect_url('', resp.url)}); treating as failure"
        )
        return False


def parse_site_date(text: str) -> Optional[date]:
    """Parse the site's ``9 January, 2026`` style date into a ``date``."""
    if not text:
        return None
    cleaned = text.replace(",", " ").strip()
    cleaned = " ".join(cleaned.split())
    for fmt in ("%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None



ACTION_LABELS = (FIRST_TIME_LABEL, RESCHEDULE_LABEL)


def find_schedule_action(links, schedule_id: str) -> Tuple[str, str]:
    """Return ``(href, label)`` of the scheduling action, or ``("", "")``.

    Only GET links count: "Cancel Appointment" shares the ``/appointment``
    href and differs solely by ``data-method="delete"``.
    """
    base = f"/niv/schedule/{schedule_id}"
    for link in links:
        if getattr(link, "method", "get") != "get" or not link.href:
            continue
        path = link.href.split("?")[0].rstrip("/")
        label = " ".join(link.text.split()).lower()
        if path.endswith(f"{base}/continue"):
            return link.href, link.text
        if path.endswith(f"{base}/appointment") and label in ACTION_LABELS:
            return link.href, link.text
    return "", ""


_CARD_START = re.compile(r'(?=<div[^>]*class="[^"]*\bapplication\b)')
_TAG = re.compile(r"<[^>]+>")


def appointments_by_schedule(html: str) -> Dict[str, str]:
    """``schedule_id -> "1 November, 2027"`` read off the group page.

    Each application is its own card holding its continue_actions link and,
    once booked, a ``<p class="consular-appt">`` line. Splitting on the card
    keeps one applicant's date from being attributed to another; a chunk is
    only trusted when it names exactly one schedule.
    """
    out: Dict[str, str] = {}
    if not html:
        return out
    for chunk in _CARD_START.split(html):
        ids = set(SCHEDULE_LINK_RE.findall(chunk))
        if len(ids) != 1:
            continue
        text = " ".join(unescape(_TAG.sub(" ", chunk)).split())
        text = text.replace(" :", ":")
        m = CONSULAR_APPT_RE.search(text)
        if m:
            out[ids.pop()] = m.group(1)
    return out
