"""Deterministic requirement extraction for ShopZen 2.0.

This module is deliberately independent of the LLM and web-search providers.
It extracts facts explicitly stated by a shopper, preserves conversation state,
and identifies genuinely missing fields. Unknown values remain None.
"""
from __future__ import annotations

import re
from typing import Any

CATEGORY_KEYWORDS = {
    "laptop": ("laptop", "notebook", "macbook"),
    "smartphone": ("phone", "smartphone", "mobile", "iphone"),
    "tablet": ("tablet", "ipad"),
    "earbuds": ("earbuds", "earphones", "airpods", "tws"),
    "headphones": ("headphones", "headset"),
    "smartwatch": ("smartwatch", "smart watch", "watch"),
    "television": ("tv", "television"),
    "camera": ("camera", "dslr", "mirrorless"),
    "shoes": ("shoes", "sneakers", "trainers"),
}

USE_CASE_KEYWORDS = {
    "coding": ("coding", "programming", "software development", "developer"),
    "gaming": ("gaming", "games", "play games"),
    "college": ("college", "student", "university", "classes"),
    "photography": ("photography", "camera quality", "photos"),
    "content_creation": ("content creation", "video editing", "editing"),
    "office": ("office", "work", "productivity"),
    "travel": ("travel", "travelling", "portable"),
}

PRIORITY_KEYWORDS = {
    "performance": ("performance", "fast", "powerful", "processor"),
    "battery": ("battery", "battery life", "backup"),
    "camera": ("camera", "photo quality", "video quality"),
    "display": ("display", "screen"),
    "value": ("value for money", "best value", "worth the money"),
    "lightweight": ("lightweight", "light weight", "portable"),
    "durability": ("durable", "durability", "build quality"),
}

def normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").lower()).strip()

def extract_budget(text: str) -> dict[str, int | None]:
    """Extract an explicitly stated INR budget.

    Supports ₹70,000, Rs. 70k, 70 thousand, under 70k and between 50k and 70k.
    """
    t = normalize_text(text).replace(",", "")
    currency = r"(?:₹|rs\.?\s*|inr\s*)?"
    number = r"(\d+(?:\.\d+)?)\s*(k| thousand| lakh| lac)?"

    between = re.search(
        currency + number + r"\s*(?:to|and|-)\s*" + currency + number, t
    )
    if between:
        low = _to_rupees(between.group(1), between.group(2))
        high = _to_rupees(between.group(3), between.group(4))
        return {"budget_min": min(low, high), "budget_max": max(low, high)}

    match = re.search(currency + number, t)
    if not match:
        return {"budget_min": None, "budget_max": None}

    amount = _to_rupees(match.group(1), match.group(2))
    if re.search(r"\b(?:under|below|less than|max(?:imum)?|upto|up to|within)\b", t):
        return {"budget_min": None, "budget_max": amount}
    if re.search(r"\b(?:above|over|more than|at least|min(?:imum)?)\b", t):
        return {"budget_min": amount, "budget_max": None}
    if re.search(r"\b(?:around|approximately|approx|about)\b", t):
        return {"budget_min": round(amount * 0.9), "budget_max": round(amount * 1.1)}
    # A currency-prefixed amount is a stated budget; a bare number is ambiguous.
    if re.search(r"(?:₹|\brs\.?\s*|\binr\s*|\bbudget\b)", t):
        return {"budget_min": None, "budget_max": amount}
    return {"budget_min": None, "budget_max": None}

def _to_rupees(value: str, unit: str | None) -> int:
    amount = float(value)
    unit = (unit or "").strip()
    if unit == "k":
        amount *= 1_000
    elif unit in ("thousand",):
        amount *= 1_000
    elif unit in ("lakh", "lac"):
        amount *= 100_000
    return int(amount)

def extract_requirements(message: str) -> dict[str, Any]:
    """Extract only facts supported by the current user message."""
    text = normalize_text(message)
    category = None
    for name, words in CATEGORY_KEYWORDS.items():
        if any(re.search(r"\b" + re.escape(word) + r"\b", text) for word in words):
            category = name
            break

    use_cases = [
        key for key, words in USE_CASE_KEYWORDS.items()
        if any(word in text for word in words)
    ]
    priorities = [
        key for key, words in PRIORITY_KEYWORDS.items()
        if any(word in text for word in words)
    ]

    brand = None
    brands = ("apple", "samsung", "oneplus", "xiaomi", "redmi", "realme",
              "vivo", "oppo", "iqoo", "poco", "asus", "acer", "lenovo",
              "hp", "dell", "msi", "boat", "jbl", "sony", "nike", "adidas")
    for candidate in brands:
        if re.search(r"\b" + re.escape(candidate) + r"\b", text):
            brand = candidate
            break

    budget = extract_budget(text)
    return {
        "category": category,
        "budget_min": budget["budget_min"],
        "budget_max": budget["budget_max"],
        "use_cases": use_cases,
        "priorities": priorities,
        "brand": brand,
        "raw_request": message.strip(),
    }

def merge_requirements(previous: dict[str, Any] | None,
                       extracted: dict[str, Any]) -> dict[str, Any]:
    """Merge new explicit facts without erasing previously known requirements."""
    result = dict(previous or {})
    for key, value in extracted.items():
        if value is None or value == "" or value == []:
            continue
        if key in ("use_cases", "priorities"):
            result[key] = list(dict.fromkeys((result.get(key) or []) + value))
        else:
            result[key] = value
    return result

def missing_requirements(profile: dict[str, Any]) -> list[str]:
    """Return fields worth clarifying; budget is not mandatory for every search."""
    missing = []
    if not profile.get("category"):
        missing.append("category")
    if profile.get("category") in ("laptop", "smartphone", "tablet") and not profile.get("use_cases") and not profile.get("priorities"):
        missing.append("primary_use_or_priority")
    return missing
