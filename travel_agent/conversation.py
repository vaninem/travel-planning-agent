"""Collect trip requirements conversationally, then hand a confirmed request to the job queue."""

from copy import deepcopy
from datetime import datetime, timedelta
import json
import logging
import re
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .domain import DEFAULT_MEALS_PER_PERSON_DAY, ProviderError, TripRequest
from .providers import ChatCompletionsModel
from .store import JobConflict


logger = logging.getLogger(__name__)


class ConversationTurn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    revision: int = Field(ge=0)
    message_id: str = Field(min_length=1, max_length=80)
    message: str = Field(default="", max_length=2_000)
    question_id: str | None = Field(default=None, max_length=40)
    choices: list[str] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def has_answer(self):
        if not self.message and not self.choices:
            raise ValueError("请输入需求或选择一个回答")
        return self


def today():
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def _questions(draft: dict) -> list[tuple]:
    questions = [
        ("city", "这次想去哪个城市？也可以一起告诉我日期、人数和想怎么玩。", [], False),
        ("start_date", "打算哪天出发？可以选日期，也可以直接说“下周六”。",
         [("tomorrow", "明天", (today() + timedelta(days=1)).isoformat()),
          ("saturday", "下周六", (today() + timedelta(days=12 - today().weekday())).isoformat())], False),
        ("days", "准备玩几天？", [("2", "2 天", 2), ("3", "3 天", 3), ("5", "5 天", 5), ("7", "7 天", 7)], False),
        ("travelers", "这趟一共几个人？我会按全团人数核算预算和住宿。",
         [("1", "1 人", 1), ("2", "2 人", 2), ("3", "3 人", 3), ("4", "4 人", 4)], False),
        ("budget", "全团总预算是多少？包含住宿、餐饮、门票和市内交通，往返目的地的交通另计。",
         [("2000", "¥2,000", 2000), ("4000", "¥4,000", 4000), ("8000", "¥8,000", 8000), ("none", "暂不设上限", None)], False),
        ("interests", "更想体验哪些内容？可以多选，也可以说说必去的地方。",
         [(value, value, value) for value in ("经典地标", "美食", "博物馆", "自然风光", "亲子", "艺术")], True),
        ("transport", "在当地主要怎么出行？",
         [("transit", "公共交通", "transit"), ("driving", "驾车", "driving"), ("walking", "步行", "walking")], False),
    ]
    if draft.get("days", 2) > 1:
        questions.append(("hotel", "需要我一起安排酒店吗？",
                          [("yes", "需要推荐酒店", True), ("no", "已有住宿", False)], False))
        if draft.get("hotel") is True:
            questions.extend([
                ("hotel_budget", "每间房每晚最多接受多少钱？这是酒店上限，仍会遵守全团总预算。",
                 [("300", "¥300 以内", 300), ("500", "¥500 以内", 500), ("800", "¥800 以内", 800),
                  ("none", "按总预算安排", None)], False),
                ("hotel_priority", "挑酒店时，你最在意什么？",
                 [("balanced", "综合均衡", "balanced"), ("value", "性价比", "value"),
                  ("comfort", "住得舒适", "comfort"), ("location", "位置方便", "location")], False),
                ("hotel_details", "酒店还有哪些要求？可多选，区域或品牌也可以直接输入，例如“住静安寺附近，想要希尔顿双床房”。",
                 [("double", "大床房", {"bed_type": "double"}), ("twin", "双床房", {"bed_type": "twin"}),
                  ("breakfast", "含早餐", {"breakfast": True}), ("parking", "有停车场", {"parking": True}),
                  ("stars4", "4 星及以上", {"min_stars": 4}), ("none", "没有其他要求", {})], True),
            ])
    return questions


