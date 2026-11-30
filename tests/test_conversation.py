"""Conversation entry points, persisted retries, and preference-aware hotel selection."""

from datetime import date
import uuid

from fastapi.testclient import TestClient
import httpx
import pytest

from travel_agent.api import create_app
from travel_agent.conversation import ConversationTurn, advance_conversation, initial_conversation
from travel_agent.domain import ProviderError, TripRequest
from travel_agent.hotels import assess_hotel
from travel_agent.planner import PlanningSession, PlanCheck
from travel_agent.queue import SQLiteSignal
from travel_agent.rollinggo import RollingGoPricing


@pytest.fixture
def offline_conversation(monkeypatch):
    monkeypatch.setattr("travel_agent.conversation.today", lambda: date(2026, 11, 29))

    def unavailable(*_args):
        raise ProviderError("model_unavailable", "offline")

    monkeypatch.setattr("travel_agent.conversation._model_extract", unavailable)


def answer(current, text="", choices=()):
    return advance_conversation(current, ConversationTurn(
        revision=current["revision"], message_id=uuid.uuid4().hex, message=text,
        question_id=current["question"]["id"] if current["question"] else None, choices=list(choices),
    ))


def test_rich_first_message_extracts_requirements_without_inventing_budget(offline_conversation):
    current = {"revision": 0, **initial_conversation()}
    result = answer(current, "我想去杭州玩三天，两个人，住西湖附近的双床房，每晚500元")
    assert result["draft"]["city"] == "杭州"
    assert result["draft"]["days"] == 3 and result["draft"]["travelers"] == 2
    assert "budget" not in result["draft"] and "start_date" not in result["draft"]
    assert result["question"]["id"] == "start_date"
    assert result["draft"]["hotel_preferences"]["bed_type"] == "twin"
    assert result["draft"]["hotel_preferences"]["area"] == "西湖"
    assert result["draft"]["hotel_preferences"]["nightly_max"] == 500
    assert result["draft"]["hotel"] is True


def test_model_extract_normalizes_types_and_keeps_unanswered_hotel_questions(monkeypatch):
    monkeypatch.setattr("travel_agent.conversation._model_extract", lambda *_: {
        "city": "Seattle", "days": "3", "hotel_preferences": {"bed_type": "twin"},
    })
    result = answer({"revision": 0, **initial_conversation()}, "想去西雅图，玩3天，双床房")
    assert result["draft"]["days"] == 3
    assert result["draft"]["hotel_preferences"] == {"bed_type": "twin"}
    assert result["question"]["id"] == "start_date"


def test_selection_overrides_model_and_rejects_contradictory_beds(offline_conversation):
    state = {"revision": 0, **initial_conversation()}
    state["draft"] = {"city": "杭州", "start_date": "2026-12-05", "days": 3, "travelers": 2,
                      "budget": 4000, "interests": ["美食"], "transport": "transit", "hotel": True,
                      "hotel_preferences": {"nightly_max": 500, "priority": "comfort"}}
    state["question"] = {"id": "hotel_details"}
    with pytest.raises(ValueError):
        answer(state, choices=("double", "twin"))
    result = answer(state, choices=("twin", "breakfast"))
    assert result["ready"]
    assert result["request"]["hotel_preferences"]["bed_type"] == "twin"
    assert result["request"]["hotel_preferences"]["breakfast"] is True
    assert result["request"]["meals_per_person_day"] == 120


def test_api_conversation_survives_reload_and_confirmation_is_idempotent(tmp_path, offline_conversation):
    app = create_app(database=tmp_path / "chat.sqlite3", queue=SQLiteSignal())
    with TestClient(app) as client:
        current = client.post("/api/conversations").json()
        identifier = current["id"]

        def send(text="", choices=()):
            nonlocal current
            data = {"revision": current["revision"], "message_id": uuid.uuid4().hex, "message": text,
                    "question_id": current["question"]["id"] if current["question"] else None, "choices": list(choices)}
            response = client.post(f"/api/conversations/{identifier}/messages", json=data)
            assert response.status_code == 200, response.text
            current = response.json()
            replay = client.post(f"/api/conversations/{identifier}/messages", json=data)
            assert replay.json() == current
            assert client.get(f"/api/conversations/{identifier}").json() == current
            return data

        first = send("我想去上海玩3天，2人，预算4000，2026-12-05出发")
        assert current["question"]["id"] == "interests"
        send(choices=("美食", "博物馆"))
        send(choices=("transit",))
        send(choices=("yes",))
        send(choices=("500",))
        send(choices=("comfort",))
        send(choices=("twin", "breakfast"))
        assert current["ready"]
        url = f"/api/conversations/{identifier}/plan"
        body = {"revision": current["revision"], "mode": "fixture"}
        created = client.post(url, json=body)
        assert created.status_code == 202, created.text
        assert client.post(url, json=body).json()["id"] == created.json()["id"]
        assert len(client.get("/api/jobs").json()["jobs"]) == 1
        assert client.get(f"/api/conversations/{identifier}").json()["job_id"] == created.json()["id"]
        stale = {**first, "message_id": uuid.uuid4().hex}
        assert client.post(f"/api/conversations/{identifier}/messages", json=stale).status_code == 409
        send("每晚800元")
        assert current["draft"]["hotel_preferences"]["nightly_max"] == 800
        assert current["job_id"] is None
        assert client.post(url, json=body).status_code == 409


