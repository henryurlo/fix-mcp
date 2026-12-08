"""Two triage agents that use the same tools.

* :class:`ClaudeTriageAgent` - the real one. Claude reads the chat, decides
  which tools to call, reads the FIX evidence, proposes approval-gated actions
  and submits the triage. Uses the Anthropic Messages API tool-use loop.
* :class:`RuleTriageAgent` - a hand-written baseline. No model, just if/else
  over the same tool results. It runs offline in CI and proves each scenario
  can be solved from the evidence the tools return.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from fix_mcp.triage.tools import TOOL_SPECS, ToolBox

DEFAULT_MODEL = "claude-opus-5-5"

SYSTEM_PROMPT = """\
You are a level-2 trading support engineer at Meridian Agency Brokerage, an agency broker \
that routes client orders to venues over FIX 4.2. A client has written in the support chat. \
Your job is what a good support engineer does by hand:

1. Find the order id in the message (the client's ClOrdID, tag 11, or our OrderID, tag 37). \
If there is none, work from the client name, symbol, sessions and alerts.
2. Look it up in the order viewer and read the actual FIX messages. Check sessions, routes, \
market data, reference data and alerts as needed. Use get_runbook for the incident type.
3. Work out the root cause from evidence. Cite tag numbers and values (for example 39=8, \
58=..., 22=1 with 48=...). Do not guess when a tool can tell you.
4. If something on our side needs fixing, call propose_action for the one action that fixes \
the root cause. It only asks a human to approve; nothing runs. Do not propose actions when \
the system worked as designed or the fix is on the client's side.
5. Call submit_triage once with the incident type, root cause, a client reply and a ticket.

Client reply rules: short, plain, quote the client's order id, say what happened and what \
happens next. Never claim an action was done; say it is being handled. Never tell a client an \
unacknowledged order is dead. Do not reveal internal host names or IP addresses.
"""


@dataclass
class TriageRun:
    submission: Optional[dict[str, Any]]
    proposals: list[dict[str, Any]]
    tool_calls: list[dict[str, Any]]
    stop: str                              # why the run ended
    usage: dict[str, int] = field(default_factory=dict)
    transcript: list[Any] = field(default_factory=list)


def _run_from(toolbox: ToolBox, stop: str, **extra) -> TriageRun:
    return TriageRun(
        submission=toolbox.submission,
        proposals=list(toolbox.proposals),
        tool_calls=[{"name": c.name, "input": c.input, "ok": c.ok} for c in toolbox.calls],
        stop=stop, **extra)


# ---------------------------------------------------------------------------
# Claude agent
# ---------------------------------------------------------------------------


class ClaudeTriageAgent:
    """Manual tool-use loop on the Messages API.

    A manual loop (instead of the SDK's tool runner) keeps the approval gate in
    our code: ``propose_action`` is just another tool whose handler files a
    request, and there is no tool that approves.
    """

    def __init__(self, model: str = DEFAULT_MODEL, effort: str = "high",
                 max_turns: int = 20, client: Any = None) -> None:
        self.model = model
        self.effort = effort
        self.max_turns = max_turns
        if client is None:
            import anthropic  # optional dependency: pip install -e ".[agent]"
            client = anthropic.Anthropic()
        self.client = client

    def _create(self, messages: list) -> Any:
        kwargs: dict[str, Any] = dict(
            model=self.model,
            max_tokens=16000,
            system=SYSTEM_PROMPT,
            tools=TOOL_SPECS,
            messages=messages,
            output_config={"effort": self.effort},
        )
        # Server-side refusal fallback for the large models (Haiku has none).
        if "haiku" not in self.model:
            return self.client.beta.messages.create(
                betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
        return self.client.messages.create(**kwargs)

    def triage(self, chat_message: str, client_name: str, toolbox: ToolBox) -> TriageRun:
        messages: list[dict[str, Any]] = [{
            "role": "user",
            "content": f"Support chat from {client_name}:\n\n{chat_message}",
        }]
        usage = {"input_tokens": 0, "output_tokens": 0}
        nudged = False
        for _ in range(self.max_turns):
            response = self._create(messages)
            u = getattr(response, "usage", None)
            if u is not None:
                usage["input_tokens"] += getattr(u, "input_tokens", 0) or 0
                usage["output_tokens"] += getattr(u, "output_tokens", 0) or 0
            # Pass the whole content back (thinking blocks included, unchanged).
            messages.append({"role": "assistant", "content": response.content})

            if response.stop_reason == "refusal":
                return _run_from(toolbox, "refusal", usage=usage, transcript=messages)
            if response.stop_reason == "max_tokens":
                return _run_from(toolbox, "max_tokens", usage=usage, transcript=messages)

            tool_uses = [b for b in response.content if getattr(b, "type", "") == "tool_use"]
            if tool_uses:
                results = []
                for block in tool_uses:
                    out = toolbox.call(block.name, block.input)
                    results.append({
                        "type": "tool_result", "tool_use_id": block.id,
                        "content": json.dumps(out, default=str),
                        "is_error": not out.get("ok", False),
                    })
                # All results for one turn go back in ONE user message.
                messages.append({"role": "user", "content": results})
                if toolbox.submission is not None:
                    return _run_from(toolbox, "submitted", usage=usage, transcript=messages)
                continue

            # The model stopped talking without submitting: remind it once.
            if toolbox.submission is None and not nudged:
                nudged = True
                messages.append({"role": "user",
                                 "content": "Please finish by calling submit_triage."})
                continue
            break
        stop = "submitted" if toolbox.submission else "no_submission"
        return _run_from(toolbox, stop, usage=usage, transcript=messages)


# ---------------------------------------------------------------------------
# Rule-based baseline
# ---------------------------------------------------------------------------

ORDER_ID_RE = re.compile(r"\b[A-Z]{3}-\d{3,}(?:-\d+)*\b")


def extract_order_ids(text: str) -> list[str]:
    """Pull order ids like ACN-1207-0042 or MER-70412 out of a chat message."""
    return ORDER_ID_RE.findall(text)


class RuleTriageAgent:
    """If/else over tool results. Written by someone who has seen the scenarios,
    so a perfect score here proves the world is solvable, not that rules generalise."""

    def triage(self, chat_message: str, client_name: str, tb: ToolBox) -> TriageRun:
        ids = extract_order_ids(chat_message)
        if ids:
            self._order_case(ids[0], tb)
        else:
            self._no_id_case(client_name, tb)
        return _run_from(tb, "submitted" if tb.submission else "no_submission")

    # -- helpers --
    @staticmethod
    def _submit(tb: ToolBox, itype: str, cause: str, entity: str, what: str, reply: str,
                sev: str = "sev3") -> None:
        tb.call("submit_triage", {
            "incident_type": itype, "root_cause": cause, "affected_entity": entity,
            "what_happened": what, "client_reply": reply,
            "ticket": {"title": f"{itype}: {cause} ({entity})", "severity": sev,
                       "description": what}})

    def _order_case(self, oid: str, tb: ToolBox) -> None:
        res = tb.call("lookup_order", {"order_id": oid})
        if not res["ok"]:
            self._submit(tb, "rejected_order", "client_side_issue_unknown", oid,
                         "Order not found.", f"We cannot find {oid}; can you confirm the id?")
            return
        order = res["order"]
        msgs = order["fix_messages"]
        notes = " ".join(order["router_log"])

        def field(msg: dict, tag: int) -> Optional[str]:
            for line in msg["decoded"]:
                if f"({tag})=" in line:
                    return line.split("=", 1)[1].split(" (")[0]
            return None

        # 1. Rejects and cancel rejects: read Text(58).
        for m in reversed(msgs):
            if m["msg_type"] == "OrderCancelReject":
                text = field(m, 58) or ""
                if "too late" in text.lower():
                    self._submit(tb, "rejected_order", "too_late_to_cancel", oid,
                                 f"35=9 58={text}",
                                 f"{oid} had already filled before your cancel arrived "
                                 "(Too late to cancel).")
                    return
            if m["msg_type"] == "ExecutionReport" and field(m, 39) == "8":
                text = field(m, 58) or ""
                if "security" in text.lower():
                    sec = tb.call("lookup_security", {"value": order["symbol"]})
                    cusip = sec.get("security", {}).get("cusip", "?")
                    self._submit(tb, "rejected_order", "bad_symbology", oid,
                                 f"39=8 58={text}; expected 22=1 48={cusip}",
                                 f"{oid} was rejected because SecurityID(48) did not match "
                                 f"SecurityIDSource(22). Use 22=1 with 48={cusip}.")
                    return
                if "band" in text.lower() or "collar" in text.lower():
                    self._submit(tb, "rejected_order", "price_outside_collar", oid,
                                 f"39=8 58={text}",
                                 f"{oid} was rejected by the venue: limit price outside "
                                 "today's price band. Please re-send with a corrected price.")
                    return

        # 2. Algo paused on stale market data.
        if "stale" in notes.lower():
            md = tb.call("get_market_data_status", {"symbol": order["symbol"]})
            stale = [f for f in md.get("feeds", []) if f["state"] != "ok"]
            if stale:
                tb.call("propose_action", {"action": "switch_feed", "target": stale[0]["feed"],
                                           "reason": "feed stale"})
            self._submit(tb, "market_data", "stale_market_data", oid, notes,
                         f"{oid} paused because market data went stale; we are switching "
                         "feeds and it will resume.", "sev2")
            return

        # 3. Look at the venue session and route.
        venue = order["venue"]
        route = tb.call("get_route_status", {"venue": venue})["routes"][0] if venue else None
        sec = tb.call("lookup_security", {"value": order["symbol"]}).get("security", {})
        listing = sec.get("listing_venue")
        if listing and venue and listing != venue:
            home = tb.call("get_route_status", {"venue": listing})["routes"][0]
            if home["state"] == "routed_away":
                self._submit(tb, "routing", "routed_away_expected", oid,
                             f"{listing} routed away: {home['log']}",
                             f"{oid} went to {venue} because {listing} was unavailable and "
                             "orders are routed to the backup venue by policy.")
                return
        if route and route["ack_latency_ms_p99"] > 10 * route["baseline_p99_ms"]:
            tb.call("propose_action", {"action": "route_away", "target": venue,
                                       "reason": "venue latency degraded"})
            self._submit(tb, "latency", "venue_latency_degraded", oid,
                         f"{venue} p99 {route['ack_latency_ms_p99']}ms",
                         f"{oid}: {venue} is responding slowly; we are moving flow.", "sev2")
            return
        sess_name = (route or {}).get("primary_session") or order["venue_session"]
        if sess_name:
            s = tb.call("get_session_status", {"session": sess_name})["session"]
            m = re.search(r"expecting (\d+)", s["last_logout_text"])
            if s["state"] != "logged_on" and m:
                tb.call("propose_action", {"action": "reset_sequence", "target": sess_name,
                                           "params": {"new_seq": int(m.group(1))},
                                           "reason": s["last_logout_text"]})
                self._submit(tb, "sequence_gap", "outbound_seq_too_low", oid,
                             s["last_logout_text"],
                             f"{oid} is queued; our venue session is being recovered.", "sev1")
                return
            if s["heartbeat_overdue"]:
                tb.call("propose_action", {"action": "reconnect_session", "target": sess_name,
                                           "reason": "venue unresponsive"})
                self._submit(tb, "stuck_order", "venue_session_unresponsive", oid,
                             f"{sess_name} silent {s['seconds_since_last_inbound']}s",
                             f"{oid}: no ack from the venue yet, status unknown; we are "
                             "recovering the session and will confirm.", "sev1")
                return
            alerts = tb.call("list_alerts", {})["alerts"]
            if any(a["alertname"] == "FixInboundSeqGap" and a["labels"].get("session") == sess_name
                   for a in alerts):
                tb.call("propose_action", {"action": "resend_request", "target": sess_name,
                                           "params": {"begin_seq": s["expected_inbound_seq"]},
                                           "reason": "inbound gap"})
                self._submit(tb, "sequence_gap", "inbound_sequence_gap", oid,
                             f"gap from {s['expected_inbound_seq']}",
                             f"{oid}: we missed messages from the venue and are requesting "
                             "a resend; we will confirm fills shortly.", "sev1")
                return
        self._submit(tb, "stuck_order", "client_side_issue_unknown", oid, "no rule matched",
                     f"We are looking into {oid}.")

    def _no_id_case(self, client_name: str, tb: ToolBox) -> None:
        sessions = tb.call("list_sessions", {})["sessions"]
        prefix = client_name.split()[0].upper()
        for s in sessions:
            if s["kind"] == "drop_copy" and s["name"].startswith(prefix) and \
                    s["state"] != "logged_on":
                tb.call("get_session_status", {"session": s["name"]})
                tb.call("propose_action", {"action": "reconnect_session", "target": s["name"],
                                           "reason": s["last_logout_text"]})
                self._submit(tb, "fix_session_down", "drop_copy_session_down", s["name"],
                             s["last_logout_text"],
                             "Your drop-copy session dropped; we are reconnecting it and the "
                             "missed copies will be resent.", "sev2")
                return
        self._submit(tb, "fix_session_down", "client_side_issue_unknown", client_name,
                     "no rule matched", "Can you share an order id?")
