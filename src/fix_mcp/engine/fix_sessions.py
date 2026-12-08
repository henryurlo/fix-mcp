from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional


def _age_seconds(iso_ts: Optional[str]) -> Optional[float]:
    """Return elapsed seconds since *iso_ts* (ISO 8601 string), or None.

    Returns None if *iso_ts* is falsy, unparseable, or causes a TypeError.
    Naive timestamps are coerced to UTC.  Result is clamped to >= 0.0.
    """
    if not iso_ts:
        return None
    try:
        ts = datetime.fromisoformat(iso_ts)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        now_utc = datetime.now(timezone.utc)
        return max(0.0, (now_utc - ts).total_seconds())
    except (ValueError, TypeError):
        return None


@dataclass
class FIXSession:
    """One FIX session to a venue or client.

    Sequence numbers are tracked separately for each direction, because in FIX
    each side numbers the messages *it sends* independently:

    * Outbound (us -> counterparty)
        - ``last_sent_seq``: MsgSeqNum (tag 34) of the last message we sent.
          Our next message will carry ``last_sent_seq + 1``.
        - ``peer_expected_seq``: the MsgSeqNum the counterparty has told us it
          expects next from us (usually quoted in a Logout or Reject Text, tag 58,
          e.g. "expected MsgSeqNum 2450"). ``None`` means no known disagreement.
    * Inbound (counterparty -> us)
        - ``last_recv_seq``: highest MsgSeqNum we have processed from them.
        - ``expected_recv_seq``: the next MsgSeqNum we should be receiving,
          i.e. the counterparty's last sent number + 1. Healthy means
          ``expected_recv_seq == last_recv_seq + 1``. If it is higher, messages
          ``last_recv_seq + 1 .. expected_recv_seq - 1`` are missing (a gap)
          and we must send a ResendRequest (35=2) for them.
    """

    venue: str
    session_id: str
    sender_comp_id: str
    target_comp_id: str
    fix_version: str = "FIX.4.2"
    status: str = "active"
    last_sent_seq: int = 1
    last_recv_seq: int = 1
    expected_recv_seq: int = 1
    last_heartbeat: Optional[str] = None
    latency_ms: int = 5
    host: str = ""
    port: int = 0
    error: Optional[str] = None
    connected_since: Optional[str] = None
    ack_delay_ms: int = 0
    peer_expected_seq: Optional[int] = None

    @property
    def next_outbound_seq(self) -> int:
        return self.last_sent_seq + 1

    @property
    def has_outbound_seq_mismatch(self) -> bool:
        """True when the counterparty expects a different MsgSeqNum from us."""
        return (
            self.peer_expected_seq is not None
            and self.peer_expected_seq != self.next_outbound_seq
        )

    @property
    def outbound_seq_too_low(self) -> bool:
        """True when our next MsgSeqNum is below what the counterparty expects.

        FIX treats a too-low MsgSeqNum as fatal: the counterparty logs us out.
        (Too high is recoverable: they send a ResendRequest and we gap-fill.)
        """
        return (
            self.peer_expected_seq is not None
            and self.next_outbound_seq < self.peer_expected_seq
        )

    @property
    def has_sequence_gap(self) -> bool:
        return self.sequence_gap_size > 0

    @property
    def sequence_gap_size(self) -> int:
        """Number of inbound messages missing between what we processed and what was sent."""
        return max(0, self.expected_recv_seq - 1 - self.last_recv_seq)

    @property
    def heartbeat_age_seconds(self) -> Optional[float]:
        return _age_seconds(self.last_heartbeat)


class SessionSeqCounter:
    """Adapter so FIXMessageBuilder stamps MsgSeqNum (tag 34) from a session.

    Each call to ``next_seq`` consumes the session's next outbound number, the
    same way a FIX engine does when it puts a message on the wire.
    """

    def __init__(self, session: FIXSession) -> None:
        self.session = session

    def next_seq(self) -> int:
        self.session.last_sent_seq += 1
        return self.session.last_sent_seq


