from argparse import ArgumentParser
from dataclasses import replace
import sqlite3
from datetime import datetime, timezone
from html import escape
import re

import gradio as gr

from sma.agent import MAX_PAUSED_DRAFTS, SAMPLE_REQUEST, SAMPLE_ROUTE, WorkflowContext, create_workflow, is_affirmative, is_confirmation, pause_active
from sma.config import GPT_MODEL, Settings
from sma.ical_export import calendar_text
from sma.domain import KST, MEAL_NAMES, MODE_NAMES, WEEKDAYS, UserError
from sma.draft_store import DraftStore, has_draft
from sma.hosted import APP_PATH, OAUTH_PATH, HostedAuth, HostedConfig
from sma.kakao_routes import find_place
from sma.providers import GoogleCalendar, route_link
from sma.local_setup import (
    GOOGLE_CLIENT_ID, KAKAO_KEY, MAP_DEMO, MAP_GUIDE, MAP_KEY,
    MUSEUM, MUSEUM_ADDRESS, LocalSetup, allowed_request, map_result, normalize_places, place_query,
)
from sma.ui import CSS, HEAD, build_theme

EMPTY_PREVIEW = "**아직 초안이 없어요.**\n\n왼쪽에서 하고 싶은 일을 한 문장으로 말해 주세요. 필요한 건 하나씩 물어볼게요."
DRAFT_EXAMPLES = {
    "basis": "출발 기준 또는 도착 기준",
    "date": "내일",
    "deadline_time": "오후 4시 또는 몰라",
    "task_reminder_time": "오후 4시",
    "arrival_target": "오후 1시까지",
    "arrival_period": "오후",
    "start_period": "오전 또는 오후",
    "end_period": "오전 또는 오후",
    "origin": "오산역",
    "destination": "국중박",
    "travel": "대중교통",
    "start": "오후 2시",
    "end": "오후 3시",
    "manual_minutes": "한 2시간 걸려",
    "meal": "출발 전에 먹을래",
}
ARCHIVE_SAVE = re.compile(r"(?:현재\s*)?(?:이\s*)?초안(?:을)?\s*(?:임시\s*)?저장(?:해\s*줘(?:요)?|해)?[.! ]*")
ARCHIVE_ACTION = re.compile(r"(?:보관한|저장한|보관함의)\s+(.+?)(?:\s*초안)?(?:을|를)?\s*(불러\s*와|불러오기|삭제)(?:해\s*줘(?:요)?|\s*줘(?:요)?|해)?[.! ]*")


def plain_markdown(value: str) -> str:
    return re.sub(r"([\\`*_\[\]()!#>|])", r"\\\1", escape(value))


