import json
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from time import monotonic
from typing import TypedDict

import requests
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from pydantic import ValidationError

from .config import ROOT, Settings
from .domain import KST, MODE_NAMES, UNSPECIFIC_PLACES, WEEKDAYS, Draft, Plan, Route, UserError, make_plan, planned_entries, travel_overlaps_meal
from .korean_time import KOREAN_HOURS, TIME_PATTERN, arrival_edit, clock_parts, clock_value, date_mentions, mentioned_times, resolve_date, resolve_period, simple_datetime_edit
from .providers import GoogleCalendar, lookup_route

SAMPLE_REQUEST = "내일 14:00~15:00 팀 발표. 대중교통으로 갈 거고 발표 준비도 필요해."
SAMPLE_ROUTE = "출발지: 오산역 / 목적지: 수원역"
TOOL_NAME = "update_schedule_draft"
PROMPT_PATH = ROOT / "prompts" / "schedule_agent.txt"
GROQ_PROMPT_PATH = ROOT / "prompts" / "schedule_agent_groq.txt"
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"

TRAVEL_WORDS = {
    "TRANSIT": ("대중교통", "버스", "기차", "열차", "지하철", "전철", "ktx", "srt"),
    "DRIVE": ("자동차", "차로", "자차", "운전", "택시"),
    "WALK": ("도보", "걸어"),
    "BICYCLE": ("자전거",),
    "NONE": ("이동 없음", "이동 안", "이동 필요 없", "집에서", "온라인", "화상", "줌"),
}
DURATION_PATTERN = re.compile(
    r"(?:소요(?:\s*시간)?[ :이은는]*([0-9]{1,3})(?:\s*분)?|([0-9]{1,3})\s*분\s*(?:정도\s*)?(?:걸려|걸립|걸린대|걸렸|소요돼))"
)
MEAL_QUESTION = "이동이 식사 시간과 겹쳐요. 출발 전이나 도착 후에 식사할까요? 생략해도 돼요."
REMINDER_LABEL = re.compile(r"(?:알림|리마인드|알려)(?:만|은|을)?\s*")
REMINDER_OFFSET = re.compile(r"(\d{1,3})\s*(시간|분)\s*(?:전|앞)")
BUFFER_PATTERN = re.compile(r"(\d{1,3})\s*분\s*(?:정도\s*)?(?:여유|일찍)")
HOME_TRIP = re.compile(r"(본가|고향|기숙사)(?:에|로)?\s*(?:내려가|올라가|이동|갈\s*(?:거|게|래|예정)|가(?:요|려고|겠|는|고|기로|야|[.!?\s]|$))")
TRIP_INTENT = re.compile(r"^(?:나(?:는)?\s+)?([가-힣A-Za-z\d][가-힣A-Za-z\d -]{0,30}?)\s*(?:로\s+|에\s+|\s+)여행(?:을)?\s*(?:가|갈)")
VISIT_REQUEST = re.compile(
    r"^(?:[가-힣A-Za-z\d -]{1,30}\s+(?:가서|가면)\s+)?"
    r"([가-힣A-Za-z\d][가-힣A-Za-z\d -]{0,50}?)\s*(?:에\s+|로\s+|\s+)"
    r"(?:가는|방문(?:하는)?|관람(?:하는)?|들르는)\s+일정(?:을)?\s*(?:추가|등록|넣어|잡아)"
)
ORIGIN_REPLY = re.compile(
    r"^(?:나는?\s+)?([가-힣A-Za-z\d][가-힣A-Za-z\d .-]{0,40}?)\s*에서"
    r"(?=\s*(?:$|[.!?,]|출발|가|대중교통|버스|기차|지하철|전철|자차|자동차|차로|택시|도보|걸어|자전거))"
)
TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": ["new", "answer", "edit", "followup", "unclear"]},
        "topic_evidence": {"type": "string", "description": "intent=new일 때만 현재 발화에서 독립된 행동을 나타내는 원문 구절"},
        "kind": {"type": "string", "enum": ["activity", "movement", "destination_activity", "alarm"]},
        "complex_plan": {"type": "boolean"},
        "group": {"type": "boolean"},
        "title": {"type": "string", "description": "독립 일정의 구체적인 활동명. 예: 친구와 식사, 팀 발표"},
        **{key: {"type": "string"} for key in ("date", "start", "end")},
        "origin": {"type": "string", "description": "명시된 출발지"},
        "destination": {"type": "string", "description": "명시된 도착지 또는 현지 활동 장소. 원문 지명으로 보낸다."},
        "end_date": {"type": "string", "description": "종료 날짜. 다음 날 종료라면 기존 시작 날짜와 다른 날짜다."},
        "arrival_target": {"type": "string", "description": "사용자가 확정한 HH:MM. '1시'처럼 오전·오후가 미정이면 이 필드를 보내지 않는다."},
        "basis": {"type": "string", "enum": ["event", "departure", "arrival"]},
        "travel": {"type": "string", "enum": list(TRAVEL_WORDS)},
        "manual_minutes": {"type": "integer"},
        "meal": {"type": "string", "enum": ["before_departure", "after_arrival", "none"],
                 "description": "직전에 이동이 식사 시간과 겹친다고 물었을 때 사용자가 선택한 식사 시점"},
        "arrival_buffer": {"type": "integer"},
        "reminder": {"type": "integer"},
        "tasks": {
            "type": "array",
            "items": {
                "type": "object", "required": ["title", "minutes"],
                "properties": {"title": {"type": "string"}, "minutes": {"type": "integer"}},
            },
        },
    },
}
ANSWER_CONTEXT = {
    "basis": "출발 또는 도착 기준. 같은 답에 목표 시각을 함께 말할 수 있다.",
    "arrival_target": "현재 목적지에 도착할 목표 시각.",
    "arrival_period": "앞에서 말한 도착 목표의 오전 또는 오후.",
    "start": "현재 활동 시작 시각 또는 현재 이동의 출발 시각.",
    "end": "현재 활동 종료 시각이나 소요 시간.",
    "start_period": "이미 말한 시작 시각이 오전인지 오후인지 확인한다.",
    "end_period": "이미 말한 종료 시각이 오전인지 오후인지 확인한다.",
    "end_optional": "사용자가 미정이라고 답한 활동 종료 시각. 확정된 경우에만 채운다.",
    "date": "현재 일정의 날짜. 새 활동이 함께 제시되었는지 확인한다.",
    "origin": "현재 이동의 출발지. 장소 이름만 말해도 출발지 답변이다.",
    "destination": "현재 이동의 목적지. 장소 이름만 말해도 목적지 답변이다.",
    "travel": "현재 이동의 교통수단.",
    "manual_minutes": "현재 이동에 걸리는 시간.",
    "meal": "현재 이동 중 식사 여부와 출발 전 또는 도착 후 선택.",
    "group_status": "현재 약속의 확정 여부.",
    "deadline_time": "현재 할 일의 공식 마감 시각. 마감 시각은 시작이나 알림 시각과 별개다.",
    "deadline_midnight": "자정이 마감일 시작(00:00)인지 끝(24:00)인지 선택하는 답.",
    "task_schedule": "마감과 별개인 작업 시작 날짜 또는 시각. 마감 기준 상대 시간도 답이 된다.",
    "submission": "공식 마감보다 먼저 제출할 목표 시각.",
}
SCHEDULE_TOOLS = [{"type": "function", "function": {
    "name": TOOL_NAME, "description": "일정과 준비 초안에 새 정보 및 사용자가 요청한 변경을 반영",
    "parameters": TOOL_SCHEMA,
}}]
RETRY_EXAMPLES = {
    "basis": "‘출발 시각 기준’ 또는 ‘도착 시각 기준’",
    "date": "‘내일’이나 ‘12월 10일’",
    "start": "‘오후 2시’나 ‘14:00’",
    "end": "‘오후 4시’나 ‘한 시간’",
    "deadline_time": "‘오후 4시’, ‘24시’ 또는 ‘아직 몰라’",
    "deadline_midnight": "‘그날 시작’, ‘그날 끝’ 또는 날짜가 붙은 00:00",
    "task_schedule": "‘마감 하루 전’이나 ‘금요일 오후 2시’",
    "submission": "‘마감 1시간 전’이나 ‘30분 전’",
    "manual_minutes": "‘45분 걸려’나 ‘한 시간 정도’",
}


class PausedDraft(TypedDict):
    archive_ref: tuple[str, int] | None
    draft: Draft
    pending: str | None
    feedback: str
    utterances: list[str]
    step: int


class State(TypedDict, total=False):
    archive_ref: tuple[str, int] | None
    draft: Draft
    plan: Plan | None
    text: str
    action: str
    reply: str
    trace: list[str]
    links: list[str]
    saved: bool
    failed_save: bool
    ready: bool
    now: datetime
    pending: str | None
    feedback: str
    tool_turn: list[dict]
    calendar_checked: bool
    retry_lookup: bool
    route: Route | None
    travel_preview: Plan | None
    utterances: list[str]
    paused_drafts: list[PausedDraft]
    approval: dict | None
    step: int
    route_cache: dict[tuple, Route]
    unresolved_turns: int
    context_route: str
    linked_movement: str | None
    root_title: str | None
    acknowledgement: str | None


@dataclass(frozen=True)
class WorkflowContext:
    calendar: GoogleCalendar


def is_confirmation(text: str) -> bool:
    return bool(re.fullmatch(r"이대로\s*(?:확정|등록|저장)\s*(?:해\s*(?:줘(?:요)?|주세요)|할게(?:요)?)?[.!\s]*", text))


def is_affirmative(text: str) -> bool:
    return bool(re.fullmatch(r"(?:네|예|응|어|좋아(?:요)?|그래(?:요)?|맞아(?:요)?|승인(?:할게(?:요)?)?|동의(?:해요)?|그렇게\s*해\s*줘(?:요)?)(?:[ ,]+(?:그렇게|진행|적용)\s*해\s*줘(?:요)?)?[.!\s]*", text))


_NEGATIVE = re.compile(r"(?:아니(?:요|야|지)?|안\s*돼(?:요)?|하지\s*마(?:세요)?|취소)[.!\s]*")
_REGISTER = re.compile(r"(?:(?:일정|캘린더)(?:에|을)?\s*)?(?:등록|확정)(?:해\s*줘(?:요)?|해|할래)?[.! ]*")


def travel_mentioned(mode: str, text: str) -> bool:
    choice = re.split(r"말고|대신", text.lower())[-1]
    return any(re.search(r"(?<![가-힣])차로", choice) if word == "차로" else word in choice
               for word in TRAVEL_WORDS.get(mode, ()))


def reminder_update(draft: Draft, text: str) -> dict:
    label = REMINDER_LABEL.search(text)
    if not label or not (notice := REMINDER_OFFSET.match(text, label.end()) or REMINDER_OFFSET.search(text, endpos=label.start())):
        return {}
    minutes = int(notice[1]) * (60 if notice[2] == "시간" else 1)
    if draft.basis == "arrival":
        item = re.search(r"(이동|출발|식사|밥|방문|관람)\s*알림", text)
        if item:
            kind = {"출발": "이동", "밥": "식사", "방문": "일정", "관람": "일정"}.get(item[1], item[1])
            return {"item_reminders": {**draft.item_reminders, kind: minutes}}
    return {"reminder": minutes}


def draft_arguments(message: dict) -> tuple[dict | None, bool]:
    calls = [call.get("function", {}) for call in message.get("tool_calls") or [] if isinstance(call, dict)]
    native_count = len(calls)
    content = message.get("content") or ""
    text_call = re.fullmatch(r"\s*<tool_call>\s*(.*?)\s*</tool_call>\s*", content, re.DOTALL)
    if text_call:
        try:
            calls.append(json.loads(text_call[1]))
        except json.JSONDecodeError:
            pass
    for index, call in enumerate(calls):
        if not isinstance(call, dict) or call.get("name") != TOOL_NAME:
            continue
        arguments = call.get("arguments")
        try:
            if isinstance(arguments, str):
                arguments = json.loads(arguments)
        except json.JSONDecodeError:
            continue
        if isinstance(arguments, dict):
            return arguments, index >= native_count
    return None, False


def schedule_messages(state: State, draft: Draft, now: datetime, prompt_path=PROMPT_PATH) -> list[dict]:
    text = state["text"]
    try:
        prompt = prompt_path.read_text(encoding="utf-8").strip()
    except OSError:
        raise UserError(f"prompts/{prompt_path.name} 파일을 읽을 수 없어요. 파일이 있는지 확인해주세요.") from None
    clocks = list(TIME_PATTERN.finditer(text))
    times = mentioned_times(text)
    ambiguous_clock = clocks[0][0] if len(clocks) == 1 and not times and clocks[0]["korean_hour"] and (
        not clocks[0]["period"] and 1 <= clock_parts(clocks[0])[0] <= 12
    ) else None
    context = {
        "현재": f"{now.isoformat(timespec='minutes')} {WEEKDAYS[now.weekday()]}요일",
        "날짜 힌트": resolved.isoformat() if (resolved := resolve_date(text, now.date())) else None,
        "시각 힌트": {"확정 표기": times, "오전·오후 확인 필요": ambiguous_clock},
        "현재 대화 주제": draft.title,
        "전체 계획": state.get("root_title") or draft.title,
        "초안": draft.model_dump(mode="json", exclude_none=True, exclude_defaults=True),
        "최근 사용자 발화": state.get("utterances", []),
        "직전 확인 항목": state.get("pending"),
        "직전 확인 내용": state.get("feedback"),
        "직전 질문이 기다리는 답": ANSWER_CONTEXT.get(state.get("pending")),
    }
    # The app, not the model, owns draft selection and preserves all untouched fields.
    prompt += ("\n현재 발화의 근거로 바뀌는 필드만 도구로 보내고, 기존 초안값을 다시 보낼 필요는 없다. "
               "한국어 단답은 직전 확인 항목과 함께 해석한다. 시각 힌트가 오전·오후 확인을 요구하면 시각 필드를 생략한다. "
               "초안에 없는 날짜·시각·장소를 추측하지 않는다.")
    return [
        {"role": "system", "content": prompt + "\n" + json.dumps(context, ensure_ascii=False)},
        *state.get("tool_turn", []),
        {"role": "user", "content": text},
    ]


