"""Permission policy for autonomous tool execution."""
from dataclasses import dataclass

@dataclass(frozen=True)
class ToolDecision:
    allowed: bool
    requires_approval: bool
    reason: str

SENSITIVE_ACTIONS = {
    "purchase", "payment", "transfer_money", "place_order", "cancel_order",
    "change_account", "change_password", "delete_data", "send_message",
    "publish_content", "accept_terms",
}

def authorize_tool(action: str, risk: str = "read_only", autonomy: str = "autonomous") -> ToolDecision:
    action = str(action or "").strip().lower()
    risk = str(risk or "unknown").strip().lower()
    autonomy = str(autonomy or "controlled").strip().lower()
    if action in SENSITIVE_ACTIONS or risk in {"financial", "irreversible", "destructive", "external_commit"}:
        return ToolDecision(False, True, "Explicit user approval is required for consequential actions.")
    if risk in {"read_only", "reversible"} and autonomy == "autonomous":
        return ToolDecision(True, False, "Allowed by autonomous policy for safe, reversible work.")
    if risk == "read_only" and autonomy in {"controlled", "assisted"}:
        return ToolDecision(True, False, "Read-only research is permitted.")
    return ToolDecision(False, True, "Action is outside the current automatic-execution policy.")
