from argparse import ArgumentParser
from datetime import datetime
from statistics import median
from time import perf_counter

from .agent import SAMPLE_REQUEST, read_groq
from .config import GPT_MODEL, Settings
from .domain import KST, Draft, UserError


def measure(settings: Settings, samples: int) -> int:
    now = datetime.now(KST)
    durations = []
    valid_calls = 0
    print(f"{GPT_MODEL} · 동일한 일정 요청 {samples}회", flush=True)
    for index in range(samples):
        started = perf_counter()
        arguments, _, trace, _ = read_groq({"text": SAMPLE_REQUEST}, Draft(), now, settings)
        duration = perf_counter() - started
        durations.append(duration)
        valid_calls += arguments is not None
        print(f"{index + 1}회 · 전체 {duration:.2f}초 · " + " · ".join(trace), flush=True)
    print(f"전체 시간 중앙값 {median(durations):.2f}초 · 유효한 도구 호출 {valid_calls}/{samples}회")
    return 0 if valid_calls == samples else 1


def main() -> int:
    parser = ArgumentParser(description="GPT-OSS 20B 일정 요청의 응답 시간 측정")
    parser.add_argument("--samples", type=int, default=5, help="측정 횟수 (기본 5회)")
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples는 1 이상의 정수여야 합니다.")
    try:
        return measure(Settings.from_env(), args.samples)
    except UserError as error:
        print(f"SMA 벤치마크 오류 · {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
