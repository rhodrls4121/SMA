from dataclasses import dataclass, field
from os import getenv
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
GPT_MODEL = "openai/gpt-oss-20b"


@dataclass(frozen=True)
class Settings:
    maps_key: str = ""
    calendar_id: str = ""
    token_path: Path = ROOT / ".secrets" / "calendar_token.json"
    token_json: str = ""
    host: str = "127.0.0.1"
    port: int = 7860
    groq_api_key: str = field(default="", repr=False)
    route_provider: str = "google"
    kakao_rest_key: str = field(default="", repr=False)

    @classmethod
    def from_env(cls, *, hosted=False):
        load_dotenv(ROOT / ".env")
        default_route = "google" if getenv("CODESPACES") == "true" else "kakao"
        route_provider = "google" if hosted else getenv("SMA_ROUTE_PROVIDER", default_route).strip().lower()
        if route_provider not in {"google", "kakao"}:
            raise ValueError("SMA_ROUTE_PROVIDER는 google 또는 kakao로 설정해 주세요.")
        return cls(
            maps_key=getenv("SMA_MAPS_API_KEY", ""),
            calendar_id=getenv("SMA_CALENDAR_ID", "").strip(),
            token_path=Path(getenv("SMA_CALENDAR_TOKEN_PATH", str(cls.token_path))),
            token_json=getenv("SMA_CALENDAR_TOKEN_JSON", ""),
            host=getenv("SMA_HOST", "0.0.0.0" if getenv("CODESPACES") == "true" else "127.0.0.1"),
            port=int(getenv("SMA_PORT", "7860")),
            groq_api_key=getenv("GROQ_API_KEY", "").strip(),
            route_provider=route_provider,
            kakao_rest_key=getenv("SMA_KAKAO_REST_API_KEY", "").strip() if route_provider == "kakao" else "",
        )
