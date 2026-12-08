import os
import tempfile

# Keep the approval audit log out of the working tree during tests.
os.environ.setdefault(
    "FIX_MCP_AUDIT_LOG", os.path.join(tempfile.mkdtemp(prefix="fix-mcp-audit-"), "audit.jsonl")
)