def ollama_request(state: State, draft: Draft, now: datetime, settings: Settings) -> dict:
    return {
        "model": settings.model,
        "stream": False,
        "keep_alive": "10m",
        "messages": schedule_messages(state, draft, now),
        "tools": SCHEDULE_TOOLS,
        "options": {"temperature": 0, "num_predict": 360, "num_ctx": 4096},
    }


def schedule_response(message: dict, text: str, service: str, trace: list[str]) -> tuple[dict | None, str, list[str], list[dict]]:
    arguments, recovered = draft_arguments(message)
    if arguments is not None:
        trace.append(f"{service} → {TOOL_NAME}" + (" · 텍스트 호출 복구" if recovered else ""))
        return arguments, "", trace, [
            {"role": "user", "content": text[:500]},
            {"role": "assistant", "content": "", "tool_calls": [{"function": {
                "name": TOOL_NAME, "arguments": arguments,
            }}]},
        ]
    note = str(message.get("content") or "").strip()[:450]
    return None, "" if "<tool_call>" in note else note, trace, []


def read_ollama(state: State, draft: Draft, now: datetime, settings: Settings) -> tuple[dict | None, str, list[str], list[dict]]:
    started = monotonic()
    body = ollama_request(state, draft, now, settings)
    try:
        response = requests.post(
            settings.ollama_url + "/api/chat",
            json=body,
            timeout=settings.ollama_timeout,
        )
        response.raise_for_status()
        payload = response.json()
        message = payload["message"]
        trace = [f"Ollama 응답 · {monotonic() - started:.2f}초"]
        for field, label in (("load_duration", "모델 로드"), ("prompt_eval_duration", "입력 처리"), ("eval_duration", "응답 생성")):
            if isinstance(duration := payload.get(field), (int, float)) and duration >= 100_000_000:
                trace.append(f"{label} · {duration / 1e9:.2f}초")

        return schedule_response(message, state["text"], "Ollama", trace)
    except requests.Timeout:
        raise UserError("Ollama 응답 시간이 지났어요. 다시 보내거나 모델 설정을 확인해주세요.") from None
    except (requests.RequestException, ValueError, TypeError, AttributeError, KeyError):
        raise UserError(f"Ollama의 '{settings.model}' 모델을 호출할 수 없어요. 주소와 모델 설치를 확인해주세요.") from None


def groq_request(state: State, draft: Draft, now: datetime, settings: Settings) -> dict:
    messages = schedule_messages(state, draft, now, GROQ_PROMPT_PATH)
    history = messages[1:-1]
    messages[1:-1] = []
    if len(history) == 3 and history[-1]["role"] == "tool":
        user, assistant, result = history
        previous = assistant["tool_calls"][0]["function"]
        call_id = "call_sma_previous"
        messages[1:1] = [user, {"role": "assistant", "tool_calls": [{
            "id": call_id, "type": "function", "function": {
                "name": previous["name"], "arguments": json.dumps(previous["arguments"], ensure_ascii=False),
            },
        }]}, {"role": "tool", "tool_call_id": call_id, "content": result["content"]}]
    return {
        "model": settings.groq_model,
        "messages": messages,
        "tools": SCHEDULE_TOOLS,
        "temperature": 0,
        "max_completion_tokens": 640,
        "reasoning_effort": "low",
        "reasoning_format": "hidden",
    }


def read_groq(state: State, draft: Draft, now: datetime, settings: Settings) -> tuple[dict | None, str, list[str], list[dict]]:
    if not settings.groq_api_key:
        raise UserError("Groq 키가 없어요. 로컬 .env에 GROQ_API_KEY를 설정하고 앱을 다시 실행해 주세요.")
    started = monotonic()
    body = groq_request(state, draft, now, settings)
    try:
        response = requests.post(GROQ_CHAT_URL, json=body, timeout=30,
                                 headers={"Authorization": f"Bearer {settings.groq_api_key}"})
        if response.status_code == 401:
            raise UserError("Groq가 API 키를 인증하지 못했어요. 로컬 .env의 키와 만료 여부를 확인해 주세요.")
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After", "")
            wait = f"{retry_after}초 뒤에" if retry_after.isdecimal() and 0 < int(retry_after) <= 60 else "잠시 뒤에"
            raise UserError(f"Groq 무료 사용 한도에 도달했어요. {wait} 같은 메시지를 다시 보내 주세요.")
        response.raise_for_status()
        payload = response.json()
        choice = payload["choices"][0]
        if choice.get("finish_reason") == "length":
            raise UserError("Groq가 답을 끝까지 생성하지 못했어요. 메시지를 조금 짧게 나눠 보내 주세요.")
        trace = [f"Groq 응답 · {monotonic() - started:.2f}초"]
        usage = payload.get("usage") or {}
        if "prompt_tokens" in usage and "completion_tokens" in usage:
            trace.append(f"토큰 · 입력 {usage['prompt_tokens']} · 출력 {usage['completion_tokens']}")
        return schedule_response(choice["message"], state["text"], "Groq", trace)
    except requests.Timeout:
        raise UserError("Groq 응답 시간이 지났어요. 다시 보내 주세요.") from None
    except requests.HTTPError as error:
        raise UserError(f"Groq가 {settings.groq_model} 요청을 처리하지 못했어요 (HTTP {error.response.status_code}).") from None
    except (requests.RequestException, ValueError, TypeError, AttributeError, KeyError, IndexError):
        raise UserError("Groq의 응답을 읽을 수 없어요. 인터넷 연결을 확인하고 다시 보내 주세요.") from None


def with_tool_result(state: State, feedback: str, status: str) -> dict:
    turn = state.get("tool_turn", [])
    result = {"feedback": feedback}
    if turn:
        result["tool_turn"] = [*turn[:2], {
            "role": "tool", "tool_name": TOOL_NAME,
            "content": json.dumps({"상태": status, "결과": feedback}, ensure_ascii=False),
        }]
    return result


_HOURS = "|".join(sorted(KOREAN_HOURS, key=len, reverse=True))
_MANUAL_DURATION = re.compile(
    rf"(?:(?:지도(?:에서|로)?|지도상(?:으로는)?)\s*(?:보니|보니까|확인하니|확인했는데)?\s*)?"
    rf"(?P<label>소요(?:\s*시간)?\s*[:：이은는]?\s*)?"
    rf"(?:약\s*|한\s+(?=\d))?"
    rf"(?:(?P<hours>\d{{1,2}}|{_HOURS})\s*시간\s*)?"
    rf"(?:(?P<minutes>\d{{1,3}})\s*분?)?\s*"
    rf"(?:정도\s*)?(?P<marker>걸려(?:요)?|걸립(?:니)?다|걸린대(?:요)?|걸린다(?:고\s*(?:해|나와)(?:요)?)?|걸릴\s*것\s*같아(?:요)?|소요돼(?:요)?)?"
    rf"[.! ]*"
)


def manual_duration(text: str, pending: str | None) -> int | None:
    # Only accept a duration as travel evidence when explicitly labeled or answering the route question.
    match = _MANUAL_DURATION.fullmatch(text)
    if not match or not (match["hours"] or match["minutes"]):
        return None
    if not (pending == "manual_minutes" or match["label"] or match["marker"]):
        return None
    if not (match["hours"] or "분" in text or match["label"]):
        return None
    hours = match["hours"] or "0"
    value = 60 * (int(hours) if hours.isdigit() else KOREAN_HOURS[hours]) + int(match["minutes"] or 0)
    return value if 1 <= value <= 1440 else None


_TOPIC_PREFIX = re.compile(r"^(?:(?:그리고|그런데|근데|아\s*그리고)\s+)?(?:새\s*일정(?:으로|을|은|이)?|다른\s*일정(?:으로|을|은|이)?|별도\s*일정(?:으로|을|은|이)?)\s*[:：,]?\s*")
MAX_PAUSED_DRAFTS = 20
_RESUME = re.compile(
    r"^(?:(?:이전|아까|직전|보류한)\s*일정(?:을)?|보류\s*(?P<index>\d{1,3})\s*번(?:을)?)\s*"
    r"(?:이어서(?:\s*(?:해줘|하자))?|계속(?:\s*해줘)?|다시\s*(?:열어줘|보여줘)|불러\s*와(?:\s*줘)?)[.! ]*$"
)


def pause_active(state: State) -> list[PausedDraft]:
    draft = state.get("draft")
    if not draft or not (draft.title or draft.date or draft.due_date or draft.tasks or draft.origin or draft.destination) or state.get("saved"):
        return []
    return [{
        "draft": draft, "pending": state.get("pending"), "feedback": state.get("feedback", ""),
        "archive_ref": state.get("archive_ref"),
        "utterances": state.get("utterances", [])[-4:], "step": state.get("step", 0),
    }]
_DISTINCT_EVENT = re.compile(
    r"(등록금|납부|과제|팀플|숙제|리포트|보고서|회의|미팅|시험|발표|수업|약속|알바|병원|면접|운동|장보기)"
    r".{0,20}(?:해야|내야|있어|할\s*거|준비|보려고|가야|갈\s*거|갈래|잡아|추가|제출)"
)
_EDIT_INTENT = re.compile(r"아니(?:야)?[, ]|말고|대신|바꿔|수정|변경|빼줘|취소|정정|^출발지|^목적지|^도착지")
_PLACE = r"[가-힣A-Za-z\d][가-힣A-Za-z\d .-]{0,39}?"


def event_kind(text: str) -> str | None:
    return match[1] if (match := _DISTINCT_EVENT.search(text)) else None


def topic_input(draft: Draft, text: str, now: datetime) -> tuple[str, bool]:
    if not draft.title:
        if marker := _TOPIC_PREFIX.match(text):
            return text[marker.end():].strip(), False
        return text, False
    if marker := _TOPIC_PREFIX.match(text):
        return text[marker.end():].strip(), True
    if not _EDIT_INTENT.search(text):
        kind = event_kind(text)
        if kind and kind not in (draft.title or ""):
            return re.sub(r"^(?:그리고|아\s*그리고)\s+", "", text), True
        if draft.alarm_only and _ROUTE_PAIR.match(travel_phrase(text, now)):
            return text, True
        if not draft.alarm_only and _ALARM_REQUEST.search(text) and _WAKE.search(text):
            return text, True
    return text, False


def place_correction(draft: Draft, text: str) -> dict:
    # Resolve places with explicit grammatical evidence instead of inferring from model output.
    choice = re.split(r"\s*(?:말고|대신)\s*|^아니(?:야)?[,\s]+", text)[-1].strip()
    if pair := re.fullmatch(
        rf"({_PLACE})\s*(?:에서|부터)\s+({_PLACE})\s*까지(?:\s*(?:가요|갈(?:래|게|\s*거야)|이동(?:해|할게)))?[.!]?", choice
    ):
        return {"origin": pair[1], "destination": pair[2]}
    for labels, field in ((r"출발지|출발하는\s*곳", "origin"), (r"목적지|도착지", "destination")):
        labeled = re.fullmatch(
            rf"(?:{labels})(?:는|은|가|를|을)?\s*(?:[:：]\s*|\s+)({_PLACE})(?:으로|로|에서|까지)?"
            rf"(?:\s*(?:바꿔(?:\s*줘)?|수정(?:해\s*줘)?|정정(?:해\s*줘)?|맞아))?[.!]?", choice
        )
        if labeled:
            return {field: labeled[1]}
    if choice != text and (match := re.fullmatch(rf"({_PLACE})\s*(에서|까지)(?:\s*(?:갈게|갈\s*거야|가요|출발해|도착해|바꿔(?:\s*줘)?))?[.!]?", choice)):
        return {"origin" if match[2] == "에서" else "destination": match[1]}
    if old_new := re.fullmatch(rf"({_PLACE})(?:은|는|이|가)?\s+(?:말고|대신)\s+({_PLACE})(?:으로|로)(?:\s*(?:바꿔(?:\s*줘)?|할게|수정해줘))?[.!]?", text):
        fields = [name for name in ("origin", "destination") if getattr(draft, name) == old_new[1]]
        if len(fields) == 1:
            return {fields[0]: old_new[2]}
    return {}


