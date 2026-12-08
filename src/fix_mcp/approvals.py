"""Server-enforced human approval for risky MCP tools.

Plain-language summary
----------------------
Every tool the server offers is put in one of four classes (``TOOL_RISK``):

* ``read``      looks at state and changes nothing (query orders, check sessions).
* ``sim``       drives the training simulator itself (advance the clock, inject
                an incident, take a snapshot). These do not exist on a real desk.
* ``approval``  the approval plumbing itself (ask for approval, read the audit).
* ``risky``     changes orders, sessions, venues or reference data. On a real
                desk these are the commands that need a second pair of eyes.

A ``risky`` tool called by the AI agent is **blocked** unless the call carries
an ``approval_token``. The flow is:

1. The agent calls ``request_approval`` with the exact tool and arguments it
   wants to run, and why. Nothing runs. The server returns a request id.
2. A human reads the request and approves it, outside the agent's reach:
   ``fix-mcp-approve <request code>`` in a terminal, or the Python call
   ``ApprovalGate.approve`` from an operator console.
3. Approving produces a token: the request id, tool, a fingerprint of the
   exact arguments, the approver's name and an expiry time, signed with an
   HMAC secret that the agent never sees.
4. The agent calls the risky tool with that token. The server checks the
   signature, that the tool and arguments are the ones approved, that the token
   has not expired, and that it was never used before. Then it runs, once.

Every risky attempt, allowed or blocked, is written to an append-only audit log
(``AuditLog``): who, what, the decision, and the result. Each line carries the
hash of the line before it, so editing or deleting an old line is detectable.

Fail-closed rule: a tool missing from ``TOOL_RISK`` is treated as ``risky``.
A new tool must declare itself here, and a test checks that every tool does.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

# ---------------------------------------------------------------------------
# 1. Classification: the single place that says which tools are risky
# ---------------------------------------------------------------------------

READ = "read"
SIM = "sim"
APPROVAL = "approval"
RISKY = "risky"

TOOL_RISK: dict[str, str] = {
    # -- read: looks, never touches ----------------------------------------
    "query_orders": READ,
    "check_fix_sessions": READ,
    "check_ticker": READ,
    "validate_orders": READ,
    "run_premarket_check": READ,
    "check_algo_status": READ,
    "session_heartbeat": READ,
    "dump_session_state": READ,
    "tail_logs": READ,
    "grep_logs": READ,
    "check_market_data_staleness": READ,
    "check_pending_acks": READ,
    "list_snapshots": READ,
    "diff_snapshot": READ,
    "time_status": READ,
    "get_trace": READ,
    "get_trace_stats": READ,
    "get_manual_runbook": READ,
    "score_scenario": READ,
    # -- sim: training-simulator controls, no real-desk equivalent ----------
    "list_scenarios": SIM,          # action=load swaps the whole simulated world
    "advance_time": SIM,
    "resume_simulation": SIM,
    "inject_event": SIM,
    "save_snapshot": SIM,
    "rollback_to_snapshot": SIM,
    "approve_action": SIM,          # legacy scoring note; authorizes nothing
    # -- approval plumbing -------------------------------------------------
    "request_approval": APPROVAL,
    "get_approval_audit": APPROVAL,
    # -- risky: touches orders, sessions, venues or reference data ----------
    "send_order": RISKY,
    "cancel_replace": RISKY,
    "cancel_order": RISKY,
    "update_ticker": RISKY,
    "load_ticker": RISKY,
    "fix_session_issue": RISKY,     # resend / reset / reconnect a FIX session
    "reset_sequence": RISKY,
    "send_algo_order": RISKY,
    "modify_algo": RISKY,
    "cancel_algo": RISKY,
    "release_stuck_orders": RISKY,
    "update_venue_status": RISKY,   # route-away happens here
    "clear_market_data_delay": RISKY,
}

# Argument the agent adds to a risky call. Stripped before the tool runs.
TOKEN_ARG = "approval_token"


def risk_of(tool: str) -> str:
    """Class of a tool. Unknown tools are risky (fail closed)."""
    return TOOL_RISK.get(tool, RISKY)


def is_risky(tool: str) -> bool:
    return risk_of(tool) == RISKY


def args_digest(arguments: dict[str, Any]) -> str:
    """Fingerprint of the exact arguments, ignoring key order and the token."""
    clean = {k: v for k, v in arguments.items() if k != TOKEN_ARG}
    blob = json.dumps(clean, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# ---------------------------------------------------------------------------
# 2. Audit log: append-only, hash-chained JSON lines
# ---------------------------------------------------------------------------

class AuditLog:
    """Append-only record of every risky attempt and every approval decision.

    Kept in memory and, when ``path`` is set, appended to a JSON-lines file.
    There is no update or delete method on purpose. ``verify()`` recomputes the
    hash chain and returns False if any line was changed, removed or reordered.
    """

    GENESIS = "0" * 64

    def __init__(self, path: Optional[str | Path] = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path) if path else None
        self._clock = clock
        self._lock = threading.Lock()
        self.entries: list[dict[str, Any]] = []
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _hash(entry: dict[str, Any]) -> str:
        body = {k: v for k, v in entry.items() if k != "hash"}
        return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()

    def record(self, event: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            prev = self.entries[-1]["hash"] if self.entries else self.GENESIS
            entry = {
                "seq": len(self.entries) + 1,
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._clock())),
                "event": event,
                **fields,
                "prev_hash": prev,
            }
            entry["hash"] = self._hash(entry)
            self.entries.append(entry)
            if self.path:
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, sort_keys=True, default=str) + "\n")
            return entry

    @classmethod
    def verify_entries(cls, entries: list[dict[str, Any]]) -> bool:
        prev = cls.GENESIS
        for e in entries:
            if e.get("prev_hash") != prev or cls._hash(e) != e.get("hash"):
                return False
            prev = e["hash"]
        return True

    def verify(self) -> bool:
        return self.verify_entries(self.entries)


# ---------------------------------------------------------------------------
# 3. The gate: requests, signed tokens, single use, expiry
# ---------------------------------------------------------------------------

@dataclass
class ApprovalRequest:
    request_id: str
    tool: str
    arguments: dict[str, Any]
    digest: str
    reason: str
    requested_by: str
    created_at: float
    status: str = "pending"   # pending / approved / denied / used

    def code(self) -> str:
        """Self-contained code a human pastes into ``fix-mcp-approve``."""
        payload = {"rid": self.request_id, "tool": self.tool, "args": self.arguments}
        return _b64(json.dumps(payload, sort_keys=True, default=str).encode())


@dataclass
class Decision:
    allowed: bool
    message: str
    request_id: Optional[str] = None
    approver: Optional[str] = None


@dataclass
class ApprovalGate:
    """Decides whether a tool call may run. The only path to a risky action."""

    secret: bytes = field(default_factory=lambda: secrets.token_bytes(32))
    ttl_seconds: int = 300
    clock: Callable[[], float] = time.time
    audit: AuditLog = field(default_factory=AuditLog)

    def __post_init__(self) -> None:
        self.requests: dict[str, ApprovalRequest] = {}
        self._used: set[str] = set()
        self._lock = threading.Lock()

    # -- step 1: the agent asks ------------------------------------------------
    def request(self, tool: str, arguments: dict[str, Any], reason: str,
                requested_by: str = "agent") -> ApprovalRequest:
        if not is_risky(tool):
            raise ValueError(f"'{tool}' is {risk_of(tool)}, it does not need approval")
        clean = {k: v for k, v in arguments.items() if k != TOKEN_ARG}
        rid = f"APR-{secrets.token_hex(4).upper()}"
        req = ApprovalRequest(rid, tool, clean, args_digest(clean), reason or "",
                              requested_by, self.clock())
        with self._lock:
            self.requests[rid] = req
        self.audit.record("requested", request_id=rid, tool=tool, arguments=clean,
                          actor=requested_by, reason=req.reason, decision="pending")
        return req

    # -- step 2: a human decides --------------------------------------------
    def sign(self, request_id: str, tool: str, digest: str, approver: str,
             expires_at: int) -> str:
        """Mint a token. Anyone holding ``secret`` can do this, so only operators hold it."""
        payload = {"rid": request_id, "tool": tool, "digest": digest,
                   "approver": approver, "exp": int(expires_at)}
        body = _b64(json.dumps(payload, sort_keys=True).encode())
        sig = hmac.new(self.secret, body.encode(), hashlib.sha256).hexdigest()
        return f"{body}.{sig}"

    def approve(self, request_id: str, approver: str) -> str:
        """In-process approval by a human operator. Returns the token."""
        if not approver or approver.strip().lower() in {"agent", "claude", "assistant"}:
            raise PermissionError("an approval needs a named human approver")
        req = self.requests.get(request_id)
        if req is None or req.status != "pending":
            raise PermissionError(f"no pending approval request {request_id}")
        req.status = "approved"
        exp = int(self.clock()) + self.ttl_seconds
        self.audit.record("approved", request_id=request_id, tool=req.tool,
                          arguments=req.arguments, actor=approver, decision="approved",
                          expires_at=exp)
        return self.sign(request_id, req.tool, req.digest, approver, exp)

    def deny(self, request_id: str, approver: str, reason: str = "") -> None:
        req = self.requests.get(request_id)
        if req is None or req.status != "pending":
            raise PermissionError(f"no pending approval request {request_id}")
        req.status = "denied"
        self.audit.record("denied", request_id=request_id, tool=req.tool,
                          arguments=req.arguments, actor=approver, decision="denied",
                          reason=reason)

    # -- step 3: the server checks, at the moment of execution ---------------
    def check(self, tool: str, arguments: dict[str, Any], source: str) -> Decision:
        """Allow or block one call. Consumes the token if it is valid."""
        if not is_risky(tool):
            return Decision(True, "not risky")
        token = arguments.get(TOKEN_ARG)
        if not token:
            return self._block(tool, arguments, source, None,
                               "approval required: call request_approval first")
        try:
            body, sig = str(token).rsplit(".", 1)
            expected = hmac.new(self.secret, body.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(expected, sig):
                raise ValueError("bad signature")
            payload = json.loads(_unb64(body))
        except Exception:  # noqa: BLE001 — any malformed token is simply invalid
            return self._block(tool, arguments, source, None, "approval token is invalid")

        rid = payload.get("rid")
        approver = payload.get("approver")
        if payload.get("tool") != tool:
            return self._block(tool, arguments, source, rid,
                               f"token was approved for '{payload.get('tool')}', not '{tool}'")
        if payload.get("digest") != args_digest(arguments):
            return self._block(tool, arguments, source, rid,
                               "arguments differ from what the human approved")
        if self.clock() > payload.get("exp", 0):
            return self._block(tool, arguments, source, rid, "approval token has expired")
        req = self.requests.get(rid)
        if req is None:
            return self._block(tool, arguments, source, rid,
                               "this server never issued that approval request")
        if req.status == "denied":
            return self._block(tool, arguments, source, rid, "a human denied this request")
        with self._lock:
            if rid in self._used:
                return self._block(tool, arguments, source, rid,
                                   "approval token was already used (single use)")
            self._used.add(rid)
            req.status = "used"
        return Decision(True, "approved", request_id=rid, approver=approver)

    def _block(self, tool: str, arguments: dict[str, Any], source: str,
               rid: Optional[str], why: str) -> Decision:
        clean = {k: v for k, v in arguments.items() if k != TOKEN_ARG}
        self.audit.record("blocked", request_id=rid, tool=tool, arguments=clean,
                          actor=source, decision="denied", reason=why)
        return Decision(False, why, request_id=rid)

    def record_result(self, decision: Decision, tool: str, arguments: dict[str, Any],
                      source: str, ok: bool, output: str) -> None:
        clean = {k: v for k, v in arguments.items() if k != TOKEN_ARG}
        self.audit.record("executed", request_id=decision.request_id, tool=tool,
                          arguments=clean, actor=source, approver=decision.approver,
                          decision="approved" if decision.request_id else "operator_direct",
                          result="ok" if ok else "error", output=output[:300])


# ---------------------------------------------------------------------------
# 4. Building the server's gate from environment variables
# ---------------------------------------------------------------------------

def gate_from_env() -> ApprovalGate:
    """FIX_MCP_APPROVAL_SECRET   shared with fix-mcp-approve; random if unset
    FIX_MCP_APPROVAL_TTL      token lifetime in seconds (default 300)
    FIX_MCP_AUDIT_LOG         JSON-lines audit file (default logs/approval-audit.jsonl)
    """
    secret_env = os.environ.get("FIX_MCP_APPROVAL_SECRET", "")
    secret = secret_env.encode() if secret_env else secrets.token_bytes(32)
    ttl = int(os.environ.get("FIX_MCP_APPROVAL_TTL", "300"))
    path = os.environ.get("FIX_MCP_AUDIT_LOG", "logs/approval-audit.jsonl")
    return ApprovalGate(secret=secret, ttl_seconds=ttl, audit=AuditLog(path or None))


def human_approval_required_for(source: str) -> bool:
    """Which callers must present a token.

    FIX_MCP_APPROVAL_SCOPE=agent (default): calls from the AI agent (every MCP
    transport) are gated; a human clicking in the local console acts directly
    and is audited as ``operator_direct``.
    FIX_MCP_APPROVAL_SCOPE=all: the console is gated too. Use this whenever the
    REST API is reachable by anything other than a trusted operator.
    """
    scope = os.environ.get("FIX_MCP_APPROVAL_SCOPE", "agent").lower()
    return scope == "all" or source != "dashboard"


# ---------------------------------------------------------------------------
# 5. fix-mcp-approve: the human's side, in a terminal the agent cannot reach
# ---------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    """Approve one request and print its token.

    Usage:  fix-mcp-approve <request code> --by "Your Name" [--yes]

    Needs the same FIX_MCP_APPROVAL_SECRET as the server.
    """
    import argparse

    p = argparse.ArgumentParser(prog="fix-mcp-approve", description=main.__doc__)
    p.add_argument("code", help="the request code shown by request_approval")
    p.add_argument("--by", required=True, help="your name, recorded as the approver")
    p.add_argument("--yes", action="store_true", help="skip the y/N prompt")
    a = p.parse_args(argv)

    secret = os.environ.get("FIX_MCP_APPROVAL_SECRET", "")
    if not secret:
        print("FIX_MCP_APPROVAL_SECRET is not set; it must match the server's.")
        return 2
    try:
        req = json.loads(_unb64(a.code))
        rid, tool, args = req["rid"], req["tool"], req["args"]
    except Exception:  # noqa: BLE001
        print("That is not a valid request code.")
        return 2
    if not is_risky(tool):
        print(f"'{tool}' is not a risky tool; nothing to approve.")
        return 2

    print(f"Request {rid}\n  Tool:      {tool}\n  Arguments: {json.dumps(args, sort_keys=True)}")
    if not a.yes and input("Approve exactly this? [y/N] ").strip().lower() != "y":
        print("Not approved.")
        return 1
    ttl = int(os.environ.get("FIX_MCP_APPROVAL_TTL", "300"))
    gate = ApprovalGate(secret=secret.encode(), ttl_seconds=ttl)
    token = gate.sign(rid, tool, args_digest(args), a.by, int(time.time()) + ttl)
    print(f"\nApproved by {a.by}, valid {ttl}s, single use. Give this token to the agent:\n{token}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
