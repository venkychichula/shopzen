"""Fast deterministic request classification; model output is never treated as fact."""
from dataclasses import dataclass
import re

@dataclass(frozen=True)
class IntentResult:
    intent: str
    confidence: float
    entities: dict
    reason: str

GREETING = {"hi", "hello", "hey", "hii", "hiii", "good morning", "good afternoon", "good evening"}

def classify_request(message: str) -> IntentResult:
    text = re.sub(r"\\s+", " ", str(message or "").strip().lower())
    if not text:
        return IntentResult("empty", 1.0, {}, "empty input")
    if re.sub(r"[^a-z ]", "", text).strip() in GREETING:
        return IntentResult("greeting", 1.0, {}, "exact greeting match")
    if re.search(r"\\b(compare|comparison|versus|vs)\\b", text):
        return IntentResult("product_comparison", 0.96, {}, "comparison phrase")
    if re.search(r"\\b(price|cost|cheapest|discount|deal|under|below)\\b", text):
        return IntentResult("price_research", 0.88, {}, "price-related phrase")
    if re.search(r"\\b(review|reviews|pros and cons|reliable|trustworthy)\\b", text):
        return IntentResult("review_research", 0.86, {}, "review-related phrase")
    if re.search(r"\\b(buy|shopping|shop|recommend|suggest|find|looking for|need|want)\\b", text):
        return IntentResult("shopping_discovery", 0.82, {}, "shopping action phrase")
    return IntentResult("general_conversation", 0.60, {}, "default conversational route")
