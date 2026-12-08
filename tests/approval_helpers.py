"""Test helper: run a tool the way a supervised operator would.

Risky tools now need a human-approved token (see fix_mcp/approvals.py). Tests
that exercise what a risky tool *does* go through the real gate: request,
approve as a named human, then call with the token. Nothing is bypassed.
"""

from fix_mcp.approvals import is_risky


async def call_approved(server, name, args, approver="test-operator"):
    if not is_risky(name):
        return await server.call_tool(name, args)
    req = server._approval_gate.request(name, args, reason="test", requested_by="test")
    token = server._approval_gate.approve(req.request_id, approver)
    return await server.call_tool(name, {**args, "approval_token": token})
