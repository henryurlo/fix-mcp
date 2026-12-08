"""A small, fictional trading world for the support-triage agent.

Think of this module as the "core infra" a support engineer looks at:

* an **order viewer** (every order with the FIX messages that touched it),
* **FIX sessions** (client order sessions, venue sessions, drop-copy sessions),
* **routes** (which venue an order goes to, and the backup if it is down),
* **market-data feeds** (last update time per symbol),
* **reference data** (which symbol a CUSIP or ISIN belongs to),
* **alerts** (what Prometheus/Alertmanager would be firing right now).

Everything here is invented. The broker, clients, venues, symbols and
identifiers are fictional. Only the FIX tag numbers and their meanings come
from the public FIX 4.2/4.4 specification.

The world is **read-only for the agent**. The only way to change it is
:meth:`TradingWorld.execute`, which needs an :class:`ApprovalGrant` that only
:class:`ApprovalGate` can mint, and only when a human approves.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fix_mcp.fix.protocol import calculate_body_length, calculate_checksum

SOH_DISPLAY = "|"  # we display SOH (0x01) as a pipe, like most log viewers

# Human-readable names for the tags that show up in support work.
TAG_NAMES: dict[int, str] = {
    6: "AvgPx", 7: "BeginSeqNo", 8: "BeginString", 9: "BodyLength", 10: "CheckSum",
    11: "ClOrdID", 14: "CumQty", 16: "EndSeqNo", 17: "ExecID", 22: "SecurityIDSource",
    31: "LastPx", 32: "LastQty", 34: "MsgSeqNum", 35: "MsgType", 36: "NewSeqNo",
    37: "OrderID", 38: "OrderQty", 39: "OrdStatus", 40: "OrdType", 41: "OrigClOrdID",
    43: "PossDupFlag", 44: "Price", 45: "RefSeqNum", 48: "SecurityID", 49: "SenderCompID",
    52: "SendingTime", 54: "Side", 55: "Symbol", 56: "TargetCompID", 58: "Text",
    59: "TimeInForce", 98: "EncryptMethod", 100: "ExDestination", 102: "CxlRejReason",
    103: "OrdRejReason", 108: "HeartBtInt", 112: "TestReqID", 123: "GapFillFlag",
    150: "ExecType", 151: "LeavesQty", 373: "SessionRejectReason", 434: "CxlRejResponseTo",
}

MSG_TYPES = {
    "0": "Heartbeat", "1": "TestRequest", "2": "ResendRequest", "3": "Reject",
    "4": "SequenceReset", "5": "Logout", "8": "ExecutionReport", "9": "OrderCancelReject",
    "A": "Logon", "D": "NewOrderSingle", "F": "OrderCancelRequest", "H": "OrderStatusRequest",
}

ORD_STATUS = {
    "0": "New", "1": "PartiallyFilled", "2": "Filled", "4": "Canceled",
    "6": "PendingCancel", "8": "Rejected", "A": "PendingNew", "C": "Expired",
}


def build_fix(msg_type: str, sender: str, target: str, seq: int, sending_time: str,
              body: list[tuple[int, Any]]) -> str:
    """Build a FIX 4.2 message with a correct BodyLength (9) and CheckSum (10).

    Returned with ``|`` in place of SOH so it is readable in logs and tests.
    """
    header = [(35, msg_type), (49, sender), (56, target), (34, seq), (52, sending_time)]
    soh = "\x01"
    body_str = "".join(f"{t}={v}{soh}" for t, v in header + body)
    head = f"8=FIX.4.2{soh}9={calculate_body_length(body_str)}{soh}"
    checksum = calculate_checksum(head + body_str)
    return (head + body_str + f"10={checksum}{soh}").replace(soh, SOH_DISPLAY)


def parse_fix(raw: str) -> dict[int, str]:
    """Parse a pipe-delimited FIX message into ``{tag: value}``."""
    out: dict[int, str] = {}
    for part in raw.strip(SOH_DISPLAY).split(SOH_DISPLAY):
        if "=" in part:
            tag, value = part.split("=", 1)
            out[int(tag)] = value
    return out


def explain_fix(raw: str) -> list[str]:
    """Turn a raw FIX message into ``Name(tag)=value`` lines a human can read."""
    lines = []
    for tag, value in parse_fix(raw).items():
        name = TAG_NAMES.get(tag, f"Tag{tag}")
        extra = ""
        if tag == 35:
            extra = f" ({MSG_TYPES.get(value, '?')})"
        elif tag == 39:
            extra = f" ({ORD_STATUS.get(value, '?')})"
        lines.append(f"{name}({tag})={value}{extra}")
    return lines


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class FixEvent:
    """One FIX message as captured by the gateway, with direction."""

    time: datetime
    session: str
    direction: str  # "in" (we received) or "out" (we sent)
    raw: str

    def to_dict(self) -> dict[str, Any]:
        fields = parse_fix(self.raw)
        return {
            "time": self.time.strftime("%H:%M:%S.%f")[:-3],
            "session": self.session,
            "direction": self.direction,
            "msg_type": MSG_TYPES.get(fields.get(35, ""), fields.get(35, "")),
            "raw": self.raw,
            "decoded": explain_fix(self.raw),
        }


@dataclass
class Order:
    order_id: str          # our id (tag 37 on reports back to the client)
    cl_ord_id: str         # the client's id (tag 11)
    client: str
    symbol: str
    side: str              # "BUY" / "SELL"
    qty: int
    price: Optional[float]
    tif: str               # DAY / IOC
    status: str            # see ORD_STATUS values
    venue: Optional[str]   # where we routed it, None if never routed
    client_session: str
    venue_session: Optional[str]
    filled_qty: int = 0
    events: list[FixEvent] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # OMS/router log lines

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id, "cl_ord_id": self.cl_ord_id, "client": self.client,
            "symbol": self.symbol, "side": self.side, "qty": self.qty, "price": self.price,
            "tif": self.tif, "status": self.status, "filled_qty": self.filled_qty,
            "venue": self.venue, "client_session": self.client_session,
            "venue_session": self.venue_session, "router_log": list(self.notes),
            "fix_messages": [e.to_dict() for e in self.events],
        }


@dataclass
class Session:
    name: str
    kind: str              # "client" / "venue" / "drop_copy"
    counterparty: str
    state: str             # "logged_on" / "logged_out" / "disconnected"
    heartbeat_interval_s: int
    last_inbound: datetime
    next_outbound_seq: int     # the MsgSeqNum we will send next
    expected_inbound_seq: int  # the MsgSeqNum we expect to receive next
    last_logout_text: str = ""
    log: list[FixEvent] = field(default_factory=list)

    def to_dict(self, now: datetime) -> dict[str, Any]:
        age = (now - self.last_inbound).total_seconds()
        return {
            "name": self.name, "kind": self.kind, "counterparty": self.counterparty,
            "state": self.state, "heartbeat_interval_s": self.heartbeat_interval_s,
            "seconds_since_last_inbound": round(age, 1),
            "heartbeat_overdue": age > 2 * self.heartbeat_interval_s,
            "next_outbound_seq": self.next_outbound_seq,
            "expected_inbound_seq": self.expected_inbound_seq,
            "last_logout_text": self.last_logout_text,
        }


@dataclass
class Route:
    venue: str
    primary_session: str
    backup_venue: Optional[str]
    state: str                     # "primary" / "routed_away" / "down"
    ack_latency_ms_p50: float
    ack_latency_ms_p99: float
    baseline_p99_ms: float
    log: list[str] = field(default_factory=list)


@dataclass
class Feed:
    name: str
    symbols: list[str]
    last_update: datetime
    state: str                     # "ok" / "stale" / "gapped"
    backup_feed: Optional[str] = None
    detail: str = ""


@dataclass
class Security:
    symbol: str
    name: str
    cusip: str
    isin: str
    listing_venue: str
    price_band: tuple[float, float]  # the venue's limit-price collar for today


@dataclass
class Alert:
    """Shaped like an Alertmanager alert: a name, labels, and a summary."""

    alertname: str
    severity: str
    labels: dict[str, str]
    summary: str
    since: datetime

    def to_dict(self) -> dict[str, Any]:
        return {"alertname": self.alertname, "severity": self.severity,
                "labels": self.labels, "summary": self.summary,
                "since": self.since.strftime("%H:%M:%S")}


# ---------------------------------------------------------------------------
# Approval: the server, not the model, decides what runs
# ---------------------------------------------------------------------------

# Every state-changing action the agent can ask for. Anything else is refused.
ACTIONS: dict[str, str] = {
    "resend_request": "Send a FIX ResendRequest (35=2) on a session to recover missed messages.",
    "reset_sequence": "Set a session's outbound MsgSeqNum to the number the counterparty expects.",
    "reconnect_session": "Log out and log back on a FIX session.",
    "route_away": "Move new orders for a venue to its backup venue.",
    "switch_feed": "Switch a market-data feed to its backup line.",
    "cancel_order": "Send an OrderCancelRequest (35=F) for an order.",
}


@dataclass(frozen=True)
class ApprovalGrant:
    request_id: str
    action: str
    target: str
    params: tuple[tuple[str, Any], ...]
    approver: str
    signature: str


@dataclass
class PendingAction:
    request_id: str
    action: str
    target: str
    params: dict[str, Any]
    reason: str
    status: str = "pending"  # pending / approved / denied / executed


class ApprovalGate:
    """Holds proposed actions until a human approves or denies them.

    The agent can only *propose*. Approving needs a call the agent does not
    have, and the grant it produces is signed with a secret that never leaves
    this object, so a forged or replayed grant is refused by the world.
    """

    def __init__(self) -> None:
        self._secret = secrets.token_bytes(32)
        self.pending: dict[str, PendingAction] = {}
        self._used: set[str] = set()
        self._n = 0

    def _sign(self, request_id: str, action: str, target: str, params: tuple) -> str:
        msg = f"{request_id}|{action}|{target}|{params!r}".encode()
        return hmac.new(self._secret, msg, hashlib.sha256).hexdigest()

    def propose(self, action: str, target: str, params: dict[str, Any], reason: str) -> PendingAction:
        if action not in ACTIONS:
            raise ValueError(f"unknown action {action!r}; allowed: {sorted(ACTIONS)}")
        self._n += 1
        req = PendingAction(f"APR-{self._n:03d}", action, target, dict(params), reason)
        self.pending[req.request_id] = req
        return req

    def approve(self, request_id: str, approver: str) -> ApprovalGrant:
        """Called by a human operator (CLI prompt, console button), never by the agent."""
        req = self.pending.get(request_id)
        if req is None or req.status != "pending":
            raise PermissionError(f"no pending request {request_id}")
        req.status = "approved"
        params = tuple(sorted(req.params.items()))
        sig = self._sign(req.request_id, req.action, req.target, params)
        return ApprovalGrant(req.request_id, req.action, req.target, params, approver, sig)

    def deny(self, request_id: str) -> None:
        if request_id in self.pending:
            self.pending[request_id].status = "denied"

    def verify_and_consume(self, grant: ApprovalGrant) -> None:
        expected = self._sign(grant.request_id, grant.action, grant.target, grant.params)
        if not hmac.compare_digest(expected, grant.signature):
            raise PermissionError("approval grant signature is invalid")
        if grant.request_id in self._used:
            raise PermissionError("approval grant was already used")
        self._used.add(grant.request_id)
        self.pending[grant.request_id].status = "executed"


# ---------------------------------------------------------------------------
# The world
# ---------------------------------------------------------------------------


@dataclass
class TradingWorld:
    now: datetime
    orders: dict[str, Order] = field(default_factory=dict)
    sessions: dict[str, Session] = field(default_factory=dict)
    routes: dict[str, Route] = field(default_factory=dict)
    feeds: dict[str, Feed] = field(default_factory=dict)
    securities: dict[str, Security] = field(default_factory=dict)
    alerts: list[Alert] = field(default_factory=list)
    gate: ApprovalGate = field(default_factory=ApprovalGate)
    action_log: list[str] = field(default_factory=list)

    # ---- order viewer ---------------------------------------------------

    def find_order(self, any_id: str) -> Optional[Order]:
        """Look up by our OrderID (37) or the client's ClOrdID (11)."""
        key = any_id.strip()
        if key in self.orders:
            return self.orders[key]
        for order in self.orders.values():
            if order.cl_ord_id == key:
                return order
        return None

    def search_orders(self, client: Optional[str] = None, symbol: Optional[str] = None) -> list[Order]:
        out = []
        for o in self.orders.values():
            if client and client.lower() not in o.client.lower():
                continue
            if symbol and symbol.upper() != o.symbol.upper():
                continue
            out.append(o)
        return out

    # ---- reference data -------------------------------------------------

    def lookup_security(self, value: str) -> Optional[Security]:
        v = value.strip().upper()
        for s in self.securities.values():
            if v in (s.symbol.upper(), s.cusip.upper(), s.isin.upper()):
                return s
        return None

    # ---- the only way to change anything -------------------------------

    def execute(self, grant: ApprovalGrant) -> str:
        """Run an approved action. Refuses anything without a valid grant."""
        if not isinstance(grant, ApprovalGrant):
            raise PermissionError("an approval grant is required")
        self.gate.verify_and_consume(grant)
        params = dict(grant.params)
        handler = getattr(self, f"_do_{grant.action}")
        result = handler(grant.target, params)
        self.action_log.append(f"{grant.request_id} {grant.action} {grant.target} "
                               f"by {grant.approver}: {result}")
        return result

    def _session(self, name: str) -> Session:
        if name not in self.sessions:
            raise ValueError(f"unknown session {name}")
        return self.sessions[name]

    def _do_resend_request(self, target: str, params: dict) -> str:
        s = self._session(target)
        begin = int(params.get("begin_seq", s.expected_inbound_seq))
        s.log.append(FixEvent(self.now, s.name, "out", build_fix(
            "2", "MERIDIAN", s.counterparty, s.next_outbound_seq, _ts(self.now),
            [(7, begin), (16, 0)])))
        s.next_outbound_seq += 1
        return f"ResendRequest sent on {target} from {begin} to infinity"

    def _do_reset_sequence(self, target: str, params: dict) -> str:
        s = self._session(target)
        new_seq = int(params["new_seq"])
        s.next_outbound_seq = new_seq
        return f"{target} next outbound MsgSeqNum set to {new_seq}"

    def _do_reconnect_session(self, target: str, params: dict) -> str:
        s = self._session(target)
        s.state = "logged_on"
        s.last_inbound = self.now
        return f"{target} logged on"

    def _do_route_away(self, target: str, params: dict) -> str:
        r = self.routes[target]
        r.state = "routed_away"
        return f"new orders for {target} now go to {r.backup_venue}"

    def _do_switch_feed(self, target: str, params: dict) -> str:
        f = self.feeds[target]
        f.state = "ok"
        f.last_update = self.now
        return f"{target} switched to {f.backup_feed}"

    def _do_cancel_order(self, target: str, params: dict) -> str:
        o = self.find_order(target)
        if o is None:
            raise ValueError(f"unknown order {target}")
        o.status = "6"
        return f"cancel sent for {o.order_id}"


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y%m%d-%H:%M:%S.") + f"{dt.microsecond // 1000:03d}"


def t(hms: str, base: datetime = datetime(2026, 12, 7, tzinfo=timezone.utc)) -> datetime:
    """Helper for scenario files: ``t("14:30:05.120")`` on the scenario day (UTC)."""
    hh, mm, rest = hms.split(":")
    ss, _, ms = rest.partition(".")
    return base + timedelta(hours=int(hh), minutes=int(mm), seconds=int(ss),
                            milliseconds=int(ms or 0))
