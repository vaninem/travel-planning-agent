"""Rank provider hotel evidence against the traveler's explicit preferences."""

import math

from .budget import lodging_cost
from .domain import TripRequest
from .pricing import lodging_scope


def hotel_query(request: TripRequest) -> str:
    preferences = request.hotel_preferences
    return " ".join(part for part in (preferences.area, preferences.brand, "酒店") if part)


def assess_hotel(request: TripRequest, hotel: dict, *, mode: str) -> dict:
    preferences = request.hotel_preferences
    facts = hotel.get("hotel_facts") or {}
    matched, unverified, mismatches = [], [], []

    def check(label: str, actual: bool | None) -> None:
        target = unverified if actual is None else matched if actual else mismatches
        target.append(label)

    cost = lodging_cost(request, hotel, mode=mode)
    nights, rooms = lodging_scope(request)
    nightly = cost / (nights * rooms) if cost is not None and nights and rooms else None
    quote = hotel.get("pricing") or {}
    highest = quote.get("room_nightly_max", nightly) if nightly is not None else None
    lowest = quote.get("room_nightly_min", nightly) if nightly is not None else None
    if preferences.nightly_max is not None:
        check(f"每间每晚不超过 ¥{preferences.nightly_max:g}",
              None if highest is None else highest <= preferences.nightly_max + 0.001)
    if preferences.nightly_min is not None:
        check(f"每间每晚至少 ¥{preferences.nightly_min:g}",
              None if lowest is None else lowest >= preferences.nightly_min - 0.001)
    stars = facts.get("stars")
    if preferences.min_stars:
        check(f"{preferences.min_stars} 星及以上",
              None if not isinstance(stars, (int, float)) else stars >= preferences.min_stars)
    if preferences.bed_type != "any":
        check("双床房" if preferences.bed_type == "twin" else "大床房",
              None if not facts.get("bed_type") else facts["bed_type"] == preferences.bed_type)
    if preferences.breakfast:
        check("含早餐", facts.get("breakfast"))
    if preferences.parking:
        check("有停车场", facts.get("parking"))
    for key, label in (("area", "区域关键词"), ("brand", "酒店品牌")):
        value = getattr(preferences, key)
        if value:
            text = " ".join(str(hotel.get(field) or "") for field in ("name", "address"))
            actual = facts.get(key)
            check(f"{label} · {value}", True if value.casefold() in text.casefold()
                  else (value.casefold() in str(actual).casefold() if actual else None))
    return {"matched": matched, "unverified": unverified, "mismatches": mismatches,
            "eligible": not mismatches, "nightly_per_room": round(nightly, 2) if nightly is not None else None}


def hotel_rank(request: TripRequest, hotel: dict, *, mode: str, anchor: dict | None = None) -> tuple:
    assessment = assess_hotel(request, hotel, mode=mode)
    facts = hotel.get("hotel_facts") or {}
    stars = facts.get("stars") or 0
    distance = float("inf")
    if anchor and isinstance(hotel.get("lat"), (int, float)) and isinstance(hotel.get("lng"), (int, float)):
        latitude = math.radians((hotel["lat"] + anchor["lat"]) / 2)
        distance = math.hypot((hotel["lng"] - anchor["lng"]) * math.cos(latitude),
                              hotel["lat"] - anchor["lat"]) * 111
    price = assessment["nightly_per_room"]
    priority = request.hotel_preferences.priority
    preference_score = -len(assessment["matched"])
    if priority == "comfort":
        preference_score -= stars
    quality = distance if priority == "location" else price or 0
    return (len(assessment["mismatches"]), len(assessment["unverified"]), price is None,
            preference_score, quality)


def describe_hotel(request: TripRequest, hotel: dict, *, mode: str) -> dict:
    match = assess_hotel(request, hotel, mode=mode)
    reasons = {"balanced": "综合住宿要求与可查价格选择", "value": "优先匹配要求且价格较低的住宿",
               "comfort": "优先匹配房型、设施和酒店星级", "location": "优先匹配住宿区域并靠近行程地点"}
    return {**hotel, "preference_match": {**match, "reason": reasons[request.hotel_preferences.priority]}}