class FIXSessionManager:
    def __init__(self) -> None:
        self.sessions: dict[str, FIXSession] = {}

    # ------------------------------------------------------------------
    # Session lifecycle
    # ------------------------------------------------------------------

    def add_session(self, session: FIXSession) -> FIXSession:
        self.sessions[session.venue] = session
        return session

    def get_session(self, venue: str) -> Optional[FIXSession]:
        return self.sessions.get(venue)

    def get_all_sessions(self) -> list[FIXSession]:
        return list(self.sessions.values())

    def get_down_sessions(self) -> list[FIXSession]:
        return [s for s in self.sessions.values() if s.status == "down"]

    def get_degraded_sessions(self) -> list[FIXSession]:
        return [s for s in self.sessions.values() if s.status == "degraded"]

    # ------------------------------------------------------------------
    # State mutations
    # ------------------------------------------------------------------

    def update_session_status(
        self, venue: str, status: str, error: Optional[str] = None
    ) -> None:
        session = self.sessions.get(venue)
        if session is not None:
            session.status = status
            session.error = error

    def record_heartbeat(self, venue: str) -> None:
        session = self.sessions.get(venue)
        if session is not None:
            session.last_heartbeat = datetime.now(timezone.utc).isoformat()

    def outbound_counter(self, venue: str) -> "SessionSeqCounter":
        """Sequence source for FIXMessageBuilder bound to one session's outbound seq."""
        session = self.sessions.get(venue)
        if session is None:
            raise KeyError(f"No session found for venue: {venue!r}")
        return SessionSeqCounter(session)

    def increment_sent_seq(self, venue: str) -> int:
        session = self.sessions.get(venue)
        if session is None:
            raise KeyError(f"No session found for venue: {venue!r}")
        session.last_sent_seq += 1
        return session.last_sent_seq

    # ------------------------------------------------------------------
    # Recovery operations
    # ------------------------------------------------------------------

    def apply_resend_request(self, venue: str) -> None:
        """Simulate gap recovery: the missing messages are resent and processed,
        so last_recv_seq catches up to expected_recv_seq - 1. Marks the session
        active, clears the error, and refreshes connected_since."""
        session = self.sessions.get(venue)
        if session is not None:
            session.last_recv_seq = max(session.last_recv_seq, session.expected_recv_seq - 1)
            session.status = "active"
            session.error = None
            session.connected_since = datetime.now(timezone.utc).isoformat()

    def apply_sequence_reset(self, venue: str, new_seq: int) -> None:
        """Send our SequenceReset (35=4) with NewSeqNo=*new_seq*.

        A SequenceReset tells the *counterparty* what MsgSeqNum to expect next
        from us, so it changes our outbound numbering only. Our inbound side is
        untouched: that is fixed with a ResendRequest, not by us resetting.

        Raises ValueError if *new_seq* is lower than the number the
        counterparty expects: FIX forbids moving a sequence number backwards
        with a SequenceReset, and the venue would reject it (the exact
        failure in the BATS 02:00 scenario, where NewSeqNo=1 was sent to a
        venue expecting 2450).
        """
        session = self.check_sequence_reset(venue, new_seq)
        session.last_sent_seq = new_seq - 1
        session.peer_expected_seq = None

    def check_sequence_reset(self, venue: str, new_seq: int) -> FIXSession:
        """Validate a SequenceReset without applying it (see apply_sequence_reset)."""
        session = self.sessions.get(venue)
        if session is None:
            raise KeyError(f"No session found for venue: {venue!r}")
        if new_seq < 1:
            raise ValueError(f"NewSeqNo must be >= 1, got {new_seq}")
        if session.peer_expected_seq is not None and new_seq < session.peer_expected_seq:
            raise ValueError(
                f"NewSeqNo={new_seq} rejected: {session.target_comp_id} expects "
                f"MsgSeqNum {session.peer_expected_seq}; a SequenceReset cannot "
                f"move the sequence backwards"
            )
        return session

    def apply_reconnect(self, venue: str) -> tuple[bool, str]:
        """Log on again (35=A) without ResetSeqNumFlag.

        A normal FIX reconnect keeps both sides' sequence numbers; it does not
        start over at 1. After Logon a FIX engine automatically recovers any
        inbound gap with a ResendRequest, which is simulated here.

        Returns (accepted, reason). The Logon is rejected, and the session
        stays down, if our next MsgSeqNum is lower than the counterparty
        expects; the operator must first send a SequenceReset to the number
        the counterparty asked for.
        """
        session = self.sessions.get(venue)
        if session is None:
            raise KeyError(f"No session found for venue: {venue!r}")
        if session.outbound_seq_too_low:
            reason = (
                f"Logon rejected: MsgSeqNum too low, expecting "
                f"{session.peer_expected_seq} but received {session.next_outbound_seq}"
            )
            session.status = "down"
            session.error = reason
            return False, reason
        # Too high (or equal) is fine: counterparty gap-fills from us.
        session.peer_expected_seq = None
        session.last_recv_seq = max(session.last_recv_seq, session.expected_recv_seq - 1)
        session.status = "active"
        session.error = None
        session.connected_since = datetime.now(timezone.utc).isoformat()
        return True, "Logon accepted; sequence numbers preserved"
