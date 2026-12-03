"""Deterministic orchestration primitives for ShopZen's first engine release."""
from dataclasses import dataclass
from .intent import classify_request
from .policy import authorize_tool

@dataclass(frozen=True)
class EnginePlan:
    intent: str
    steps: tuple
    autonomy: str

WORKFLOWS = {
    "shopping_discovery": ("understand_constraints", "retrieve_candidates", "verify_sources", "rank_options", "explain_recommendation"),
    "product_comparison": ("identify_products", "retrieve_specifications", "verify_sources", "compare_tradeoffs", "explain_verdict"),
    "price_research": ("identify_exact_variant", "query_retailers", "verify_product_urls_and_prices", "report_freshness"),
    "review_research": ("retrieve_review_sources", "group_recurring_themes", "check_source_quality", "summarize_evidence"),
    "general_conversation": ("understand_question", "select_knowledge_or_tool_path", "compose_grounded_response"),
    "greeting": ("respond_naturally",),
    "empty": ("ask_for_request",),
}

def create_plan(message: str, autonomy: str = "autonomous") -> EnginePlan:
    routed = classify_request(message)
    return EnginePlan(routed.intent, WORKFLOWS.get(routed.intent, WORKFLOWS["general_conversation"]), autonomy)

def check_tool_permission(action: str, risk: str = "read_only", autonomy: str = "autonomous"):
    return authorize_tool(action, risk, autonomy)
