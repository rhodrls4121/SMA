from dataclasses import dataclass, field
from hmac import compare_digest
from os import getenv
from secrets import token_urlsafe
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from oauthlib.oauth2 import OAuth2Error
from requests import RequestException

from .providers import SCOPES

AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
OAUTH_PATH = "/auth/google"
CALLBACK_PATH = f"{OAUTH_PATH}/callback"
APP_PATH = "/sma/"
LOGIN_WINDOW = 300
SESSION_WINDOW = 8 * 60 * 60


@dataclass(frozen=True)
class HostedConfig:
    origin: str
    client_id: str
    client_secret: str = field(repr=False)

    @classmethod
    def from_env(cls):
        origin = getenv("SMA_PUBLIC_ORIGIN", "").strip().rstrip("/")
        client_id = getenv("SMA_GOOGLE_CLIENT_ID", "").strip()
        client_secret = getenv("SMA_GOOGLE_CLIENT_SECRET", "").strip()
        url = urlsplit(origin)
        local_http = url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
        if (not url.hostname or not (url.scheme == "https" or local_http) or url.username is not None
                or url.path or url.query or url.fragment):
            raise ValueError("SMA_PUBLIC_ORIGIN에 앱의 HTTPS 주소를 입력해 주세요. 로컬 테스트는 HTTP를 사용할 수 있어요.")
        if not client_id or not client_secret:
            raise ValueError("서버에 SMA_GOOGLE_CLIENT_ID와 SMA_GOOGLE_CLIENT_SECRET을 설정해 주세요.")
        return cls(origin, client_id, client_secret)

    def oauth_flow(self, verifier: str) -> Flow:
        return Flow.from_client_config({"web": {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "auth_uri": AUTH_URI,
            "token_uri": TOKEN_URI,
        }}, scopes=SCOPES, redirect_uri=self.origin + CALLBACK_PATH,
            code_verifier=verifier, autogenerate_code_verifier=False)


@dataclass(frozen=True)
class LoginAttempt:
    verifier: str
    expires: float


@dataclass(frozen=True)
class BrowserLogin:
    owner: str
    credentials: Credentials = field(repr=False)
    expires: float


