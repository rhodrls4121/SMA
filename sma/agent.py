import json
import re
from datetime import datetime, timedelta
from time import monotonic
from typing import TypedDict

import requests
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from .config import ROOT, Settings
from .domain import KST, WEEKDAYS, Draft, Plan, Route, UserError, make_plan, planned_entries
from .korean_time import arrival_edit, mentioned_times, resolve_date, simple_datetime_edit
from .providers import GoogleCalendar, lookup_route

SAMPLE_REQUEST = "내일 14:00~15:00 팀 발표. 대중교통으로 갈 거고 발표 준비도 필요해."
SAMPLE_ROUTE = "출발지: 오산역 / 목적지: 수원역"
TOOL_NAME = "update_schedule_draft"
PROMPT_PATH = ROOT / "prompts" / "schedule_agent.txt"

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
MEAL_QUESTION = "밥은 출발 전에 먹을까요, 도착 후에 먹을까요? 생략해도 돼요."
REMINDER_LABEL = re.compile(r"(?:알림|리마인드|알려)(?:만|은|을)?\s*")
REMINDER_OFFSET = re.compile(r"(\d{1,3})\s*(시간|분)\s*(?:전|앞)")
BUFFER_PATTERN = re.compile(r"(\d{1,3})\s*분\s*(?:정도\s*)?(?:여유|일찍)")
HOME_TRIP = re.compile(r"(본가|고향|기숙사)(?:에|로)?\s*(?:내려가|올라가|이동|가(?:요|려고|겠|는|고|기로|야|[.!?\s]|$))")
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
        **{key: {"type": "string"} for key in ("title", "date", "start", "end", "origin", "destination", "arrival_target")},
        "basis": {"type": "string", "enum": ["event", "departure", "arrival"]},
        "travel": {"type": "string", "enum": list(TRAVEL_WORDS)},
        "manual_minutes": {"type": "integer"},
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


class State(TypedDict, total=False):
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
    route_key: tuple | None
    travel_preview: Plan | None
    utterances: list[str]


def is_confirmation(text: str) -> bool:
    return bool(re.fullmatch(r"이대로\s*(?:확정|등록|저장)\s*(?:해\s*(?:줘(?:요)?|주세요)|할게(?:요)?)?[.!\s]*", text))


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


def ollama_request(state: State, draft: Draft, now: datetime, settings: Settings) -> dict:
    text = state["text"]
    try:
        prompt = PROMPT_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        raise UserError("prompts/schedule_agent.txt 파일을 읽을 수 없어요. 파일이 있는지 확인해주세요.") from None
    context = {
        "현재": f"{now.isoformat(timespec='minutes')} {WEEKDAYS[now.weekday()]}요일",
        "날짜 힌트": resolved.isoformat() if (resolved := resolve_date(text, now.date())) else None,
        "초안": draft.model_dump(mode="json", exclude_none=True, exclude_defaults=True),
        "최근 사용자 발화": state.get("utterances", []),
        "직전 확인 항목": state.get("pending"),
        "직전 확인 내용": state.get("feedback"),
    }
    return {
        "model": settings.model,
        "stream": False,
        "keep_alive": "10m",
        "messages": [
            {"role": "system", "content": prompt + "\n" + json.dumps(context, ensure_ascii=False)},
            *state.get("tool_turn", []),
            {"role": "user", "content": text},
        ],
        "tools": [{"type": "function", "function": {
            "name": TOOL_NAME, "description": "일정과 준비 초안에 새 정보 및 사용자가 요청한 변경을 반영",
            "parameters": TOOL_SCHEMA,
        }}],
        "options": {"temperature": 0, "num_predict": 360, "num_ctx": 4096},
    }


def read_ollama(state: State, draft: Draft, now: datetime, settings: Settings) -> tuple[dict | None, str, list[str], list[dict]]:
    started = monotonic()
    body = ollama_request(state, draft, now, settings)
    text = state["text"]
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

        arguments, recovered = draft_arguments(message)
        if arguments is not None:
            trace.append(f"Ollama → {TOOL_NAME}" + (" · 텍스트 호출 복구" if recovered else ""))
            return arguments, "", trace, [
                {"role": "user", "content": text[:500]},
                {"role": "assistant", "content": "", "tool_calls": [{"function": {
                    "name": TOOL_NAME, "arguments": arguments,
                }}]},
            ]
        note = str(message.get("content") or "").strip()[:450]
        if "<tool_call>" in note:
            note = ""
        return None, note, trace, []
    except requests.Timeout:
        raise UserError("Ollama 응답 시간이 지났어요. 다시 보내거나 모델 설정을 확인해주세요.") from None
    except (requests.RequestException, ValueError, TypeError, AttributeError, KeyError):
        raise UserError(f"Ollama의 '{settings.model}' 모델을 호출할 수 없어요. 주소와 모델 설치를 확인해주세요.") from None


