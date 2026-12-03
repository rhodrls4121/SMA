import json
import re
from datetime import datetime, timedelta
from time import monotonic
from typing import TypedDict

import requests
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from .config import ROOT, Settings
from .domain import KST, WEEKDAYS, Draft, Plan, UserError, make_plan, planned_entries
from .korean_time import mentioned_times, resolve_date, simple_datetime_edit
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
REMINDER_PATTERN = re.compile(r"(\d{1,3})\s*(시간|분)\s*(?:전|앞).*(?:알림|알려|리마인드)")
BUFFER_PATTERN = re.compile(r"(\d{1,3})\s*분\s*(?:정도\s*)?(?:여유|일찍)")
HOME_TRIP = re.compile(r"(본가|고향|기숙사)(?:에|로)?\s*(?:내려가|올라가|이동|가(?:요|려고|겠|는|고|기로|야|[.!?\s]|$))")
TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        **{key: {"type": "string"} for key in ("title", "date", "start", "end", "origin", "destination")},
        "basis": {"type": "string", "enum": ["event", "departure"]},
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


def read_ollama(state: State, draft: Draft, now: datetime, settings: Settings) -> tuple[dict | None, str, list[str], list[dict]]:
    started = monotonic()
    text = state["text"]
    try:
        prompt = PROMPT_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        raise UserError("prompts/schedule_agent.txt 파일을 읽을 수 없어요. 파일이 있는지 확인해주세요.") from None
    context = {
        "현재": f"{now.isoformat(timespec='minutes')} {WEEKDAYS[now.weekday()]}요일",
        "날짜 힌트": resolved.isoformat() if (resolved := resolve_date(text, now.date())) else None,
        "초안": draft.model_dump(mode="json", exclude_none=True, exclude_defaults=True),
        "직전 확인 항목": state.get("pending"),
        "직전 확인 내용": state.get("feedback"),
    }
    try:
        response = requests.post(
            settings.ollama_url + "/api/chat",
            json={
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
            },
            timeout=settings.ollama_timeout,
        )
        response.raise_for_status()
        payload = response.json()
        message = payload["message"]
        trace = [f"Ollama 응답 · {monotonic() - started:.2f}초"]
        if isinstance(payload.get("load_duration"), (int, float)) and payload["load_duration"] >= 100_000_000:
            trace.append(f"모델 로드 · {payload['load_duration'] / 1e9:.2f}초")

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
    patch = {key: value for key, value in raw.items() if key in Draft.model_fields and value is not None}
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
        if not isinstance(mode, str) or not any(word in text.lower() for word in TRAVEL_WORDS.get(mode, ())):
            patch.pop("travel")
    if duration := DURATION_PATTERN.search(text):
        patch["manual_minutes"] = int(duration[1] or duration[2])
    else:
        patch.pop("manual_minutes", None)
    patch.pop("reminder", None)
    if reminder := REMINDER_PATTERN.search(text):
        patch["reminder"] = int(reminder[1]) * (60 if reminder[2] == "시간" else 1)
    patch.pop("arrival_buffer", None)
    if buffer := BUFFER_PATTERN.search(text):
        patch["arrival_buffer"] = int(buffer[1])
    if draft.title and not re.search(r"제목|이름|주제|새 일정", text):
        patch.pop("title", None)
    if draft.tasks is not None and not re.search(r"준비|과제|리허설|빼|추가|삭제|제외|넣어", text):
        patch.pop("tasks", None)
    return patch


