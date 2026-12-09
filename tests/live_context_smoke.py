"""Live Gradio/Groq smoke test using fictional plans; never confirms or saves."""
from argparse import ArgumentParser
from time import monotonic

from gradio_client import Client

CASES = (
    ("normal / museum", [
        ("나 내일 국중박 가려고", lambda reply, note, rows: "국립중앙박물관" in note),
        ("오후 1시까지 도착해야 해", lambda reply, note, rows: "도착 목표** 13:00" in note),
        ("오산에서 대중교통으로 갈 거야", lambda reply, note, rows: "오산 → 국립중앙박물관" in note),
        ("한 2시간 걸려", lambda reply, note, rows: bool(rows) and "120분" in note),
        ("출발 전에 먹을래", lambda reply, note, rows: {"이동", "식사", "일정"} <= {r[0] for r in rows}),
    ]),
    ("exception / departure correction", [
        ("나 내일 국중박 가려고", None),
        ("오후 1시까지 도착해야 해", None),
        ("오산에서 대중교통으로 갈 거야", None),
        ("한 2시간 걸려", None),
        ("아니, 평택에서 갈 거야", lambda reply, note, rows:
         "평택 → 국립중앙박물관" in note and "도착 목표** 13:00" in note and
         "120분" not in note and not any(r[0] == "이동" for r in rows)),
    ]),
    ("exception / different intent", [
        ("나 서울 여행 가려고", None),
        ("목요일에 과제할 거야", lambda reply, note, rows: "과제" in note and "출발지" not in note),
        ("이전 일정 이어서", lambda reply, note, rows: "서울 여행" in reply and "**서울 여행**" in note),
    ]),
    ("exception / keep multiple drafts", [
        ("나 서울 여행 가려고", None),
        ("새 일정: 목요일에 과제할 거야", None),
        ("새 일정: 나 팀플 준비해야 해", lambda reply, note, rows:
         "팀플" in reply and "과제" in note and "서울 여행" in note),
        ("보류 2번 이어서", lambda reply, note, rows:
         "서울 여행" in reply and "과제" in note and "팀플" in note),
    ]),
    ("extra / obligations", [
        ("나 내일까지 등록금 내야 돼", lambda reply, note, rows:
         "등록금" in note and ("마감" in reply or "몇 시까지" in reply)),
        ("오후 4시", lambda reply, note, rows: "16:00" in note and "등록금" in note),
        ("나 팀플 준비해야 해", lambda reply, note, rows:
         "팀플" in note and "16:00" not in note and "등록금" not in reply),
    ]),
)

def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=7862)
    args = parser.parse_args()
    passed = total = native_tool_turns = 0
    for name, steps in CASES:
        client = Client(f"http://127.0.0.1:{args.port}", verbose=False)
        history = []
        print(f"\n{name}", flush=True)
        for utterance, check in steps:
            started = monotonic()
            _, history, table, preview, trace, *_ = client.predict(
                utterance, history, api_name="/message"
            )
            content = history[-1]["content"]
            reply = content if isinstance(content, str) else " ".join(
                item.get("text", "") for item in content if isinstance(item, dict)
            )
            rows = table.get("data", [])
            native_tool_turns += int("Groq → update_schedule_draft" in trace and "텍스트 호출 복구" not in trace)
            ok = check(reply, preview, rows) if check else None
            if ok is not None:
                total += 1
                passed += int(ok)
            print(f"  {('PASS' if ok else 'FAIL') if ok is not None else 'STEP'} "
                  f"{monotonic() - started:.2f}s | {utterance} → {reply}", flush=True)
            if ok is False:
                print("    preview:", preview.splitlines()[:10], "trace:", trace, flush=True)
    print(f"\n{passed}/{total} assertions passed.", flush=True)
    print(f"Native Groq function calls observed: {native_tool_turns}", flush=True)
    return int(passed != total or native_tool_turns == 0)

if __name__ == "__main__":
    raise SystemExit(main())