def question_for(draft: dict, answered: list[str]) -> dict | None:
    preferences = draft.get("hotel_preferences") or {}
    for identifier, prompt, choices, multiple in _questions(draft):
        present = identifier in draft
        if identifier == "hotel_budget":
            present = "nightly_max" in preferences
        elif identifier == "hotel_priority":
            present = "priority" in preferences
        elif identifier == "hotel_details":
            present = identifier in answered
        if not present:
            return {"id": identifier, "prompt": prompt, "multiple": multiple,
                    "choices": [{"id": key, "label": label} for key, label, _ in choices]}
    return None


def _validated_draft(draft: dict, patch: dict) -> dict:
    allowed = set(TripRequest.model_fields)
    if set(patch) - allowed:
        raise ValueError("无法识别的旅行条件")
    result = {**draft, **patch}
    if "hotel_preferences" in patch:
        if not isinstance(patch["hotel_preferences"], dict):
            raise ValueError("酒店要求必须是对象")
        result["hotel_preferences"] = {**draft.get("hotel_preferences", {}), **patch["hotel_preferences"]}
    normalized = TripRequest.model_validate({"city": "待定", "start_date": today(), "days": 2, **result}).model_dump(mode="json")
    partial = {key: normalized[key] for key in result}
    if "hotel_preferences" in result:
        partial["hotel_preferences"] = {key: normalized["hotel_preferences"][key] for key in result["hotel_preferences"]}
    return partial


def _local_extract(text: str, draft: dict, question: dict | None) -> dict:
    patch = {}
    if match := re.search(r"(\d{4}-\d{1,2}-\d{1,2})", text):
        patch["start_date"] = match[1]
    elif "明天" in text:
        patch["start_date"] = (today() + timedelta(days=1)).isoformat()
    elif "后天" in text:
        patch["start_date"] = (today() + timedelta(days=2)).isoformat()
    elif "下周六" in text:
        patch["start_date"] = (today() + timedelta(days=12 - today().weekday())).isoformat()
    for field, pattern in (("days", r"(\d+)\s*天"), ("travelers", r"(\d+)\s*(?:个人|人)")):
        if match := re.search(pattern, text):
            patch[field] = int(match[1])
    numbers = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7}
    for field, unit in (("days", "天"), ("travelers", "人")):
        if match := re.search(r"([一二两三四五六七])(?:个)?" + unit, text):
            patch[field] = numbers[match[1]]
    if match := re.search(r"(?:去|到|目的地[是为：:]?)\s*([\u4e00-\u9fff]{2,8}?)(?:玩|旅游|旅行|出差|[，,。\s\d]|$)", text):
        patch["city"] = match[1]
    if match := re.search(r"(?:总预算|预算)\s*(\d+(?:\.\d+)?)(万|千)?", text):
        patch["budget"] = float(match[1]) * {"万": 10000, "千": 1000, None: 1}[match[2]]
    preferences = {}
    if match := re.search(r"(?:每晚|一晚|每间每晚)[^\d]{0,5}(\d+(?:\.\d+)?)", text):
        preferences["nightly_max"] = float(match[1])
    if "双床" in text:
        preferences["bed_type"] = "twin"
    elif "大床" in text:
        preferences["bed_type"] = "double"
    if match := re.search(r"(?:住|酒店在|酒店选)([^，,。；;]{2,35}?)附近", text):
        preferences["area"] = match[1]
    for brand in ("希尔顿", "万豪", "全季", "亚朵", "如家", "汉庭", "洲际"):
        if brand in text:
            preferences["brand"] = brand
            break
    if match := re.search(r"([1-5一二三四五])星", text):
        preferences["min_stars"] = numbers.get(match[1], int(match[1]) if match[1].isdigit() else 1)
    if "早餐" in text or "含早" in text:
        preferences["breakfast"] = not bool(re.search(r"不(?:需要|要|含).{0,2}早", text))
    if "停车" in text:
        preferences["parking"] = not bool(re.search(r"不(?:需要|要).{0,2}停车", text))
    for keyword, value in (("舒适", "comfort"), ("性价比", "value"), ("位置方便", "location"), ("均衡", "balanced")):
        if keyword in text:
            preferences["priority"] = value
    if preferences:
        patch["hotel_preferences"] = preferences
    if re.search(r"不需要.{0,3}酒店|已有住宿|不用.{0,3}酒店", text):
        patch["hotel"] = False
    elif "酒店" in text or any(key in preferences for key in ("nightly_max", "bed_type", "brand", "min_stars")):
        patch["hotel"] = True
    interests = [value for value in ("经典地标", "美食", "博物馆", "自然风光", "亲子", "艺术")
                 if value in text and not re.search(r"不(?:想|要|去|喜欢|爱|考虑){0,3}" + value, text)]
    if interests:
        patch["interests"] = interests
    for keyword, value in (("公共交通", "transit"), ("地铁", "transit"), ("开车", "driving"), ("驾车", "driving"), ("步行", "walking")):
        if keyword in text:
            patch["transport"] = value
    if question:
        field = question["id"]
        if field == "city" and not patch.get("city") and re.fullmatch(r"[\w\u4e00-\u9fff ·.-]{2,40}", text):
            patch["city"] = text
        elif field in {"days", "travelers", "budget"} and re.fullmatch(r"\d+(?:\.\d+)?", text):
            patch[field] = float(text) if field == "budget" else int(text)
        elif field == "budget" and re.search(r"不限|没.*上限|不设", text):
            patch["budget"] = None
        elif field == "interests" and "interests" not in patch:
            patch["interests"] = [part.strip() for part in re.split(r"[，,、]", text) if part.strip()]
        elif field == "hotel_budget":
            if match := re.search(r"^(\d+(?:\.\d+)?)(?:元|以内|左右|以下|每晚|一晚)*$", text):
                patch.setdefault("hotel_preferences", {})["nightly_max"] = float(match[1])
            elif re.search(r"不限|按总预算|没.*上限", text):
                patch.setdefault("hotel_preferences", {})["nightly_max"] = None
        elif field == "hotel_priority":
            for keyword, value in (("舒适", "comfort"), ("性价比", "value"), ("位置", "location"), ("均衡", "balanced")):
                if keyword in text:
                    patch.setdefault("hotel_preferences", {})["priority"] = value
        elif field == "hotel" and re.search(r"不需要|已有|不用", text):
            patch["hotel"] = False
        elif field == "hotel" and re.search(r"需要|推荐|安排", text):
            patch["hotel"] = True
        elif field == "transport":
            for keyword, value in (("公共交通", "transit"), ("地铁", "transit"), ("开车", "driving"), ("驾车", "driving"), ("步行", "walking")):
                if keyword in text:
                    patch["transport"] = value
    return patch


