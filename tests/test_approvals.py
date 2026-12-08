"""The server refuses risky actions unless a human approved them.

What these tests prove, in plain words:
  * A risky tool called by the agent without approval does nothing and is logged.
  * An approval works once, only for the exact tool and arguments, and expires.
  * Forged, denied or mismatched approvals are refused.
  * Read-only tools work exactly as before and leave no audit noise.
  * Every tool declares its risk class; an undeclared tool is treated as risky.
  * The audit log is append-only and tampering is detectable.
"""
import asyncio
import importlib
import json
import re
import sys

import pytest

from fix_mcp import approvals
from fix_mcp.approvals import ApprovalGate, AuditLog, TOOL_RISK, is_risky


def _load_server():
    for name in list(sys.modules):
        if name == "fix_mcp.server":
            sys.modules.pop(name)
    server = importlib.import_module("fix_mcp.server")
    server.reset_runtime("bats_startup_0200")
    return server


def _call(server, tool, args, source=None):
    token = server._call_source.set(source) if source else None
    try:
        return asyncio.run(server.call_tool(tool, args))[0].text
    finally:
        if token:
            server._call_source.reset(token)


RESET = ("fix_session_issue", {"venue": "BATS", "action": "reset_sequence"})


def _request_and_approve(server, tool, args, approver="Henry"):
    out = _call(server, "request_approval", {"tool": tool, "arguments": args, "reason": "test"})
    rid = re.search(r"APR-[0-9A-F]{8}", out).group(0)
    return rid, server._approval_gate.approve(rid, approver)


# --- 1. risky tools are blocked without approval ----------------------------

def test_risky_tool_without_token_is_blocked_and_changes_nothing() -> None:
    server = _load_server()
    before = server.session_manager.get_session("BATS").next_outbound_seq

    out = _call(server, *RESET)

    assert out.startswith("ERROR: BLOCKED")
    assert "Nothing was executed" in out
    assert server.session_manager.get_session("BATS").next_outbound_seq == before
    last = server._approval_gate.audit.entries[-1]
    assert (last["event"], last["tool"], last["decision"]) == ("blocked", "fix_session_issue", "denied")


@pytest.mark.parametrize("tool", sorted(t for t, r in TOOL_RISK.items() if r == "risky"))
def test_every_risky_tool_is_blocked_without_token(tool) -> None:
    server = _load_server()
    out = _call(server, tool, {"venue": "BATS"})
    assert out.startswith("ERROR: BLOCKED"), out


def test_request_approval_alone_executes_nothing() -> None:
    server = _load_server()
    before = server.session_manager.get_session("BATS").next_outbound_seq
    out = _call(server, "request_approval", {"tool": RESET[0], "arguments": RESET[1], "reason": "seq too low"})
    assert "NOTHING HAS BEEN EXECUTED" in out
    assert "fix-mcp-approve" in out
    assert server.session_manager.get_session("BATS").next_outbound_seq == before


# --- 2. an approval works once, for exactly what was approved ---------------

def test_approved_call_runs_once_then_token_is_spent() -> None:
    server = _load_server()
    _, token = _request_and_approve(server, *RESET)

    out = _call(server, RESET[0], {**RESET[1], "approval_token": token})
    assert "NewSeqNo=2450" in out
    executed = server._approval_gate.audit.entries[-1]
    assert executed["event"] == "executed"
    assert executed["approver"] == "Henry"
    assert executed["result"] == "ok"

    again = _call(server, RESET[0], {**RESET[1], "approval_token": token})
    assert again.startswith("ERROR: BLOCKED")
    assert "already used" in again


def test_token_expires() -> None:
    server = _load_server()
    gate = server._approval_gate
    _, token = _request_and_approve(server, *RESET)
    real_clock = gate.clock
    gate.clock = lambda: real_clock() + gate.ttl_seconds + 1
    try:
        out = _call(server, RESET[0], {**RESET[1], "approval_token": token})
    finally:
        gate.clock = real_clock
    assert out.startswith("ERROR: BLOCKED")
    assert "expired" in out


def test_token_is_bound_to_the_exact_arguments() -> None:
    server = _load_server()
    _, token = _request_and_approve(server, *RESET)
    out = _call(server, RESET[0], {"venue": "BATS", "action": "reset_sequence",
                                   "new_seq": 1, "approval_token": token})
    assert "arguments differ" in out


def test_token_is_bound_to_the_tool() -> None:
    server = _load_server()
    _, token = _request_and_approve(server, *RESET)
    out = _call(server, "cancel_algo", {**RESET[1], "approval_token": token})
    assert "not 'cancel_algo'" in out


def test_forged_token_is_refused() -> None:
    server = _load_server()
    forger = ApprovalGate()  # different secret, as an agent would have
    rid = server._approval_gate.request(*RESET, reason="x").request_id
    fake = forger.sign(rid, RESET[0], approvals.args_digest(RESET[1]), "Henry", 9_999_999_999)
    out = _call(server, RESET[0], {**RESET[1], "approval_token": fake})
    assert "invalid" in out
    assert _call(server, RESET[0], {**RESET[1], "approval_token": "garbage"}).startswith("ERROR: BLOCKED")


