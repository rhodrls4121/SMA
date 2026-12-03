import json
from datetime import datetime
from typing import TypedDict

import requests
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from .config import Settings
from .domain import KST, Draft, Plan, UserError, make_plan
from .providers import GoogleCalendar, lookup_route

SAMPLE_REQUEST = "내일 14:00~15:00 팀 발표. 대중교통으로 갈 거고 발표 준비도 필요해."
SAMPLE_ROUTE = "출발지: 오산역 / 목적지: 수원역"
TOOL_NAME = "update_schedule_draft"



def ollama_update(draft: Draft, text: str, now: datetime, settings: Settings) -> dict:
    schema = Draft.model_json_schema()
    system = (
        f"현재 한국 시간은 {now.isoformat(timespec='minutes')}이다. "
        "일정관리 앱의 데이터 추출기다. 답변 대신 update_schedule_draft 함수를 한 번 호출한다. "
        "기존 초안 기준으로 사용자가 추가하거나 수정한 필드만 인자로 보낸다. "
        "날짜는 YYYY-MM-DD, 시간은 한국 시간 HH:MM이며 오늘/내일 같은 날짜는 현재 시간으로 계산한다. "
        "사용자가 말하지 않은 날짜, 시작·종료 시각, 출발지, 목적지 또는 이동 방식을 추측하지 않는다. "
        "온라인 일정 또는 명시적 이동 없음은 travel=NONE이다. "
        "사용자가 필요한 준비를 언급하거나 발표처럼 준비가 분명한 경우, "
        "준비 과제를 최대 4개 제안하고 예상 소요분을 tasks에 넣을 수 있다. "
        "기존 준비 초안은 사용자의 수정 요청이 있을 때만 바꾼다. "
        "'준비 없음'이면 tasks=[], 사용자가 직접 이동 소요시간을 줬으면 manual_minutes를 사용한다. "
        "사용자가 다른 값으로 바꾸려는 필드만 반환한다. 모르면 해당 필드를 생략한다. "
        "외부 시스템, 경로 및 저장 결과를 주장하지 않는다.\n"
        "기존 초안: " + draft.model_dump_json(exclude_none=True)
    )
    try:
        response = requests.post(
            settings.ollama_url + "/api/chat",
            json={
                "model": settings.model, "stream": False,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": text}],
                "tools": [{"type": "function", "function": {
                    "name": TOOL_NAME, "description": "사용자 메시지에서 일정 초안의 변경점만 받는다.",
                    "parameters": schema,
                }}],
                "options": {"temperature": 0},
            },
            timeout=settings.ollama_timeout,
        )
        response.raise_for_status()
        for call in response.json().get("message", {}).get("tool_calls", []):
            function = call.get("function", {})
            if function.get("name") == TOOL_NAME:
                args = function.get("arguments", {})
                args = json.loads(args) if isinstance(args, str) else args
                if isinstance(args, dict):
                    return args
        raise UserError("모델이 일정 초안 함수를 호출하지 않았어요. 날짜와 시간을 포함해 한 문장으로 다시 써주세요.")
    except requests.Timeout:
        raise UserError("Ollama 응답 시간이 지났어요. 다시 보내거나 모델 설정을 확인해주세요.") from None
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        raise UserError(f"Ollama의 '{settings.model}' 모델을 호출할 수 없어요. 주소와 모델 설치를 확인해주세요.") from None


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


def create_workflow(settings: Settings, clock=lambda: datetime.now(KST)):
    calendar = GoogleCalendar(settings)

    def extract(state: State):
        draft = state.get("draft", Draft())
        now = clock()
        trace = []
        try:
            patch = ollama_update(draft, state["text"], now, settings)
            trace.append(f"Ollama → {TOOL_NAME}")
            patch = {key: value for key, value in patch.items()
                     if key in Draft.model_fields and (value is not None or key == "manual_minutes")}
            if not patch:
                raise UserError(draft.missing() or "어떤 항목을 바꿀까요? 바꿀 내용을 구체적으로 알려주세요.")
            if any(key in patch and patch[key] != getattr(draft, key)
                   for key in ("travel", "origin", "destination")) and "manual_minutes" not in patch:
                patch["manual_minutes"] = None
            updated = Draft.model_validate({**draft.model_dump(), **patch})
        except ValidationError:
            return {"reply": "날짜는 YYYY-MM-DD, 시각은 HH:MM으로 다시 입력해주세요. 준비 과제는 5~240분으로 입력할 수 있어요.",
                    "ready": False, "trace": trace, "plan": None}
        except UserError as error:
            return {"reply": str(error), "ready": False, "trace": trace, "plan": None}
        return {"draft": updated, "plan": None, "saved": False, "failed_save": False,
                "ready": True, "trace": trace, "now": now}

    def validate(state: State):
        question = state["draft"].missing()
        if question:
            return {"ready": False, "reply": question}
        if state["draft"].times()[0] <= state["now"]:
            return {"ready": False, "reply": "이미 지난 일정이에요. 앞으로의 날짜와 시각을 알려주세요."}
        return {"ready": True}

    def propose(state: State):
        draft = state["draft"]
        trace = state["trace"].copy()
        now = state["now"]
        try:
            route = lookup_route(draft, settings)
            if route:
                trace.append(f"이동 시간 조회 · {route.source}")
            busy = calendar.busy(now, draft.times()[1])
            trace.append("캘린더 일정 조회")
            plan = make_plan(draft, route, busy, now)
        except UserError as error:
            return {"reply": str(error), "trace": trace}
        trace.append("일정·준비 시간·알림 계산")
        return {"plan": plan, "trace": trace,
                "reply": "일정과 알림 초안을 만들었어요. 아래 시간을 검토하고 확정해주세요."}

    def confirm(state: State):
        plan = state.get("plan")
        if not plan or state.get("saved"):
            return {"reply": "확정할 새 초안이 없어요. 일정을 입력해주세요."}
        if not state.get("failed_save"):
            now = clock()
            if plan.entries[0].start <= now:
                return {"reply": "초안의 첫 시작 시각이 지났어요. 일정을 새로 제안받아주세요.", "plan": None}
            if any(entry.notify_at is not None and entry.notify_at < now for entry in plan.entries):
                refreshed = propose({**state, "now": now, "plan": None, "trace": []})
                if refreshed.get("plan"):
                    refreshed["reply"] = "기존 알림 시각이 지나 새 초안을 만들었어요. 변경된 시각을 확인하고 다시 확정해주세요."
                return {"plan": None, **refreshed}
        try:
            links = calendar.save(plan)
        except (UserError, OSError) as error:
            return {"failed_save": True, "reply": str(error) if isinstance(error, UserError)
                    else "데이터 파일에 저장하지 못했어요. 저장 위치와 권한을 확인해주세요."}
        target = "Google Calendar"
        return {"links": links, "saved": True, "failed_save": False,
                "trace": state.get("trace", []) + [f"{target} 저장"],
                "reply": f"{target}에 일정 {len(plan.entries)}건을 저장했어요."}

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
