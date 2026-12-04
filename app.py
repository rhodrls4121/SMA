from argparse import ArgumentParser
from html import escape
import re

import gradio as gr

from sma.agent import SAMPLE_REQUEST, SAMPLE_ROUTE, create_workflow, is_confirmation
from sma.config import Settings
from sma.domain import MEAL_NAMES, MODE_NAMES, WEEKDAYS
from sma.providers import route_link

CSS = """
.gradio-container { max-width: 1260px !important; }
#masthead { padding: 20px 0 12px; border-bottom: 1px solid var(--border-color-primary); }
#masthead h1 { margin-bottom: 6px; }
#providers { margin: 3px 0 18px; }
#preview { align-self: flex-start; }
"""


def plain_markdown(value: str) -> str:
    return re.sub(r"([\\`*_\[\]()!#>|])", r"\\\1", escape(value))


def build_app(settings: Settings):
    workflow = create_workflow(settings)
    calendar_name = "Google Calendar"
    maps_name = "Google Maps"
    agent_name = f"Ollama · {settings.model}"

    with gr.Blocks(title="SMA 일정관리", analytics_enabled=False) as app:
        gr.Markdown("# SMA 일정관리\n할 일이나 일정을 말하면 계획을 함께 정리해요.", elem_id="masthead")
        gr.Markdown(f"**{escape(agent_name)}**  ·  {calendar_name}  ·  {maps_name}  ·  한국 시간",
                    elem_id="providers")
        session = gr.State({})
        with gr.Row(equal_height=False):
            with gr.Column(scale=5, min_width=330):
                chat = gr.Chatbot(label="일정 대화", height=380, buttons=[], render_markdown=False)
                message = gr.Textbox(label="일정, 할 일 또는 수정 요청", placeholder="금요일에 본가 내려가야 해", max_lines=4)
                with gr.Row():
                    send = gr.Button("보내기", variant="primary")
                    reset = gr.Button("새 일정")
                with gr.Row():
                    sample = gr.Button("발표 예시 입력", size="sm")
                    sample_route = gr.Button("출발지·목적지 예시 입력", size="sm")
            with gr.Column(scale=6, min_width=360, elem_id="preview"):
                gr.Markdown("## 계획과 알림")
                note = gr.Markdown("할 일을 말하면 이곳에 초안이 표시됩니다.")
                table = gr.Dataframe(
                    headers=["구분", "일정", "시작", "종료", "알림"],
                    datatype=["str"] * 5, row_count=0, column_count=5, interactive=False,
                    show_label=False, wrap=True,
                )
                confirm = gr.Button(f"{calendar_name}에 확정", variant="primary", interactive=False)
                with gr.Accordion("처리 기록", open=False):
                    trace = gr.Textbox(show_label=False, interactive=False, lines=4)

        def view(result):
            plan = result.get("plan")
            preview = plan or result.get("travel_preview")
            draft = result.get("draft")
            if not draft or not (draft.title or draft.date or draft.tasks):
                return [], "할 일을 말하면 이곳에 초안이 표시됩니다."

            title = plain_markdown(draft.title or "새 일정")
            day = f"{draft.date:%m월 %d일} {WEEKDAYS[draft.date.weekday()]}요일" if draft.date else "날짜 확인 전"
            start_label = {"departure": "출발", "arrival": "방문 시작", "event": "시작"}[draft.basis]
            timing = f" · {start_label} {draft.start:%H:%M}" if draft.start else ""
            if draft.end and draft.basis != "departure":
                end_label = "방문 종료" if draft.basis == "arrival" else "종료"
                timing += f" · {end_label} {draft.end:%H:%M}"
            details = [f"**{title}** · {day}{timing}"]
            if draft.ambiguous_arrival:
                hour = draft.ambiguous_arrival.strftime("%H:%M").lstrip("0")
                details.append(f"**도착 목표** {hour} · 오전/오후 확인 전")
            elif draft.arrival_target:
                details.append(f"**도착 목표** {draft.arrival_target:%H:%M}")
            if draft.origin or draft.destination:
                origin = plain_markdown(draft.origin or "출발지 확인 전")
                destination = plain_markdown(draft.destination or "목적지 확인 전")
                details.append(f"{origin} → {destination}")
            if draft.travel:
                details.append(f"**교통수단** {MODE_NAMES[draft.travel]}")
            if draft.meal:
                meal = MEAL_NAMES[draft.meal]
                details.append(f"**식사** {meal}" + (f" · {draft.meal_minutes}분" if draft.meal != "none" else ""))
            if not plan:
                if result.get("pending") and result.get("feedback"):
                    details.append(plain_markdown(result["feedback"]))
                if result.get("pending") == "manual_minutes":
                    details.append(f"[Google 지도에서 경로 확인]({route_link(draft)})")
            elif not result.get("calendar_checked"):
                details.append("**기존 일정 확인 전** · 캘린더 연결이 필요합니다.")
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
            rows = preview.table() if preview else [
                ["준비 제안", f"{task.title} ({task.minutes}분)", "—", "—", "—"]
                for task in draft.tasks or []
            ]
            return rows, "\n\n".join(details)

        def outputs(result, history):
            rows, details = view(result)
            enabled = bool(result.get("plan") and result.get("calendar_checked")) and not result.get("saved")
            return ("", history, result, rows, details, "\n".join(result.get("trace", [])),
                    gr.update(interactive=enabled))

        def send_message(text, history, state):
            clean = (text or "").strip()
            confirming = is_confirmation(clean)
            if not clean or len(clean) > 1500 or (state.get("failed_save") and not confirming):
                if clean:
                    guidance = ("기존 초안을 다시 확정하거나 새 일정으로 넘어가세요."
                                if state.get("failed_save") else "일정은 1,500자 이내로 입력해주세요.")
                    history = [*history, {"role": "assistant", "content": guidance}]
                return outputs(state, history)
            if state.get("saved") and not confirming:
                state = {}
            result = workflow.invoke({**state, "action": "message", "text": clean})
            history = [*history, {"role": "user", "content": clean},
                       {"role": "assistant", "content": result["reply"]}]
            return outputs(result, history)

        def save_plan(history, state):
            result = workflow.invoke({**state, "action": "confirm"})
            return outputs(result, [*history, {"role": "assistant", "content": result["reply"]}])

        bindings = [message, chat, session, table, note, trace, confirm]
        send.click(send_message, [message, chat, session], bindings, concurrency_id="schedule", api_name="message")
        message.submit(send_message, [message, chat, session], bindings, concurrency_id="schedule", api_name=False)
        confirm.click(save_plan, [chat, session], bindings, concurrency_id="schedule", api_name="confirm")
        reset.click(lambda: outputs({}, []), None, bindings, concurrency_id="schedule", api_name="reset")
        sample.click(lambda: SAMPLE_REQUEST, None, message, api_name=False)
        sample_route.click(lambda: SAMPLE_ROUTE, None, message, api_name=False)
    return app


if __name__ == "__main__":
    parser = ArgumentParser(description="SMA 일정관리")
    parser.add_argument("--open", action="store_true", help="시작할 때 기본 브라우저 열기")
    args = parser.parse_args()
    config = Settings.from_env()
    build_app(config).queue().launch(
        server_name=config.host, server_port=config.port, share=False,
        inbrowser=args.open,
        theme=gr.themes.Soft(primary_hue="indigo", neutral_hue="slate"),
        css=CSS,
    )
