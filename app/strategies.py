"""Pluggable consulate-specific polling strategies.

Different Canadian consular posts release appointments on different rhythms.
Rather than hard-coding post-specific timing into :mod:`app.worker`, learned
patterns live here as self-contained strategy objects registered by facility
ID and plugged in automatically when that consulate is watched.

Adding a strategy for another post is just defining a class matching
:class:`ConsulateStrategy` and adding its facility ID to
:data:`CONSULATE_STRATEGIES`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Protocol, Sequence
from zoneinfo import ZoneInfo

from .consulates import consulate_name

VANCOUVER = 95


@dataclass(frozen=True)
class SweepPlan:
    """When and how to run the next polling sweep."""

    sleep_seconds: float
    # Strategy name and phase for logs/diagnostics (empty for default polling).
    strategy: str = ""
    phase: str = ""
    # Exact UTC wakeup instant when aligning to a clock boundary so pre-sleep
    # work (such as refreshing prewarmed forms) cannot shift the wakeup time.
    target_utc: Optional[datetime] = None
    # Override for days.json direct->gateway hedge delay on the next sweep
    # (None = client default, 0.0 = immediate parallel direct+gateway race).
    days_hedge_delay: Optional[float] = None
    # Refresh prewarmed booking forms before sleeping to target_utc.
    force_prewarm: bool = False
    # Skip the regular rate limiter on the next sweep's availability poll.
    urgent_poll: bool = False
    # The wake at the end of this sleep only launches a background days.json
    # ticket instead of a full (blocking) sweep. 12-17 18:50: the checkpoint
    # sweep's days.json was held 34s from T-16, so the T-0.5 burst never ran.
    early_ticket: bool = False
    # Override for the burst's hedge-wave spacing on the next sweep (None =
    # client default). The pre-mark burst puts all its tickets before the mark.
    days_hedge_interval: Optional[float] = None


class ConsulateStrategy(Protocol):
    """Interface implemented by every pluggable consulate polling strategy."""

    name: str
    facility_id: int

    def plan_next(
        self,
        now_utc: datetime,
        base_interval: float,
        *,
        exclusive: bool,
    ) -> SweepPlan:
        """Compute the wait and execution hints for the next sweep."""
        ...


@dataclass(frozen=True)
class VancouverFiveMinuteSniper:
    """Clock-aligned 5-minute sniper strategy for Vancouver (facility 95).

    Empirically derived from 30 days of 24/7 New Relic polling telemetry
    (154,519 polls, 35 in-window matches, 62 <300-day drops):

    * 100% of releases (35/35 matches, 62/62 <300d drops) occurred strictly
      between 17:00 and 01:59 ``America/Vancouver`` local time (00:00..08:59
      UTC), with 0 drops during 02:00..16:59.
    * 100% of releases occurred on exact 5-minute clock boundaries
      (``:00, :05, :10, ..., :55``), each surviving less than one minute.

    Behaviour:
    * **Quiet hours (02:00..16:59 local):** relax to ``quiet_interval_seconds``
      (when watching Vancouver exclusively) while waking ``prewarm_lead_seconds``
      before the 17:00 sniper window opens.
    * **Active hours (17:00..01:59 local):**
      - Wake ``prewarm_lead_seconds`` before the burst starts (``:X4:44.5``),
        launch one background days.json ticket (``early_ticket``; it never
        blocks the loop, and if the server holds it through the mark its
        answer is handed to the burst), refresh booking forms in the
        background, then sleep to ``burst_lead_seconds`` *before* the
        5-minute boundary (``:X4:59.500``).
      - The first burst sweep starts its tickets at ``:X4:59.50``, ``.65``
        and ``.80`` (``pre_mark_hedge_interval_seconds``; each also opens a
        connection, ~0.13s), so all are on the wire before the mark: by
        completion time the last second before the mark answered first
        (median T+22s vs T+27s for requests sent at T+3..6s, 12-15/16 logs).
      - Across ``:X4:59.5`` .. ``:X5:10`` (straddling the 5-minute boundary),
        relax TPS (``urgent_poll=True``), race all configured routes
        immediately (``days_hedge_delay=0.0``), and poll every
        ``burst_interval_seconds`` (1.0s).
      - Between 5-minute marks, poll lightly every ``off_mark_interval_seconds``
        so off-cadence drops are still caught without burning request quota.
    """

    name: str = "vancouver-5m-sniper"
    facility_id: int = VANCOUVER
    timezone_name: str = "America/Vancouver"
    active_start_hour: int = 17
    active_end_hour: int = 2
    cadence_seconds: int = 300
    burst_lead_seconds: float = 0.5
    burst_window_seconds: float = 10.0
    burst_interval_seconds: float = 1.0
    pre_mark_hedge_interval_seconds: float = 0.15
    prewarm_lead_seconds: float = 15.0
    off_mark_interval_seconds: float = 60.0
    quiet_interval_seconds: float = 120.0

    def _is_active(self, local: datetime) -> bool:
        hour = local.hour
        if self.active_start_hour < self.active_end_hour:
            return self.active_start_hour <= hour < self.active_end_hour
        return hour >= self.active_start_hour or hour < self.active_end_hour

    def _next_active_start(self, local: datetime) -> datetime:
        candidate = local.replace(
            hour=self.active_start_hour, minute=0, second=0, microsecond=0,
        )
        if candidate <= local:
            candidate += timedelta(days=1)
        return candidate

    def plan_next(
        self,
        now_utc: datetime,
        base_interval: float,
        *,
        exclusive: bool,
    ) -> SweepPlan:
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        tz = ZoneInfo(self.timezone_name)
        local = now_utc.astimezone(tz)
        cadence_minutes = self.cadence_seconds // 60

        if not self._is_active(local):
            active_start = self._next_active_start(local)
            sec_to_active = (active_start - local).total_seconds()
            if sec_to_active <= self.burst_lead_seconds:
                return SweepPlan(
                    sleep_seconds=self.burst_interval_seconds,
                    strategy=self.name,
                    phase="5m-burst",
                    days_hedge_delay=0.0,
                    urgent_poll=True,
                )
            sec_to_burst = sec_to_active - self.burst_lead_seconds
            if sec_to_burst <= self.prewarm_lead_seconds + 1.0:
                target_utc = (
                    active_start - timedelta(seconds=self.burst_lead_seconds)
                ).astimezone(timezone.utc)
                return SweepPlan(
                    sleep_seconds=max(0.0, sec_to_burst),
                    strategy=self.name,
                    phase="align-5m",
                    target_utc=target_utc,
                    days_hedge_delay=0.0,
                    force_prewarm=True,
                    urgent_poll=True,
                    days_hedge_interval=self.pre_mark_hedge_interval_seconds,
                )
            sec_to_prewarm = sec_to_burst - self.prewarm_lead_seconds
            step = self.quiet_interval_seconds if exclusive else base_interval
            sleep = min(step, sec_to_prewarm)
            return SweepPlan(
                sleep_seconds=max(0.0, sleep),
                strategy=self.name,
                phase="quiet" if exclusive else "shared-quiet",
                early_ticket=sec_to_prewarm <= step,
            )

        # Active release window (17:00..01:59 local).
        sec_in_cycle = (
            (local.minute % cadence_minutes) * 60
            + local.second
            + local.microsecond / 1_000_000.0
        )
        sec_to_next_mark = self.cadence_seconds - sec_in_cycle
        next_mark_utc = now_utc + timedelta(seconds=sec_to_next_mark)

        # 1. Inside the sniper burst window straddling a 5-minute mark
        #    ([-burst_lead_seconds .. +burst_window_seconds)).
        if (
            sec_to_next_mark <= self.burst_lead_seconds
            or sec_in_cycle + self.burst_interval_seconds < self.burst_window_seconds
        ):
            return SweepPlan(
                sleep_seconds=self.burst_interval_seconds,
                strategy=self.name,
                phase="5m-burst",
                days_hedge_delay=0.0,
                urgent_poll=True,
            )

        # 2. Approaching the next burst start (:X4:57): refresh prewarm now and
        #    wake right when the pre-mark burst window opens.
        sec_to_burst = sec_to_next_mark - self.burst_lead_seconds
        if sec_to_burst <= self.prewarm_lead_seconds + 1.0:
            burst_start_utc = next_mark_utc - timedelta(seconds=self.burst_lead_seconds)
            return SweepPlan(
                sleep_seconds=max(0.0, sec_to_burst),
                strategy=self.name,
                phase="align-5m",
                target_utc=burst_start_utc,
                days_hedge_delay=0.0,
                force_prewarm=True,
                urgent_poll=True,
                days_hedge_interval=self.pre_mark_hedge_interval_seconds,
            )

        # 3. Between 5-minute marks: light polling, landing cleanly on the
        #    prewarm checkpoint (prewarm_lead_seconds before burst starts).
        sec_to_prewarm = sec_to_burst - self.prewarm_lead_seconds
        step = (
            self.off_mark_interval_seconds
            if exclusive
            else min(self.off_mark_interval_seconds, base_interval)
        )
        if sec_to_prewarm <= step:
            return SweepPlan(
                sleep_seconds=max(0.0, sec_to_prewarm),
                strategy=self.name,
                phase="wait-prewarm",
                early_ticket=True,
            )
        return SweepPlan(
            sleep_seconds=max(0.0, step),
            strategy=self.name,
            phase="off-mark",
        )


# Registry of learned consulate strategies, keyed by AIS facility_id.
CONSULATE_STRATEGIES: Dict[int, ConsulateStrategy] = {
    VANCOUVER: VancouverFiveMinuteSniper(),
}


def resolve_strategies(
    watched_consulates: Sequence[int],
    enabled: bool = True,
) -> List[ConsulateStrategy]:
    """Return the deduplicated strategies matching ``watched_consulates``."""
    if not enabled:
        return []
    seen = set()
    active: List[ConsulateStrategy] = []
    for facility_id in watched_consulates:
        strategy = CONSULATE_STRATEGIES.get(facility_id)
        if strategy is not None and strategy.name not in seen:
            seen.add(strategy.name)
            active.append(strategy)
    return active


def describe_strategies(strategies: Sequence[ConsulateStrategy]) -> str:
    """Human-readable summary for startup logs."""
    return ", ".join(
        f"{s.name} ({consulate_name(s.facility_id)})" for s in strategies
    )


def plan_next_sweep(
    strategies: Sequence[ConsulateStrategy],
    watched_consulates: Sequence[int],
    now_utc: datetime,
    base_interval: float,
) -> SweepPlan:
    """Combine active consulate strategies into one concrete :class:`SweepPlan`."""
    if not strategies:
        return SweepPlan(sleep_seconds=float(base_interval))

    covered = {s.facility_id for s in strategies}
    exclusive = bool(watched_consulates) and all(fid in covered for fid in watched_consulates)
    plans = [
        strategy.plan_next(now_utc, float(base_interval), exclusive=exclusive)
        for strategy in strategies
    ]
    best = min(plans, key=lambda p: p.sleep_seconds)
    # If multiple strategies wake at practically the same instant, merge their
    # execution hints so none loses its immediate race or prewarm trigger.
    coinciding = [p for p in plans if abs(p.sleep_seconds - best.sleep_seconds) < 0.25]
    if len(coinciding) == 1:
        return best
    hedge_values = [p.days_hedge_delay for p in coinciding if p.days_hedge_delay is not None]
    interval_values = [p.days_hedge_interval for p in coinciding if p.days_hedge_interval is not None]
    return SweepPlan(
        sleep_seconds=best.sleep_seconds,
        strategy=best.strategy,
        phase=best.phase,
        target_utc=best.target_utc,
        days_hedge_delay=min(hedge_values) if hedge_values else None,
        force_prewarm=any(p.force_prewarm for p in coinciding),
        urgent_poll=any(p.urgent_poll for p in coinciding),
        early_ticket=any(p.early_ticket for p in coinciding),
        days_hedge_interval=min(interval_values) if interval_values else None,
    )
