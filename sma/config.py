from dataclasses import dataclass, field
from os import getenv
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    ollama_url: str = "http://127.0.0.1:11434"
    model: str = "qwen2.5:3b"
    ollama_timeout: int = 90
    maps_key: str = ""
    calendar_id: str = ""
    token_path: Path = ROOT / ".secrets" / "calendar_token.json"
    token_json: str = ""
    host: str = "127.0.0.1"
    port: int = 7860
    llm_provider: str = "ollama"
    groq_model: str = "openai/gpt-oss-20b"
    groq_api_key: str = field(default="", repr=False)
    route_provider: str = "google"
    kakao_rest_key: str = field(default="", repr=False)

    @classmethod
    def from_env(cls, *, hosted=False):
        load_dotenv(ROOT / ".env")
        provider = "ollama" if hosted else getenv("SMA_LLM_PROVIDER", "ollama").strip().lower()
        if provider not in {"ollama", "groq"}:
            raise ValueError("SMA_LLM_PROVIDER는 ollama 또는 groq로 설정해 주세요.")
        route_provider = "google" if hosted else getenv("SMA_ROUTE_PROVIDER", "google").strip().lower()
        if route_provider not in {"google", "kakao"}:
            raise ValueError("SMA_ROUTE_PROVIDER는 google 또는 kakao로 설정해 주세요.")
        return cls(
            ollama_url=getenv("SMA_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/"),
            model=getenv("SMA_OLLAMA_MODEL", "qwen2.5:3b"),
            ollama_timeout=int(getenv("SMA_OLLAMA_TIMEOUT", "90")),
            maps_key=getenv("SMA_MAPS_API_KEY", ""),
            calendar_id=getenv("SMA_CALENDAR_ID", "").strip(),
            token_path=Path(getenv("SMA_CALENDAR_TOKEN_PATH", str(cls.token_path))),
            token_json=getenv("SMA_CALENDAR_TOKEN_JSON", ""),
            host=getenv("SMA_HOST", "0.0.0.0" if getenv("CODESPACES") == "true" else "127.0.0.1"),
            port=int(getenv("SMA_PORT", "7860")),
            llm_provider=provider,
            groq_model=getenv("SMA_GROQ_MODEL", cls.groq_model).strip() or cls.groq_model,
            groq_api_key=getenv("GROQ_API_KEY", "").strip() if provider == "groq" else "",
            route_provider=route_provider,
            kakao_rest_key=getenv("SMA_KAKAO_REST_API_KEY", "").strip() if route_provider == "kakao" else "",
        )

    @property
    def llm_service(self) -> str:
        return "Groq" if self.llm_provider == "groq" else "Ollama"

    @property
    def active_model(self) -> str:
        return self.groq_model if self.llm_provider == "groq" else self.model
