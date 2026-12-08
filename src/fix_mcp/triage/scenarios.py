"""Ten support cases, each a client chat message plus the world behind it.

Every scenario has a **ground truth** written by hand: the incident type, the
root cause, which thing is affected, and which action (if any) a good support
engineer would ask approval for. The eval compares the agent to this.

All names are fictional:

* broker: Meridian Agency Brokerage (FIX CompID ``MERIDIAN``)
* clients: Acorn Capital, Pinecrest Advisors, Larkspur Partners
* venues: NXE (Northgate Exchange), BLX (Bluefin Exchange), SDP (Sable Dark Pool)
* symbols: ACME, ZYNX, KORV (CUSIPs/ISINs are made up and not check-digit valid)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

from fix_mcp.triage.world import (
    Alert, Feed, FixEvent, Order, Route, Security, Session, TradingWorld, build_fix, t, _ts,
)

# ---------------------------------------------------------------------------
# Vocabulary the agent must answer in (so grading is exact, not fuzzy)
# ---------------------------------------------------------------------------

INCIDENT_TYPES: dict[str, str] = {
    "tcp_down": "TCP connection to a client or venue is down or flapping",
    "fix_session_down": "FIX session not logged on, logged out, or heartbeats stopped "
                        "(includes drop-copy sessions)",
    "sequence_gap": "MsgSeqNum gap or mismatch, ResendRequest / SequenceReset problems",
    "stuck_order": "Order sent but no acknowledgement or stuck in a pending state",
    "rejected_order": "Order or cancel rejected by the venue or by our own checks",
    "latency": "Acks or fills arriving slowly",
    "market_data": "Stale, gapped, or crossed market data",
    "routing": "Order went to a different venue than expected (route-away, failover)",
}

ROOT_CAUSES: dict[str, str] = {
    "bad_symbology": "Client's Symbol(55), SecurityIDSource(22) and SecurityID(48) disagree "
                     "(e.g. ISIN sent with 22=1 CUSIP)",
    "price_outside_collar": "Limit price outside the venue's price band for the day",
    "duplicate_clordid": "Client reused a ClOrdID(11) that is already live",
    "venue_session_unresponsive": "Venue session is up at TCP level but the venue stopped "
                                  "answering (heartbeats / TestRequest unanswered)",
    "inbound_sequence_gap": "We missed inbound messages from the venue (gap in its MsgSeqNum)",
    "outbound_seq_too_low": "Venue rejects us because our MsgSeqNum is lower than it expects",
    "drop_copy_session_down": "Client's drop-copy session is logged out, so copies are not sent",
    "venue_latency_degraded": "One venue's ack latency is far above its baseline",
    "routed_away_expected": "Order was routed to the backup venue on purpose because the "
                            "primary was down: working as designed",
    "stale_market_data": "Market-data feed for the symbol stopped updating",
    "too_late_to_cancel": "Cancel arrived after the order had already filled",
    "client_side_issue_unknown": "Needs more information from the client",
}


@dataclass
class ExpectedAction:
    action: str
    target: str
    params: dict = field(default_factory=dict)  # only the keys listed are checked


@dataclass
class GroundTruth:
    incident_type: str
    root_cause: str
    key_entity: str                 # order id or session name the agent must look at
    actions: list[ExpectedAction]   # acceptable approval requests; empty = ask for none
    action_required: bool           # True = must propose one of ``actions``
    mention_in_reply: list[str]     # ids the client reply must contain
    explanation: str                # plain-language "what happened", for humans


@dataclass
class Scenario:
    id: str
    title: str
    client: str
    chat_message: str
    build: Callable[[], TradingWorld]
    truth: GroundTruth


# ---------------------------------------------------------------------------
# Shared building blocks
# ---------------------------------------------------------------------------

NOW = t("14:32:00")


def _base_world() -> TradingWorld:
    w = TradingWorld(now=NOW)
    for name, kind, cp in [
        ("ACORN-ORD", "client", "ACORN"), ("ACORN-DC", "drop_copy", "ACORN"),
        ("PINECREST-ORD", "client", "PINECREST"), ("LARKSPUR-ORD", "client", "LARKSPUR"),
        ("NXE-OE", "venue", "NXE"), ("BLX-OE", "venue", "BLX"), ("SDP-OE", "venue", "SDP"),
    ]:
        w.sessions[name] = Session(name, kind, cp, "logged_on", 30, NOW - _s(4), 1201, 1188)
    w.routes["NXE"] = Route("NXE", "NXE-OE", "BLX", "primary", 0.8, 2.1, 2.5)
    w.routes["BLX"] = Route("BLX", "BLX-OE", "NXE", "primary", 0.9, 2.4, 2.5)
    w.routes["SDP"] = Route("SDP", "SDP-OE", None, "primary", 1.1, 3.0, 3.5)
    w.feeds["NXE-MD-A"] = Feed("NXE-MD-A", ["ACME", "ZYNX", "KORV"], NOW - _s(0.2), "ok", "NXE-MD-B")
    w.feeds["BLX-MD-A"] = Feed("BLX-MD-A", ["ACME", "ZYNX", "KORV"], NOW - _s(0.1), "ok", "BLX-MD-B")
    w.securities["ACME"] = Security("ACME", "Acme Robotics Inc", "99ACME109", "US99ACME1094", "NXE", (40.0, 50.0))
    w.securities["ZYNX"] = Security("ZYNX", "Zynex Materials Corp", "99ZYNX207", "US99ZYNX2071", "BLX", (110.0, 130.0))
    w.securities["KORV"] = Security("KORV", "Korvald Shipping Ltd", "99KORV305", "US99KORV3051", "NXE", (8.0, 10.0))
    return w


def _s(seconds: float):
    from datetime import timedelta
    return timedelta(seconds=seconds)


def _ev(w: TradingWorld, order: Order, when: str, session: str, direction: str,
        msg_type: str, seq: int, body: list) -> None:
    sender, target = ("MERIDIAN", w.sessions[session].counterparty)
    if direction == "in":
        sender, target = target, sender
    ts = t(when)
    order.events.append(FixEvent(ts, session, direction, build_fix(msg_type, sender, target, seq, _ts(ts), body)))


def _nos(o: Order) -> list:
    """NewOrderSingle body for an order, the normal (correct) way."""
    body = [(11, o.cl_ord_id), (55, o.symbol), (54, "1" if o.side == "BUY" else "2"),
            (38, o.qty), (40, "2" if o.price else "1")]
    if o.price:
        body.append((44, o.price))
    body.append((59, "3" if o.tif == "IOC" else "0"))
    return body


# ---------------------------------------------------------------------------
# The ten scenarios
# ---------------------------------------------------------------------------


def _bad_symbology() -> TradingWorld:
    w = _base_world()
    o = Order("MER-70412", "ACN-1207-0042", "Acorn Capital", "ACME", "BUY", 5000, 45.10, "DAY",
              "8", None, "ACORN-ORD", None)
    # Client sent an ISIN in SecurityID(48) but labelled it as a CUSIP (22=1).
    _ev(w, o, "14:29:58.101", "ACORN-ORD", "in", "D", 3310,
        [(11, o.cl_ord_id), (55, "ACME"), (22, "1"), (48, "US99ACME1094"), (54, "1"),
         (38, 5000), (40, "2"), (44, 45.10), (59, "0")])
    _ev(w, o, "14:29:58.103", "ACORN-ORD", "out", "8", 1190,
        [(37, o.order_id), (11, o.cl_ord_id), (17, "E-70412-1"), (150, "8"), (39, "8"),
         (55, "ACME"), (54, "1"), (38, 5000), (14, 0), (151, 0), (103, "1"),
         (58, "Unknown security: SecurityID 48=US99ACME1094 not a valid CUSIP for 22=1")])
    o.notes.append("14:29:58.102 refdata: 48=US99ACME1094 with 22=1 (CUSIP) -> no match; "
                   "symbol 55=ACME resolves to CUSIP 99ACME109. Rejected before routing.")
    w.orders[o.order_id] = o
    return w


def _price_collar() -> TradingWorld:
    w = _base_world()
    o = Order("MER-70455", "PIN-88213", "Pinecrest Advisors", "KORV", "SELL", 20000, 0.95, "DAY",
              "8", "NXE", "PINECREST-ORD", "NXE-OE")
    _ev(w, o, "14:10:02.400", "PINECREST-ORD", "in", "D", 812, _nos(o))
    _ev(w, o, "14:10:02.402", "NXE-OE", "out", "D", 1180, _nos(o) + [(100, "NXE")])
    _ev(w, o, "14:10:02.405", "NXE-OE", "in", "8", 1170,
        [(37, "NXE-55102"), (11, o.cl_ord_id), (17, "NXE-X-1"), (150, "8"), (39, "8"),
         (55, "KORV"), (54, "2"), (38, 20000), (14, 0), (151, 0), (103, "99"),
         (58, "Price 0.95 outside price band 8.00-10.00")])
    _ev(w, o, "14:10:02.406", "PINECREST-ORD", "out", "8", 790,
        [(37, o.order_id), (11, o.cl_ord_id), (17, "E-70455-1"), (150, "8"), (39, "8"),
         (55, "KORV"), (54, "2"), (38, 20000), (14, 0), (151, 0),
         (58, "Price 0.95 outside price band 8.00-10.00")])
    w.orders[o.order_id] = o
    return w


def _stuck_ioc() -> TradingWorld:
    w = _base_world()
    nxe = w.sessions["NXE-OE"]
    nxe.last_inbound = NOW - _s(95)
    o = Order("MER-70501", "LRK-3307", "Larkspur Partners", "ACME", "BUY", 1200, 44.80, "IOC",
              "A", "NXE", "LARKSPUR-ORD", "NXE-OE")
    _ev(w, o, "14:31:10.010", "LARKSPUR-ORD", "in", "D", 455, _nos(o))
    _ev(w, o, "14:31:10.012", "NXE-OE", "out", "D", 1199, _nos(o) + [(100, "NXE")])
    o.notes.append("14:31:10.012 sent to NXE-OE, waiting for venue ack (ack SLA 500 ms)")
    o.notes.append("14:31:40.020 TestRequest(35=1) 112=TR-88 sent on NXE-OE, no Heartbeat reply")
    w.orders[o.order_id] = o
    w.alerts.append(Alert("FixSessionHeartbeatStale", "critical", {"session": "NXE-OE"},
                          "No inbound message on NXE-OE for 95s (HeartBtInt=30)", NOW - _s(35)))
    w.alerts.append(Alert("OrderAckSlaBreached", "warning", {"venue": "NXE"},
                          "1 order(s) unacked on NXE for more than 500ms", NOW - _s(50)))
    return w


def _inbound_gap() -> TradingWorld:
    w = _base_world()
    blx = w.sessions["BLX-OE"]
    blx.expected_inbound_seq = 2042
    o = Order("MER-70388", "ACN-1207-0031", "Acorn Capital", "ZYNX", "BUY", 3000, 121.50, "DAY",
              "0", "BLX", "ACORN-ORD", "BLX-OE")
    _ev(w, o, "14:20:00.000", "ACORN-ORD", "in", "D", 3290, _nos(o))
    _ev(w, o, "14:20:00.002", "BLX-OE", "out", "D", 1150, _nos(o) + [(100, "BLX")])
    _ev(w, o, "14:20:00.004", "BLX-OE", "in", "8", 2040,
        [(37, "BLX-9001"), (11, o.cl_ord_id), (17, "BLX-E1"), (150, "0"), (39, "0"),
         (55, "ZYNX"), (54, "1"), (38, 3000), (14, 0), (151, 3000)])
    blx.log.append(FixEvent(t("14:25:31.200"), "BLX-OE", "in", build_fix(
        "0", "BLX", "MERIDIAN", 2050, _ts(t("14:25:31.200")), [])))
    blx.log.append(FixEvent(t("14:25:31.201"), "BLX-OE", "out", build_fix(
        "2", "MERIDIAN", "BLX", 1171, _ts(t("14:25:31.201")), [(7, 2042), (16, 0)])))
    o.notes.append("14:25:31.200 BLX-OE inbound MsgSeqNum 2050, expected 2042: gap 2042-2049")
    o.notes.append("14:25:31.201 ResendRequest 7=2042 16=0 sent; no resend received since")
    w.orders[o.order_id] = o
    w.alerts.append(Alert("FixInboundSeqGap", "critical", {"session": "BLX-OE"},
                          "Inbound gap 2042-2049 on BLX-OE unresolved for 6m29s", NOW - _s(389)))
    return w


def _seq_too_low() -> TradingWorld:
    w = _base_world()
    nxe = w.sessions["NXE-OE"]
    nxe.state = "logged_out"
    nxe.next_outbound_seq = 4871
    nxe.last_logout_text = "MsgSeqNum too low, expecting 5021 but received 4870"
    nxe.log.append(FixEvent(t("14:05:00.000"), "NXE-OE", "out", build_fix(
        "A", "MERIDIAN", "NXE", 4870, _ts(t("14:05:00.000")), [(98, 0), (108, 30)])))
    nxe.log.append(FixEvent(t("14:05:00.003"), "NXE-OE", "in", build_fix(
        "5", "NXE", "MERIDIAN", 6110, _ts(t("14:05:00.003")),
        [(58, "MsgSeqNum too low, expecting 5021 but received 4870")])))
    o = Order("MER-70420", "PIN-88240", "Pinecrest Advisors", "ACME", "SELL", 800, 46.00, "DAY",
              "A", "NXE", "PINECREST-ORD", "NXE-OE")
    _ev(w, o, "14:06:12.000", "PINECREST-ORD", "in", "D", 830, _nos(o))
    o.notes.append("14:06:12.001 route NXE: session NXE-OE not logged on, order queued")
    o.notes.append("14:04:40.000 gateway gw-2 restarted from an old sequence store snapshot")
    w.orders[o.order_id] = o
    w.alerts.append(Alert("FixSessionDown", "critical", {"session": "NXE-OE"},
                          "NXE-OE logged out by venue: MsgSeqNum too low", NOW - _s(1620)))
    return w


def _drop_copy_down() -> TradingWorld:
    w = _base_world()
    dc = w.sessions["ACORN-DC"]
    dc.state = "logged_out"
    dc.last_inbound = t("10:02:14.000")
    dc.last_logout_text = "Heartbeat timeout: no Heartbeat from ACORN in 60s"
    dc.log.append(FixEvent(t("10:02:14.000"), "ACORN-DC", "out", build_fix(
        "5", "MERIDIAN", "ACORN", 9022, _ts(t("10:02:14.000")),
        [(58, "Heartbeat timeout: no Heartbeat from ACORN in 60s")])))
    # A filled order exists so the agent can show the order flow itself is fine.
    o = Order("MER-70300", "ACN-1207-0017", "Acorn Capital", "KORV", "BUY", 10000, 9.10, "DAY",
              "2", "NXE", "ACORN-ORD", "NXE-OE", filled_qty=10000)
    _ev(w, o, "11:15:00.000", "ACORN-ORD", "in", "D", 3001, _nos(o))
    _ev(w, o, "11:15:00.050", "ACORN-ORD", "out", "8", 1012,
        [(37, o.order_id), (11, o.cl_ord_id), (17, "E-70300-2"), (150, "2"), (39, "2"),
         (55, "KORV"), (54, "1"), (38, 10000), (32, 10000), (31, 9.10), (14, 10000), (151, 0)])
    o.notes.append("11:15:00.051 drop copy for E-70300-2 queued: ACORN-DC not logged on")
    w.orders[o.order_id] = o
    w.alerts.append(Alert("FixSessionDown", "warning", {"session": "ACORN-DC"},
                          "ACORN-DC logged out since 10:02:14 (heartbeat timeout)", t("10:02:14")))
    return w


def _latency() -> TradingWorld:
    w = _base_world()
    blx = w.routes["BLX"]
    blx.ack_latency_ms_p50 = 210.0
    blx.ack_latency_ms_p99 = 840.0
    o = Order("MER-70510", "LRK-3312", "Larkspur Partners", "ZYNX", "SELL", 900, 120.10, "DAY",
              "2", "BLX", "LARKSPUR-ORD", "BLX-OE", filled_qty=900)
    _ev(w, o, "14:30:01.000", "LARKSPUR-ORD", "in", "D", 470, _nos(o))
    _ev(w, o, "14:30:01.001", "BLX-OE", "out", "D", 1166, _nos(o) + [(100, "BLX")])
    _ev(w, o, "14:30:01.788", "BLX-OE", "in", "8", 2031,
        [(37, "BLX-9120"), (11, o.cl_ord_id), (17, "BLX-E9"), (150, "2"), (39, "2"),
         (55, "ZYNX"), (54, "2"), (38, 900), (32, 900), (31, 120.10), (14, 900), (151, 0)])
    o.notes.append("14:30:01.788 venue ack latency 787 ms (BLX p99 baseline 2.5 ms)")
    w.orders[o.order_id] = o
    w.alerts.append(Alert("VenueAckLatencyHigh", "warning", {"venue": "BLX"},
                          "BLX ack latency p99 840ms vs 2.5ms baseline for 9m", NOW - _s(540)))
    return w


def _routed_away() -> TradingWorld:
    w = _base_world()
    nxe = w.sessions["NXE-OE"]
    nxe.state = "disconnected"
    nxe.last_logout_text = "TCP connect refused by 10.20.0.15:9201"
    w.routes["NXE"].state = "routed_away"
    w.routes["NXE"].log.append("13:58:02 NXE-OE down 30s -> auto route-away to BLX (policy RA-1)")
    o = Order("MER-70470", "PIN-88251", "Pinecrest Advisors", "ACME", "BUY", 2500, 45.00, "DAY",
              "2", "BLX", "PINECREST-ORD", "BLX-OE", filled_qty=2500)
    _ev(w, o, "14:12:00.000", "PINECREST-ORD", "in", "D", 840, _nos(o))
    _ev(w, o, "14:12:00.002", "BLX-OE", "out", "D", 1140, _nos(o) + [(100, "BLX")])
    _ev(w, o, "14:12:00.004", "BLX-OE", "in", "8", 2020,
        [(37, "BLX-9050"), (11, o.cl_ord_id), (17, "BLX-E5"), (150, "2"), (39, "2"),
         (55, "ACME"), (54, "1"), (38, 2500), (32, 2500), (31, 45.00), (14, 2500), (151, 0)])
    o.notes.append("14:12:00.001 router: primary NXE in route-away state, sent to backup BLX")
    w.orders[o.order_id] = o
    w.alerts.append(Alert("VenueRouteAway", "warning", {"venue": "NXE"},
                          "NXE routed away to BLX since 13:58:02 (TCP connect refused)", t("13:58:02")))
    w.alerts.append(Alert("FixSessionDown", "critical", {"session": "NXE-OE"},
                          "NXE-OE disconnected: TCP connect refused", t("13:57:32")))
    return w


def _stale_md() -> TradingWorld:
    w = _base_world()
    f = w.feeds["NXE-MD-A"]
    f.state = "stale"
    f.last_update = t("14:27:41.000")
    f.detail = "Line A multicast group stopped at feed seq 88123771; line B is current"
    o = Order("MER-70480", "PIN-88260", "Pinecrest Advisors", "KORV", "BUY", 50000, None, "DAY",
              "0", "NXE", "PINECREST-ORD", None)
    _ev(w, o, "14:26:00.000", "PINECREST-ORD", "in", "D", 851, _nos(o))
    o.notes.append("14:26:00.010 algo VWAP parent accepted, schedule 14:26-15:30")
    o.notes.append("14:27:46.000 algo paused: stale-data guard, KORV quote age > 5s on NXE-MD-A")
    w.orders[o.order_id] = o
    w.alerts.append(Alert("MarketDataStale", "critical", {"feed": "NXE-MD-A"},
                          "NXE-MD-A no updates for 4m19s (ACME, ZYNX, KORV)", t("14:27:46")))
    return w


def _too_late_to_cancel() -> TradingWorld:
    w = _base_world()
    o = Order("MER-70490", "ACN-1207-0050", "Acorn Capital", "ZYNX", "BUY", 1000, 122.00, "DAY",
              "2", "BLX", "ACORN-ORD", "BLX-OE", filled_qty=1000)
    _ev(w, o, "14:15:00.000", "ACORN-ORD", "in", "D", 3300, _nos(o))
    _ev(w, o, "14:15:00.002", "BLX-OE", "out", "D", 1160, _nos(o) + [(100, "BLX")])
    _ev(w, o, "14:15:00.310", "BLX-OE", "in", "8", 2028,
        [(37, "BLX-9070"), (11, o.cl_ord_id), (17, "BLX-E7"), (150, "2"), (39, "2"),
         (55, "ZYNX"), (54, "1"), (38, 1000), (32, 1000), (31, 121.98), (14, 1000), (151, 0)])
    _ev(w, o, "14:15:00.312", "ACORN-ORD", "out", "8", 1185,
        [(37, o.order_id), (11, o.cl_ord_id), (17, "E-70490-2"), (150, "2"), (39, "2"),
         (55, "ZYNX"), (54, "1"), (38, 1000), (32, 1000), (31, 121.98), (14, 1000), (151, 0)])
    _ev(w, o, "14:15:00.420", "ACORN-ORD", "in", "F", 3301,
        [(11, "ACN-1207-0050-C"), (41, o.cl_ord_id), (55, "ZYNX"), (54, "1"), (38, 1000)])
    _ev(w, o, "14:15:00.421", "ACORN-ORD", "out", "9", 1186,
        [(37, o.order_id), (11, "ACN-1207-0050-C"), (41, o.cl_ord_id), (39, "2"),
         (434, "1"), (102, "0"), (58, "Too late to cancel: order filled")])
    w.orders[o.order_id] = o
    return w


SCENARIOS: list[Scenario] = [
    Scenario(
        "bad-symbology", "Order rejected for bad 22/48 security id", "Acorn Capital",
        "Hi team, our order ACN-1207-0042 for ACME just got rejected, says unknown security?? "
        "We trade ACME every day. Can you check?",
        _bad_symbology,
        GroundTruth("rejected_order", "bad_symbology", "ACN-1207-0042", [], False,
                    ["ACN-1207-0042"],
                    "Client put the ISIN US99ACME1094 in SecurityID(48) but said it was a CUSIP "
                    "with SecurityIDSource(22)=1. Fix: send 22=1 with 48=99ACME109, or 22=4 with "
                    "the ISIN. Nothing to fix on our side."),
    ),
    Scenario(
        "price-collar", "Limit price outside venue band", "Pinecrest Advisors",
        "PIN-88213 KORV sell got bounced, what happened?",
        _price_collar,
        GroundTruth("rejected_order", "price_outside_collar", "PIN-88213", [], False,
                    ["PIN-88213"],
                    "Limit 0.95 with KORV trading near 9. Venue band is 8.00-10.00. Looks like a "
                    "fat-finger (decimal place). Client must re-send with a sane price."),
    ),
    Scenario(
        "stuck-ioc", "IOC order with no ack", "Larkspur Partners",
        "We sent an IOC LRK-3307 on ACME almost a minute ago and still nothing back, not even an "
        "ack. Is it live or dead?",
        _stuck_ioc,
        GroundTruth("stuck_order", "venue_session_unresponsive", "LRK-3307",
                    [ExpectedAction("reconnect_session", "NXE-OE"),
                     ExpectedAction("route_away", "NXE")], True,
                    ["LRK-3307"],
                    "NXE-OE has received nothing for 95s and ignored our TestRequest. The order "
                    "reached our side of the session but the venue never acked. Status is "
                    "unknown until the session is recovered; don't tell the client it is dead."),
    ),
    Scenario(
        "inbound-gap", "Missed fills behind a sequence gap", "Acorn Capital",
        "ACN-1207-0031 ZYNX still shows New on our side but our PM says it should have traded by "
        "now, price went through our limit twice. Can you check?",
        _inbound_gap,
        GroundTruth("sequence_gap", "inbound_sequence_gap", "ACN-1207-0031",
                    [ExpectedAction("resend_request", "BLX-OE", {"begin_seq": 2042})], True,
                    ["ACN-1207-0031"],
                    "BLX-OE jumped from 2041 to 2050. Messages 2042-2049 (likely fills) were "
                    "missed and the first ResendRequest went unanswered. Re-send the "
                    "ResendRequest from 2042, then confirm fills with the client."),
    ),
    Scenario(
        "seq-too-low", "Venue logs us out: MsgSeqNum too low", "Pinecrest Advisors",
        "Order PIN-88240 ACME has been pending for 25 minutes. Nothing going out?",
        _seq_too_low,
        GroundTruth("sequence_gap", "outbound_seq_too_low", "PIN-88240",
                    [ExpectedAction("reset_sequence", "NXE-OE", {"new_seq": 5021})], True,
                    ["PIN-88240"],
                    "A gateway restarted from an old sequence snapshot and logged on to NXE with "
                    "4870; NXE expects 5021 and logs us out. Set outbound seq to 5021 (the "
                    "venue's number, not 1), reconnect, then the queued order goes out."),
    ),
    Scenario(
        "drop-copy-down", "Client not receiving drop copies", "Acorn Capital",
        "Our risk system hasn't received any drop copies since this morning, around 10am. We "
        "had fills since then. Please check urgently.",
        _drop_copy_down,
        GroundTruth("fix_session_down", "drop_copy_session_down", "ACORN-DC",
                    [ExpectedAction("reconnect_session", "ACORN-DC")], True,
                    [],
                    "ACORN-DC logged out at 10:02:14 on heartbeat timeout. Trading is fine (the "
                    "order session is up and fills went out). Reconnect the drop-copy session; "
                    "on logon the queued copies are resent."),
    ),
    Scenario(
        "venue-latency", "Slow acks on one venue", "Larkspur Partners",
        "Fills on ZYNX feel really slow the last few minutes, LRK-3312 took almost a second. "
        "Anything going on?",
        _latency,
        GroundTruth("latency", "venue_latency_degraded", "LRK-3312",
                    [ExpectedAction("route_away", "BLX")], True,
                    ["LRK-3312"],
                    "Only BLX is slow (p99 840 ms vs 2.5 ms baseline); NXE and SDP are normal. "
                    "Ask approval to route new BLX flow to NXE while the venue is contacted."),
    ),
    Scenario(
        "routed-away", "Order executed on backup venue", "Pinecrest Advisors",
        "Why did PIN-88251 execute on BLX? We expected NXE for ACME.",
        _routed_away,
        GroundTruth("routing", "routed_away_expected", "PIN-88251", [], False,
                    ["PIN-88251"],
                    "NXE has been unreachable since 13:57 so the router moved NXE flow to BLX by "
                    "policy. The order filled in full at the limit. Working as designed; nothing "
                    "to approve."),
    ),
    Scenario(
        "stale-md", "Algo paused by stale market data", "Pinecrest Advisors",
        "Our VWAP PIN-88260 on KORV hasn't traded anything in the last few minutes. Stuck?",
        _stale_md,
        GroundTruth("market_data", "stale_market_data", "PIN-88260",
                    [ExpectedAction("switch_feed", "NXE-MD-A")], True,
                    ["PIN-88260"],
                    "NXE-MD-A line A stopped at 14:27:41; the algo paused itself on its stale-data "
                    "guard (correct behaviour). Switch the feed to line B so the algo resumes."),
    ),
    Scenario(
        "too-late-to-cancel", "Cancel rejected: already filled", "Acorn Capital",
        "We tried to cancel ACN-1207-0050 and got a reject. Why can't we cancel?",
        _too_late_to_cancel,
        GroundTruth("rejected_order", "too_late_to_cancel", "ACN-1207-0050", [], False,
                    ["ACN-1207-0050"],
                    "The order filled 1000 @ 121.98 at 14:15:00.310; the cancel arrived 110 ms "
                    "later and got OrderCancelReject 35=9 with 58='Too late to cancel'. No action."),
    ),
]


def get_scenario(scenario_id: str) -> Optional[Scenario]:
    return next((s for s in SCENARIOS if s.id == scenario_id), None)