def _model_extract(text: str, draft: dict, messages: list[dict], question: dict | None) -> dict:
    schema = TripRequest.model_json_schema()
    instruction = (
        "你是旅行需求收集助手。只输出JSON对象，包含用户本轮明确提供或修改的字段，字段结构参考schema。"
        "不要填写猜测值，不要替用户选择预算、出发日期、人数或酒店偏好。"
        "budget是全团人民币预算，hotel_preferences.nightly_max是每间每晚人民币上限。"
        "用户未给日期时不要使用今天，明确相对日期时按提供的当前日期计算。"
        "用户说已有住宿则hotel=false。地区和品牌写hotel_preferences.area与brand。"
        "“没有其他要求”返回空对象。“四星以上”是min_stars=4。"
        "保留用户明确的舒适、安静、亲子等要求到notes。\n"
        + json.dumps({"today": today().isoformat(), "current": draft, "question": question, "schema": schema}, ensure_ascii=False)
    )
    history = [{"role": item["role"], "content": item["content"]} for item in messages[-8:]]
    with httpx.Client(timeout=18, trust_env=False) as client:
        reply = ChatCompletionsModel(client).complete({
            "messages": [{"role": "system", "content": instruction}, *history, {"role": "user", "content": text}],
            "temperature": 0, "response_format": {"type": "json_object"},
        })
    content = (reply.get("content") or "").strip()
    content = re.sub(r"^\x60{3}(?:json)?\s*|\s*\x60{3}$", "", content)
    patch = json.loads(content)
    if not isinstance(patch, dict):
        raise ValueError("旅行条件必须是对象")
    return patch