class HostedAuth:
    def __init__(self, config: HostedConfig):
        self.config = config
        self.secure = config.origin.startswith("https://")
        prefix = "__Host-" if self.secure else ""
        self.login_cookie = prefix + "sma_oauth"
        self.session_cookie = prefix + "sma_session"
        self.attempts: dict[str, LoginAttempt] = {}
        self.sessions: dict[str, BrowserLogin] = {}
        self.lock = Lock()

    def login_for(self, request: Request | None) -> BrowserLogin | None:
        if request is None:
            return None
        key = request.cookies.get(self.session_cookie, "")
        with self.lock:
            login = self.sessions.get(key)
            if login and login.expires <= monotonic():
                self.sessions.pop(key, None)
                return None
            return login

    def identity(self, request: Request) -> str | None:
        login = self.login_for(request)
        return login.owner if login else None

    def oauth_flow(self, verifier: str) -> Flow:
        return self.config.oauth_flow(verifier)

    def set_cookie(self, response: Response, name: str, value: str, duration: int):
        response.set_cookie(name, value, max_age=duration, secure=self.secure, httponly=True, samesite="lax")

    def clear_cookie(self, response: Response, name: str):
        response.delete_cookie(name, secure=self.secure, httponly=True, samesite="lax")

    @staticmethod
    def remember(store: dict, key: str, entry: LoginAttempt | BrowserLogin, limit: int):
        now = monotonic()
        for expired in [name for name, item in store.items() if item.expires <= now]:
            del store[expired]
        if len(store) >= limit:
            raise HTTPException(503, "접속 요청이 많아요. 잠시 뒤 다시 시도해 주세요.")
        store[key] = entry

    def web_app(self) -> FastAPI:
        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

        @app.middleware("http")
        async def private_responses(request: Request, call_next):
            response = await call_next(request)
            if request.url.path == "/" or request.url.path.startswith("/auth/"):
                response.headers["Cache-Control"] = "no-store"
                response.headers["Referrer-Policy"] = "no-referrer"
            return response

        @app.get("/")
        def landing(request: Request, error: bool = False):
            if self.login_for(request):
                return RedirectResponse(APP_PATH, status_code=303)
            feedback = '<p role="status">연결을 완료하지 못했어요. Google 로그인을 다시 시도해 주세요.</p>' if error else ""
            return HTMLResponse(f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>SMA 일정관리</title><style>
body{{font:1rem/1.6 system-ui,sans-serif;color:#132239;background:#f5f7fb;margin:0}}
main{{max-width:34rem;margin:15vh auto;padding:2rem 1.5rem}}
a{{display:inline-block;padding:.75rem 1.25rem;border-radius:.5rem;background:#235ac7;color:white;text-decoration:none;font-weight:700}}
</style></head><body><main><h1>SMA 일정관리</h1>
<p>Google 계정으로 로그인해 기본 캘린더를 연결하세요. 일정은 확정한 뒤 등록돼요.</p>
{feedback}<a href="{OAUTH_PATH}/login">Google로 로그인</a></main></body></html>""")

        @app.get(f"{OAUTH_PATH}/login")
        def login(request: Request):
            if self.login_for(request):
                return RedirectResponse(APP_PATH, status_code=303)
            state, verifier = token_urlsafe(32), token_urlsafe(64)
            flow = self.oauth_flow(verifier)
            url, _ = flow.authorization_url(state=state, prompt="select_account consent", access_type="offline")
            with self.lock:
                self.attempts.pop(request.cookies.get(self.login_cookie, ""), None)
                self.remember(self.attempts, state, LoginAttempt(verifier, monotonic() + LOGIN_WINDOW), limit=256)
            response = RedirectResponse(url, status_code=303)
            self.set_cookie(response, self.login_cookie, state, LOGIN_WINDOW)
            return response

        @app.get(CALLBACK_PATH)
        def callback(request: Request, state: str = "", code: str = ""):
            cookie = request.cookies.get(self.login_cookie, "")
            if not state or not compare_digest(state.encode(), cookie.encode()):
                return RedirectResponse("/?error=true", status_code=303)
            with self.lock:
                attempt = self.attempts.pop(state, None)
            response = RedirectResponse("/?error=true", status_code=303)
            self.clear_cookie(response, self.login_cookie)
            if not attempt or attempt.expires <= monotonic() or not code:
                return response
            try:
                flow = self.oauth_flow(attempt.verifier)
                flow.fetch_token(code=code, timeout=12)
                credentials = flow.credentials
                granted = credentials.granted_scopes or credentials.scopes or ()
                if not credentials.token or not credentials.refresh_token or not set(SCOPES).issubset(granted):
                    return response
            except (OAuth2Error, RequestException, ValueError, Warning):
                return response
            key = token_urlsafe(32)
            owner = token_urlsafe(24)
            with self.lock:
                self.sessions.pop(request.cookies.get(self.session_cookie, ""), None)
                self.remember(self.sessions, key, BrowserLogin(owner, credentials, monotonic() + SESSION_WINDOW), limit=512)
            response.headers["location"] = APP_PATH
            self.set_cookie(response, self.session_cookie, key, SESSION_WINDOW)
            return response

        @app.post(f"{OAUTH_PATH}/logout")
        def logout(request: Request):
            if request.headers.get("origin") != self.config.origin:
                raise HTTPException(403)
            with self.lock:
                self.sessions.pop(request.cookies.get(self.session_cookie, ""), None)
            response = RedirectResponse("/", status_code=303)
            self.clear_cookie(response, self.session_cookie)
            return response

        return app
