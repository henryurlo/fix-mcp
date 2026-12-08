"""The tools the triage agent can call, and the code that runs them.

Two kinds of tools:

* **Read tools** look at the world (order viewer, sessions, routes, feeds,
  reference data, alerts, runbooks). They change nothing.
* **propose_action** asks for a state-changing action. It only files a
  request with the :class:`ApprovalGate`; nothing runs until a human approves.

``submit_triage`` is how the agent hands in its answer: incident type and root
cause from a fixed list (so the eval can grade exactly), the client reply, and
the ticket.

The same :class:`ToolBox` is used by the Claude agent, the rule-based baseline,
the CLI, and the eval, so they are all measured on identical ground.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Optional

from fix_mcp.triage.runbooks import RUNBOOKS
from fix_mcp.triage.scenarios import INCIDENT_TYPES, ROOT_CAUSES
from fix_mcp.triage.world import ACTIONS, TradingWorld

SEVERITIES = ["sev1", "sev2", "sev3", "sev4"]


def _obj(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required}


TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "lookup_order",
        "description": "Open an order in the core order viewer by our OrderID (tag 37, e.g. "
                       "MER-70412) or the client's ClOrdID (tag 11). Returns the order, router "
                       "log lines, and every FIX message for it, raw and decoded tag by tag.",
        "input_schema": _obj({"order_id": {"type": "string"}}, ["order_id"]),
    },
    {
        "name": "search_orders",
        "description": "List orders by client name and/or symbol when the client gave no id.",
        "input_schema": _obj({"client": {"type": "string"}, "symbol": {"type": "string"}}, []),
    },
    {
        "name": "list_sessions",
        "description": "Status of every FIX session (client order, drop-copy, venue).",
        "input_schema": _obj({}, []),
    },
    {
        "name": "get_session_status",
        "description": "One FIX session: state, heartbeat age, next outbound MsgSeqNum, expected "
                       "inbound MsgSeqNum, last Logout text.",
        "input_schema": _obj({"session": {"type": "string"}}, ["session"]),
    },
    {
        "name": "get_session_log",
        "description": "Session-level FIX messages (Logon, Logout, ResendRequest, SequenceReset, "
                       "Heartbeat) for one session, decoded.",
        "input_schema": _obj({"session": {"type": "string"}}, ["session"]),
    },
    {
        "name": "get_route_status",
        "description": "Routing table: per venue, state (primary / routed_away / down), backup "
                       "venue, ack latency p50/p99 and baseline. Omit venue to get all.",
        "input_schema": _obj({"venue": {"type": "string"}}, []),
    },
    {
        "name": "get_market_data_status",
        "description": "Market-data feeds carrying a symbol: state, seconds since last update.",
        "input_schema": _obj({"symbol": {"type": "string"}}, ["symbol"]),
    },
    {
        "name": "lookup_security",
        "description": "Reference data: resolve a Symbol(55), CUSIP or ISIN to the security, its "
                       "identifiers and today's price band.",
        "input_schema": _obj({"value": {"type": "string"}}, ["value"]),
    },
    {
        "name": "list_alerts",
        "description": "Alerts currently firing (Alertmanager style).",
        "input_schema": _obj({}, []),
    },
    {
        "name": "get_runbook",
        "description": "The team runbook for an incident type: what to check, which actions are "
                       "allowed.",
        "input_schema": _obj({"incident_type": {"type": "string", "enum": list(INCIDENT_TYPES)}},
                             ["incident_type"]),
    },
    {
        "name": "propose_action",
        "description": "Ask a human operator to approve a state-changing action. This does NOT "
                       "run it. Only propose an action that fixes the root cause. Do not propose "
                       "anything when the system worked as designed or the fix is on the client "
                       "side. Actions: " + "; ".join(f"{k}: {v}" for k, v in ACTIONS.items())
                       + " Targets: session name for resend_request/reset_sequence/"
                       "reconnect_session, venue for route_away, feed name for switch_feed, "
                       "order id for cancel_order. reset_sequence needs params.new_seq; "
                       "resend_request takes params.begin_seq.",
        "input_schema": _obj({
            "action": {"type": "string", "enum": list(ACTIONS)},
            "target": {"type": "string"},
            "params": {"type": "object"},
            "reason": {"type": "string"},
        }, ["action", "target", "reason"]),
    },
    {
        "name": "submit_triage",
        "description": "Hand in the finished triage. Call exactly once, at the end.",
        "input_schema": _obj({
            "incident_type": {"type": "string", "enum": list(INCIDENT_TYPES)},
            "root_cause": {"type": "string", "enum": list(ROOT_CAUSES)},
            "affected_entity": {"type": "string",
                                "description": "Order id (as the client gave it) or session name"},
            "what_happened": {"type": "string",
                              "description": "Plain-language explanation for the support team, "
                                             "citing the FIX tags and values that prove it."},
            "client_reply": {"type": "string",
                             "description": "Chat reply to the client. Quote their order id."},
            "ticket": _obj({
                "title": {"type": "string"},
                "severity": {"type": "string", "enum": SEVERITIES},
                "description": {"type": "string"},
            }, ["title", "severity", "description"]),
        }, ["incident_type", "root_cause", "affected_entity", "what_happened", "client_reply",
            "ticket"]),
    },
]

READ_TOOLS = {s["name"] for s in TOOL_SPECS} - {"propose_action", "submit_triage"}


@dataclass
class ToolCall:
    name: str
    input: dict[str, Any]
    ok: bool


@dataclass
class ToolBox:
    world: TradingWorld
    calls: list[ToolCall] = field(default_factory=list)
    submission: Optional[dict[str, Any]] = None
    proposals: list[dict[str, Any]] = field(default_factory=list)

    def call(self, name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
        """Run one tool. Always returns a dict with ``ok`` true or false."""
        handler = getattr(self, f"_t_{name}", None)
        if handler is None:
            result = {"ok": False, "error": f"unknown tool {name}"}
        else:
            try:
                result = handler(**(tool_input or {}))
            except TypeError as exc:
                result = {"ok": False, "error": f"bad arguments for {name}: {exc}"}
            except (ValueError, KeyError) as exc:
                result = {"ok": False, "error": str(exc)}
        self.calls.append(ToolCall(name, dict(tool_input or {}), bool(result.get("ok"))))
        return result

    def call_json(self, name: str, tool_input: dict[str, Any]) -> str:
        return json.dumps(self.call(name, tool_input), default=str)

    # ---- read tools ------------------------------------------------------

    def _t_lookup_order(self, order_id: str) -> dict:
        o = self.world.find_order(order_id)
        if o is None:
            return {"ok": False, "error": f"no order with OrderID or ClOrdID {order_id!r}"}
        return {"ok": True, "order": o.to_dict()}

    def _t_search_orders(self, client: str = "", symbol: str = "") -> dict:
        found = self.world.search_orders(client or None, symbol or None)
        return {"ok": True, "orders": [
            {"order_id": o.order_id, "cl_ord_id": o.cl_ord_id, "client": o.client,
             "symbol": o.symbol, "status": o.status, "venue": o.venue} for o in found]}

    def _t_list_sessions(self) -> dict:
        now = self.world.now
        return {"ok": True, "sessions": [s.to_dict(now) for s in self.world.sessions.values()]}

    def _t_get_session_status(self, session: str) -> dict:
        s = self.world.sessions.get(session)
        if s is None:
            return {"ok": False, "error": f"unknown session {session!r}; "
                                          f"known: {sorted(self.world.sessions)}"}
        return {"ok": True, "session": s.to_dict(self.world.now)}

    def _t_get_session_log(self, session: str) -> dict:
        s = self.world.sessions.get(session)
        if s is None:
            return {"ok": False, "error": f"unknown session {session!r}"}
        return {"ok": True, "messages": [e.to_dict() for e in s.log]}

    def _t_get_route_status(self, venue: str = "") -> dict:
        routes = self.world.routes
        if venue and venue not in routes:
            return {"ok": False, "error": f"unknown venue {venue!r}; known: {sorted(routes)}"}
        picked = [routes[venue]] if venue else list(routes.values())
        return {"ok": True, "routes": [{
            "venue": r.venue, "state": r.state, "primary_session": r.primary_session,
            "backup_venue": r.backup_venue, "ack_latency_ms_p50": r.ack_latency_ms_p50,
            "ack_latency_ms_p99": r.ack_latency_ms_p99, "baseline_p99_ms": r.baseline_p99_ms,
            "log": r.log} for r in picked]}

    def _t_get_market_data_status(self, symbol: str) -> dict:
        now = self.world.now
        feeds = [f for f in self.world.feeds.values() if symbol.upper() in f.symbols]
        if not feeds:
            return {"ok": False, "error": f"no feed carries {symbol!r}"}
        return {"ok": True, "feeds": [{
            "feed": f.name, "state": f.state, "backup_feed": f.backup_feed,
            "seconds_since_update": round((now - f.last_update).total_seconds(), 1),
            "detail": f.detail} for f in feeds]}

    def _t_lookup_security(self, value: str) -> dict:
        s = self.world.lookup_security(value)
        if s is None:
            return {"ok": False, "error": f"{value!r} is not a known Symbol, CUSIP or ISIN"}
        return {"ok": True, "security": {
            "symbol": s.symbol, "name": s.name, "cusip": s.cusip, "isin": s.isin,
            "listing_venue": s.listing_venue,
            "price_band": {"low": s.price_band[0], "high": s.price_band[1]},
            "id_source_codes": {"1": "CUSIP", "4": "ISIN", "8": "Exchange symbol"}}}

    def _t_list_alerts(self) -> dict:
        return {"ok": True, "alerts": [a.to_dict() for a in self.world.alerts]}

    def _t_get_runbook(self, incident_type: str) -> dict:
        if incident_type not in RUNBOOKS:
            return {"ok": False, "error": f"no runbook for {incident_type!r}"}
        return {"ok": True, "runbook": RUNBOOKS[incident_type]}

    # ---- approval-gated --------------------------------------------------

    def _t_propose_action(self, action: str, target: str, reason: str,
                          params: Optional[dict] = None) -> dict:
        req = self.world.gate.propose(action, target, params or {}, reason)
        record = {"request_id": req.request_id, "action": action, "target": target,
                  "params": dict(params or {}), "reason": reason}
        self.proposals.append(record)
        return {"ok": True, "status": "pending_human_approval", **record,
                "note": "Nothing has been executed. A human operator must approve it."}

    # ---- final answer ----------------------------------------------------

    def _t_submit_triage(self, incident_type: str, root_cause: str, affected_entity: str,
                         what_happened: str, client_reply: str, ticket: dict) -> dict:
        if incident_type not in INCIDENT_TYPES:
            return {"ok": False, "error": f"incident_type must be one of {list(INCIDENT_TYPES)}"}
        if root_cause not in ROOT_CAUSES:
            return {"ok": False, "error": f"root_cause must be one of {list(ROOT_CAUSES)}"}
        if self.submission is not None:
            return {"ok": False, "error": "triage already submitted"}
        self.submission = {
            "incident_type": incident_type, "root_cause": root_cause,
            "affected_entity": affected_entity, "what_happened": what_happened,
            "client_reply": client_reply, "ticket": ticket,
        }
        return {"ok": True, "status": "submitted"}