def build_app(settings: Settings, hosted: HostedAuth | None = None):
    if hosted:
        settings = replace(settings, calendar_id="", token_json="")
    setup = None if hosted else LocalSetup(settings)
    archives = DraftStore() if setup and setup.enabled else None

    workflow = create_workflow(setup.current() if setup else settings), 0

    def settings_revision():
        return setup.revision if setup else 0

    def active_workflow():
        nonlocal workflow
        active = workflow
        if setup and settings_revision() != active[1]:
            current, revision = setup.snapshot()
            active = create_workflow(current), revision
            workflow = active
        return active

    def browser_login(state, request):
        if not hosted:
            return None
        login = hosted.login_for(request.request if request else None)
        if not login:
            raise gr.Error("로그인 세션이 끝났어요. SMA 첫 화면에서 Google로 다시 로그인해 주세요.")
        if state and state.get("owner") != login.owner:
            raise gr.Error("현재 Google 로그인과 다른 세션에 속한 초안이에요. SMA를 새 탭에서 열어 주세요.")
        return login

    def invoke(state, login, **updates):
        engine, revision = active_workflow()
        args = {**state, **updates}
        text = updates.get("text", "")
        registration = updates.get("action") == "confirm" or is_confirmation(text) or (
            is_affirmative(text) and (state.get("approval") or {}).get("register")
        )
        if registration and state.get("settings_revision", 0) != revision:
            return {**state, "plan": None, "calendar_checked": False,
                    "reply": "연결 설정이 바뀌었어요. ‘다시 조회’로 초안을 확인한 뒤 확정해 주세요."}
        if login:
            result = engine.invoke(args, context=WorkflowContext(GoogleCalendar(settings, user_credentials=login.credentials)))
            result["owner"] = login.owner
        else:
            result = engine.invoke(args)
        result["settings_revision"] = revision
        return result

    def save_maps(key, request: gr.Request):
        return setup.save_key(key, request)

    def connect_gpt(key, request: gr.Request):
        return setup.apply_groq_key(key, request)

    def connect_calendar(client_id, client_secret, request: gr.Request):
        message = setup.start_oauth(client_id, client_secret, request)
        return "", "", message, gr.update(active=setup.busy)

    def watch_calendar():
        return setup.calendar_status(), gr.update(active=setup.busy)

    calendar_name = "Google Calendar"
    kakao_routes = settings.route_provider == "kakao"
    maps_name = "카카오맵 · 카카오모빌리티" if kakao_routes else "Google Maps"
    agent_name = f"Groq · {GPT_MODEL}"

    with gr.Blocks(title="SMA 일정관리", analytics_enabled=False) as app:
        with gr.Row(elem_id="sma-header"):
            with gr.Column(scale=1, min_width=220):
                gr.Markdown("# SMA 일정관리\n일정과 이동을 대화로 계획하세요. 확정하면 캘린더에 등록돼요.", elem_id="masthead")
                gr.Markdown(f"**{escape(agent_name)}** · {calendar_name} · {maps_name} · 한국 시간", elem_id="providers")
            gr.HTML('<button type="button" id="sma-theme-button" aria-pressed="false">다크 모드</button>',
                    elem_id="sma-theme-control", scale=0, min_width=112)
        session = gr.State({})
        if hosted:
            gr.HTML(f'<form method="post" action="{OAUTH_PATH}/logout">'
                    '<p>연결된 Google 계정의 기본 캘린더에 등록해요.</p>'
                    '<button type="submit">로그아웃</button></form>')
        if setup and setup.enabled:
            with gr.Accordion("GPT 연결 설정", open=False):
                with gr.Row():
                    groq_key = gr.Textbox(label="Groq API 키", type="password", max_lines=1)
                    apply_groq = gr.Button("Groq 키 적용")
                gpt_status = gr.Markdown(setup.gpt_status())
            app.load(setup.gpt_status, outputs=gpt_status, api_name=False, queue=False)
            apply_groq.click(connect_gpt, [groq_key], [groq_key, gpt_status], api_name=False, queue=False)
            with gr.Row(elem_id="sma-calendar-controls"):
                calendar_status = gr.Markdown(setup.calendar_status())
            with gr.Accordion("캘린더 연결 설정", open=False):
                with gr.Row():
                    oauth_client = gr.Textbox(label="Google OAuth 클라이언트 ID", type="password", max_lines=1)
                    oauth_secret = gr.Textbox(label="Google OAuth 클라이언트 비밀값", type="password", max_lines=1)
                authorize = gr.Button("Google로 로그인", elem_id="sma-calendar-login")
                gr.Markdown("로그인 연결은 앱을 닫을 때까지 유지돼요.")
            calendar_watch = gr.Timer(value=1, active=False)
            authorize.click(connect_calendar, [oauth_client, oauth_secret],
                            [oauth_client, oauth_secret, calendar_status, calendar_watch], api_name=False, queue=False)
            calendar_watch.tick(watch_calendar, None, [calendar_status, calendar_watch], api_name=False, queue=False)
            with gr.Accordion("지도 API 키", open=False):
                map_status = gr.Markdown(setup.map_status())
                with gr.Row():
                    key_label = "카카오 REST API 키" if kakao_routes else "Google Routes API 키"
                    map_key = gr.Textbox(label=key_label, type="password", max_lines=1)
                    save_key = gr.Button("지도 키 적용")
                setting_note = gr.Markdown("지도 키는 앱을 닫을 때까지 적용돼요.")
            app.load(setup.map_status, outputs=map_status, api_name=False, queue=False)
            app.load(setup.calendar_status, outputs=calendar_status, api_name=False, queue=False)
            save_key.click(save_maps, [map_key], [map_key, map_status, setting_note],
                           api_name=False, queue=False)
        with gr.Row(equal_height=False, elem_id="sma-workspace"):
            with gr.Column(scale=5, min_width=280, elem_classes="sma-panel"):
                chat = gr.Chatbot(label="일정 대화", height="clamp(220px, 37vh, 390px)", buttons=[],
                                  render_markdown=False, elem_id="schedule-chat")
                message = gr.Textbox(label="일정, 할 일 또는 수정 요청", placeholder="예: 나 내일 국중박 가려고", max_lines=4)
                with gr.Row():
                    send = gr.Button("보내기", variant="primary", scale=2, min_width=96)
                    new_draft = gr.Button("새 일정", min_width=76)
                with gr.Accordion("전체 초기화", open=False):
                    gr.Markdown("아래 버튼을 누르면 현재 초안과 보류된 초안, 대화가 지워져요. 캘린더에 이미 저장한 일정은 그대로 남아요.")
                    gr.Markdown("이 PC 보관함에 임시저장한 초안도 그대로 남아요.")
                    reset = gr.Button("현재·보류 초안과 대화 지우기", variant="stop")
                with gr.Accordion("입력 예시", open=False, elem_id="sma-examples"):
                    with gr.Row():
                        example_trip = gr.Button("박물관 가기", size="sm")
                        example_task = gr.Button("등록금 챙기기", size="sm")
                    with gr.Row():
                        sample = gr.Button("발표 준비", size="sm")
                        sample_route = gr.Button("출발지·목적지 입력", size="sm")
            with gr.Column(scale=6, min_width=280, elem_id="preview", elem_classes="sma-panel"):
                gr.Markdown("## 일정 초안", elem_id="sma-preview-title")
                note = gr.Markdown(EMPTY_PREVIEW, elem_id="draft-summary")
                table = gr.Dataframe(
                    headers=["구분", "일정", "시작", "종료", "알림"],
                    datatype=["str"] * 5, row_count=0, column_count=5, interactive=False,
                    show_label=False, wrap=True,
                )
                confirm = gr.Button("확정하고 내 기본 캘린더에 저장" if hosted else "확정하고 Google 캘린더에 저장",
                                    variant="primary", interactive=False)
                ics_download = gr.Button("연결 없이 일정 파일(.ics) 받기")
                ics_status = gr.Markdown(
                    "일정을 완성하면 계정 연결 없이 파일을 받을 수 있어요. "
                    "다른 캘린더에서 가져온 뒤 알림이 반영됐는지 확인하세요. Windows 알람은 자동으로 설정되지 않아요."
                )
                ics_payload = gr.Textbox(visible=False, interactive=False)
                if archives is not None:
                    with gr.Accordion("이 PC의 초안 보관함", open=False):
                        gr.Markdown("임시저장을 누른 초안만 이 PC에 남아요. 대화나 API 키는 보관하지 않아요.")
                        with gr.Row():
                            archive_save = gr.Button("초안 임시저장")
                            archive_copy = gr.Button("새 복사본으로 저장")
                        archive_choice = gr.Dropdown(label="보관된 초안", choices=[], allow_custom_value=False)
                        with gr.Row():
                            archive_load = gr.Button("불러오기")
                            archive_refresh = gr.Button("목록 새로고침")
                            archive_delete = gr.Button("선택한 초안 삭제", variant="stop")
                        archive_status = gr.Markdown()
                        archive_confirm = gr.Button("보관함 요청 승인")
                with gr.Accordion("처리 기록 · 도구 호출 및 시간", open=False):
                    trace = gr.Textbox(show_label=False, interactive=False, lines=4)

        def shelf_details(result):
            parked = result.get("paused_drafts") or []
            lines = []
            for number, entry in enumerate(parked, 1):
                previous = entry.get("draft")
                title = plain_markdown(getattr(previous, "title", None) or "제목 미정")
                day = f" · {previous.date:%m월 %d일}" if getattr(previous, "date", None) else ""
                if deadline := getattr(previous, "due_date", None):
                    day += f" · 마감 {deadline:%m월 %d일}"
                lines.append(f"{number}. **{title}**{day}")
            if not lines:
                return ""
            return "\n".join(["#### 보류된 초안", *lines, "", "예: **보류 1번 이어서**라고 입력하면 해당 초안으로 돌아가요."])

        def view(result):
            plan = result.get("plan")
            preview = plan or result.get("travel_preview")
            root = result.get("draft")
            step = result.get("step", 0)
            draft = root.followups[step - 1] if root and step else root
            pending = result.get("pending")
            approval = result.get("approval") or {}
            approval_notice = ""
            if approval.get("question"):
                approval_notice = f"> **승인 대기** {plain_markdown(approval['question'])}\n> ‘네’ 또는 ‘아니요’로 답해 주세요."
            if not draft or not (draft.title or draft.date or draft.due_date or draft.tasks or draft.origin or draft.destination):
                if approval_notice:
                    return [], "\n\n".join(filter(None, [approval_notice, shelf_details(result)]))
                if pending:
                    question = result.get("feedback") or result.get("reply")
                    if question:
                        return [], "\n\n".join(filter(None, [f"> **다음 질문:** {plain_markdown(question)}", shelf_details(result)]))
                return [], "\n\n".join(filter(None, [EMPTY_PREVIEW, shelf_details(result)]))

            title = plain_markdown(draft.title or "새 일정")
            day = f"{draft.date:%m월 %d일} {WEEKDAYS[draft.date.weekday()]}요일" if draft.date else "날짜 확인 전"
            travel_label = "현지 일정 시작" if draft.activity_at_destination else "이동 기준 확인 전"
            start_label = {"departure": "출발", "arrival": "현지 일정 시작", "event": "시작", "travel": travel_label}[draft.basis]
            timing = f" · {start_label} {draft.start:%H:%M}" if draft.start else ""
            if draft.basis == "departure" and draft.activity_start:
                timing += f" · 현지 일정 시작 {draft.activity_start:%H:%M}"
            if draft.end and draft.basis != "departure":
                end_label = "방문 종료" if draft.basis == "arrival" else "종료"
                end_day = f"{draft.end_date:%m월 %d일} " if draft.end_date and draft.end_date != draft.date else ""
                timing += f" · {end_label} {end_day}{draft.end:%H:%M}"
            elif draft.end_unknown:
                timing += " · 종료 미정"
            details = [f"### **{title}**"]
            if draft.due_date:
                deadline = f"{draft.due_date:%m월 %d일} {WEEKDAYS[draft.due_date.weekday()]}요일"
                if draft.due_time:
                    deadline += f" {draft.due_time:%H:%M}"
                elif draft.due_time_unknown:
                    deadline += " · 마감 시각 미상"
                else:
                    deadline += " · 마감 시각 확인 전"
                details.append(f"**마감:** {deadline}")
            if submission := draft.submission_at():
                details.append(f"**제출 목표** {submission:%m월 %d일} {WEEKDAYS[submission.weekday()]}요일 {submission:%H:%M}")
            day_label = "할 시간" if draft.due_date else "일시"
            details.append(f"**{day_label}:** {day}{timing}")
            if reminder_date := getattr(draft, "task_reminder_date", None):
                reminder = f"{reminder_date:%m월 %d일}"
                when = getattr(draft, "task_reminder_time", None)
                reminder += f" {when:%H:%M}" if when else " · 시각 확인 전"
                details.append(f"**요청 알림:** {reminder}")

            if result.get("saved"):
                details.insert(0, "**상태: 저장 완료**")
            elif result.get("failed_save"):
                details.insert(0, "**상태: 저장 실패** · 대화에 나온 안내를 확인해 주세요.")
            elif plan and result.get("calendar_checked"):
                details.insert(0, "**상태: 확정 가능** · 아래 내용을 확인한 뒤 저장해 주세요.")
            elif plan:
                details.insert(0, "**상태: 캘린더 확인 필요** · 초안은 아직 저장하지 않았어요.")
            else:
                details.insert(0, "**상태: 초안 작성 중**")
            if approval_notice:
                details.insert(1, approval_notice)
            elif pending and not plan:
                question = result.get("feedback") or result.get("reply") or dict(draft.missing()).get(pending)
                if question:
                    example = DRAFT_EXAMPLES.get(pending)
                    next_step = f"> **다음에 답할 것:** {plain_markdown(question)}"
                    if example:
                        next_step += f"\n> 예: {plain_markdown(example)}"
                    details.insert(1, next_step)
            if draft.ambiguous_arrival:
                hour = draft.ambiguous_arrival.strftime("%H:%M").lstrip("0")
                details.append(f"**도착 목표** {hour} · 오전/오후 확인 전")
            elif draft.arrival_target:
                details.append(f"**도착 목표** {draft.arrival_target:%H:%M}")
            if draft.origin or draft.destination:
                origin = plain_markdown(draft.origin or "출발지 확인 전")
                destination = plain_markdown(draft.destination or "목적지 확인 전")
                details.append(f"**이동 경로:** {origin} → {destination}")
            if draft.travel:
                details.append(f"**교통수단** {MODE_NAMES[draft.travel]}")
            if draft.route_alarm:
                alarm_label = "출발 시각" if draft.route_alarm == "departure" else "예상 도착 시각"
                details.append(f"**이동 알림:** {alarm_label}")
            if draft.meal:
                meal = MEAL_NAMES[draft.meal]
                details.append(f"**식사** {meal}" + (f" · {draft.meal_minutes}분" if draft.meal != "none" else ""))
            if draft.manual_minutes is not None and not (preview and preview.route):
                details.append(f"**직접 입력한 이동시간:** {draft.manual_minutes}분")
            if not plan:
                if pending == "manual_minutes" and draft.origin and draft.destination:
                    details.append(f"[Google 지도에서 경로 확인]({route_link(draft)})")
                    if setup and not (kakao_routes and draft.travel in {"DRIVE", "TRANSIT"}) and not setup.current().maps_key:
                        details.append(f"[시험용 지도 키]({MAP_DEMO}) · [일반 Routes 설정]({MAP_GUIDE}) · 키 없이 지도에서 본 시간을 직접 입력해도 돼요.")
            elif not result.get("calendar_checked") and not hosted and setup.enabled:
                details.append("상단의 **캘린더 연결 설정**에서 Google로 로그인하거나 아래에서 일정 파일을 받을 수 있어요.")
            if preview and preview.route:
                route = preview.route
                route_line = f"**이동** {route.minutes}분 · {route.source}"
                if route.link:
                    route_line += f" · [지도에서 경로 확인]({route.link})"
                details.append(route_line)
                if draft.travel == "WALK" and route.source.startswith("Google Maps"):
                    details.append("도보 경로에는 보도나 보행로가 정확히 표시되지 않을 수 있습니다.")
            if preview:
                details.extend(f"- {plain_markdown(notice)}" for notice in preview.notices)
            if result.get("saved"):
                label = "캘린더 일정"
                links = [f"[{label} {i}]({url})" for i, url in enumerate(result.get("links", []), 1)
                         if url.startswith("https://www.google.com/calendar/")]
                details.append(" · ".join(links) if links else f"**{calendar_name} 저장 완료**")
            if root.followups:
                details.append("**계획 순서**\n\n" + "\n".join(
                    f"- {'첫 일정' if i == 0 else f'후속 {i}번'}{' (현재)' if i == step else ''} · {plain_markdown(part.title or '제목 미정')}"
                    for i, part in enumerate([root, *root.followups])))
            rows = preview.table() if preview else [
                ["준비 제안", f"{task.title} ({task.minutes}분)", "—", "—", "—"]
                for task in draft.tasks or []
            ]
            return rows, "\n\n".join(filter(None, [*details, shelf_details(result)]))

        def outputs(result, history):
            rows, details = view(result)
            enabled = (bool(result.get("plan") and result.get("calendar_checked")) and not result.get("saved")
                       and not result.get("approval") and not result.get("archive_approval")
                       and result.get("settings_revision", 0) == settings_revision())
            return ("", history, result, rows, details, "\n".join(result.get("trace", [])),
                    gr.update(interactive=enabled))

        def make_ics(state, request: gr.Request = None):
            browser_login(state, request)
            if state.get("approval") or state.get("archive_approval"):
                return "", "대기 중인 요청을 승인하거나 취소한 뒤 일정을 내보내 주세요."
            plan = state.get("plan")
            if plan is None:
                return "", "아직 내보낼 일정이 없어요. 오른쪽의 다음 질문에 답해서 초안을 완성해 주세요."
            now = datetime.now(timezone.utc)
            try:
                if any(entry.start <= now for entry in plan.entries):
                    return "", "이미 지난 일정이 있어요. 일정을 다시 확인하고 파일을 받아 주세요."
                value = calendar_text(plan, now=now)
            except (TypeError, ValueError, OverflowError):
                return "", "이 일정의 시간 형식을 확인할 수 없어 파일을 만들지 않았어요."
            return value, (
                "**SMA-일정.ics**를 다운로드해 사용하는 캘린더에서 가져오세요. "
                "기존 일정과 겹치는지, 알림이 반영됐는지 확인해 주세요. 중복 가져오기에 주의하세요."
            )

        def send_message(text, history, state, request: gr.Request = None):
            login = browser_login(state, request)
            clean = (text or "").strip()
            confirming = is_confirmation(clean)
            if (MAP_KEY.fullmatch(clean) or KAKAO_KEY.fullmatch(clean) or GOOGLE_CLIENT_ID.fullmatch(clean)
                    or re.search(r"\b(?:gsk_|GOCSPX-)[A-Za-z0-9_-]{15,}\b", clean)
                    or ("client_secret" in clean and "googleusercontent.com" in clean)):
                guidance = ("배포용 SMA는 Google 로그인으로 연결해요. 키나 비밀번호는 입력하지 마세요." if hosted
                            else "키는 채팅 밖의 설정에 입력해 주세요. Groq는 ‘GPT 연결 설정’, 지도는 ‘지도 API 키’, Google OAuth는 ‘캘린더 연결 설정’을 이용해 주세요.")
                history = [*history, {"role": "assistant", "content": guidance}]
                return outputs(state, history)
            if query := place_query(clean):
                current_settings = setup.current() if setup else settings
                if query in {"출발지", "목적지", "도착지"}:
                    root = state.get("draft")
                    step = state.get("step", 0)
                    place_draft = root.followups[step - 1] if root and step else root
                    query = getattr(place_draft, "origin" if query == "출발지" else "destination", None)
                if not query:
                    reply = "아직 장소가 정해지지 않았어요. 주소를 찾을 장소 이름을 말해 주세요."
                elif query == MUSEUM:
                    reply = f"{MUSEUM}의 주소는 {MUSEUM_ADDRESS}예요."
                elif current_settings.route_provider == "kakao" and current_settings.kakao_rest_key:
                    try:
                        _, _, address = find_place(query, current_settings.kakao_rest_key)
                        reply = f"‘{query}’의 주소는 {address}예요."
                    except UserError as error:
                        reply = str(error)
                else:
                    reply = f"오른쪽 지도 링크에서 ‘{query}’의 위치를 확인할 수 있어요."
                history = [*history, {"role": "user", "content": clean}, {"role": "assistant", "content": reply}]
                values = list(outputs(state, history))
                if query:
                    values[4] += "\n\n" + map_result(query, current_settings.route_provider)
                return tuple(values)
            if state.get("settings_revision", 0) != settings_revision():
                state = {**state, "plan": None, "calendar_checked": False, "retry_lookup": True, "route_cache": {}}
                if (state.get("approval") or {}).get("register"):
                    state["approval"] = None
                if confirming:
                    history = [*history, {"role": "assistant", "content": "API 설정이 바뀌었어요. ‘다시 조회’로 초안을 확인한 뒤 확정해 주세요."}]
                    return outputs(state, history)
            if not clean or len(clean) > 1500 or (state.get("failed_save") and not confirming):
                if clean:
                    guidance = ("일부 일정이 이미 등록됐을 수 있어요. 현재 계획을 다시 확정해 등록을 마쳐주세요."
                                if state.get("failed_save") else "일정은 1,500자 이내로 입력해주세요.")
                    history = [*history, {"role": "assistant", "content": guidance}]
                return outputs(state, history)
            if archives is not None and (state.get("archive_approval") or ARCHIVE_SAVE.fullmatch(clean) or ARCHIVE_ACTION.fullmatch(clean)):
                archived = archive_message(clean, history, state, request)
                if archived is not None:
                    return archived
                state = {**state, "archive_approval": None}
            if state.get("saved") and not confirming and not state.get("approval"):
                state = {"paused_drafts": state.get("paused_drafts", [])}
            result = invoke(state, login, action="message", text=normalize_places(clean))
            history = [*history, {"role": "user", "content": clean},
                       {"role": "assistant", "content": result["reply"]}]
            return outputs(result, history)

        def save_plan(history, state, request: gr.Request = None):
            login = browser_login(state, request)
            if state.get("archive_approval"):
                return outputs(state, [*history, {"role": "assistant", "content": "보관함 요청을 먼저 승인하거나 취소해주세요."}])
            if state.get("settings_revision", 0) != settings_revision():
                return outputs(state, [*history, {"role": "assistant", "content": "API 설정이 바뀌었어요. ‘다시 조회’로 초안을 확인한 뒤 확정해 주세요."}])
            result = invoke(state, login, action="confirm")
            return outputs(result, [*history, {"role": "assistant", "content": result["reply"]}])

        def reset_plan(state, request: gr.Request = None):
            browser_login(state, request)
            return outputs({}, [])

        bindings = [message, chat, session, table, note, trace, confirm]
        if archives is not None:
            def local_only(request):
                if not allowed_request(request, settings.port):
                    raise gr.Error("초안 보관함은 이 PC에서만 사용할 수 있어요.")

            def archive_failure(error):
                if isinstance(error, UserError):
                    return str(error)
                return "초안 보관함에 접근하지 못했어요. Windows 계정이나 저장 위치를 확인해주세요."

            def archive_choices(selected=None):
                options = []
                for item in archives.list():
                    draft = item.draft
                    label = (draft.title or draft.destination or "제목 미정").strip() or "제목 미정"
                    if day := draft.due_date or draft.date:
                        label += f" · {day:%Y-%m-%d}"
                    when = datetime.fromisoformat(item.updated)
                    options.append((label + f" · {when:%m/%d %H:%M:%S}", item.key))
                return gr.update(choices=options, value=selected if selected in {key for _, key in options} else None)

            def refresh_archives(request: gr.Request):
                local_only(request)
                try:
                    return archive_choices(), ""
                except (OSError, sqlite3.Error, ValueError) as error:
                    return gr.skip(), archive_failure(error)

            def ask_archive(action, key, state):
                if action in {"save", "copy"}:
                    draft = state.get("draft")
                    if not has_draft(draft):
                        raise UserError("먼저 저장할 초안을 만들어 주세요.")
                    target = None if action == "copy" else state.get("archive_ref")
                    instruction = "이 PC에 새 복사본으로 저장할까요?" if action == "copy" else "이 PC 보관함에 저장할까요?"
                else:
                    item = archives.get(key)
                    draft, target = item.draft, (item.key, item.version)
                    instruction = "보관함에서 불러올까요?" if action == "load" else "보관함에서 삭제할까요?"
                title = draft.title or draft.destination or "제목 미정"
                prompt = f"‘{title}’ 초안을 {instruction} ‘네’라고 답하거나 보관함 요청 승인 버튼을 눌러주세요."
                return {**state, "approval": None, "archive_approval": (action, target, draft)}, prompt

            def apply_archive(state):
                action, target, draft = state["archive_approval"]
                state = {**state, "archive_approval": None}
                if action in {"save", "copy"}:
                    item = archives.save(draft, target)
                    return {**state, "archive_ref": (item.key, item.version)}, "이 PC에 초안을 임시저장했어요.", item.key
                if action == "delete":
                    archives.delete(*target)
                    if state.get("archive_ref") == target:
                        state["archive_ref"] = None
                    state["paused_drafts"] = [
                        {**item, "archive_ref": None} if item.get("archive_ref") == target else item
                        for item in state.get("paused_drafts", [])
                    ]
                    return state, "보관함에서 선택한 초안을 삭제했어요.", None
                item = archives.get(target[0])
                if item.version != target[1]:
                    raise UserError("승인을 기다리는 동안 보관본이 바뀌었어요. 다시 선택해 주세요.")
                shelf = [paused for paused in [*pause_active(state), *state.get("paused_drafts", [])]
                         if paused.get("archive_ref") != target or paused["draft"] != item.draft]
                if len(shelf) > MAX_PAUSED_DRAFTS:
                    raise UserError("보류 초안이 가득 차서 지금 초안을 보존할 수 없어요. 보류 초안을 먼저 정리해 주세요.")
                engine, revision = active_workflow()
                restored = engine.invoke({
                    "action": "restore", "draft": item.draft, "now": datetime.now(KST),
                    "archive_ref": target, "paused_drafts": shelf, "trace": ["이 PC에서 초안 복원"],
                })
                restored["settings_revision"] = revision
                restored["retry_lookup"] = restored.get("ready", False)
                detail = "‘다시 계산’이라고 하면 일정과 경로를 확인해요." if restored["retry_lookup"] else restored.get("reply", "")
                return restored, f"저장한 초안을 불러왔어요. {detail}", item.key

            def archive_button(action):
                def handler(key, history, state, request: gr.Request):
                    local_only(request)
                    try:
                        next_state, reply = ask_archive(action, key, state)
                    except (UserError, OSError, sqlite3.Error, ValueError) as error:
                        next_state, reply = state, archive_failure(error)
                    return (*outputs(next_state, [*history, {"role": "assistant", "content": reply}]), plain_markdown(reply))
                return handler

            def approve_archive(history, state, request: gr.Request):
                local_only(request)
                if not state.get("archive_approval"):
                    return (*outputs(state, history), gr.skip(), "승인할 보관함 요청이 없어요.")
                try:
                    next_state, reply, key = apply_archive(state)
                    choices = archive_choices(key)
                except (UserError, OSError, sqlite3.Error, ValueError) as error:
                    next_state, reply, choices = {**state, "archive_approval": None}, archive_failure(error), gr.skip()
                return (*outputs(next_state, [*history, {"role": "assistant", "content": reply}]), choices, plain_markdown(reply))

            def archive_message(text, history, state, request):
                local_only(request)
                if state.get("archive_approval") and is_affirmative(text):
                    return approve_archive([*history, {"role": "user", "content": text}], state, request)[:len(bindings)]
                try:
                    if ARCHIVE_SAVE.fullmatch(text):
                        state, reply = ask_archive("save", None, state)
                    elif match := ARCHIVE_ACTION.fullmatch(text):
                        items = [item for item in archives.list() if item.draft.title == match[1].strip()]
                        if len(items) != 1:
                            raise UserError("보관함 목록에서 해당 초안을 골라주세요.")
                        state, reply = ask_archive("delete" if match[2] == "삭제" else "load", items[0].key, state)
                    elif re.fullmatch(r"(?:아니(?:요)?|취소|하지\s*마)[.! ]*", text):
                        state, reply = {**state, "archive_approval": None}, "보관함 요청을 취소했어요."
                    else:
                        return None
                except (UserError, OSError, sqlite3.Error, ValueError) as error:
                    state, reply = {**state, "archive_approval": None}, archive_failure(error)
                return outputs(state, [*history, {"role": "user", "content": text}, {"role": "assistant", "content": reply}])

            archive_binding = dict(api_name=False, concurrency_id="schedule")
            app.load(refresh_archives, outputs=[archive_choice, archive_status], **archive_binding)
            archive_refresh.click(refresh_archives, outputs=[archive_choice, archive_status], **archive_binding)
            for button, action in ((archive_save, "save"), (archive_copy, "copy"), (archive_load, "load"), (archive_delete, "delete")):
                button.click(archive_button(action), [archive_choice, chat, session], [*bindings, archive_status], **archive_binding)
            archive_confirm.click(approve_archive, [chat, session], [*bindings, archive_choice, archive_status], **archive_binding)
        send.click(send_message, [message, chat, session], bindings, concurrency_id="schedule", api_name="message")
        message.submit(send_message, [message, chat, session], bindings, concurrency_id="schedule", api_name=False)
        def start_new_draft(typed):
            typed = (typed or "").lstrip()
            return typed if typed.startswith("새 일정:") else f"새 일정: {typed}"

        new_draft.click(start_new_draft, message, message, api_name=False)
        confirm.click(save_plan, [chat, session], bindings, concurrency_id="schedule", api_name="confirm")
        reset.click(reset_plan, session, bindings, concurrency_id="schedule", api_name="reset")
        # Create a Blob in the user's browser instead of putting schedule data in a server temp file.
        ics_download.click(make_ics, session, [ics_payload, ics_status], api_name=False,
                           concurrency_id="schedule").success(
            fn=None, inputs=[ics_payload], outputs=[], api_name=False,
            js="""(data) => {
                if (typeof data !== 'string' || !data.startsWith('BEGIN:VCALENDAR')) return [];
                const url = URL.createObjectURL(new Blob([data], {type: 'text/calendar;charset=utf-8'}));
                const link = document.createElement('a');
                link.href = url;
                link.download = 'SMA-일정.ics';
                document.body.appendChild(link);
                link.click();
                link.remove();
                setTimeout(() => URL.revokeObjectURL(url), 1000);
                return [];
            }""",
        )
        example_trip.click(lambda: "나 내일 국중박 가려고", None, message, api_name=False)
        example_task.click(lambda: "나 내일까지 등록금 내야 돼", None, message, api_name=False)
        sample.click(lambda: SAMPLE_REQUEST, None, message, api_name=False)
        sample_route.click(lambda: SAMPLE_ROUTE, None, message, api_name=False)
    return app


