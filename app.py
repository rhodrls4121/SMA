from html import escape

import gradio as gr

from sma.agent import SAMPLE_REQUEST, SAMPLE_ROUTE, create_workflow
from sma.config import Settings
from sma.domain import MODE_NAMES

CSS = """
.gradio-container { max-width: 1260px !important; }
#masthead { padding: 20px 0 12px; border-bottom: 1px solid var(--border-color-primary); }
#masthead h1 { margin-bottom: 6px; }
#providers { margin: 3px 0 18px; }
#preview { align-self: flex-start; }
"""


def build_app(settings: Settings):
    workflow = create_workflow(settings)
    calendar_name = "Google Calendar"
    maps_name = "Google Maps"
    agent_name = f"Ollama · {settings.model}"

    with gr.Blocks(title="SMA 일정관리", analytics_enabled=False) as app:
        gr.Markdown("# SMA 일정관리\n일정을 입력하고, 준비·출발·알림 시간을 확인하세요.", elem_id="masthead")
        gr.Markdown(f"**{escape(agent_name)}**  ·  {calendar_name}  ·  {maps_name}  ·  한국 시간",
                    elem_id="providers")
        session = gr.State({})
        with gr.Row(equal_height=False):
            with gr.Column(scale=5, min_width=330):
                chat = gr.Chatbot(label="일정 대화", height=380, buttons=[])
                message = gr.Textbox(label="일정 또는 답변", placeholder="내일 오후 2시에 팀 발표가 있어", max_lines=4)
                with gr.Row():
                    send = gr.Button("보내기", variant="primary")
                    reset = gr.Button("새 일정")
                with gr.Row():
                    sample = gr.Button("발표 예시 입력", size="sm")
                    sample_route = gr.Button("출발지·목적지 예시 입력", size="sm")
            with gr.Column(scale=6, min_width=360, elem_id="preview"):
                gr.Markdown("## 일정과 알림")
                note = gr.Markdown("일정에 필요한 정보가 모이면 초안이 표시됩니다.")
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
            draft = result.get("draft")
            if not plan:
                return [], "일정에 필요한 정보가 모이면 초안이 표시됩니다."
            details = [f"**{escape(draft.title)}** · {draft.date.isoformat()} (한국 시간)"]
            if plan.route:
                route = plan.route
                route_line = f"**이동** {MODE_NAMES[draft.travel]} · {route.minutes}분 · {route.source}"
                if route.link:
                    route_line += f" · [지도에서 경로 확인]({route.link})"
                details.append(route_line)
                if draft.travel == "WALK" and route.source.startswith("Google Maps"):
                    details.append("도보 경로에는 보도나 보행로가 정확히 표시되지 않을 수 있습니다.")
            details.extend(f"- {escape(notice)}" for notice in plan.notices)
            if result.get("saved"):
                label = "캘린더 일정"
                links = [f"[{label} {i}]({url})" for i, url in enumerate(result.get("links", []), 1)
                         if url.startswith("https://www.google.com/calendar/")]
                details.append(" · ".join(links) if links else f"**{calendar_name} 저장 완료**")
            return plan.table(), "\n\n".join(details)

        def outputs(result, history):
            rows, details = view(result)
            enabled = bool(result.get("plan")) and not result.get("saved")
            return ("", history, result, rows, details, "\n".join(result.get("trace", [])),
                    gr.update(interactive=enabled))

        def send_message(text, history, state):
            clean = (text or "").strip()
            if not clean or len(clean) > 1500 or state.get("failed_save"):
                if clean:
                    guidance = ("기존 초안을 다시 확정하거나 새 일정으로 넘어가세요."
                                if state.get("failed_save") else "일정은 1,500자 이내로 입력해주세요.")
                    history = [*history, {"role": "assistant", "content": guidance}]
                return outputs(state, history)
            if state.get("saved"):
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
    config = Settings.from_env()
    build_app(config).queue().launch(
        server_name=config.host, server_port=config.port, share=False,
        theme=gr.themes.Soft(primary_hue="indigo", neutral_hue="slate"),
        css=CSS,
    )