def direct_visit(text: str, now: datetime) -> dict:
    dates = date_mentions(text, now.date())
    cleaned = text
    for match, _ in reversed(dates):
        tail = re.match(r"(?:에|은|는)?\s*", cleaned[match.end():])
        cleaned = cleaned[:match.start()] + " " + cleaned[match.end() + tail.end():]
    if visit := re.fullmatch(
        r"(?:나(?:는)?\s+)?(?:서울\s+)?([가-힣A-Za-z\d][가-힣A-Za-z\d .-]{0,36}?(?:박물관|미술관|공원|도서관|동물원))"
        r"\s*(?:에|으로|로)?\s*(?:가려고(?:\s*해)?|갈\s*(?:거야|예정(?:이야)?|래)|방문할\s*(?:거야|예정(?:이야)?))[\s.!?]*",
        cleaned.strip(),
    ):
        patch = {"title": f"{visit[1]} 방문", "destination": visit[1], "basis": "arrival"}
        if resolved := resolve_date(text, now.date()):
            patch["date"] = resolved
        return patch
    return {}


_WORK_KIND = re.compile(r"등록금|납부|과제|팀플|숙제|리포트|보고서")
_PAYMENT_KINDS = {"등록금", "납부"}
_MIDNIGHT = re.compile(r"자정|날(?:짜|이)?\s*바뀔\s*때|날(?:짜|이)?\s*바뀌는\s*(?:때|시각)|다음\s*날로\s*넘어갈\s*때")
_MIDNIGHT_EDGE = re.compile(
    r"(?:그\s*날|당일)\s*(?:시작(?:\s*[,·:]?\s*00:00)?|(?P<end>끝)(?:\s*[,·:]?\s*24\s*(?:시|:00))?)"
    r"(?:이요|이야|이에요|예요|야|요|으로)?[.! ]*"
)
_RELATIVE_NUMBER = {"한": 1, "두": 2, "세": 3, "네": 4, "하루": 1, "이틀": 2, "사흘": 3, "나흘": 4}
_WORK_OFFSET = re.compile(r"(?:(?P<days>하루|이틀|사흘|나흘)|(?P<number>\d{1,4}|한|두|세|네)\s*(?P<unit>일|시간|분))\s*전")
_SUBMISSION = re.compile(r"제출|올려|올릴|업로드")
_WORK_START = re.compile(r"시작|착수")
_START_UNKNOWN = re.compile(r"시작(?:\s*(?:시간|시각))?(?:은|는|을|이|도)?\s*(?:아직\s*|잘\s*)?(?:모르|모른|몰라|미정|안\s*정했|정해지지)")
_ALARM_REQUEST = re.compile(r"(?:알람|알림)(?:을|를|만)?\s*(?:맞춰|잡아|걸어|해\s*줘|줘|설정|추가)|알려\s*줘")
_TRIP_ALARM = re.compile(
    r"(?P<anchor>출발|도착)\s*(?:(?:시각|시간)(?:에|으로)?|(?:할\s*)?때(?:에)?|에)\s*"
    rf"(?:{_ALARM_REQUEST.pattern})"
)
_WAKE = re.compile(r"일어[나날난났]|기상|깨워")
_COMPLEX = re.compile(r"여행|출장|과제|팀플|숙제|리포트|보고서|프로젝트|(?:이사|발표|공연)\s*준비")
_GROUP = re.compile(r"친구|동료|팀원|가족|동아리|연인|같이|함께|일행|여럿|회의|미팅|팀플|약속|모임")
_FOLLOWUP = re.compile(r"^(?:그리고\s+)?(?:그\s*다음|그\s*뒤|이어서|다음\s*단계|후속\s*일정)(?:에|로는|로|는)?\s*[:：,]?\s*")
_RETURN = re.compile(r"돌아[오올온가갈간]|복귀|귀가|귀국")
_END_FIELD = r"(?:끝나는\s*(?:시각|시간)|종료(?:\s*(?:시각|시간))?)"
_END_LABEL = re.compile(rf"^(?:(?:약속|일정|모임|첫\s*일정)\s*)?{_END_FIELD}\s*[:：은는을를]?\s*")
_END_SUFFIX = re.compile(r"\s*(?:에|쯤|이면)?\s*(?:끝나(?:요|고|는\s*거야)?|끝날(?:\s*거(?:야|예요)?)?|마쳐(?:요)?)[.! ]*$")
_UNDECIDED_CLOCK = re.compile(r"(?:아직\s*)?(?:미정(?:이에요|이야)?|모르겠(?:어|어요)|몰라(?:요)?|(?:안\s*정했|정해지지\s*않았)(?:어|어요)?)[.!? ]*")
_TRAVEL_QUERY = re.compile(r"(?P<field>이동\s*(?:시간|소요\s*시간)|교통\s*수단)(?:은|는|이|가)?\s*(?:어떻게\s*돼|뭐야|얼마(?:야|나\s*걸려)|알려\s*줘|확인해\s*줘)?[?!. /]*")
_LINK_EXISTING = re.compile(r"(?:기존|같은|이)\s*일정(?:에|으로|이야|이요|이랑)?(?:\s*(?:붙여\s*줘|이어\s*줘))?[.! ]*")
_SKIP = re.compile(r"(?:없어(?:요)?|필요\s*없어(?:요)?|생략(?:해\s*줘|할게)?|건너뛰어(?:\s*줘)?)[.!\s]*")
_PAUSE = re.compile(r"(?:(?:이|지금|현재)\s*(?:일정|초안)(?:을|은)?\s*)?(?:잠깐\s*|일단\s*)?(?:보류|미뤄\s*둬)(?:해\s*줘(?:요)?|해|할게)?[.! ]*")
_DELETE = re.compile(r"(?:(?:이|지금|현재)\s*(?:일정|초안)(?:을|은)?\s*|보류\s*(?P<index>\d{1,3})\s*번(?:을)?\s*|후속(?:\s*일정)?\s*(?P<step>\d{1,3})\s*번(?:을)?\s*|(?:일정|초안)(?:을)?\s*)삭제(?:해\s*줘(?:요)?|해)?[.! ]*")
_MOVEMENT = re.compile(r"(?:\b|(?<=[\s가-힣]))(?:가려고|갈려고|가려구|갈\s*(?:거|게|래|예정)|이동|출발|도착|방문|여행|내려가|올라가|돌아오|돌아가|귀가|복귀)|(?:에|로)\s+가(?:요|[.! ]|$)")
_ROUTE_PLACE = r"[가-힣A-Za-z\d][가-힣A-Za-z\d -]{0,39}?"
_ROUTE_MODE = "|".join(re.escape(word) for mode, words in TRAVEL_WORDS.items() if mode != "NONE"
                      for word in words if word != "차로")
_ACTIVITY_TRANSPORT = re.compile(rf"(?:{_ROUTE_MODE}|차)(?:으로|로)?\s*(?:(?:을|를)?\s*타고\s*)?(?:가|갈|이동|출발)")
_ROUTE_PAIR = re.compile(
    rf"^({_ROUTE_PLACE})\s*(?:에서|부터)\s*({_ROUTE_PLACE})\s*(?:까지|에|으로|로)?\s*"
    rf"(?:(?:{_ROUTE_MODE})(?:으로|로)?\s*|차로\s*)?"
    r"(?=가(?:려고|려구|는|야|요|겠|기로|고|[.!? ]|$)|갈(?:려고|\s*(?:거|게|래|예정))|이동|내려가|올라가)"
)
_COMPACT_MOVEMENT = re.compile(r"^(?:(?:야|아)\s+)?(?:(?:나(?:는)?|우리(?:는)?)\s+)?(?P<place>[가-힣A-Za-z\d]{2,24})(?<!으러)(?<!하러)(?:갈려고|가려고|가려구)(?:\s*해)?[.! ]*$")
_BASIS_SUFFIX = r"(?:\s*기준)?(?:으?로)?(?:\s*(?:할래|할게|이야|이요|요))?[.! ]*"
_BASIS_DEPART = re.compile(r"출발(?:\s*(?:시각|시간))?" + _BASIS_SUFFIX)
_BASIS_ARRIVE = re.compile(r"도착(?:\s*(?:시각|시간))?" + _BASIS_SUFFIX)


def travel_phrase(text: str, now: datetime) -> str:
    cleaned = re.sub(r"^(?:(?:아|야|그리고)\s+)?(?:(?:나(?:는)?|우리(?:는)?)\s+)?", "", text)
    for match, _ in reversed(date_mentions(cleaned, now.date())):
        tail = re.match(r"(?:에|은|는)?\s*", cleaned[match.end():])
        cleaned = cleaned[:match.start()] + " " + cleaned[match.end() + tail.end():]
    for match in reversed(list(TIME_PATTERN.finditer(cleaned))):
        tail = re.match(r"\s*(?:까지(?:는)?|부터|쯤|에는|에|[~–])?\s*", cleaned[match.end():])
        cleaned = cleaned[:match.start()] + " " + cleaned[match.end() + tail.end():]
    return cleaned.strip()


def trip_alarm_update(text: str) -> dict:
    if alarm := _TRIP_ALARM.search(text):
        return {"route_alarm": "departure" if alarm["anchor"] == "출발" else "arrival"}
    return {}


def alarm_update(draft: Draft, text: str, now: datetime) -> dict:
    if _TRIP_ALARM.search(text):
        return {}
    if not draft.alarm_only and (draft.title or not _ALARM_REQUEST.search(text) or _WORK_KIND.search(text)):
        return {}
    if draft.alarm_only and not (_ALARM_REQUEST.search(text) or date_mentions(text, now.date()) or TIME_PATTERN.search(text)):
        return {}
    patch = {"alarm_only": True, "travel": "NONE", "tasks": []}
    if not draft.title:
        patch["title"] = "기상 알림" if _WAKE.search(text) else "알림"
    if day := resolve_date(text, now.date()):
        patch["task_reminder_date"] = day
    if len(times := mentioned_times(text)) == 1:
        patch["task_reminder_time"] = times[0]
    return patch


def movement_update(draft: Draft, text: str, now: datetime, pending: str | None) -> dict:
    if draft.basis == "travel":
        clear = {"unassigned_time": None, "ambiguous_unassigned": None}
        if _BASIS_DEPART.fullmatch(text):
            patch = {"basis": "departure", "start": draft.unassigned_time, "activity_start": draft.start, **clear}
            if draft.ambiguous_unassigned:
                patch["pending_clock"] = {"field": "start", "clock": draft.ambiguous_unassigned, "day": draft.date}
            return patch
        if _BASIS_ARRIVE.fullmatch(text):
            return {"basis": "arrival", "arrival_target": draft.unassigned_time,
                    "ambiguous_arrival": draft.ambiguous_unassigned, **clear}
        arrival_hint = "arrival_target" if re.search(r"까지(?:요|야)?[.! ]*$", text) else pending
        has_route = bool(_ROUTE_PAIR.match(travel_phrase(text, now)))
        if arrival := arrival_edit(text, arrival_hint, draft.ambiguous_arrival, travel_deadline=has_route):
            day = resolve_date(text, now.date())
            return {**arrival, **clear, **trip_alarm_update(text), **({"date": day} if day else {})}
        if "출발" in _TRIP_ALARM.sub("", text) and len(times := mentioned_times(text)) == 1:
            return {"basis": "departure", "start": times[0], "activity_start": draft.start, **clear,
                    **trip_alarm_update(text), **({"date": day} if (day := resolve_date(text, now.date())) else {})}
        return trip_alarm_update(text)
    if draft.title:
        return {}
    cleaned = travel_phrase(text, now)
    pair = _ROUTE_PAIR.match(cleaned)
    if not pair and not _MOVEMENT.search(text):
        return {}
    place = re.match(rf"^({_ROUTE_PLACE})(?:에|으로|로)\s+(?=(?:여행(?:을)?\s*)?(?:가|갈|이동|내려|올라|돌아))", cleaned)
    trip = HOME_TRIP.search(cleaned)
    if not (pair or place or trip):
        return {}
    destination = pair[2] if pair else (place or trip)[1]
    complex_plan = bool(_COMPLEX.search(text))
    patch = {"title": f"{destination} {'여행' if complex_plan else '이동'}", "destination": destination,
             "basis": "travel", "movement_only": True, "complex_plan": complex_plan}
    if pair:
        patch["origin"] = pair[1]
    patch.update(trip_alarm_update(text))
    if complex_plan:
        patch["tasks"] = [{"title": "교통편 확인", "minutes": 15}, {"title": "짐 챙기기", "minutes": 20}]
    if day := resolve_date(text, now.date()):
        patch["date"] = day
    if arrival := arrival_edit(text, pending, None, travel_deadline=bool(pair)):
        patch.update(arrival)
    elif len(clocks := list(TIME_PATTERN.finditer(text))) == 1:
        departure = "출발" in _TRIP_ALARM.sub("", text)
        match = clocks[0]
        if value := clock_value(match):
            if departure:
                patch.update(basis="departure", start=value)
            else:
                patch["unassigned_time"] = value
        elif match["korean_hour"] and not match["period"]:
            hour, minute = clock_parts(match)
            if 1 <= hour <= 12 and minute <= 59:
                value = f"{hour:02}:{minute:02}"
                if departure:
                    patch.update(basis="departure", pending_clock={"field": "start", "clock": value, "day": patch.get("date")})
                else:
                    patch["ambiguous_unassigned"] = value
    modes = [mode for mode in TRAVEL_WORDS if mode != "NONE" and travel_mentioned(mode, text)]
    if len(modes) == 1:
        patch["travel"] = modes[0]
    return patch
_NO_TRAVEL = re.compile(r"(?:과제(?:인데|ㄴ데)|과젠데|숙젠데|팀플인데)?\s*(?:이동(?:이|은|할\s*일이)?\s*)?(?:없(?:다고|어(?:요)?|다|음|습니다)|어딨어|온라인(?:이야|이에요)?)[.!? ]*")
_TASK_LABELS = {"등록금": "등록금 납부", "납부": "납부", "팀플": "팀플 준비", "숙제": "숙제",
                "과제": "과제", "리포트": "리포트 작성", "보고서": "보고서 작성"}