if __name__ == "__main__":
    parser = ArgumentParser(description="SMA 일정관리")
    parser.add_argument("--open", action="store_true", help="시작할 때 기본 브라우저 열기")
    parser.add_argument("--hosted", action="store_true", help="서버 지도 키와 사용자별 Google 로그인으로 실행")
    args = parser.parse_args()
    try:
        config = Settings.from_env(hosted=args.hosted)
    except ValueError as error:
        parser.error(str(error))
    theme = build_theme()
    if args.hosted:
        import uvicorn

        try:
            hosted = HostedAuth(HostedConfig.from_env())
        except ValueError as error:
            parser.error(str(error))
        if not config.maps_key:
            parser.error("서버에 SMA_MAPS_API_KEY를 설정해 주세요.")
        app = gr.mount_gradio_app(
            hosted.web_app(), build_app(config, hosted).queue(), path=APP_PATH.rstrip("/"),
            auth_dependency=hosted.identity, trusted_origins=[hosted.config.origin],
            root_path=APP_PATH.rstrip("/"),
            show_error=False, enable_monitoring=False, mcp_server=False,
            theme=theme, css=CSS, head=HEAD,
        )
        uvicorn.run(app, host=config.host, port=config.port, workers=1, access_log=False)
    else:
        build_app(config).queue().launch(server_name=config.host, server_port=config.port, share=False,
                                        inbrowser=args.open, head=HEAD, theme=theme, css=CSS)
