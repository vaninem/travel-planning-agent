"""Read-only hotel pricing from RollingGo's redirect-mode MCP tools."""

from datetime import UTC, datetime
from decimal import Decimal, ROUND_HALF_UP
import json
import os
import re
from time import monotonic
from urllib.parse import parse_qsl, unquote, urlsplit

import httpx

from .amap_mcp import StreamableMCP
from .domain import ProviderError, TripRequest
from .pricing import CNY, _amount, _coordinates, _dict, _distance_km, _items, _text, lodging_scope


ROLLINGGO_URL = "https://mcp.rollinggo.cn/mcp"
ROLLINGGO_NAME = "RollingGo"
STOP_ERRORS = {"http_401", "http_403", "http_429", "version", "protocol", "connection", "deadline"}


def _room_facts(rate: dict, adults: int = 1) -> dict:
    name = _text(rate.get("roomNameCn") or rate.get("roomName"))
    bed_description = _text(rate.get("bedTypeDescription")) or name
    twin = bool(re.search(r"双床|twin|2\s*(?:single|twin|单人床)", bed_description, re.I))
    double = bool(re.search(r"大床|double|queen|king", bed_description, re.I))
    bed = ("twin" if twin else "double") if twin != double else None
    meal_description = _text(rate.get("mealTypeStr")) or name
    breakfast = None
    if re.search(r"不含早|无早|不提供早餐|无餐|不含餐|仅住宿|without breakfast|room only", meal_description, re.I):
        breakfast = False
    elif re.search(r"含早|双早|单早|breakfast included", meal_description, re.I):
        breakfast = True
        meal_amount = rate.get("mealAmount")
        if isinstance(meal_amount, (int, float)):
            breakfast = meal_amount >= adults
        elif "单早" in meal_description and adults > 1:
            breakfast = False
    return {key: value for key, value in {"bed_type": bed, "breakfast": breakfast}.items() if value is not None}


def rollinggo_available() -> bool:
    return bool(os.getenv("ROLLINGGO_API_KEY", "").strip())