def academic_task(draft: Draft, text: str) -> str | None:
    found = _WORK_KIND.search(draft.title or "") or _WORK_KIND.search(text)
    return found[0] if found else None


def cutoff_update(match: re.Match, day, asked: str | None) -> dict:
    hour, minute = clock_parts(match)
    if hour == 24 and minute == 0 and not match["period"] and day:
        return {"due_date": day + timedelta(days=1), "due_time": "00:00", "due_midnight_ambiguous": False,
                "due_time_unknown": False}
    if (match["period"] == "밤" and hour == 12) or (asked == "deadline_midnight" and hour == 0):
        return {"due_midnight_ambiguous": True, "due_time_unknown": False}
    value = clock_value(match)
    return {"due_time": value, "due_time_unknown": False, "due_midnight_ambiguous": False} if value else {}


def task_relative_update(draft: Draft, text: str, pending: str | None) -> dict:
    if not draft.due_date or not (relative := _WORK_OFFSET.search(text)):
        return {}
    quantity = relative["days"] or relative["number"]
    amount = int(quantity) if quantity.isdecimal() else _RELATIVE_NUMBER[quantity]
    unit = relative["unit"] or "일"
    minutes = amount * {"일": 1440, "시간": 60, "분": 1}[unit]
    if not 1 <= minutes <= 43200:
        return {}
    if _ALARM_REQUEST.search(text):
        if due := draft.due_at():
            alarm = due - timedelta(minutes=minutes)
            return {"task_reminder_date": alarm.date(), "task_reminder_time": alarm.time()}
        return {}
    if (pending == "submission" or _SUBMISSION.search(text)) and not _WORK_START.search(text):
        return {"submission_offset_minutes": minutes}
    standalone = _WORK_OFFSET.fullmatch(re.sub(r"^(?:마감|기한)(?:일)?\s*", "", text).rstrip(".!? "))
    if _WORK_START.search(text) or (pending in {"task_schedule", "date"} and standalone):
        if unit == "일":
            return {"date": draft.due_date - timedelta(days=amount), "start_unknown": False}
        if due := draft.due_at():
            start = due - timedelta(minutes=minutes)
            return {"date": start.date(), "start": start.time(), "start_unknown": False}
    if pending == "start" and unit == "일" and draft.date and standalone:
        return {"date": draft.due_date - timedelta(days=amount)}
    return {}


def task_update(draft: Draft, text: str, now: datetime, pending: str | None) -> dict:
    """Separate a task cutoff and alarm from the actual work block."""
    kind = academic_task(draft, text)
    if not kind or draft.basis != "event":
        return {}
    text = text.strip().rstrip("'\"’”").strip()
    if draft.title and (relative := task_relative_update(draft, text, pending)):
        return relative
    patch: dict = {}
    if _START_UNKNOWN.search(text):
        patch.update(start_unknown=True)
        if draft.start is not None:
            patch.update(start=None, end=None, date=None)
    if draft.title and _NO_TRAVEL.fullmatch(text.strip()):
        return {"travel": "NONE"}

    deadline_text = bool(re.search(r"마감|기한|까지", text)) and not _ALARM_REQUEST.search(text)
    deadline_pending = pending in {"deadline_time", "deadline_midnight"}
    if deadline_text:
        dates = date_mentions(text, now.date())
        day = resolve_date(text, now.date())
        clocks = list(TIME_PATTERN.finditer(text))
        cutoff = [
            m for m in clocks
            if re.match(r"\s*까지", text[m.end():]) or
            re.search(r"(?:마감|기한)(?:\s*시각|\s*시간)?(?:은|는|이)?\s*[:：]?\s*$", text[:m.start()])
        ]
        midnight = bool(_MIDNIGHT.search(text))
        date_cutoff = any(re.match(r"\s*까지", text[m.end():]) for m, _ in dates)
        if midnight or cutoff or date_cutoff or (day and re.search(r"마감|기한", text)):
            if day and day != draft.due_date:
                patch.update(due_date=day, due_time=None, due_time_unknown=False)
            if midnight and not cutoff:
                patch.update(due_time=None, due_time_unknown=False, due_midnight_ambiguous=True)
            elif len(cutoff) == 1:
                patch.update(cutoff_update(cutoff[0], day or draft.due_date, None if day else pending))
            elif day and day != draft.due_date:
                patch["due_midnight_ambiguous"] = False
            if not patch:
                # A repeated cutoff is not a new start time.
                patch["due_date"] = draft.due_date
        elif re.search(r"(?:그때|그떄|그\s*시간|그날)\s*까지", text) and draft.due_date:
            patch["due_date"] = draft.due_date

    if draft.title and deadline_pending and not deadline_text:
        if (not _START_UNKNOWN.search(text) and
                re.fullmatch(r"(?:마감\s*)?(?:시각|시간)?\s*(?:은|는)?\s*(?:(?:잘|아직)\s*)?(?:몰라(?:요)?|없어(?:요)?|안\s*나왔어)[.!]?", text)):
            patch.update(due_time_unknown=True, due_midnight_ambiguous=False)
        elif draft.due_date and pending == "deadline_midnight" and (edge := _MIDNIGHT_EDGE.fullmatch(text)):
            patch.update(due_date=draft.due_date + timedelta(days=int(edge["end"] is not None)), due_time="00:00",
                         due_time_unknown=False, due_midnight_ambiguous=False)
        elif _MIDNIGHT.search(text):
            patch.update(due_time_unknown=False, due_midnight_ambiguous=True)
        elif (match := TIME_PATTERN.fullmatch(re.sub(r"(?:이야|이에요|이요|예요|야|요)$", "", text.rstrip(".!? ")))) is not None:
            patch.update(cutoff_update(match, draft.due_date, pending))
        elif not _ALARM_REQUEST.search(text) and (plain := simple_datetime_edit(text, now.date(), "start")) and plain.get("start"):
            patch.update(due_time=plain["start"], due_time_unknown=False, due_midnight_ambiguous=False)
            if plain.get("date"):
                patch["due_date"] = plain["date"]

    if draft.due_time is not None and pending == "task_schedule" and (clock := TIME_PATTERN.fullmatch(text.rstrip(".!? "))):
        if mentioned_times(text) == [draft.due_time.strftime("%H:%M")] or (
            draft.due_time.strftime("%H:%M") == "00:00" and clock_parts(clock) == (24, 0) and not clock["period"]
        ):
            return {"due_time": draft.due_time}
    if draft.title and pending == "task_schedule" and not deadline_text and not _ALARM_REQUEST.search(text):
        patch.update(simple_datetime_edit(text, now.date(), "start"))

    if _ALARM_REQUEST.search(text) or (pending in {"task_reminder", "task_reminder_date"}
                                         and not deadline_text and not _START_UNKNOWN.search(text)
                                         and not re.search(r"(?:에|부터)\s*시작", text)):
        day = resolve_date(text, now.date())
        times = mentioned_times(text)
        if len(times) == 1 and not re.search(r"(?:시간|분)\s*전", text):
            patch.update(task_reminder_time=times[0], task_reminder_date=day or draft.task_reminder_date)
        elif pending == "task_reminder_date" and day and draft.task_reminder_time is not None:
            patch["task_reminder_date"] = day
    if patch:
        if not draft.title:
            patch["title"] = _TASK_LABELS.get(kind, kind)
        if draft.travel is None or (_NO_TRAVEL.fullmatch(text.strip()) is not None):
            patch["travel"] = "NONE"
    return patch


def grounded_patch(draft: Draft, raw: dict, text: str, now: datetime, pending: str | None) -> dict:
    """Accept proposed tasks. Require user evidence for fields that control real scheduling."""
    patch = {key: value for key, value in raw.items() if key in Draft.model_fields and key in TOOL_SCHEMA["properties"] and value is not None}
    if pending != "meal" or raw.get("intent") != "answer" or patch.get("meal") not in ("before_departure", "after_arrival", "none"):
        patch.pop("meal", None)
    patch.pop("complex_plan", None)
    patch.pop("group", None)
    patch.pop("arrival_target", None)
    patch.pop("end_date", None)
    arrival = arrival_edit(text, pending, draft.ambiguous_arrival)
    patch.pop("basis", None)
    resolved = resolve_date(text, now.date())
    wants_end = pending in {"end", "end_period", "end_optional"} and not re.search(r"시작|출발", text)
    if resolved and wants_end:
        patch.pop("date", None)
        patch["end_date"] = resolved
    elif resolved:
        patch["date"] = resolved
    else:
        patch.pop("date", None)
    times = mentioned_times(text)
    for key in ("start", "end"):
        value = patch.get(key)
        if not isinstance(value, str) or value[:5] not in times:
            patch.pop(key, None)
        else:
            patch[key] = value[:5]
    if len(times) == 1 and wants_end:
        patch.pop("start", None)
        patch["end"] = times[0]
    elif len(times) == 1 and pending in {"start", "start_period"} and not {"start", "end"} & patch.keys():
        patch["start"] = times[0]
    if draft.start is None and len(times) == 1 and "end" not in patch and not re.search(r"종료|끝나|마치|까지", text):
        patch.setdefault("start", times[0])
    if arrival or (draft.basis == "arrival" and not re.search(r"(?:방문|관람).*(?:시작|종료|끝|바꿔|수정)", text)):
        patch.pop("start", None)
        patch.pop("end", None)
    if pending in {"deadline_time", "deadline_midnight"} and not _WORK_START.search(text):
        for key in ("start", "end", "date"):
            patch.pop(key, None)

    trip = HOME_TRIP.search(text)
    if trip and not draft.title:
        patch.setdefault("title", f"{trip[1]} 이동")
        patch["basis"] = "travel"
        patch.setdefault("destination", trip[1])
        patch.setdefault("tasks", [
            {"title": "교통편 확인", "minutes": 15}, {"title": "짐 챙기기", "minutes": 20},
        ])

    compact_text = "".join(text.lower().split())
    for key in ("origin", "destination"):
        value = patch.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip() or
                                  "".join(value.lower().split()) not in compact_text or _WORK_OFFSET.fullmatch(value.strip())):
            patch.pop(key)
        if draft.travel == "NONE" and academic_task(draft, text) and not re.search(r"출발지|도착지|목적지", text):
            patch.pop(key, None)
    if "travel" in patch:
        mode = patch["travel"]
        if not isinstance(mode, str) or not travel_mentioned(mode, text):
            patch.pop("travel")
    if (duration := manual_duration(text, pending)) is not None:
        patch["manual_minutes"] = duration
    elif duration_match := DURATION_PATTERN.search(text):
        if not re.search(r"알림|리마인드|식사|방문|준비", text):
            patch["manual_minutes"] = int(duration_match[1] or duration_match[2])
        else:
            patch.pop("manual_minutes", None)
    else:
        patch.pop("manual_minutes", None)
    patch.pop("reminder", None)
    patch.update(reminder_update(draft, text))
    patch.pop("arrival_buffer", None)
    if buffer := BUFFER_PATTERN.search(text):
        patch["arrival_buffer"] = int(buffer[1])
    if draft.title and not re.search(r"제목|이름|주제|새 일정", text):
        patch.pop("title", None)
    if draft.tasks is not None and not re.search(r"준비|과제|리허설|빼|추가|삭제|제외|넣어", text):
        patch.pop("tasks", None)
    return {**patch, **arrival}