def with_tool_result(state: State, feedback: str, status: str) -> dict:
    turn = state.get("tool_turn", [])
    result = {"feedback": feedback}
    if turn:
        result["tool_turn"] = [*turn[:2], {
            "role": "tool", "tool_name": TOOL_NAME,
            "content": json.dumps({"상태": status, "결과": feedback}, ensure_ascii=False),
        }]
    return result


def grounded_patch(draft: Draft, raw: dict, text: str, now: datetime, pending: str | None) -> dict:
    """Accept proposed tasks. Require user evidence for fields that control real scheduling."""
    patch = {key: value for key, value in raw.items() if key in TOOL_SCHEMA["properties"] and value is not None}
    patch.pop("arrival_target", None)
    arrival = arrival_edit(text, pending, draft.ambiguous_arrival)
    if patch.get("basis") == "arrival" or draft.basis == "arrival":
        patch.pop("basis", None)
    resolved = resolve_date(text, now.date())
    if resolved:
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
    if len(times) == 1 and pending in {"start", "end"} and not {"start", "end"} & patch.keys():
        patch[pending] = times[0]
    if draft.start is None and len(times) == 1 and "end" not in patch and not re.search(r"종료|끝나|마치|까지", text):
        patch.setdefault("start", times[0])
    if arrival or (draft.basis == "arrival" and not re.search(r"(?:방문|관람).*(?:시작|종료|끝|바꿔|수정)", text)):
        patch.pop("start", None)
        patch.pop("end", None)

    trip = HOME_TRIP.search(text)
    if trip and not draft.title:
        patch.setdefault("title", f"{trip[1]} 이동")
        patch["basis"] = "departure"
        patch.setdefault("destination", trip[1])
        patch.setdefault("tasks", [
            {"title": "교통편 확인", "minutes": 15}, {"title": "짐 챙기기", "minutes": 20},
        ])
    if "basis" in patch and draft.title and not re.search(r"출발|도착|내려가|올라가|회의|약속|온라인", text):
        patch.pop("basis")

    compact_text = "".join(text.lower().split())
    for key in ("origin", "destination"):
        value = patch.get(key)
        if value is not None and (not isinstance(value, str) or "".join(value.lower().split()) not in compact_text):
            patch.pop(key)
    if mode := patch.get("travel"):
        if not isinstance(mode, str) or not travel_mentioned(mode, text):
            patch.pop("travel")
    if duration := DURATION_PATTERN.search(text):
        patch["manual_minutes"] = int(duration[1] or duration[2])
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
    patch = arrival_edit(text, pending, draft.ambiguous_arrival)
    if visit := VISIT_REQUEST.match(text):
        patch.update(title=f"{visit[1]} 방문", destination=visit[1], basis="arrival")
    elif not draft.title and (trip := TRIP_INTENT.match(text)):
        patch.update(title=f"{trip[1]} 여행", destination=trip[1], basis="arrival")
    if draft.basis != "arrival" and patch.get("basis") != "arrival":
        return {}
    day = resolve_date(text, now.date())
    modes = [mode for mode in TRAVEL_WORDS if mode != "NONE" and travel_mentioned(mode, text)]
    if origin := ORIGIN_REPLY.match(text):
        patch["origin"] = origin[1]
    elif pending in {"origin", "destination"} and not (day or modes or patch):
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
    if pending == "meal" or re.search(r"밥|식사|끼니|먹", text):
        choice = re.split(r"말고|대신", text)[-1]
        before = bool(re.search(r"출발\s*전|가기\s*전", choice))
        after = bool(re.search(r"도착\s*(?:후|뒤|해서)|가서", choice))
        if re.search(r"생략|안\s*먹|(?:밥|식사).*(?:빼|제외)", choice):
            patch["meal"] = "none"
        elif before != after:
            patch["meal"] = "before_departure" if before else "after_arrival"
    for phrase, field in ((r"식사|밥", "meal_minutes"), (r"방문|관람", "visit_minutes")):
        if duration := re.search(rf"(?:{phrase})(?:\s*시간)?(?:은|는|을|를)?\s*(\d{{1,3}})\s*(시간|분)", text):
            patch[field] = int(duration[1]) * (60 if duration[2] == "시간" else 1)
    if edit := re.match(r"(?:방문|관람)\s*(시작|종료|끝)\s*(?:시각|시간)?\s*[:：은는을를]?\s*", text):
        patch.update(simple_datetime_edit(text[edit.end():], now.date(), "start" if edit[1] == "시작" else "end"))
    if patch and day:
        patch["date"] = day
    patch.update(reminder_update(draft, text))
    if patch and (buffer := BUFFER_PATTERN.search(text)):
        patch["arrival_buffer"] = int(buffer[1])
    return patch


