"""Scenario scoring engine with 4 KPIs and post-scenario dashboard.

KPIs:
  1. Time-to-recovery — time from each incident starting to the engine seeing
     it fixed in live state (session active, sequences aligned).
  2. SLA compliance — share of institutional orders that are flowing and have
     not breached their SLA. Orders still blocked earn no credit.
  3. Regulatory/compliance violations — no detector exists yet, so this KPI
     is reported as "not measured" and carries no weight.
  4. Notional preserved vs lost — fill rate vs rejected/cancelled notional.

Honesty rules:
  * A KPI with nothing to measure is marked ``measured=False`` and excluded
    from the weighted total. It does not get a free 1.0.
  * An incident only counts as recovered when live state proves it, never
    because the operator resumed the simulation.
  * Incidents already present when the scenario loads are tracked from the
    start, so doing nothing cannot score well.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from fix_mcp.engine.oms import OMS, Order
from fix_mcp.engine.fix_sessions import FIXSessionManager


# ---------------------------------------------------------------------------
# Event tracking
# ---------------------------------------------------------------------------

# Incident types whose recovery the engine can verify from live state.
# Only these count toward Time-to-Recovery; others are timeline annotations.
VERIFIABLE_EVENT_TYPES = frozenset({"venue_outage", "seq_gap"})


@dataclass
class TrackedEvent:
    timestamp: str
    event_type: str  # "venue_outage", "luld", "reject_spike", "seq_gap", "sla_breach"
    venue: str
    details: dict
    recovery_time: Optional[float] = None  # seconds to recovery, None if unresolved
    started_at: float = field(default_factory=time.time)
    scored: bool = True  # False = annotation only, not part of Time-to-Recovery

    @property
    def duration_seconds(self) -> Optional[float]:
        return self.recovery_time if self.recovery_time is not None else None


@dataclass
class ApprovedAction:
    timestamp: str
    action: str
    tool_name: str
    order_ids: list[str]
    approved_by: str
    risk_flag: str
    result: str  # "success" | "failed" | "partial"
    affected_orders: list[str] = field(default_factory=list)
    error_code: Optional[str] = None  # SEQ_GAP, VENUE_REJECT, COMPLIANCE_BLOCK, SLA_EXPIRED


# Flags the engine sets on an order that cannot trade until someone fixes it.
_BLOCKING_FLAGS = frozenset({"venue_down", "symbol_not_loaded"})


def _is_blocked(order: Order) -> bool:
    return order.status == "stuck" or bool(_BLOCKING_FLAGS.intersection(order.flags))


# ---------------------------------------------------------------------------
# Score report
# ---------------------------------------------------------------------------

@dataclass
class KPIScore:
    """Single KPI with its score, weight, and details."""
    name: str
    weight: float
    score: float  # 0.0 to 1.0
    raw_value: Any
    max_value: Any
    details: str
    measured: bool = True  # False = nothing to measure; excluded from total


@dataclass
class ScenarioScoreReport:
    """Full post-scenario score report."""
    scenario: str
    timestamp: str
    duration_seconds: float

    # KPIs
    kpis: list[KPIScore] = field(default_factory=list)
    total_weighted_score: float = 0.0

    # Details
    sla_breaches: int = 0
    sla_total_institutional: int = 0
    compliance_violations: int = 0
    total_notional_lost: float = 0.0
    total_notional_preserved: float = 0.0
    recovery_times: list[float] = field(default_factory=list)
    avg_recovery_time: float = 0.0
    events: list[TrackedEvent] = field(default_factory=list)
    actions: list[ApprovedAction] = field(default_factory=list)

    @property
    def grade(self) -> str:
        if not any(k.measured for k in self.kpis):
            return "N/A — nothing measurable yet"
        s = self.total_weighted_score
        if s >= 0.90:
            return "A — Outstanding"
        if s >= 0.75:
            return "B — Competent"
        if s >= 0.60:
            return "C — Acceptable"
        if s >= 0.40:
            return "D — Needs Improvement"
        return "F — Critical Failures"

    def format_report(self) -> str:
        """Human-readable report for the dashboard."""
        lines = [
            f"SCENARIO SCORE REPORT — {self.scenario}",
            f"Timestamp: {self.timestamp}",
            f"Duration: {self.duration_seconds:.0f}s ({self.duration_seconds/60:.1f} min)",
            f"Overall Score: {self.total_weighted_score:.2f} ({self.grade})",
            "",
            "KPI BREAKDOWN",
            "─" * 60,
        ]

        for kpi in self.kpis:
            if not kpi.measured:
                lines.append(f"  {kpi.name}: NOT MEASURED (excluded from score)")
                lines.append(f"    {kpi.details}")
                lines.append("")
                continue
            lines.append(f"  {kpi.name}: {kpi.score:.2f}/{1.0} (weight: {kpi.weight:.0%})")
            lines.append(f"    {kpi.details}")
            lines.append("")

        lines.append("EVENTS")
        lines.append("─" * 60)
        if self.events:
            for ev in self.events:
                if not ev.scored:
                    dur = "annotation (not scored)"
                elif ev.duration_seconds is not None:
                    dur = f"{ev.duration_seconds:.1f}s"
                else:
                    dur = "UNRESOLVED"
                lines.append(f"  [{ev.event_type}] {ev.venue} — recovery: {dur}")
                if ev.details:
                    lines.append(f"    {ev.details}")
        else:
            lines.append("  No disruptive events recorded")

        lines.append("")
        lines.append("SLA SUMMARY")
        lines.append("─" * 60)
        lines.append(f"  Breaches: {self.sla_breaches} / {self.sla_total_institutional} institutional orders")

        lines.append("")
        lines.append("NOTIONAL SUMMARY")
        lines.append("─" * 60)
        lines.append(f"  Preserved (filled): ${self.total_notional_preserved:,.0f}")
        lines.append(f"  Lost (rejected/cancelled): ${self.total_notional_lost:,.0f}")
        total = self.total_notional_preserved + self.total_notional_lost
        fill_rate = (self.total_notional_preserved / total * 100) if total > 0 else 0
        lines.append(f"  Fill rate: {fill_rate:.1f}%")

        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Scoring Engine
# ---------------------------------------------------------------------------

@dataclass
class ScoringEngine:
    """Tracks events, actions, and computes post-scenario KPI scores."""

    scenario: str = ""
    events: list[TrackedEvent] = field(default_factory=list)
    actions: list[ApprovedAction] = field(default_factory=list)
    start_time: Optional[float] = None
    breached_order_ids: set[str] = field(default_factory=set)
    compliance_violations: int = 0

    @property
    def sla_breaches(self) -> int:
        return len(self.breached_order_ids)

    def start(
        self,
        scenario: str,
        session_manager: Optional[FIXSessionManager] = None,
    ) -> None:
        self.scenario = scenario
        self.events = []
        self.actions = []
        self.start_time = time.time()
        self.breached_order_ids = set()
        self.compliance_violations = 0
        if session_manager is not None:
            self.seed_incidents(session_manager)

    def seed_incidents(self, session_manager: FIXSessionManager) -> None:
        """Track incidents that already exist when the scenario loads."""
        for sess in session_manager.get_all_sessions():
            if sess.status == "down":
                self.track_event("venue_outage", sess.venue, {"seeded": True, "error": sess.error})
            if sess.has_sequence_gap or sess.has_outbound_seq_mismatch:
                self.track_event("seq_gap", sess.venue, {"seeded": True})

    def track_event(
        self,
        event_type: str,
        venue: str = "",
        details: Optional[dict] = None,
    ) -> Optional[TrackedEvent]:
        """Record an event. Returns None if the same incident is already open."""
        venue = (venue or "").upper()
        scored = event_type in VERIFIABLE_EVENT_TYPES
        if scored:
            for ev in self.events:
                if ev.scored and ev.recovery_time is None and ev.event_type == event_type and ev.venue == venue:
                    return None
        ev = TrackedEvent(
            timestamp=datetime.now(timezone.utc).isoformat(),
            event_type=event_type,
            venue=venue,
            details=details or {},
            scored=scored,
        )
        self.events.append(ev)
        return ev

    @staticmethod
    def _is_resolved(ev: TrackedEvent, session_manager: FIXSessionManager) -> bool:
        sess = session_manager.get_session(ev.venue)
        if sess is None:
            return False
        if ev.event_type == "venue_outage":
            return sess.status == "active"
        if ev.event_type == "seq_gap":
            return (
                sess.status == "active"
                and not sess.has_sequence_gap
                and not sess.has_outbound_seq_mismatch
            )
        return False

    def refresh_resolutions(self, session_manager: FIXSessionManager) -> int:
        """Mark open incidents recovered if live state shows them fixed.

        Recovery time is measured from when the incident started, not from
        scenario start. Returns how many incidents were newly resolved.
        """
        now = time.time()
        resolved = 0
        for ev in self.events:
            if ev.scored and ev.recovery_time is None and self._is_resolved(ev, session_manager):
                ev.recovery_time = max(0.0, now - ev.started_at)
                resolved += 1
        return resolved

    def record_action(
        self,
        tool_name: str,
        action: str,
        order_ids: list[str],
        approved_by: str,
        risk_flag: str,
        result: str,
        affected_orders: Optional[list[str]] = None,
        error_code: Optional[str] = None,
    ) -> None:
        self.actions.append(ApprovedAction(
            timestamp=datetime.now(timezone.utc).isoformat(),
            action=action,
            tool_name=tool_name,
            order_ids=order_ids,
            approved_by=approved_by,
            risk_flag=risk_flag,
            result=result,
            affected_orders=affected_orders or order_ids,
            error_code=error_code,
        ))

    def mark_sla_breach(self, order_id: str) -> None:
        """Count each order's SLA breach once, however often it is checked."""
        self.breached_order_ids.add(order_id)

    def mark_compliance_violation(self) -> None:
        self.compliance_violations += 1

    def compute_score(
        self,
        oms: OMS,
        session_manager: FIXSessionManager,
    ) -> ScenarioScoreReport:
        """Compute full KPI score report from final state."""
        duration = time.time() - self.start_time if self.start_time else 0
        orders = list(oms.orders.values())

        self.refresh_resolutions(session_manager)

        # === KPI 1: Time-to-recovery (verifiable incidents only) ===
        scored_events = [ev for ev in self.events if ev.scored]
        recovery_times = [
            ev.duration_seconds for ev in scored_events
            if ev.duration_seconds is not None
        ]
        avg_recovery = sum(recovery_times) / len(recovery_times) if recovery_times else 0.0
        unrecovered = [ev for ev in scored_events if ev.recovery_time is None]
        recovery_measured = bool(scored_events)
        if not recovery_measured:
            recovery_score = 0.0
        else:
            # Each incident: 1.0 if recovered in < 30s, linearly down to 0 at 5 min;
            # 0 if unresolved. Average across incidents.
            per_event = [
                0.0 if ev.recovery_time is None
                else max(0.0, min(1.0, 1.0 - (ev.recovery_time - 30.0) / 270.0))
                for ev in scored_events
            ]
            recovery_score = sum(per_event) / len(per_event)

        # === KPI 2: SLA compliance (distinct institutional orders) ===
        # An institutional order counts as "met" only if it has not breached
        # its SLA AND is no longer blocked. A blocked order has not met its
        # SLA yet, so leaving it alone cannot earn credit.
        institutional = [o for o in orders if o.is_institutional]
        sla_total = len(institutional)
        sla_measured = sla_total > 0
        breached = [o for o in institutional if o.order_id in self.breached_order_ids]
        blocked = [
            o for o in institutional
            if o.order_id not in self.breached_order_ids and _is_blocked(o)
        ]
        sla_met = sla_total - len(breached) - len(blocked)
        breach_score = (sla_met / sla_total) if sla_measured else 0.0

        # === KPI 3: Compliance violations ===
        # No compliance detector exists yet, so nothing is measured.
        compliance_measured = False
        compliance_score = 0.0

        # === KPI 4: Notional preserved ===
        filled = [o for o in orders if o.status == "filled"]
        rejected = [o for o in orders if o.status == "rejected"]
        cancelled = [o for o in orders if o.status == "canceled"]

        preserved = sum(o.notional_value for o in filled)
        lost_rejected = sum(o.notional_value for o in rejected)
        lost_cancelled = sum(o.notional_value for o in cancelled)
        total_notional = preserved + lost_rejected + lost_cancelled
        notional_measured = total_notional > 0
        notional_score = (preserved / total_notional) if notional_measured else 0.0

        # === Weighted total over measured KPIs only ===
        weights = {
            "recovery": 0.20,
            "sla": 0.30,
            "compliance": 0.30,
            "notional": 0.20,
        }
        parts = [
            (recovery_score, weights["recovery"], recovery_measured),
            (breach_score, weights["sla"], sla_measured),
            (compliance_score, weights["compliance"], compliance_measured),
            (notional_score, weights["notional"], notional_measured),
        ]
        measured_weight = sum(w for _, w, m in parts if m)
        total_score = (
            sum(sc * w for sc, w, m in parts if m) / measured_weight
            if measured_weight > 0 else 0.0
        )

        report = ScenarioScoreReport(
            scenario=self.scenario,
            timestamp=datetime.now(timezone.utc).isoformat(),
            duration_seconds=duration,
            sla_breaches=self.sla_breaches,
            sla_total_institutional=sla_total,
            compliance_violations=self.compliance_violations,
            total_notional_lost=lost_rejected + lost_cancelled,
            total_notional_preserved=preserved,
            recovery_times=recovery_times,
            avg_recovery_time=avg_recovery,
            events=self.events.copy(),
            actions=self.actions.copy(),
        )

        report.kpis = [
            KPIScore(
                name="Time-to-Recovery",
                weight=weights["recovery"],
                score=recovery_score,
                raw_value=f"{avg_recovery:.1f}s avg",
                max_value="< 30s",
                details=(
                    f"Recovered {len(recovery_times)}/{len(scored_events)} incidents, "
                    f"{len(unrecovered)} unresolved"
                    if recovery_measured else "No verifiable incidents occurred"
                ),
                measured=recovery_measured,
            ),
            KPIScore(
                name="SLA Compliance",
                weight=weights["sla"],
                score=breach_score,
                raw_value=f"{self.sla_breaches}/{sla_total}",
                max_value="0 breaches",
                details=(
                    f"{sla_met}/{sla_total} institutional orders flowing within SLA; "
                    f"{len(breached)} breached, {len(blocked)} still blocked"
                ),
                measured=sla_measured,
            ),
            KPIScore(
                name="Regulatory Compliance",
                weight=weights["compliance"],
                score=compliance_score,
                raw_value=str(self.compliance_violations),
                max_value="0 violations",
                details="No compliance detector is implemented yet",
                measured=compliance_measured,
            ),
            KPIScore(
                name="Notional Preserved",
                weight=weights["notional"],
                score=notional_score,
                raw_value=f"${preserved:,.0f}",
                max_value=f"${total_notional:,.0f} total",
                details=(
                    f"Fill rate: {notional_score:.0%} (${lost_rejected:,.0f} rejected, ${lost_cancelled:,.0f} cancelled)"
                    if notional_measured else "No orders filled, rejected or cancelled yet"
                ),
                measured=notional_measured,
            ),
        ]

        report.total_weighted_score = round(total_score, 4)
        return report