class RollingGoPricing:
    def __init__(self, client: httpx.Client):
        self.key = os.getenv("ROLLINGGO_API_KEY", "").strip()
        self.mcp = StreamableMCP(client, ROLLINGGO_URL, service=ROLLINGGO_NAME,
                                 headers={"Authorization": f"Bearer {self.key}"})

    def _booking_url(self, value: object, hotel_id: int, checkin: str, checkout: str) -> str:
        if not isinstance(value, str) or any(ch.isspace() or ch == "\\" for ch in value):
            return ""
        if self.key in unquote(value):
            return ""
        try:
            link = urlsplit(value)
        except ValueError:
            return ""
        if (link.scheme != "https" or link.netloc.lower() not in {"rollinggo.cn", "www.rollinggo.cn"}
                or link.path.rstrip("/") != "/pages/hotel/detail/index"):
            return ""
        expected = {"id": str(hotel_id), "hotelid": str(hotel_id), "checkin": checkin, "checkindate": checkin,
                    "checkout": checkout, "checkoutdate": checkout}
        for name, parameter in parse_qsl(link.query):
            normalized = name.lower().replace("_", "").replace("-", "")
            if normalized in expected and parameter != expected[normalized]:
                return ""
        return value

    def _call(self, name: str, arguments: dict, deadline: float) -> dict:
        for attempt in range(2):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise ProviderError("RollingGo_mcp_deadline", "酒店报价查询超时")
            self.mcp.timeout = min(6.0, remaining)
            try:
                return self.mcp.call_tool(name, arguments)
            except ProviderError as error:
                if attempt or not error.retryable or error.code.endswith("_http_429"):
                    raise

    def hotels(self, request: TripRequest, anchor: dict | None = None) -> list[dict]:
        nights, rooms = lodging_scope(request)
        if not self.key or not 1 <= nights <= 28:
            return []
        checkin, checkout = request.dates()[0], request.dates()[-1]
        adults = min(request.travelers, 2)
        preferences = request.hotel_preferences
        deadline = monotonic() + 25
        search = {
            "originQuery": f"查询{request.city}从{checkin}开始入住{nights}晚的酒店",
            "place": request.city, "placeType": "城市", "size": 10 if request.budget is not None else 5,
            "checkInParam": {"checkInDate": checkin, "stayNights": nights, "adultCount": adults},
        }
        search["originQuery"] += "；住宿要求：" + json.dumps(preferences.model_dump(exclude_defaults=True), ensure_ascii=False)
        if request.notes:
            search["originQuery"] += "；用户补充：" + request.notes
        if preferences.area:
            search.update(place=request.city + " " + preferences.area, placeType="详细地址")
        if preferences.min_stars:
            search["filterOptions"] = {"starRatings": [float(preferences.min_stars), 5.0]}
        tags = {}
        if preferences.nightly_max:
            tags["maxPricePerNight"] = preferences.nightly_max
        if preferences.brand:
            tags["preferredBrands"] = [preferences.brand]
        if tags:
            search["hotelTags"] = tags
        candidate_response = self._call("searchHotels", search, deadline)
        if candidate_response.get("success") is False:
            return []
        candidates = _items(candidate_response.get("hotelInformationList"))[:search["size"]]
        quote_limit = 3
        if request.budget is not None:
            quote_limit = 6
            try:
                higher_tier = self._call("searchHotels", {
                    **search, "filterOptions": {"starRatings": [float(preferences.min_stars or 4), 5.0]},
                }, deadline)
            except ProviderError:
                higher_tier = {}
            premium = _items(higher_tier.get("hotelInformationList"))[:search["size"]]
            target = preferences.nightly_max or request.budget / (nights * rooms)

            def price_distance(row: dict) -> tuple[bool, bool, float]:
                price = _dict(row.get("price"))
                amount = _amount(price.get("lowestPrice")) if price.get("currency") == CNY else None
                if not amount:
                    return True, False, 0
                return False, amount > target, abs(target - amount)

            # Keep options from the original results, then choose other hotels by their indicative rates.
            candidates = candidates[:2] + sorted(premium + candidates[2:], key=price_distance)
        results, unpriced = [], []
        seen = set()
        stop_quotes = False
        anchor_country = _text(anchor.get("country")).lower() if anchor else ""
        for row in candidates:
            identifier, name = row.get("hotelId"), _text(row.get("name") or row.get("nameEn"))
            point = _coordinates({"coordinates": row})
            country = _text(row.get("areaCode")).lower()
            if type(identifier) is not int or identifier <= 0 or identifier in seen or not name or not point:
                continue
            if anchor and (_distance_km(anchor, point) > 75 or (anchor_country and country != anchor_country)):
                continue
            seen.add(identifier)
            source_url = self._booking_url(row.get("bookingUrl"), identifier, checkin, checkout)
            hotel = {"poi_id": f"rollinggo-{identifier}", "name": name, "address": _text(row.get("address")),
                     "city": request.city, "city_code": "", "country": country, "lng": point[0], "lat": point[1],
                     "category": "酒店", "indoor": True, "evidence": "rollinggo", "source_name": ROLLINGGO_NAME}
            stars = _amount(row.get("starRating"))
            hotel["hotel_facts"] = {"stars": stars} if stars is not None and 0 < stars <= 5 else {}
            raw_tags = row.get("tags")
            tags = " ".join(tag for tag in raw_tags if isinstance(tag, str)) if isinstance(raw_tags, list) else ""
            if re.search(r"无停车场|不提供停车", tags):
                hotel["hotel_facts"]["parking"] = False
            elif "停车场" in tags:
                hotel["hotel_facts"]["parking"] = True
            pricing = None
            try:
                if not stop_quotes:
                    pricing = self._quote(identifier, source_url, request, nights, rooms, checkin, checkout, deadline)
            except ProviderError as error:
                stop_quotes = error.code.removeprefix("RollingGo_mcp_") in STOP_ERRORS
            if pricing:
                hotel["hotel_facts"].update(pricing.pop("room_facts", {}))
                results.append({**hotel, "source_url": pricing["source_url"], "pricing": pricing})
            elif source_url:
                unpriced.append({**hotel, "source_url": source_url,
                                 "pricing": {"status": "unknown", "nights": nights, "rooms": rooms}})
            if len(results) == quote_limit:
                break
        return sorted(results, key=lambda hotel: hotel["pricing"]["total"]) if results else unpriced

    def _quote(self, hotel_id: int, search_url: str, request: TripRequest, nights: int, rooms: int,
               checkin: str, checkout: str, deadline: float) -> dict | None:
        double_rooms, single_rooms = divmod(request.travelers, 2)
        nightly = Decimal(0)
        url = ""
        room_notes = []
        selected_facts = []
        room_amounts = []
        for adults, count in ((2, double_rooms), (1, single_rooms)):
            if not count:
                continue
            detail = self._call("getHotelDetail", {
                "hotelId": hotel_id, "dateParam": {"checkInDate": checkin, "checkOutDate": checkout},
                "occupancyParam": {"roomCount": 1, "adultCount": adults},
            }, deadline)
            if (detail.get("success") is not True or detail.get("hotelId") != hotel_id
                    or detail.get("checkIn") != checkin or detail.get("checkOut") != checkout):
                return None
            rates = []
            for rate in _items(detail.get("roomRatePlans")):
                if rate.get("currency") != CNY or rate.get("isOnRequest") is True or rate.get("inventoryCount") == 0:
                    continue
                capacity = _dict(rate.get("roomInfo")).get("maxOccupancy")
                if type(capacity) is int and capacity < adults:
                    continue
                amount = _amount(rate.get("averagePrice"))
                if amount is None and nights == 1:
                    amount = _amount(rate.get("totalPrice"))
                if amount is not None and 0 < amount <= 100_000_000:
                    facts = _room_facts(rate, adults)
                    preferred = request.hotel_preferences
                    checks = ([facts.get("bed_type") == preferred.bed_type if facts.get("bed_type") else None]
                              if preferred.bed_type != "any" else [])
                    if preferred.breakfast:
                        checks.append(facts.get("breakfast"))
                    if preferred.nightly_max is not None:
                        checks.append(amount <= preferred.nightly_max)
                    if preferred.nightly_min is not None:
                        checks.append(amount >= preferred.nightly_min)
                    room_label = " · ".join(part for part in (
                        _text(rate.get("roomNameCn") or rate.get("roomName")),
                        _text(rate.get("bedTypeDescription")), _text(rate.get("mealTypeStr")),
                    ) if part)
                    rates.append((sum(value is False for value in checks), sum(value is None for value in checks),
                                  amount, room_label, facts))
            if not rates:
                return None
            _, _, amount, room_name, facts = min(rates, key=lambda rate: rate[:3])
            selected_facts.append(facts)
            room_amounts.append(amount)
            nightly += Decimal(str(amount)) * count
            if room_name:
                room_notes.append(f"{count} 间{room_name}，每间 {adults} 人")
            url = url or self._booking_url(detail.get("bookingUrl"), hotel_id, checkin, checkout)
        url = url or search_url
        if not url:
            return None
        cents = Decimal("0.01")
        notes = ["按查询到的平均每晚房价估算住宿合计，最终房价以预订页面为准。"]
        if room_notes:
            notes.insert(0, "、".join(room_notes))
        if rooms > 1:
            notes.append("多间房按对应人数的单间报价估算，请到预订页面核对多间库存。")
        room_facts = {key: selected_facts[0][key] for key in selected_facts[0]
                      if all(facts.get(key) == selected_facts[0][key] for facts in selected_facts)}
        return {"status": "quoted", "currency": CNY, "nightly": float(nightly.quantize(cents, rounding=ROUND_HALF_UP)),
                "total": float((nightly * nights).quantize(cents, rounding=ROUND_HALF_UP)), "total_estimated": True,
                "nights": nights, "rooms": rooms, "source_url": url, "source_name": ROLLINGGO_NAME,
                "observed_at": datetime.now(UTC).isoformat(timespec="seconds"), "notes": notes, "room_facts": room_facts,
                "room_nightly_min": min(room_amounts), "room_nightly_max": max(room_amounts)}