def initial_conversation() -> dict:
    question = question_for({}, [])
    return {"draft": {}, "answered": [], "question": question, "ready": False, "request": None,
            "messages": [{"role": "assistant", "content": "告诉我这次旅行的想法，我会补问还缺少的信息，再按你的要求挑选酒店。\n" + question["prompt"]}]}


def advance_conversation(current: dict, turn: ConversationTurn) -> dict:
    if current["revision"] != turn.revision:
        raise JobConflict("对话已更新，请加载最新消息后重试。")
    draft = deepcopy(current["draft"])
    answered = list(current["answered"])
    question = question_for(draft, answered)
    label = turn.message
    patch = {}
    if turn.choices:
        if not question or turn.question_id != question["id"]:
            raise JobConflict("这个问题已更新，请回答最新问题。")
        options = next(item[2] for item in _questions(draft) if item[0] == question["id"])
        selected = {key: (text, value) for key, text, value in options if key in turn.choices}
        if (len(selected) != len(turn.choices) or (not question["multiple"] and len(selected) != 1)
                or ("none" in selected and len(selected) > 1) or {"double", "twin"} <= selected.keys()):
            raise ValueError("请选择有效的回答，房型和“没有其他要求”不能同时选择。")
        label = "、".join(text for text, _ in selected.values()) + ("；" + turn.message if turn.message else "")
        identifier = question["id"]
        values = [value for _, value in selected.values()]
        if identifier == "hotel_details":
            patch = {"hotel_preferences": {key: value for option in values for key, value in option.items()}}
        elif identifier in {"hotel_budget", "hotel_priority"}:
            field = "nightly_max" if identifier == "hotel_budget" else "priority"
            patch = {"hotel_preferences": {field: values[0]}}
        else:
            patch = {identifier: values if question["multiple"] else values[0]}
        answered.append(identifier)

    if turn.message:
        extracted = _local_extract(turn.message, draft, question)
        try:
            model_patch = _model_extract(turn.message, draft, current["messages"], question)
            extracted = _validated_draft(extracted, model_patch)
        except (ProviderError, httpx.HTTPError, ValueError, ValidationError) as error:
            logger.warning("Conversation extraction used local rules (%s)",
                           error.code if isinstance(error, ProviderError) else type(error).__name__)
        # Selection buttons retain their exact meaning when free text accompanies them.
        if "hotel_preferences" in extracted and "hotel_preferences" in patch:
            extracted["hotel_preferences"].update(patch["hotel_preferences"])
        extracted.update({key: value for key, value in patch.items() if key != "hotel_preferences"})
        patch = {**patch, **extracted}
        if question and question["id"] == "hotel_details":
            answered.append("hotel_details")
        notes = (draft.get("notes", "") + "\n" + turn.message).strip()
        patch["notes"] = notes[-1000:]
    draft = _validated_draft(draft, patch)
    if draft.get("start_date") and datetime.fromisoformat(str(draft["start_date"])).date() < today():
        raise ValueError("出发日期已经过去，请选择今天或之后的日期。")
    question = question_for(draft, answered)
    request = None
    if question is None:
        request = TripRequest.model_validate({"meals_per_person_day": DEFAULT_MEALS_PER_PERSON_DAY,
                                             "hotel": draft.get("days", 2) > 1, **draft}).payload()
    reply = question["prompt"] if question else "需求整理好了。你可以确认下方信息并开始规划，也可以继续说出想调整的要求。"
    return {"draft": draft, "answered": list(dict.fromkeys(answered)), "question": question,
            "ready": question is None, "request": request,
            "messages": [*current["messages"], {"role": "user", "content": label}, {"role": "assistant", "content": reply}]}
