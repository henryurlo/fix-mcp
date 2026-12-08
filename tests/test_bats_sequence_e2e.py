"""BATS 02:00 scenario: the venue expects MsgSeqNum 2450 and we restarted at 1.

The correct recovery is SequenceReset NewSeqNo=2450 (the number the venue asked
for), then Logon. Resetting to 1 or reconnecting first must fail loudly.
"""
import asyncio
import importlib
import sys

from approval_helpers import call_approved


def _load_server():
    for name in list(sys.modules):
        if name == "fix_mcp.server" or name.startswith("fix_mcp.server."):
            sys.modules.pop(name)
    return importlib.import_module("fix_mcp.server")


def _call(server, tool, args):
    return asyncio.run(call_approved(server, tool, args))[0].text


def _bats_server():
    server = _load_server()
    server.reset_runtime("bats_startup_0200")
    return server


def test_check_sessions_reports_outbound_mismatch() -> None:
    server = _bats_server()
    out = _call(server, "check_fix_sessions", {})
    assert "OUTBOUND SEQ MISMATCH" in out
    assert "expects MsgSeqNum 2450" in out


def test_reconnect_before_reset_is_rejected() -> None:
    server = _bats_server()
    out = _call(server, "fix_session_issue", {"venue": "BATS", "action": "reconnect"})
    assert out.startswith("ERROR")
    assert "MsgSeqNum too low" in out
    assert server.session_manager.get_session("BATS").status == "down"


def test_reset_to_one_is_refused() -> None:
    server = _bats_server()
    out = _call(server, "fix_session_issue",
                {"venue": "BATS", "action": "reset_sequence", "new_seq": 1})
    assert out.startswith("ERROR")
    assert server.session_manager.get_session("BATS").next_outbound_seq == 2


def test_default_reset_uses_counterparty_expected_seq_then_reconnect() -> None:
    server = _bats_server()
    out = _call(server, "fix_session_issue", {"venue": "BATS", "action": "reset_sequence"})
    assert "NewSeqNo=2450" in out
    assert "36=2450" in out  # tag 36 NewSeqNo on the wire

    out = _call(server, "fix_session_issue", {"venue": "BATS", "action": "reconnect"})
    session = server.session_manager.get_session("BATS")
    assert "accepted" in out
    assert session.status == "active"
    assert "34=2450" in out  # Logon goes out with the number the venue expects
    assert "56=BZX_GW" in out  # addressed to this session's counterparty
    assert session.next_outbound_seq == 2451  # preserved and advancing, not reset to 1


def test_standalone_reset_sequence_tool_uses_same_rule() -> None:
    server = _bats_server()
    out = _call(server, "reset_sequence", {"venue": "BATS"})
    assert "2450" in out
    assert server.session_manager.get_session("BATS").next_outbound_seq == 2450


def test_healthy_sessions_show_no_false_gap() -> None:
    server = _load_server()
    server.reset_runtime("eod_moc_1530")  # all four sessions healthy
    out = _call(server, "check_fix_sessions", {})
    assert "SEQUENCE GAP" not in out


def test_resend_request_asks_for_the_missing_range() -> None:
    server = _load_server()
    server.reset_runtime("morning_triage")  # ARCA: processed 4580, next expected 4582
    out = _call(server, "fix_session_issue", {"venue": "ARCA", "action": "resend_request"})
    assert "7=4581" in out and "16=4581" in out  # BeginSeqNo / EndSeqNo
    assert not server.session_manager.get_session("ARCA").has_sequence_gap
