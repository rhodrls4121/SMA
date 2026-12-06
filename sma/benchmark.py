from argparse import ArgumentParser
from datetime import datetime
from statistics import median
from time import perf_counter

import requests

from .agent import SAMPLE_REQUEST, draft_arguments, ollama_request
from .config import Settings
from .domain import KST, Draft, UserError


def seconds(value: float | None) -> str:
    return f"{value:.2f}초" if value is not None else "—"


def measure(settings: Settings, samples: int, require_gpu: bool) -> int:
    now = datetime.now(KST)
    body = ollama_request({"text": SAMPLE_REQUEST}, Draft(), now, settings)
    print(f"{settings.model} · 동일한 일정 요청 {samples}회", flush=True)
    print("첫 요청은 현재 모델 상태에서 측정하며, 이후 요청은 모델과 입력 캐시를 재사용할 수 있어요.", flush=True)
    elapsed = []
    valid_calls = 0
    with requests.Session() as session:
        for index in range(samples):
            started = perf_counter()
            response = session.post(f"{settings.ollama_url}/api/chat", json=body, timeout=settings.ollama_timeout)
            elapsed.append(perf_counter() - started)
            response.raise_for_status()
            payload = response.json()
            duration = payload.get("eval_duration")
            count = payload.get("eval_count")
            rate = f"{count * 1e9 / duration:.1f} 토큰/초" if duration and count is not None else "—"
            arguments, recovered = draft_arguments(payload.get("message") or {})
            valid_calls += bool(arguments)
            call = ("텍스트 호출 복구" if recovered else "함수 호출") if arguments else "유효한 호출 없음"
            stages = []
            for field, label in (("load_duration", "로드"), ("prompt_eval_duration", "입력"), ("eval_duration", "생성")):
                value = payload.get(field)
                stages.append(f"{label} {seconds(value / 1e9 if value is not None else None)}")
            details = " · ".join([*stages, rate, call])
            print(f"{index + 1}회 · 전체 {seconds(elapsed[-1])} · {details}", flush=True)

        response = session.get(f"{settings.ollama_url}/api/ps", timeout=5)
        response.raise_for_status()
        name = settings.model
        names = {name}
        if ":" not in name.rsplit("/", 1)[-1]:
            names.add(f"{name}:latest")
        model = next((running for running in response.json().get("models", [])
                      if running.get("name") in names or running.get("model") in names), {})

    if len(elapsed) > 1:
        print(f"두 번째 이후 전체 시간 중앙값 · {seconds(median(elapsed[1:]))}")
    vram, size = model.get("size_vram"), model.get("size")
    if vram is not None and size:
        processor = "CPU" if vram == 0 else ("GPU" if vram >= size else "CPU/GPU 혼합")
        print(f"모델 적재 · {processor} · GPU 메모리 {vram / 2**20:,.0f} / {size / 2**20:,.0f} MiB")
    else:
        print("모델 적재 위치 · 확인 불가")
    if require_gpu and not vram:
        print("Ollama에서 GPU 메모리 사용을 확인하지 못했어요.")
        return 2
    return 0 if valid_calls == samples else 1


def main() -> int:
    parser = ArgumentParser(description="SMA가 보내는 일정 펑션콜링 요청의 Ollama 응답 시간 측정")
    parser.add_argument("--samples", type=int, default=5, help="측정 횟수 (기본 5회)")
    parser.add_argument("--require-gpu", action="store_true", help="GPU 사용을 확인하지 못하면 실패 처리")
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples는 1 이상의 정수여야 합니다.")
    try:
        return measure(Settings.from_env(), args.samples, args.require_gpu)
    except requests.HTTPError as error:
        print(f"Ollama HTTP {error.response.status_code}. 서버 로그와 모델 설치 여부를 확인해주세요.")
    except requests.RequestException:
        print("Ollama 응답을 받지 못했어요. 실행 상태와 SMA_OLLAMA_URL 설정을 확인해주세요.")
    except (UserError, OSError, ValueError, TypeError) as error:
        print(f"SMA 벤치마크 오류 · {error}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
