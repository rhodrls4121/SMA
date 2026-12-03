from dataclasses import dataclass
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

    @classmethod
    def from_env(cls):
        load_dotenv(ROOT / ".env")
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
        )