def test_hotel_preference_filters_survive_budget_optimization():
    request = TripRequest(city="上海", start_date="2026-12-05", days=3, travelers=4, budget=4000,
                          hotel_preferences={"nightly_max": 500, "bed_type": "twin", "breakfast": True})
    place = {"poi_id": "p", "name": "公园", "lng": 121.48, "lat": 31.23}
    hotels = [
        {**place, "poi_id": "cheap", "hotel_facts": {"bed_type": "double", "breakfast": False},
         "pricing": {"status": "quoted", "currency": "CNY", "total": 720}},
        {**place, "poi_id": "match", "hotel_facts": {"bed_type": "twin", "breakfast": True},
         "pricing": {"status": "quoted", "currency": "CNY", "total": 1800}},
        {**place, "poi_id": "expensive", "hotel_facts": {"bed_type": "twin", "breakfast": True},
         "pricing": {"status": "quoted", "currency": "CNY", "total": 2400}},
    ]
    session = PlanningSession(request, {"places": {"p": place}, "hotels": {h["poi_id"]: h for h in hotels}},
                              mode="live", strategy="fixed", client=None, exchange=None)
    assert session.hotel_candidate()["poi_id"] == "match"
    result = session.fit_budget(PlanCheck([{"date": day, "legs": [], "stops": []} for day in request.dates()], hotels[0], []))
    assert result.hotel["poi_id"] == "match"
    assert assess_hotel(request, hotels[2], mode="live")["nightly_per_room"] == 600
    assert assess_hotel(request, hotels[2], mode="live")["eligible"] is False
    mixed_quote = {**hotels[1], "pricing": {**hotels[1]["pricing"], "room_nightly_max": 700}}
    assert assess_hotel(request, mixed_quote, mode="live")["eligible"] is False
    unknown = assess_hotel(request, {**place, "poi_id": "unknown"}, mode="live")
    assert not unknown["matched"] and len(unknown["unverified"]) == 3


def test_rollinggo_selects_matching_rate_and_sends_budget_and_brand(monkeypatch):
    monkeypatch.setenv("ROLLINGGO_API_KEY", "test")
    request = TripRequest(city="上海", start_date="2026-12-05", days=2, travelers=2,
                          hotel_preferences={"nightly_max": 600, "brand": "希尔顿", "bed_type": "twin", "breakfast": True})
    calls = []

    def tool(_self, name, args, _deadline):
        calls.append((name, args))
        url = "https://rollinggo.cn/pages/hotel/detail/index?id=12"
        if name == "searchHotels":
            return {"success": True, "hotelInformationList": [
                {"hotelId": 12, "name": "测试酒店", "latitude": 31.23, "longitude": 121.48, "bookingUrl": url,
                 "tags": ["免费停车场"]},
            ]}
        return {"success": True, "hotelId": 12, "bookingUrl": url, "checkIn": "2026-12-05", "checkOut": "2026-12-06",
                "roomRatePlans": [{"roomNameCn": "大床房无早", "currency": "CNY", "averagePrice": 200},
                                  {"roomName": "普通双人间", "bedTypeDescription": "2 单人床",
                                   "mealTypeStr": "含早餐", "mealAmount": 1, "currency": "CNY", "averagePrice": 300},
                                  {"roomName": "标准房", "bedTypeDescription": "2 单人床",
                                   "mealTypeStr": "含早餐", "mealAmount": 2, "currency": "CNY", "averagePrice": 450}]}

    monkeypatch.setattr(RollingGoPricing, "_call", tool)
    with httpx.Client() as client:
        hotel, = RollingGoPricing(client).hotels(request)
    assert hotel["pricing"]["nightly"] == 450
    assert hotel["hotel_facts"] == {"bed_type": "twin", "breakfast": True, "parking": True}
    assert calls[0][1]["hotelTags"] == {"maxPricePerNight": 600, "preferredBrands": ["希尔顿"]}