def local_update(draft: Draft, text: str, now: datetime, pending: str | None) -> dict:
    if not draft.title:
        return {}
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
        if re.fullmatch(r"(?:이대로\s*)?(?:확정|등록|저장)(?:해\s*줘|해|할게|할래)?[.! ]*", text):
            reply = "옆에 있는 Google Calendar에 확정 버튼을 눌러주세요." if state.get("calendar_checked") else "초안과 캘린더 연결을 먼저 확인해주세요."
            return {"reply": reply, "ready": False}
        if state.get("retry_lookup") and re.fullmatch(r"다시\s*(?:조회|계산|시도)(?:해\s*줘|해)?[.! ]*", text):
            return {"ready": True, "now": now, "plan": None, "calendar_checked": False,
                    "trace": ["조회 다시 시도"]}
        model_text, trace, turn = "", [], []
        try:
            patch = local_update(draft, text, now, pending)
            if patch:
                trace.append("입력값 바로 반영")
            else:
                fields, model_text, trace, turn = read_ollama(state, draft, now, settings)
                patch = grounded_patch(draft, fields or {}, text, now, pending)
                if fields is None and patch:
                    trace.append("명시된 날짜·시각과 정보 반영")
            if not patch:
                missing = draft.missing()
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
                   for key in ("travel", "origin", "destination")) and "manual_minutes" not in patch:
                patch["manual_minutes"] = None
            updated = Draft.model_validate({**draft.model_dump(), **patch})
        except ValidationError:
            guidance = "입력값을 확인해주세요. 시각은 HH:MM, 준비 시간은 5~240분으로 알려줄 수 있어요."
            return {"reply": guidance, "ready": False, "trace": trace, "plan": None,
                    **with_tool_result({"tool_turn": turn}, guidance, "입력 검증 실패")}
        except UserError as error:
            return {"reply": str(error), "ready": False, "trace": trace, "plan": None,
                    **with_tool_result(state, str(error), "모델 요청 실패")}
        return {
            "draft": updated, "plan": None, "saved": False, "failed_save": False,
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
            reply = f"{draft.date:%m월 %d일} {draft.start:%H:%M}은 이미 지났어요. 날짜나 시각을 다시 알려주세요."
            return {"ready": False, "reply": reply, "pending": "start",
                    **with_tool_result(state, reply, "시각 검증 실패")}
        return {"ready": True, "pending": None}

    def propose(state: State):
        draft = state["draft"]
        trace = state["trace"].copy()
        now = state["now"]
        route = None
        try:
            if draft.travel != "NONE":
                started = monotonic()
                route = lookup_route(draft, settings)
                trace.append(f"이동 시간 조회 · {route.source} · {monotonic() - started:.2f}초")
            end = max(entry.end for entry in planned_entries(draft, route))
        except UserError as error:
            return {"reply": str(error), "trace": trace, "retry_lookup": True,
                    **with_tool_result(state, str(error), "이동 조회 실패")}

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
            return {"reply": str(error), "trace": trace,
                    **with_tool_result(state, str(error), "계획 계산 실패")}
        trace.append("일정·준비 시간·알림 계산")
        reply = ("일정과 알림을 정리했어요. 바꿀 내용은 대화로 알려주세요. 괜찮으면 아래에서 확정해주세요."
                 if not calendar_error else f"계획 초안을 만들었어요. 캘린더 연결을 확인해야 등록할 수 있어요. {calendar_error}")
        return {"plan": plan, "trace": trace, "reply": reply, "retry_lookup": bool(calendar_error),
                "calendar_checked": not calendar_error,
                **with_tool_result(state, calendar_error or "계획 계산 완료. 사용자 확인 대기", "캘린더 조회 실패" if calendar_error else "성공")}

    def confirm(state: State):
        plan = state.get("plan")
        if not plan or state.get("saved"):
            return {"reply": "확정할 새 초안이 없어요. 일정을 입력해주세요."}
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
    graph.add_node("extract", extract)
    graph.add_node("validate", validate)
    graph.add_node("propose", propose)
    graph.add_node("confirm", confirm)
    graph.add_conditional_edges(START, lambda s: s["action"], {"message": "extract", "confirm": "confirm"})
    graph.add_conditional_edges("extract", lambda s: s["ready"], {True: "validate", False: END})
    graph.add_conditional_edges("validate", lambda s: s["ready"], {True: "propose", False: END})
    graph.add_edge("propose", END)
    graph.add_edge("confirm", END)
    return graph.compile()