def trip_update(draft: Draft, text: str, now: datetime, pending: str | None) -> dict:
    patch = arrival_edit(text, pending, draft.ambiguous_arrival,
                         travel_deadline=bool(_ROUTE_PAIR.match(travel_phrase(text, now))))
    if visit := VISIT_REQUEST.match(text):
        patch.update(title=f"{visit[1]} 방문", destination=visit[1], activity_at_destination=True)
        if not draft.title:
            patch.setdefault("basis", "travel")
    elif not draft.title and (trip := TRIP_INTENT.match(text)):
        patch.update(title=f"{trip[1]} 여행", destination=trip[1], movement_only=True)
        patch.setdefault("basis", "travel")
    if draft.basis not in {"arrival", "departure", "travel"} and patch.get("basis") not in {"arrival", "travel"}:
        return {}
    patch.update(trip_alarm_update(text))
    day = resolve_date(text, now.date())
    modes = [mode for mode in TRAVEL_WORDS if mode != "NONE" and travel_mentioned(mode, text)]
    patch.update(place_correction(draft, text))
    if origin := ORIGIN_REPLY.match(text):
        patch.setdefault("origin", origin[1])
    elif pending in {"origin", "destination"} and not (day or modes or patch or event_kind(text) or manual_duration(text, pending)
                                                          or re.search(r"에서\s+|부터\s+|까지", text)):
        label = "출발지" if pending == "origin" else "목적지"
        place = re.sub(rf"^{label}(?:는|은)?\s*[:：]?\s+", "", text)
        place = re.sub(r"(?:이요|이야|입니다)?[.!]*$", "", place).strip()
        if re.fullmatch(r"[가-힣A-Za-z\d-]{1,25}(?:\s+[가-힣A-Za-z\d-]{1,25}){0,2}", place):
            if place not in {"네", "예", "응", "그래", "아니", "좋아", "맞아"} and not re.search(
                r"모르|몰라|아직|안녕|다시|없어|어디|언제|갈게|등록|확정", place
            ):
                patch[pending] = place
    if len(modes) == 1 and (pending in {"travel", "origin", "destination"} or "origin" in patch
                            or re.search(r"(?:로|으로)\s*(?:가|갈|이동|출발|바꿔)", text)):
        patch["travel"] = modes[0]
    if (duration := manual_duration(text, pending)) is not None and not patch and pending == "manual_minutes":
        patch["manual_minutes"] = duration
    if pending == "meal" or re.search(r"밥|식사|끼니|먹", text):
        choice = re.split(r"말고|대신", text)[-1]
        before = bool(re.search(r"출발\s*전|가기\s*전", choice))
        after = bool(re.search(r"도착\s*(?:후|뒤|해서|하고\s*나서)|가서", choice))
        if re.search(r"생략|안\s*먹|(?:밥|식사).*(?:빼|제외)", choice):
            patch["meal"] = "none"
        elif before != after:
            patch["meal"] = "before_departure" if before else "after_arrival"
    for phrase, field in ((r"식사|밥", "meal_minutes"), (r"방문|관람", "visit_minutes")):
        if duration := re.search(rf"(?:{phrase})(?:\s*시간)?(?:은|는|을|를)?\s*(\d{{1,3}})\s*(시간|분)", text):
            patch[field] = int(duration[1]) * (60 if duration[2] == "시간" else 1)
    if pending == "visit_minutes":
        if duration := manual_duration(text, "manual_minutes"):
            patch.update(visit_minutes=duration, activity_duration_required=False)
        elif timing := simple_datetime_edit(text, now.date(), "end"):
            patch.update(timing)
    if edit := re.match(r"(?:방문|관람)\s*(시작|종료|끝)\s*(?:시각|시간)?\s*[:：은는을를]?\s*", text):
        patch.update(simple_datetime_edit(text[edit.end():], now.date(), "start" if edit[1] == "시작" else "end"))
    if patch and day:
        patch["date"] = day
    patch.update(reminder_update(draft, text))
    if patch and (buffer := BUFFER_PATTERN.search(text)):
        patch["arrival_buffer"] = int(buffer[1])
    return patch


def contextual_patch(draft: Draft, patch: dict, fields: dict, text: str, now: datetime, pending: str | None) -> dict:
    kind = fields.get("kind") if isinstance(fields.get("kind"), str) else None
    creating = not draft.title
    # An explicit activity with its own time range remains part of the plan even
    # when the model returns only the travel classification.
    activity = event_kind(text) if creating else None
    if activity and not _WORK_KIND.fullmatch(activity):
        clocks = list(TIME_PATTERN.finditer(text))
        if len(clocks) == 2 and re.fullmatch(r"\s*(?:~|–|-|부터)\s*", text[clocks[0].end():clocks[1].start()]):
            if len(times := mentioned_times(text)) == 2:
                patch.setdefault("start", times[0])
                patch.setdefault("end", times[1])
        if {"start", "end"} <= patch.keys():
            if not patch.get("title"):
                patch["title"] = re.search(rf"(?:팀\s*)?{re.escape(activity)}", text)[0]
            if patch.get("origin") == patch.get("destination"):
                patch.pop("origin", None)
            if match := _ACTIVITY_TRANSPORT.search(text):
                modes = [mode for mode in TRAVEL_WORDS if mode != "NONE" and travel_mentioned(mode, match[0])]
                if len(modes) == 1:
                    patch["travel"] = modes[0]
            if kind == "movement":
                kind = "destination_activity"
    travel_activity = patch.get("travel") not in {None, "NONE"} and kind != "movement" and "start" in patch and "end" in patch
    if creating and (kind in {"movement", "destination_activity"} or travel_activity or (
        patch.get("destination") and _MOVEMENT.search(text)
    )):
        has_activity = kind == "destination_activity" or travel_activity or patch.get("activity_at_destination", False)
        explicit_arrival = arrival_edit(text, pending, None)
        if explicit_arrival:
            patch.update(explicit_arrival)
        elif patch.get("basis") not in {"arrival", "departure"} and "출발" in _TRIP_ALARM.sub("", text) and (times := mentioned_times(text)):
            patch.update(basis="departure", start=times[0])
        elif patch.get("basis") not in {"arrival", "departure"}:
            patch["basis"] = "travel"
            if not has_activity and "unassigned_time" not in patch and len(times := mentioned_times(text)) == 1:
                patch["unassigned_time"] = times[0]
                patch.pop("start", None)
        patch.update(trip_alarm_update(text))
        patch.update(movement_only=not has_activity, activity_at_destination=has_activity)
        if (kind == "destination_activity" or travel_activity) and not patch.get("end"):
            patch["activity_duration_required"] = True
        if patch.get("travel") == "NONE":
            patch.pop("travel")
    elif creating and kind == "activity" and not patch.get("destination") and not _MOVEMENT.search(text):
        patch.setdefault("travel", "NONE")
    if creating and not patch.get("alarm_only"):
        complex_plan = bool(fields.get("complex_plan") is True or _COMPLEX.search(text) or patch.get("complex_plan"))
        group = bool(fields.get("group") is True or _GROUP.search(text))
        if complex_plan:
            patch["complex_plan"] = True
            work = academic_task(draft, text)
            if work and work not in {"등록금", "납부"}:
                patch.setdefault("tasks", [{"title": "요구사항 확인", "minutes": 15}, {"title": "작업 내용 점검", "minutes": 20}])
            elif re.search(r"여행|출장", text):
                patch.setdefault("tasks", [{"title": "교통편과 체류 일정 확인", "minutes": 20}, {"title": "짐 챙기기", "minutes": 20}])
        elif not re.search(r"준비|리허설|챙겨|점검", text):
            patch.pop("tasks", None)
        if group:
            patch["group"] = True
    if draft.group or patch.get("group"):
        if re.search(r"(?:아직|미정|미확정|연락\s*전)|(?:안|못)\s*(?:했|잡|정|확정)", text) and (pending == "group_status" or re.search(r"약속|연락|확정", text)):
            patch["group_status"] = "unconfirmed"
        elif (pending == "group_status" and is_affirmative(text)) or re.search(r"(?:확정했|확정됐|약속\s*잡았|연락했|정했)", text):
            patch["group_status"] = "confirmed"
        elif pending == "group_status" and _NEGATIVE.fullmatch(text):
            patch["group_status"] = "unconfirmed"
    return patch


def changed_fields(before: Draft, after: Draft) -> list[str]:
    start_label = "출발 시각" if after.basis == "departure" else "시작 시각"
    labels = {"title": "제목", "date": "날짜", "start": start_label, "end": "종료 시각", "end_date": "종료 날짜", "basis": "이동 기준",
              "arrival_target": "도착 목표", "due_date": "마감일", "due_time": "마감 시각", "origin": "출발지",
              "submission_offset_minutes": "마감 전 제출 간격(분)",
              "destination": "목적지", "travel": "교통수단", "manual_minutes": "이동 소요 시간", "reminder": "알림 간격",
              "item_reminders": "개별 알림", "arrival_buffer": "도착 여유", "meal": "식사 계획", "meal_minutes": "식사 소요 시간",
              "visit_minutes": "현지 활동 시간", "route_alarm": "이동 알림", "tasks": "준비 항목", "task_reminder_date": "알림 날짜",
              "task_reminder_time": "알림 시각", "group_status": "약속 확정 여부"}
    descriptions = []
    for field, label in labels.items():
        old, new = getattr(before, field), getattr(after, field)
        if old == new or old is None or (field == "basis" and old == "travel") or (
            field == "visit_minutes" and before.activity_duration_required
        ) or (
            field in {"origin", "destination"} and old in UNSPECIFIC_PLACES
        ):
            continue
        if field == "tasks":
            new = ", ".join(f"{task.title} {task.minutes}분" for task in new or []) or "준비 항목 없음"
        elif hasattr(new, "strftime"):
            new = new.strftime("%H:%M" if field.endswith("time") or field in {"start", "end", "arrival_target"} else "%Y-%m-%d")
        elif field == "travel" and new:
            new = {"NONE": "이동 없음", "TRANSIT": "대중교통", "DRIVE": "자동차", "WALK": "도보", "BICYCLE": "자전거"}[new]
        elif field == "basis":
            new = {"event": "활동", "travel": "미정", "departure": "출발", "arrival": "도착"}[new]
        elif field == "route_alarm" and new:
            new = {"departure": "출발 시각", "arrival": "예상 도착 시각"}[new]
        elif field == "item_reminders":
            new = ", ".join(f"{kind} {minutes}분 전" for kind, minutes in new.items()) or "기본 알림"
        descriptions.append(f"{label} → {new if new is not None else '미정'}")
    return descriptions


def route_key(draft: Draft) -> tuple:
    return draft.basis, draft.origin, draft.destination, draft.travel, draft.route_target(), draft.manual_minutes


def local_update(draft: Draft, text: str, now: datetime, pending: str | None) -> dict:
    if not draft.title:
        return {}
    if pending == "manual_minutes" and (duration := manual_duration(text, pending)) is not None:
        return {"manual_minutes": duration}
    end_label = _END_LABEL.match(text)
    start_label = re.match(r"(?:시작|출발)\s*(?:시각|시간)?\s*[:：은는을를]?\s*", text)
    if end_label or _END_SUFFIX.search(text) or pending in {"end_period", "end_optional"}:
        pending = "end"
    elif start_label or pending == "start_period":
        pending = "start"
    elif not pending and re.search(r"(?:시|분|반|:\d{2})\s*(?:으로|로)\s*(?:바꿔|수정)", text):
        pending = "start"
    time_field = end_label or start_label
    value = text[time_field.end():] if time_field else text
    if pending == "end":
        value = _END_SUFFIX.sub("", value).strip()
        if _UNDECIDED_CLOCK.fullmatch(value):
            return {"end": None, "end_date": None, "end_unknown": True, "pending_clock": None}
        if draft.basis == "event" and draft.date and draft.start and (duration := manual_duration(value, "manual_minutes")):
            end = draft.start_at() + timedelta(minutes=duration)
            return {"end": end.time(), "end_date": end.date() if end.date() != draft.date else None}
    if (clock := draft.pending_clock) and pending == clock.field and (resolved := resolve_period(value, clock.clock)):
        date_field = "end_date" if clock.field == "end" else "date"
        return {clock.field: resolved, "pending_clock": None, **({date_field: clock.day} if clock.day else {})}
    value = re.sub(r"\s*수정해\s*줘[.!]?\Z", " 바꿔줘", value)
    if date_or_time := simple_datetime_edit(value, now.date(), pending, relative_to=draft.date if pending == "end" else None,
                                            keep_ambiguous=True):
        if clock and clock.field == pending and pending in date_or_time:
            date_field = "end_date" if pending == "end" else "date"
            if clock.day and date_field not in date_or_time:
                date_or_time[date_field] = clock.day
            date_or_time["pending_clock"] = None
        return date_or_time
    if re.fullmatch(r"(?:소요(?:\s*시간)?[ :이은는]*\d{1,3}(?:\s*분)?|\d{1,3}\s*분\s*(?:정도\s*)?걸려요?)[.!]?", text):
        if DURATION_PATTERN.search(text):
            return grounded_patch(draft, {}, text, now, pending)
    if pending == "travel":
        for mode, words in TRAVEL_WORDS.items():
            for word in words:
                if re.fullmatch(re.escape(word) + r"(?:로|으로)?(?:\s*(?:갈게|갈 거야|갈거야|요|입니다))?[.!]?", text.lower()):
                    return {"travel": mode}
    if pending in {"origin", "destination"} and not re.search(r"에서|부터|까지", text):
        place = re.fullmatch(r"([가-힣\d][가-힣\d .-]{0,32}(?:역|터미널|정류장|공항))(?:이요|요|입니다)?[.!]?", text)
        if place:
            return {pending: place[1]}
    return {}