def test_denied_request_cannot_run() -> None:
    server = _load_server()
    gate = server._approval_gate
    req = gate.request(*RESET, reason="x")
    gate.deny(req.request_id, "Henry", "wrong venue")
    token = gate.sign(req.request_id, RESET[0], req.digest, "Henry", int(gate.clock()) + 60)
    out = _call(server, RESET[0], {**RESET[1], "approval_token": token})
    assert "denied" in out


def test_agent_cannot_name_itself_approver() -> None:
    gate = ApprovalGate()
    req = gate.request(*RESET, reason="x")
    with pytest.raises(PermissionError):
        gate.approve(req.request_id, "claude")


def test_cli_minted_token_is_accepted_by_server(monkeypatch, capsys) -> None:
    monkeypatch.setenv("FIX_MCP_APPROVAL_SECRET", "operator-only-secret")
    server = _load_server()
    out = _call(server, "request_approval", {"tool": RESET[0], "arguments": RESET[1], "reason": "x"})
    code = re.search(r"fix-mcp-approve (\S+)", out).group(1)

    assert approvals.main([code, "--by", "Henry", "--yes"]) == 0
    token = capsys.readouterr().out.strip().splitlines()[-1]

    result = _call(server, RESET[0], {**RESET[1], "approval_token": token})
    assert "NewSeqNo=2450" in result


# --- 3. read-only tools are unaffected --------------------------------------

def test_read_only_tools_need_no_token_and_leave_no_audit() -> None:
    server = _load_server()
    n = len(server._approval_gate.audit.entries)
    for tool in ("check_fix_sessions", "query_orders", "dump_session_state", "get_trace_stats"):
        out = _call(server, tool, {"venue": "BATS"} if tool == "dump_session_state" else {})
        assert not out.startswith("ERROR"), (tool, out)
    assert len(server._approval_gate.audit.entries) == n


def test_request_approval_rejects_non_risky_tools() -> None:
    server = _load_server()
    out = _call(server, "request_approval", {"tool": "query_orders", "arguments": {}, "reason": "x"})
    assert out.startswith("ERROR") and "does not need approval" in out


# --- 4. classification is complete and fails closed -------------------------

def test_every_tool_declares_a_risk_class() -> None:
    server = _load_server()
    listed = {t.name for t in asyncio.run(server.list_tools())}
    undeclared = listed - set(TOOL_RISK)
    assert not undeclared, f"declare these in approvals.TOOL_RISK: {sorted(undeclared)}"
    assert set(TOOL_RISK.values()) <= {"read", "sim", "approval", "risky"}


def test_unknown_tool_is_treated_as_risky() -> None:
    assert is_risky("some_tool_added_next_year")


def test_risky_tools_advertise_the_token_argument() -> None:
    server = _load_server()
    for t in asyncio.run(server.list_tools()):
        has_token = "approval_token" in t.inputSchema.get("properties", {})
        assert has_token == is_risky(t.name), t.name


# --- 5. console scope --------------------------------------------------------

def test_console_acts_directly_by_default_but_is_audited() -> None:
    server = _load_server()
    out = _call(server, *RESET, source="dashboard")
    assert "NewSeqNo=2450" in out
    last = server._approval_gate.audit.entries[-1]
    assert (last["decision"], last["actor"]) == ("operator_direct", "dashboard")


def test_scope_all_gates_the_console_too(monkeypatch) -> None:
    monkeypatch.setenv("FIX_MCP_APPROVAL_SCOPE", "all")
    server = _load_server()
    assert _call(server, *RESET, source="dashboard").startswith("ERROR: BLOCKED")


# --- 6. audit log ------------------------------------------------------------

def test_audit_log_is_append_only_and_tamper_evident(tmp_path) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    gate = ApprovalGate(audit=log)
    req = gate.request(*RESET, reason="x")
    token = gate.approve(req.request_id, "Henry")
    decision = gate.check(RESET[0], {**RESET[1], "approval_token": token}, "claude")
    gate.record_result(decision, RESET[0], RESET[1], "claude", True, "done")

    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert [e["event"] for e in lines] == ["requested", "approved", "executed"]
    assert AuditLog.verify_entries(lines)
    assert not hasattr(log, "delete") and not hasattr(log, "update")

    lines[1]["actor"] = "someone-else"  # rewrite history
    assert not AuditLog.verify_entries(lines)
    assert not AuditLog.verify_entries([lines[0], lines[2]])  # delete a line


def test_get_approval_audit_tool_reports_chain_intact() -> None:
    server = _load_server()
    _call(server, *RESET)
    out = _call(server, "get_approval_audit", {})
    assert "hash chain INTACT" in out
    assert "blocked" in out
