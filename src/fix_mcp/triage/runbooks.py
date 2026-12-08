"""Runbooks as code: what to check and what you may ask to do, per incident type.

On a real desk this knowledge lives in a few senior people's heads ("only some
people know what command to run"). Writing it down as data means the agent,
a new hire, and the eval all read the same steps.
"""

RUNBOOKS: dict[str, dict] = {
    "rejected_order": {
        "check": [
            "lookup_order: read the ExecutionReport with OrdStatus(39)=8 or the "
            "OrderCancelReject(35=9). Text(58), OrdRejReason(103), CxlRejReason(102) say why.",
            "If the reject mentions the security: lookup_security on Symbol(55) and on "
            "SecurityID(48). Check SecurityIDSource(22): 1=CUSIP (9 chars), 4=ISIN (12 chars), "
            "8=exchange symbol. A mismatch is a client-side fix.",
            "If the reject mentions price: compare Price(44) with the security's price band.",
            "If it is a cancel reject: was the order already filled before the cancel arrived?",
        ],
        "allowed_actions": [],
        "notes": "Most rejects are client-side. Explain the tag that is wrong and the correct value.",
    },
    "stuck_order": {
        "check": [
            "lookup_order: is there any ExecutionReport from the venue? What does the router log say?",
            "get_session_status on the venue session: heartbeat overdue? TestRequest answered?",
            "list_alerts for the venue.",
        ],
        "allowed_actions": ["reconnect_session", "route_away"],
        "notes": "Never tell the client an unacked order is dead. Status is unknown until the "
                 "venue session recovers or the venue desk confirms.",
    },
    "sequence_gap": {
        "check": [
            "get_session_status: compare next_outbound_seq / expected_inbound_seq with what the "
            "counterparty says (Logout Text(58), ResendRequest 7/16).",
            "get_session_log for the ResendRequest (35=2) and SequenceReset (35=4) history.",
        ],
        "allowed_actions": ["resend_request", "reset_sequence", "reconnect_session"],
        "notes": "Inbound gap: ResendRequest from the first missing number. Venue says ours is "
                 "too low: reset_sequence to the number the venue expects (never blindly to 1).",
    },
    "fix_session_down": {
        "check": [
            "get_session_status: state, last_logout_text, seconds since last inbound.",
            "Is it an order session or a drop-copy session? Is order flow itself affected?",
        ],
        "allowed_actions": ["reconnect_session"],
        "notes": "A drop-copy outage does not stop trading but blinds the client's risk system.",
    },
    "latency": {
        "check": [
            "get_route_status for every venue: is one venue slow or all of them?",
            "All slow points to our side (gateway). One slow points to the venue.",
        ],
        "allowed_actions": ["route_away"],
        "notes": "Route away only when one venue is clearly degraded and a backup exists.",
    },
    "market_data": {
        "check": [
            "get_market_data_status for the symbol: last update age and feed state.",
            "lookup_order router log: did an algo pause on a stale-data guard?",
        ],
        "allowed_actions": ["switch_feed"],
        "notes": "An algo pausing on stale data is correct behaviour. Fix the feed, not the algo.",
    },
    "routing": {
        "check": [
            "lookup_order: ExDestination(100) and router log.",
            "get_route_status for the expected venue: route-away state and why.",
        ],
        "allowed_actions": [],
        "notes": "A route-away by policy is working as designed. Explain, do not undo it.",
    },
    "tcp_down": {
        "check": ["get_session_status: state=disconnected and the connect error text."],
        "allowed_actions": ["reconnect_session", "route_away"],
        "notes": "Repeated connect refusals usually need the venue or network team.",
    },
}
