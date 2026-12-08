import pytest
from datetime import datetime, timedelta, timezone

from fix_mcp.engine.fix_sessions import FIXSession, FIXSessionManager


def test_session_gap_and_heartbeat_age() -> None:
    heartbeat = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    session = FIXSession(
        venue="ARCA",
        session_id="ARCA-1",
        sender_comp_id="FIRM",
        target_comp_id="ARCA",
        last_recv_seq=10,
        expected_recv_seq=12,
        last_heartbeat=heartbeat,
    )

    # Last processed 10, next expected 12: message 11 is missing.
    assert session.has_sequence_gap is True
    assert session.sequence_gap_size == 1
    assert session.heartbeat_age_seconds is not None
    assert session.heartbeat_age_seconds >= 4


def test_manager_recovery_operations_reset_state() -> None:
    manager = FIXSessionManager()
    manager.add_session(
        FIXSession(
            venue="ARCA",
            session_id="ARCA-1",
            sender_comp_id="FIRM",
            target_comp_id="ARCA",
            status="down",
            last_recv_seq=45,
            expected_recv_seq=47,
            error="gap",
        )
    )

    manager.apply_resend_request("ARCA")
    resent = manager.get_session("ARCA")
    assert resent.status == "active"
    assert resent.last_recv_seq == 46  # 46 resent and processed; 47 is next
    assert resent.expected_recv_seq == 47
    assert not resent.has_sequence_gap
    assert resent.error is None

    # Our SequenceReset changes what the counterparty expects from us (outbound);
    # it must not touch the inbound side.
    manager.apply_sequence_reset("ARCA", new_seq=100)
    reset = manager.get_session("ARCA")
    assert reset.last_sent_seq == 99
    assert reset.next_outbound_seq == 100
    assert reset.last_recv_seq == 46
    assert reset.expected_recv_seq == 47

    # A normal reconnect keeps sequence numbers; it never drops back to 1.
    accepted, _ = manager.apply_reconnect("ARCA")
    reconnected = manager.get_session("ARCA")
    assert accepted
    assert reconnected.status == "active"
    assert reconnected.next_outbound_seq == 100
    assert reconnected.last_recv_seq == 46
    assert reconnected.expected_recv_seq == 47


def _make_session(**overrides) -> FIXSession:
    defaults = dict(
        venue="NYSE", session_id="S1",
        sender_comp_id="ACME", target_comp_id="NYSE",
    )
    defaults.update(overrides)
    return FIXSession(**defaults)


def test_ack_delay_ms_defaults_to_zero() -> None:
    s = _make_session()
    assert s.ack_delay_ms == 0


def test_ack_delay_ms_can_be_set() -> None:
    s = _make_session(ack_delay_ms=5000)
    assert s.ack_delay_ms == 5000


def test_session_manager_preserves_ack_delay_ms() -> None:
    mgr = FIXSessionManager()
    mgr.add_session(_make_session(ack_delay_ms=5000))
    assert mgr.get_session("NYSE").ack_delay_ms == 5000


def _peer_mismatch_manager() -> FIXSessionManager:
    manager = FIXSessionManager()
    manager.add_session(
        FIXSession(
            venue="BATS",
            session_id="BATS-1",
            sender_comp_id="FIRM",
            target_comp_id="BZX_GW",
            status="down",
            last_sent_seq=1,
            last_recv_seq=2449,
            expected_recv_seq=2450,
            peer_expected_seq=2450,
        )
    )
    return manager


def test_reset_below_counterparty_expectation_is_rejected() -> None:
    manager = _peer_mismatch_manager()
    with pytest.raises(ValueError, match="expects MsgSeqNum 2450"):
        manager.apply_sequence_reset("BATS", new_seq=1)
    session = manager.get_session("BATS")
    assert session.last_sent_seq == 1  # nothing changed
    assert session.has_outbound_seq_mismatch


def test_reconnect_rejected_while_our_seq_is_too_low() -> None:
    manager = _peer_mismatch_manager()
    accepted, reason = manager.apply_reconnect("BATS")
    session = manager.get_session("BATS")
    assert not accepted
    assert "MsgSeqNum too low" in reason
    assert session.status == "down"


def test_reset_to_peer_expected_then_reconnect_succeeds() -> None:
    manager = _peer_mismatch_manager()
    manager.apply_sequence_reset("BATS", new_seq=2450)
    session = manager.get_session("BATS")
    assert session.next_outbound_seq == 2450
    assert not session.has_outbound_seq_mismatch

    accepted, _ = manager.apply_reconnect("BATS")
    assert accepted
    assert session.status == "active"
    assert session.next_outbound_seq == 2450


def test_healthy_session_is_not_a_gap() -> None:
    # Standard FIX: after processing 100, the next expected is 101. No gap.
    session = FIXSession(venue="NYSE", session_id="N", sender_comp_id="F",
                         target_comp_id="NYSE", last_recv_seq=100, expected_recv_seq=101)
    assert not session.has_sequence_gap
    assert session.sequence_gap_size == 0