def local_update(draft: Draft, text: str, now: datetime, pending: str | None) -> dict:
    if not draft.title:
        return {}
    if draft.basis == "arrival" and pending == "manual_minutes":
        if manual := re.fullmatch(r"(?:지도(?:에서|에선)\s*(?:보니|확인하니|확인했는데)?\s*)?(?:(\d{1,2})\s*시간\s*)?(?:(\d{1,3})\s*분)?\s*(?:정도\s*)?(?:걸려요?|걸리더라|걸립니다|걸린대)?[.!]?", text):
            if manual[1] or manual[2]:
                return {"manual_minutes": 60 * int(manual[1] or 0) + int(manual[2] or 0)}
    time_field = re.match(r"(종료|시작|출발)\s*(?:시각|시간)?\s*[:：은는을를]?\s*", text)
    if time_field:
        pending = "end" if time_field[1] == "종료" else "start"
    elif not pending and re.search(r"(?:시|분|반|:\d{2})\s*(?:으로|로)\s*(?:바꿔|수정)", text):
        pending = "start"
    value = text[time_field.end():] if time_field else text
    value = re.sub(r"\s*수정해\s*줘[.!]?\Z", " 바꿔줘", value)
    if date_or_time := simple_datetime_edit(value, now.date(), pending):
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
    calendar = GoogleCalendar(settings)

    def extract(state: State):
        draft = state.get("draft", Draft())
        text = state["text"]
        now = clock()
        pending = state.get("pending")
        if state.get("retry_lookup") and re.fullmatch(r"다시\s*(?:조회|계산|시도)(?:해\s*줘|해)?[.! ]*", text):
            return {"ready": True, "now": now, "plan": None, "calendar_checked": False,
                    "trace": ["조회 다시 시도"]}
        model_text, trace, turn = "", [], []
        try:
            patch = trip_update(draft, text, now, pending) or local_update(draft, text, now, pending)
            if patch and (draft.title or patch.get("title") or "basis" not in patch):
                trace.append("입력값 바로 반영")
            else:
                try:
                    fields, model_text, trace, turn = read_ollama(state, draft, now, settings)
                except UserError:
                    if not patch:
                        raise
                    fields = None
                patch = {**grounded_patch(draft, fields or {}, text, now, pending), **patch}
                if fields is None and patch:
                    trace.append("명시된 날짜·시각과 정보 반영")
            if not patch:
                missing = draft.missing()
                if pending == "manual_minutes":
                    guidance = state.get("feedback")
                elif pending == "meal":
                    guidance = MEAL_QUESTION
                else:
                    guidance = missing[0][1] if draft.title and missing else model_text
                if re.search(r"(?:등록|저장|조회|확정).{0,12}(?:완료|했|됐|되었)", guidance):
                    guidance = ""
                guidance = guidance or "계획할 일이나 바꾸고 싶은 항목을 알려주세요."
                result = {"reply": guidance, "ready": False, "trace": trace,
                          **with_tool_result({"tool_turn": turn}, guidance, "변경 없음")}
                if turn or re.search(r"바꿔|수정|변경|아니야|다르게|빼줘|삭제", text):
                    result.update(plan=None, calendar_checked=False)
                return result
            if any(key in patch and patch[key] != getattr(draft, key)
                   for key in ("travel", "origin", "destination", "date", "arrival_target")) and "manual_minutes" not in patch:
                patch["manual_minutes"] = None
            if patch.get("basis") == "arrival" and draft.basis == "departure":
                patch.setdefault("start", None)
                patch.setdefault("end", None)
            updated = Draft.model_validate({**draft.model_dump(), **patch})
        except ValidationError:
            guidance = "입력값을 확인해주세요. 시각은 HH:MM, 준비 시간은 5~240분으로 알려줄 수 있어요."
            return {"reply": guidance, "ready": False, "trace": trace, "plan": None, "travel_preview": None,
                    **with_tool_result({"tool_turn": turn}, guidance, "입력 검증 실패")}
        except UserError as error:
            return {"reply": str(error), "ready": False, "trace": trace, "plan": None,
                    **with_tool_result(state, str(error), "모델 요청 실패")}
        return {
            "draft": updated, "plan": None, "travel_preview": None, "saved": False, "failed_save": False,
            "calendar_checked": False, "retry_lookup": False, "ready": True,
            "trace": trace, "now": now, "tool_turn": turn,
        }

    def validate(state: State):
        draft = state["draft"]
        missing = draft.missing()
        if draft.date and draft.date < state["now"].date():
            missing.insert(0, ("date", f"{draft.date:%m월 %d일}은 지났어요. 날짜를 다시 알려주세요."))
        if missing:
            field, question = missing[0]
            reply = f"'{draft.title}' 초안에 반영했어요. {question}" if draft.title else question
            return {"ready": False, "reply": reply, "pending": field,
                    **with_tool_result(state, question, "추가 정보 필요")}
        if draft.start_at() <= state["now"]:
            reply = f"{draft.start_at():%m월 %d일 %H:%M}은 이미 지났어요. 날짜나 시각을 다시 알려주세요."
            return {"ready": False, "reply": reply, "pending": "arrival_target" if draft.basis == "arrival" else "start",
                    **with_tool_result(state, reply, "시각 검증 실패")}
        return {"ready": True, "pending": None}

    def propose(state: State):
        draft = state["draft"]
        trace = state["trace"].copy()
        now = state["now"]
        route = None
        route_key = None
        try:
            if draft.travel != "NONE":
                route_key = (draft.basis, draft.origin, draft.destination, draft.travel, draft.route_target(), draft.manual_minutes)
                if draft.basis == "arrival" and route_key == state.get("route_key") and not state.get("retry_lookup"):
                    route = state.get("route")
                if route is None:
                    started = monotonic()
                    route = lookup_route(draft, settings)
                    trace.append(f"이동 시간 조회 · {route.source} · {monotonic() - started:.2f}초")
        except UserError as error:
            return {"reply": str(error), "trace": trace, "retry_lookup": True, "route": None, "route_key": None,
                    "travel_preview": None, "pending": "manual_minutes",
                    **with_tool_result(state, str(error), "이동 조회 실패")}

        route_state = {"route": route, "route_key": route_key}
        try:
            if draft.basis == "arrival" and draft.meal is None:
                travel_preview = make_plan(draft, route, [], now)
                return {**route_state, "travel_preview": travel_preview, "trace": trace,
                        "reply": MEAL_QUESTION, "pending": "meal", "retry_lookup": False,
                        **with_tool_result(state, MEAL_QUESTION, "이동 시간 확인")}
            end = max(entry.end for entry in planned_entries(draft, route))
        except UserError as error:
            return {**route_state, "reply": str(error), "trace": trace,
                    **with_tool_result(state, str(error), "계획 계산 실패")}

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
            plan = make_plan(draft, route, busy, now)
        except UserError as error:
            return {**route_state, "reply": str(error), "trace": trace,
                    **with_tool_result(state, str(error), "계획 계산 실패")}
        trace.append("일정·준비 시간·알림 계산")
        reply = ('일정과 알림을 정리했어요. 바꿀 내용을 알려주거나, 괜찮으면 “이대로 등록해줘”라고 말하거나 확정 버튼을 눌러주세요.'
                 if not calendar_error else f"계획 초안을 만들었어요. 캘린더 연결을 확인해야 등록할 수 있어요. {calendar_error}")
        return {**route_state, "plan": plan, "travel_preview": None, "trace": trace, "reply": reply, "retry_lookup": bool(calendar_error),
                "calendar_checked": not calendar_error,
                **with_tool_result(state, calendar_error or "계획 계산 완료. 사용자 확인 대기", "캘린더 조회 실패" if calendar_error else "성공")}

    def confirm(state: State):
        plan = state.get("plan")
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
                refreshed = propose({**state, "now": now, "plan": None, "trace": []})
                if refreshed.get("plan") and refreshed.get("calendar_checked"):
                    refreshed["reply"] = "기존 알림 시각이 지나 새 초안을 만들었어요. 변경된 시각을 확인하고 다시 확정해주세요."
                return {"plan": None, **refreshed}
        try:
            links = calendar.save(plan)
        except (UserError, OSError) as error:
            return {"failed_save": True, "reply": str(error) if isinstance(error, UserError)
                    else "데이터 파일에 저장하지 못했어요. 저장 위치와 권한을 확인해주세요."}
        return {"links": links, "saved": True, "failed_save": False,
                "trace": state.get("trace", []) + ["Google Calendar 저장"],
                "reply": f"Google Calendar에 일정 {len(plan.entries)}건을 저장했어요."}

    graph = StateGraph(State)
    def remember(state: State):
        return {**extract(state), "utterances": [*state.get("utterances", [])[-3:], state["text"][:500]]}

    graph.add_node("extract", remember)
    graph.add_node("validate", validate)
    graph.add_node("propose", propose)
    graph.add_node("confirm", confirm)
    graph.add_conditional_edges(
        START, lambda s: "confirm" if s["action"] == "confirm" or is_confirmation(s.get("text", "")) else "message",
        {"message": "extract", "confirm": "confirm"},
    )
    graph.add_conditional_edges("extract", lambda s: s["ready"], {True: "validate", False: END})
    graph.add_conditional_edges("validate", lambda s: s["ready"], {True: "propose", False: END})
    graph.add_edge("propose", END)
    graph.add_edge("confirm", END)
    return graph.compile()