def create_workflow(settings: Settings, clock=lambda: datetime.now(KST)):
    local_calendar = GoogleCalendar(settings)

    def clarify_unchanged(state: State, draft: Draft, guidance: str, trace: list[str], turn: list[dict], *, topic=False):
        pending = state.get("pending")
        attempts = state.get("unresolved_turns", 0) + 1
        example = None if topic else RETRY_EXAMPLES.get(pending)
        if pending and attempts >= 3:
            guidance = "이 항목은 미정으로 두었어요. 결정되면 이어서 반영할게요."
        elif pending and attempts == 2:
            guidance = "지금까지 정한 내용은 초안에 있어요. 이 항목을 지금 정하기 어렵다면 ‘보류해줘’라고 답할 수 있어요."
            if example:
                guidance += f" 계속하려면 {example}처럼 답해 주세요."
        elif example:
            prefix = "입력에서 다음 항목을 확정할 수 없었어요."
            if pending == "start" and draft.date:
                prefix = f"일정 날짜는 {draft.date:%m월 %d일}로 정했어요."
            if pending == "task_schedule" and (due := draft.due_at()):
                prefix = f"마감은 {due:%m월 %d일 %H:%M}으로 잡혀 있어요. 이제 작업을 시작할 때를 정할 차례예요."
            guidance = f"{prefix} {example}처럼 답해 주세요."
        elif not topic and draft.pending_clock and pending in {"start_period", "end_period"}:
            guidance = f"{draft.pending_clock.clock.hour}시는 확인했어요. ‘오전’이나 ‘오후’ 중 어느 쪽인가요?"
        elif pending and state.get("reply") == guidance:
            guidance = "이번 답으로는 그 항목이 아직 불분명해요. 현재 일정에 어떻게 반영할지 조금 더 구체적으로 알려주세요."
        return {"reply": guidance, "ready": False, "trace": trace, "unresolved_turns": attempts,
                **with_tool_result({"tool_turn": turn}, guidance, "변경 없음")}

    def extract(state: State):
        active = state.get("draft", Draft())
        text = state["text"]
        now = clock()
        shelf = state.get("paused_drafts", [])
        text, switching = topic_input(active, text, now)
        if not text:
            return {"reply": "새로 계획할 일의 이름이나 내용을 알려주세요. 지금 초안은 그대로 두었어요.",
                    "ready": False, "trace": []}
        if switching and len(shelf) >= MAX_PAUSED_DRAFTS and pause_active(state):
            return {"reply": "보류 초안이 20개 있어요. 기존 초안을 잃지 않도록 새 초안을 열지 않았어요.",
                    "ready": False, "trace": []}
        draft = Draft() if switching else active
        pending = None if switching else state.get("pending")
        effective = {"text": text} if switching else {**state, "text": text}
        work_kind = academic_task(draft, "")
        if work_kind and work_kind not in _PAYMENT_KINDS and re.fullmatch(r"납부(?:가|는)?\s*(?:뭐야|뭔데|무슨\s*뜻이야|왜\s*나와)[.? ]*", text):
            return {"reply": "‘납부’는 돈을 낸다는 뜻이에요. 여기서는 과제를 제출하는 일정이에요.",
                    "ready": False, "trace": []}
        if not switching and state.get("retry_lookup") and re.fullmatch(r"다시\s*(?:조회|계산|시도)(?:해\s*줘|해)?[.! ]*", text):
            return {"ready": True, "now": now, "plan": None, "calendar_checked": False,
                    "trace": ["조회 다시 시도"]}
        fields, model_text, turn = None, "", []
        trace = ["별도 일정으로 분리"] if switching else []
        model_failure = None
        try:
            read_model = read_groq if settings.llm_provider == "groq" else read_ollama
            fields, model_text, model_trace, turn = read_model(effective, draft, now, settings)
            trace.extend(model_trace)
        except UserError as error:
            model_failure = error
            trace.append(f"{settings.llm_service} 해석 실패")

        try:
            patch = movement_update(draft, text, now, pending) or alarm_update(draft, text, now)
            if not patch:
                patch = task_update(draft, text, now, pending) or place_correction(draft, text)
            if not patch and not draft.title:
                patch = direct_visit(text, now)
                if patch:
                    patch.update(basis="travel", activity_at_destination=True)
            if not patch:
                patch = trip_update(draft, text, now, pending) or local_update(draft, text, now, pending)
            if not patch and pending == "group_status":
                patch = contextual_patch(draft, {}, {}, text, now, pending)
            if not patch and pending == "followup" and (_SKIP.fullmatch(text) or _NEGATIVE.fullmatch(text)):
                patch = {"followup_reviewed": True}
            compact = _COMPACT_MOVEMENT.fullmatch(text) if not draft.title else None
            if model_failure and not patch and not compact and not (switching and event_kind(text)):
                raise model_failure

            interpretation = fields or {}
            intent = interpretation.get("intent")
            if not isinstance(intent, str):
                intent = None
            if intent == "unclear" and not patch and not compact:
                guidance = model_text or ("지금 초안에 정보를 추가하려는 건가요, 별도 일정을 시작하려는 건가요?"
                                          if draft.title else "어떤 일정을 계획하려는지 조금 더 알려주세요.")
                return clarify_unchanged(effective, draft, guidance, trace, turn, topic=True)
            if not patch and intent == "new" and draft.title and not _EDIT_INTENT.search(text):
                evidence = interpretation.get("topic_evidence")
                if not isinstance(evidence, str) or len(evidence.strip()) < 4 or evidence.strip() not in text:
                    return clarify_unchanged(effective, draft, f"‘{draft.title}’ 질문에 대한 답인가요, 별도 일정인가요?",
                                             trace, turn, topic=True)
                return extract({**state, "text": f"새 일정: {text}"})
            if not patch and intent == "followup" and draft.title and not state.get("step", 0):
                return {"ready": False, "trace": trace, "followup_text": text}

            # A resolved answer stays with the current draft even if the model mislabels it.
            if patch and (intent in {"unclear", "followup"} or (draft.title and intent == "new")):
                interpretation = {}
            if patch.get("alarm_only"):
                interpretation = {}
            model_patch = grounded_patch(draft, interpretation, text, now, pending) if interpretation or not patch else {}
            for mentioned, other in (("origin", "destination"), ("destination", "origin")):
                if mentioned in patch and other not in patch and patch[mentioned] == model_patch.get(other):
                    model_patch.pop(other, None)
            if {"due_date", "due_time", "due_midnight_ambiguous", "task_reminder_date", "task_reminder_time",
                    "submission_offset_minutes", "start_unknown", "pending_clock", "unassigned_time",
                    "ambiguous_unassigned"} & patch.keys():
                # These expressions already have a scheduling role. Keep them out of other date/time slots.
                for key in ("date", "start", "end", "end_date"):
                    model_patch.pop(key, None)
            patch = {**model_patch, **patch}
            if compact:
                place = compact["place"].removesuffix("에")
                if not isinstance(patch.get("title"), str) or place not in patch["title"]:
                    patch["title"] = f"{place} 이동"
                patch.setdefault("destination", place)
            if patch:
                trace.append("규칙으로 입력 보완" if not interpretation else "입력 근거 검증")
            if switching and not patch.get("title"):
                kind = event_kind(text)
                if kind:
                    patch["title"] = {"등록금": "등록금 납부", "납부": "납부", "팀플": "팀플 준비",
                                      "과제": "과제", "회의": "회의", "발표": "발표"}.get(kind, kind)
                else:
                    return {"reply": "새 일정의 이름이나 내용을 조금만 더 알려주세요. 이전 초안은 그대로예요.",
                            "ready": False, "trace": trace}
            if patch:
                patch = contextual_patch(draft, patch, interpretation, text, now, pending)
            if not patch:
                missing = draft.missing()
                if pending == "manual_minutes":
                    guidance = state.get("feedback")
                elif pending == "meal":
                    guidance = MEAL_QUESTION
                elif pending == "deadline_time":
                    guidance = "몇 시까지 해야 하나요? 오전/오후가 들어간 시각이나 ‘몰라’라고 알려주세요."
                elif pending == "deadline_midnight":
                    guidance = state.get("feedback")
                elif pending in {"task_schedule", "task_reminder", "task_reminder_date"}:
                    guidance = state.get("feedback")
                else:
                    guidance = (state.get("feedback") if pending in {"followup", "group_status"} else None) or (
                        missing[0][1] if draft.title and missing else model_text)
                if re.search(r"(?:등록|저장|조회|확정).{0,12}(?:완료|했|됐|되었)", guidance):
                    guidance = ""
                guidance = guidance or "계획할 일이나 바꾸고 싶은 항목을 알려주세요."
                if draft.title and pending == "origin" and re.search(r"^어디까지|^지금까지|^초안", text):
                    guidance = f"지금까지의 초안은 오른쪽에서 확인할 수 있어요. {guidance}"
                return clarify_unchanged(effective, draft, guidance, trace, turn)
            if patch.get("ambiguous_arrival") and draft.arrival_target:
                patch.pop("arrival_target", None)
            if any(key in patch and patch[key] != getattr(draft, key)
                   for key in ("travel", "origin", "destination", "date", "arrival_target")) and "manual_minutes" not in patch:
                patch["manual_minutes"] = None
            if patch.get("basis") == "arrival" and draft.basis == "departure":
                patch.setdefault("start", None)
                patch.setdefault("end", None)
            if ("start" in patch and patch["start"] is not None) and draft.start_unknown:
                patch.setdefault("start_unknown", False)
            if patch.get("end") is not None:
                patch.setdefault("end_unknown", False)
            if patch.get("date") and draft.date and draft.end_date and "end_date" not in patch:
                patch["end_date"] = patch["date"] + (draft.end_date - draft.date)
            if (patch.get("basis", draft.basis) == "event" and
                academic_task(draft, patch.get("title") or text) and draft.travel is None):
                patch.setdefault("travel", "NONE")
            updated = Draft.model_validate({**draft.model_dump(), **patch})
            if (updated.basis == "event" and ("end" in patch or "end_date" in patch) and updated.date and updated.start
                    and updated.end and updated.times()[1] <= updated.times()[0]):
                guidance = (f"같은 날 {updated.end:%H:%M}은 시작 시각 {updated.start:%H:%M}보다 앞서요. "
                            "다음 날에 끝난다면 ‘다음 날 오후 4시’처럼 날짜와 시각을 알려주세요.")
                return {"reply": guidance, "ready": False, "pending": "end", "trace": trace,
                        **with_tool_result({"tool_turn": turn}, guidance, "종료 날짜·시각 확인")}
            if updated == draft and draft.title and not switching:
                guidance = state.get("feedback") or "지금 초안에 반영된 내용이에요. 다음으로 정할 항목을 알려주세요."
                return clarify_unchanged(state, draft, guidance, trace, turn)
        except ValidationError:
            guidance = "입력값을 확인해주세요. 시각은 HH:MM, 준비 시간은 5~240분으로 알려줄 수 있어요."
            return {"reply": guidance, "ready": False, "trace": trace, "plan": None, "travel_preview": None,
                    **with_tool_result({"tool_turn": turn}, guidance, "입력 검증 실패")}
        except UserError as error:
            if error is model_failure:
                return {"reply": str(error), "ready": False, "trace": trace}
            return {"reply": str(error), "ready": False, "trace": trace, "plan": None,
                    **with_tool_result(state, str(error), "모델 요청 실패")}
        route_details = []
        for field, label in (("origin", "출발지"), ("destination", "목적지"), ("travel", "교통수단")):
            if (value := getattr(updated, field)) and value != getattr(draft, field) and value != "NONE":
                route_details.append(f"{label} {MODE_NAMES[value] if field == 'travel' else value}")
        return {
            "draft": updated, "plan": None, "travel_preview": None, "saved": False, "failed_save": False,
            "calendar_checked": False, "retry_lookup": False, "ready": True,
            "unresolved_turns": 0,
            "acknowledgement": f"반영한 정보는 {', '.join(route_details)}입니다." if route_details else None,
            "step": state.get("step", 0),
            "trace": trace, "now": now, "tool_turn": turn,
            **({
                "paused_drafts": [*pause_active(state), *shelf],
                "pending": None, "feedback": "", "utterances": [], "archive_ref": None,
                "route": None, "links": [],
                "step": 0, "route_cache": {},
            } if switching else {}),
        }

    def validate_draft(state: State):
        draft = state["draft"]
        def ask(field, question, reason="추가 정보 필요"):
            return {"ready": False, "reply": question, "pending": field, "acknowledgement": None,
                    **with_tool_result(state, question, reason)}
        if clock := draft.pending_clock:
            label = "종료" if clock.field == "end" else "출발" if draft.basis == "departure" else "시작"
            hour = f"{clock.clock.hour}시" + (f" {clock.clock.minute}분" if clock.clock.minute else "")
            return ask(f"{clock.field}_period", f"{label} {hour}는 오전인가요, 오후인가요?")
        if draft.due_midnight_ambiguous:
            day = draft.due_date or state["now"].date()
            later = day + timedelta(days=1)
            return ask("deadline_midnight", f"‘자정’은 날짜가 헷갈릴 수 있어요. {day:%m월 %d일} 00:00(그날 시작)과 "
                       f"{later:%m월 %d일} 00:00(그날 끝) 중 어느 쪽이 마감인가요? ‘24시’는 그날 끝이에요.")
        if draft.due_date and draft.due_time is None and not draft.due_time_unknown:
            return ask("deadline_time", f"마감일은 {draft.due_date:%m월 %d일}이에요. 몇 시까지 해야 하나요? 모르면 ‘몰라’라고 해주세요.")
        if draft.alarm_only and draft.task_reminder_time is None:
            return ask("task_reminder", "몇 시에 알림을 받을까요? 오전/오후 또는 24시간제 시각으로 알려주세요.")
        if draft.task_reminder_time is not None:
            if not draft.task_reminder_date:
                return ask("task_reminder_date", f"{draft.task_reminder_time:%H:%M} 알림은 어느 날로 잡을까요?")
            alarm_at = datetime.combine(draft.task_reminder_date, draft.task_reminder_time, KST)
            due = draft.due_at()
            if (due and alarm_at >= due) or (draft.due_date and alarm_at.date() > draft.due_date):
                limit = due.strftime("%m월 %d일 %H:%M") if due else f"{draft.due_date:%m월 %d일}"
                return ask("task_reminder", f"요청한 알림 {alarm_at:%m월 %d일 %H:%M}은 마감 {limit}보다 앞서지 않아서 잡지 않았어요. "
                           "마감 전에 언제 알려줄까요?", "알림 시각 검증 실패")
            if alarm_at <= state["now"]:
                return ask("task_reminder", "요청한 알림 시각이 이미 지났어요. 앞으로의 날짜와 시각을 알려주세요.", "알림 시각 검증 실패")
            return {"ready": True, "pending": None}
        missing = draft.missing()
        if draft.due_date:
            timing = f" {draft.due_time:%H:%M}" if draft.due_time is not None else ""
            payment = academic_task(draft, "") in _PAYMENT_KINDS
            submission = draft.submission_at()
            if draft.submission_offset_minutes and not submission:
                return ask("deadline_time", "제출 목표를 계산하려면 공식 마감 시각이 필요해요. 몇 시까지인가요?")
            if submission and submission <= state["now"]:
                return ask("submission", f"제출 목표인 {submission:%m월 %d일 %H:%M}이 지났어요. 마감 몇 시간 전으로 다시 잡을까요?")
            if draft.start_unknown:
                return ask("task_schedule", f"마감은 {draft.due_date:%m월 %d일}{timing}로 남겨뒀어요. 시작 시각은 비워둘게요. "
                           "원하면 마감 전에 알림 받을 날짜와 시각만 알려주세요.")
            if not payment and draft.date is None and draft.start is None:
                target = f"제출 목표는 {submission:%m월 %d일 %H:%M}이에요. " if submission else f"마감은 {draft.due_date:%m월 %d일}{timing}이에요. "
                return ask("task_schedule", target + "작업은 언제 시작할까요? ‘마감 하루 전’처럼 답해도 돼요.")
            for index, (field, _) in enumerate(missing):
                if field == "date":
                    action_label = "납부할" if payment else "작업을 시작할"
                    missing[index] = ("date", f"마감은 {draft.due_date:%m월 %d일}{timing}이에요. 실제로 어느 날 {action_label} 예정인가요?")
                elif field == "start":
                    missing[index] = ("start", "몇 시에 납부할까요?" if payment else f"{draft.date:%m월 %d일} 몇 시에 작업을 시작할까요?")
                elif field == "end" and not payment:
                    missing[index] = ("end", "작업에 얼마나 걸릴까요? 예상 소요 시간이나 종료 시각을 알려주세요.")
            limit_date = submission.date() if submission else draft.due_date
            limit_time = submission.time() if submission else draft.due_time
            limit_name = "제출 목표" if submission else "마감"
            if draft.date and (draft.date > limit_date or
                (draft.date == limit_date and draft.start and limit_time is not None and draft.start > limit_time)):
                missing.insert(0, ("date" if draft.date > limit_date or draft.start is None else "start",
                                   f"작업 일정이 {limit_name} 뒤예요. 앞선 날짜나 시간을 알려주세요."))
            elif not payment and draft.end and (end_day := draft.end_date or draft.date) and (
                end_day > limit_date or (end_day == limit_date and limit_time is not None and draft.end > limit_time)
            ):
                missing.insert(0, ("end", f"작업이 {limit_name} 뒤에 끝나요. 그 전에 마칠 수 있게 소요 시간을 조정할까요?"))
        if draft.date and draft.date < state["now"].date():
            missing.insert(0, ("date", f"{draft.date:%m월 %d일}은 지났어요. 날짜를 다시 알려주세요."))
        if missing:
            field, question = missing[0]
            if acknowledgement := state.get("acknowledgement"):
                if field == "basis" and state.get("pending") == "basis":
                    question = "몇 시에 떠날지 정할까요, 몇 시까지 도착할지 정할까요?"
                reply = f"{acknowledgement} {question}"
            else:
                reply = f"'{draft.title}' 초안에 반영했어요. {question}" if draft.title else question
            return {"ready": False, "reply": reply, "pending": field,
                    "acknowledgement": None,
                    **with_tool_result(state, question, "추가 정보 필요")}
        if draft.start_at() <= state["now"]:
            reply = f"{draft.start_at():%m월 %d일 %H:%M}은 이미 지났어요. 날짜나 시각을 다시 알려주세요."
            return {"ready": False, "reply": reply, "pending": "arrival_target" if draft.basis == "arrival" else "start",
                    **with_tool_result(state, reply, "시각 검증 실패")}
        if draft.group and draft.group_status is None:
            return ask("group_status", "함께하는 분들과 약속을 확정했나요? 미정이면 지금 가능한 시간을 확인하고, 확정 후 전날에 장소와 시각을 다시 공유하면 좋아요.")
        if draft.basis == "event" and draft.end_unknown:
            return ask("end_optional", "종료 시각은 미정으로 둘게요. 이후 이동이나 다른 정보를 이어서 알려주세요.")
        return {"ready": True, "pending": None, "acknowledgement": None}

    def validate(state: State):
        root = state["draft"]
        drafts = [root, *root.followups]
        selected = min(state.get("step", 0), len(root.followups))
        deferred = None
        for index in [selected, *(index for index in range(len(drafts)) if index != selected)]:
            draft = drafts[index]
            result = validate_draft({**state, "draft": draft})
            if not result["ready"]:
                if index:
                    result["reply"] = f"후속 일정 {index} · {result['reply']}"
                if result.get("pending") == "end_optional":
                    if deferred is None:
                        deferred = {**result, "step": index}
                    continue
                return {**result, "step": index}
        if deferred:
            return deferred
        return {"ready": True, "pending": None, "step": state.get("step", 0)}

    def propose(state: State, runtime: Runtime[WorkflowContext]):
        calendar = runtime.context.calendar if runtime.context else local_calendar
        root = state["draft"]
        trace = state["trace"].copy()
        now = state["now"]
        drafts = [root, *root.followups]
        routes = []
        blocks = []
        cache = state.get("route_cache", {})
        used_routes = {}
        for index, draft in enumerate(drafts):
            route = None
            if draft.travel != "NONE" and not draft.is_reminder_only():
                key = route_key(draft)
                try:
                    route = cache.get(key) if not state.get("retry_lookup") else None
                    if route is None:
                        started = monotonic()
                        route = lookup_route(draft, settings)
                        trace.append(f"이동 시간 조회 · {route.source} · {monotonic() - started:.2f}초")
                    used_routes[key] = route
                except UserError as error:
                    return {"reply": str(error), "trace": trace, "retry_lookup": True, "route": None,
                            "route_cache": used_routes, "travel_preview": None, "pending": "manual_minutes", "step": index,
                            **with_tool_result(state, str(error), "이동 조회 실패")}
            routes.append(route)
            try:
                if draft.meal is None and travel_overlaps_meal(draft, route):
                    travel_preview = make_plan(draft.model_copy(update={"movement_only": True, "activity_at_destination": False}), route, [], now)
                    return {"route": route, "route_cache": used_routes, "travel_preview": travel_preview, "trace": trace,
                            "reply": MEAL_QUESTION, "pending": "meal", "step": index, "retry_lookup": False,
                            **with_tool_result(state, MEAL_QUESTION, "이동 시간 확인")}
                entries = planned_entries(draft, route)
                if blocks and min(entry.start for entry in entries) < max(entry.end for entry in blocks[-1]):
                    raise UserError(f"‘{draft.title}’이 앞 단계와 겹쳐요. 날짜나 시작 시각을 조정해주세요.")
                blocks.append(entries)
            except UserError as error:
                return {"route": route, "route_cache": used_routes, "step": index, "reply": str(error), "trace": trace,
                        **with_tool_result(state, str(error), "계획 계산 실패")}

        route_state = {"route": routes[state.get("step", 0)], "route_cache": used_routes}
        end = max(entry.end for group in blocks for entry in group)
        if root.complex_plan and root.travel != "NONE" and not root.followup_reviewed:
            question = "다음 이동이나 돌아오는 편도 계획할까요? 예를 들어 ‘다음 날 돌아올 거야’라고 하거나 ‘생략’이라고 알려주세요."
            preview = make_plan(root, routes[0], [], now)
            return {**route_state, "step": 0, "travel_preview": preview, "reply": question, "pending": "followup",
                    "trace": trace, **with_tool_result(state, question, "후속 계획 확인")}

        calendar_error = ""
        try:
            started = monotonic()
            busy = calendar.busy(now, end)
            trace.append(f"캘린더 일정 조회 · {monotonic() - started:.2f}초")
        except UserError as error:
            calendar_error = str(error)
            busy = []
            trace.append("캘린더 일정 조회 실패")
        try:
            plans = []
            for draft, route, entries in zip(drafts, routes, blocks):
                plan = make_plan(draft, route, busy, now)
                plans.append(plan)
                busy = [*busy, *((entry.start, entry.end) for entry in plan.entries)]
            plan = replace(plans[0], entries=tuple(sorted((entry for part in plans for entry in part.entries), key=lambda entry: entry.start)),
                           notices=tuple(notice for part in plans for notice in part.notices))
        except UserError as error:
            return {**route_state, "reply": str(error), "trace": trace,
                    **with_tool_result(state, str(error), "계획 계산 실패")}
        trace.append("일정·준비 시간·알림 계산")
        reply = ('일정과 알림을 정리했어요. 바꿀 내용을 알려주거나, 괜찮으면 “이대로 등록해줘”라고 말하거나 확정 버튼을 눌러주세요.'
                 if not calendar_error else f"계획 초안을 만들었어요. 캘린더 연결을 확인해야 등록할 수 있어요. {calendar_error}")
        if root.group_status == "unconfirmed":
            reply = "참석자에게 가능한 시간을 먼저 확인해 주세요. " + reply
        return {**route_state, "plan": plan, "travel_preview": None, "trace": trace, "reply": reply, "pending": None,
                "retry_lookup": bool(calendar_error),
                "calendar_checked": not calendar_error,
                **with_tool_result(state, calendar_error or "계획 계산 완료. 사용자 확인 대기", "캘린더 조회 실패" if calendar_error else "성공")}

    def confirm(state: State, runtime: Runtime[WorkflowContext]):
        plan = state.get("plan")
        if state.get("approval"):
            return {"reply": "먼저 대화에서 변경 요청을 승인하거나 취소해주세요."}
        if state.get("saved"):
            return {"reply": "이 초안은 이미 Google Calendar에 등록했어요."}
        if not plan:
            return {"reply": "초안을 완성하고 표시된 계획을 확인한 뒤 등록해주세요."}
        if not state.get("calendar_checked"):
            return {"reply": "캘린더 연결과 기존 일정 조회를 확인한 뒤 확정할 수 있어요."}
        if not state.get("failed_save"):
            now = clock()
            if plan.entries[0].start <= now:
                return {"reply": "초안의 첫 시작 시각이 지났어요. 일정을 새로 제안받아주세요.", "plan": None}
            if any(entry.notify_at is not None and entry.notify_at < now for entry in plan.entries):
                refreshed = propose({**state, "now": now, "plan": None, "trace": []}, runtime)
                if refreshed.get("plan") and refreshed.get("calendar_checked"):
                    refreshed["reply"] = "기존 알림 시각이 지나 새 초안을 만들었어요. 변경된 시각을 확인하고 다시 확정해주세요."
                return {"plan": None, **refreshed}
        try:
            calendar = runtime.context.calendar if runtime.context else local_calendar
            links = calendar.save(plan)
        except (UserError, OSError) as error:
            return {"failed_save": True, "reply": str(error) if isinstance(error, UserError)
                    else "데이터 파일에 저장하지 못했어요. 저장 위치와 권한을 확인해주세요."}
        return {"links": links, "saved": True, "failed_save": False,
                "trace": state.get("trace", []) + ["Google Calendar 저장"],
                "reply": f"Google Calendar에 일정 {len(plan.entries)}건을 저장했어요."}

    graph = StateGraph(State, context_schema=WorkflowContext)

    def route_context(state: State):
        text = state["text"]
        if (state.get("approval") or {}).get("register") and is_affirmative(text):
            return {"approval": None, "context_route": "confirm"}
        root = state.get("draft")
        query = _TRAVEL_QUERY.fullmatch(text)
        if not root or not root.title:
            return {"context_route": "extract"}

        parts = [root, *root.followups]
        selected = state.get("step", 0)
        moving = [(index, part) for index, part in enumerate(parts) if part.basis != "event" or part.travel not in {None, "NONE"}]
        if not query:
            pair = _ROUTE_PAIR.match(travel_phrase(text, clock()))
            if not pair or not re.search(r"얼마(?:나)?\s*걸려(?:요)?[?!. ]*$", text):
                return {"context_route": "extract"}
            moving = [(index, part) for index, part in moving if (part.origin, part.destination) == pair.groups()]
            if not moving:
                return {"context_route": "extract"}
        result = {"context_route": "reply", "ready": False, "trace": []}
        if not moving:
            return {**result, "reply": "이 계획의 이동 구간은 아직 정해지지 않았어요. 어디에서 어디로 이동하는지 알려주세요."}
        index, leg = next((entry for entry in moving if entry[0] == selected), moving[-1])
        prefix = f"‘{leg.title}’은 "
        if query and re.sub(r"\s+", "", query["field"]) == "교통수단":
            if leg.travel not in {None, "NONE"}:
                return {**result, "reply": f"‘{leg.title}’의 교통수단은 {MODE_NAMES[leg.travel]}입니다."}
            question = f"{prefix}교통수단이 미정이에요. 대중교통, 자차, 택시 중 어떻게 갈 예정인가요?"
            return {**result, "reply": question, "step": index, "pending": "travel", "feedback": question, "unresolved_turns": 0}
        if leg.manual_minutes:
            return {**result, "reply": f"{prefix}입력하신 기준으로 {leg.manual_minutes}분 걸려요."}
        missing = dict(leg.missing())
        if leg.basis == "travel":
            if not leg.origin or leg.origin in UNSPECIFIC_PLACES:
                missing["origin"] = "어디에서 출발하는지 알려주세요."
            if not leg.destination or leg.destination in UNSPECIFIC_PLACES:
                missing["destination"] = "목적지의 구체적인 지역이나 가까운 역을 알려주세요."
            if leg.travel in {None, "NONE"}:
                missing["travel"] = "어떤 교통수단으로 이동할 예정인가요?"
        field = next((key for key in ("origin", "destination", "travel", "basis", "date", "start", "arrival_period", "arrival_target")
                      if key in missing), None)
        if field:
            question = f"{prefix}이동 시간을 계산하려면 정보가 더 필요해요. {missing[field]}"
            return {**result, "reply": question, "step": index, "pending": field, "feedback": question, "unresolved_turns": 0}
        cache = state.get("route_cache", {})
        key = route_key(leg)
        try:
            route = cache.get(key) or lookup_route(leg, settings)
        except UserError as error:
            question = f"{prefix}{error}"
            return {**result, "reply": question, "step": index, "pending": "manual_minutes", "feedback": question, "unresolved_turns": 0}
        return {**result, "reply": f"{prefix}이동에 약 {route.minutes}분 걸려요.",
                "route": route, "route_cache": {**cache, key: route}, "trace": [f"이동 시간 조회 · {route.source}"]}

    def dialogue(state: State):
        text = state["text"]
        root = state.get("draft", Draft())
        shelf = state.get("paused_drafts", [])
        reset = {"plan": None, "travel_preview": None, "saved": False, "failed_save": False,
                 "calendar_checked": False, "retry_lookup": False, "route": None, "route_cache": {}, "links": [],
                 "linked_movement": None, "unresolved_turns": 0}
        resume = _RESUME.fullmatch(text)
        named = [index for index, item in enumerate(shelf) if item["draft"].title and re.fullmatch(
            rf"{re.escape(item['draft'].title)}(?:\s*(?:일정|초안))?(?:을|를)?(?:\s*(?:다시\s*열어줘|불러와\s*줘|이어서|계속))?[.! ]*", text
        )]

        def question(prompt, **operation):
            return {"approval": {"question": prompt, **operation}, "reply": f"{prompt} ‘네’ 또는 ‘아니요’로 답해주세요.",
                    "ready": False, "trace": []}

        if approval := state.get("approval"):
            if is_affirmative(text):
                return {**approval["updates"], "approval": None, "now": clock()}
            if _NEGATIVE.fullmatch(text):
                return {"approval": None, "reply": "요청을 취소했어요.", "ready": False, "trace": []}
            if text.startswith("아니") and re.search(_END_FIELD, text) and approval.get("source_text"):
                return dialogue({**state, "approval": None, "text": f"종료 {approval['source_text']}", "pending": "end"})
            if not (resume or named or _TOPIC_PREFIX.match(text) or _PAUSE.fullmatch(text) or event_kind(text) or _EDIT_INTENT.search(text)
                    or _MOVEMENT.search(text) or _ALARM_REQUEST.search(text)):
                return {"reply": f"{approval['question']} ‘네’ 또는 ‘아니요’로 답해주세요.", "ready": False, "trace": []}

        if _REGISTER.fullmatch(text):
            if not (state.get("plan") and state.get("calendar_checked")):
                return {"reply": "빠진 정보를 채우고 일정 미리보기를 확인한 뒤 등록해주세요.", "ready": False, "approval": None}
            return question(f"‘{root.title}’의 표시된 계획을 Google Calendar에 등록할까요?", register=True)

        current = pause_active(state)
        if current and re.fullmatch(r"(?:이건|그건|지금\s*건)?\s*(?:나중에|다음에)(?:\s*(?:할래|할게|하고\s*싶어|하자))?[.! ]*", text):
            return {"reply": "지금 초안을 보류할까요, 다른 날짜로 옮길까요? ‘보류해줘’ 또는 새 날짜를 알려주세요.", "ready": False}
        if _PAUSE.fullmatch(text):
            if not current:
                return {"reply": "지금 보류할 초안이 없어요.", "ready": False}
            if len(shelf) >= MAX_PAUSED_DRAFTS:
                return {"reply": "보류할 공간이 가득 찼어요. 보류 초안 하나를 먼저 정리해주세요.", "ready": False}
            return {**reset, "draft": Draft(), "paused_drafts": [*current, *shelf], "pending": None, "feedback": "",
                    "archive_ref": None, "step": 0, "approval": None, "tool_turn": [], "utterances": [], "trace": [],
                    "reply": f"‘{root.title or '현재 초안'}’을 보류했어요. 이어서 계획할 일정을 알려주세요.", "ready": False}

        if delete := _DELETE.fullmatch(text):
            if delete["step"]:
                index = int(delete["step"]) - 1
                if not 0 <= index < len(root.followups):
                    return {"reply": "삭제할 후속 일정을 찾지 못했어요.", "ready": False}
                title = root.followups[index].title or "후속 일정"
                remaining = [*root.followups[:index], *root.followups[index + 1:]]
                updated = root.model_copy(update={"followups": remaining})
                return question(f"‘{title}’ 후속 일정을 삭제할까요?", updates={
                    **reset, "draft": updated, "step": 0, "pending": None, "feedback": "", "ready": True,
                    "trace": ["후속 일정 삭제"],
                })
            index = int(delete["index"]) - 1 if delete["index"] else None
            if (index is not None and not 0 <= index < len(shelf)) or (index is None and not current):
                return {"reply": "삭제할 초안을 찾지 못했어요.", "ready": False}
            title = shelf[index]["draft"].title if index is not None else root.title
            updates = {"paused_drafts": [*shelf[:index], *shelf[index + 1:]]} if index is not None else {
                **reset, "draft": Draft(), "pending": None, "feedback": "", "step": 0,
                "archive_ref": None, "tool_turn": [], "utterances": [],
            }
            return question(f"‘{title or '제목 미정'}’ 초안을 삭제할까요?",
                            updates={**updates, "reply": "초안을 삭제했어요.", "ready": False})

        if resume or named:
            if len(named) > 1:
                return {"reply": "같은 이름의 보류 초안이 있어요. ‘보류 1번 이어서’처럼 번호를 알려주세요.", "ready": False}
            index = int(resume["index"] or 1) - 1 if resume else named[0]
            if not 0 <= index < len(shelf):
                return {"reply": "그 번호의 보류 초안이 없어요.", "ready": False, "trace": []}
            paused = shelf[index]
            return question(f"‘{paused['draft'].title or '보류 초안'}’을 불러올까요?", updates={
                **reset, **paused, "step": paused.get("step", 0), "paused_drafts": [*current, *shelf[:index], *shelf[index + 1:]],
                "tool_turn": [], "trace": ["보류한 일정 초안 복원"], "ready": True,
            })

        step = state.get("step", 0)
        if pending_movement := state.get("linked_movement"):
            if _LINK_EXISTING.fullmatch(text) or re.search(r"(?:약속|일정|모임)\s*(?:뒤|후|끝나고)", text):
                return append_step({**state, "linked_movement": None}, root, pending_movement)
            if re.fullmatch(r"(?:새|별도|다른)\s*일정(?:이야|이요|으로)?[.! ]*", text):
                return dialogue({**state, "linked_movement": None, "text": f"새 일정: {pending_movement}"})
        if select := re.match(r"^(?:첫\s*일정|후속(?:\s*일정)?\s*(?P<number>\d{1,3})\s*번)\s*[:：]\s*", text):
            step = int(select["number"] or 0)
            if not 0 <= step <= len(root.followups):
                return {"reply": "해당 번호의 일정이 없어요.", "ready": False}
            text = text[select.end():]
        explicit_new = bool(_TOPIC_PREFIX.match(text))
        link = _FOLLOWUP.match(text) if root.title and not explicit_new else None
        if link:
            text = text[link.end():].strip()
        visit_step = root.complex_plan and VISIT_REQUEST.match(text) and re.search(r"가서|가면", text)
        after_event = re.search(r"(?:약속|일정|모임)\s*(?:이\s*)?(?:뒤|후|끝나고|마치고)|끝나고|마치고", text)
        home = HOME_TRIP.search(text)
        if link or (root.title and not step and not explicit_new and (_RETURN.search(text) or visit_step or (home and after_event))):
            return append_step(state, root, text)
        if root.title and not explicit_new and home:
            for index, part in reversed(list(enumerate(root.followups, 1))):
                if part.movement_only and part.destination == home[1]:
                    if not TIME_PATTERN.search(text) and not resolve_date(text, clock().date()) and not any(
                        travel_mentioned(mode, text) for mode in TRAVEL_WORDS if mode != "NONE"
                    ):
                        validation = validate({**state, "now": clock(), "step": index})
                        validation["reply"] = f"‘{part.title}’은 약속 뒤에 이어지는 후속 일정으로 잡았어요."
                        return {**validation, "ready": False}
                    step = index
                    break
            else:
                if root.basis == "event":
                    question = f"‘{root.title}’ 뒤에 {home[1]}로 이동하는 건가요? ‘기존 일정’이나 ‘별도 일정’으로 답해 주세요."
                    return {"reply": question, "linked_movement": text, "approval": None, "ready": False, "trace": []}
        if explicit_new or topic_input(root, text, clock())[1]:
            step = 0
        if step and _END_LABEL.match(text) and root.followups[step - 1].movement_only:
            step = 0
        if (step and root.end_unknown and state.get("pending") == "basis" and TIME_PATTERN.search(text)
                and not re.search(r"출발|도착", text) and not _END_LABEL.match(text)):
            return {"reply": "그 시각이 약속 종료인지, 이후 이동의 출발 또는 도착인지 알려주세요.",
                    "ready": False, "trace": []}
        draft = root.followups[step - 1] if step else root
        effective = {**state, "draft": draft, "text": text, "step": step, "root_title": root.title}
        if step != state.get("step", 0):
            effective.update(pending=None, feedback="", tool_turn=[])
        result = extract(effective)
        if result.get("followup_text"):
            return append_step(state, root, result["followup_text"])
        if "paused_drafts" in result and result.get("draft"):
            result["paused_drafts"] = [*current, *shelf]
        elif updated := result.get("draft"):
            if step:
                followups = root.followups.copy()
                followups[step - 1] = updated
                result.update(draft=root.model_copy(update={"followups": followups}), step=step)
            descriptions = changed_fields(draft, updated) if draft.title else []
            if state.get("pending") in {"deadline_time", "deadline_midnight"} and draft.due_time is None:
                descriptions = [change for change in descriptions if not change.startswith("마감일 →")]
            if descriptions:
                details = " / ".join(descriptions)
                return question(f"‘{draft.title}’에 다음 변경을 적용할까요? {details}.", updates=result, source_text=text)
        return {**result, "approval": None, "linked_movement": None if "paused_drafts" in result else state.get("linked_movement")}

    def append_step(state: State, root: Draft, text: str):
        if not text:
            return {"reply": "후속 단계에서 할 일이나 이동할 곳을 알려주세요.", "ready": False}
        previous = root.followups[-1] if root.followups else root
        now = clock()
        if (home := HOME_TRIP.search(text)) or _RETURN.search(text):
            day = resolve_date(text, now.date())
            if day is None and previous.date and re.search(r"다음\s*날|당일|같은\s*날", text):
                day = previous.date + timedelta(days=1 if re.search(r"다음\s*날", text) else 0)
            if day is None and home and previous.end:
                day = previous.end_date or previous.date
            base = Draft(title=f"{home[1]} 이동" if home else "돌아오는 이동", date=day, basis="travel", movement_only=True,
                         origin=previous.destination if re.search(r"거기서|그곳에서", text) else None,
                         destination=home[1] if home else root.origin if re.search(r"원래\s*출발지", text) else None)
            fields = (movement_update(base, text, now, "basis") or {}) | place_correction(base, text)
            result = {"draft": Draft.model_validate({**base.model_dump(), **fields}), "now": now,
                      "trace": [], "ready": True}
        else:
            result = extract({"text": text})
        if not result.get("ready") or not result["draft"].title:
            return {"trace": result.get("trace", []), "ready": False,
                    "reply": result.get("reply") or "후속 단계에서 할 일과 장소를 알려주세요."}
        updated = root.model_copy(update={"followups": [*root.followups, result["draft"]], "followup_reviewed": True})
        return {**result, "draft": updated, "step": len(updated.followups), "approval": None, "linked_movement": None, "plan": None,
                "travel_preview": None, "calendar_checked": False, "retry_lookup": False, "links": [], "saved": False}

    def remember(state: State):
        result = dialogue(state)
        recent = result.get("utterances", state.get("utterances", []))
        return {**result, "utterances": [*recent[-3:], state["text"][:500]]}

    graph.add_node("context", route_context)
    graph.add_node("extract", remember)
    graph.add_node("validate", validate)
    graph.add_node("propose", propose)
    graph.add_node("confirm", confirm)
    graph.add_conditional_edges(
        START, lambda s: "restore" if s["action"] == "restore" else (
            "confirm" if s["action"] == "confirm" or (not s.get("approval") and is_confirmation(s.get("text", ""))) else "message"
        ),
        {"message": "context", "confirm": "confirm", "restore": "validate"},
    )
    graph.add_conditional_edges("context", lambda s: s["context_route"],
                                {"extract": "extract", "confirm": "confirm", "reply": END})
    graph.add_conditional_edges("extract", lambda s: s["ready"], {True: "validate", False: END})
    graph.add_conditional_edges("validate", lambda s: s["ready"] and s["action"] != "restore",
                                {True: "propose", False: END})
    graph.add_edge("propose", END)
    graph.add_edge("confirm", END)
    return graph.compile()
