from hmac import compare_digest
from secrets import token_urlsafe
from time import monotonic
from urllib.parse import parse_qs, urlsplit
import webbrowser
from wsgiref.simple_server import WSGIRequestHandler, make_server

from google.oauth2.credentials import Credentials
from oauthlib.oauth2 import OAuth2Error
from requests import RequestException

from .domain import UserError
from .hosted import CALLBACK_PATH, HostedConfig
from .providers import SCOPES


class CallbackHandler(WSGIRequestHandler):
    timeout = 5

    def log_message(self, *_):
        pass


def authorize_calendar(config: HostedConfig) -> Credentials:
    origin = urlsplit(config.origin)
    state = token_urlsafe(32)
    flow = config.oauth_flow(token_urlsafe(64))
    url, _ = flow.authorization_url(state=state, prompt="select_account consent", access_type="offline")
    code = ""
    received = False

    def receive(environ, start_response):
        nonlocal code, received
        status = "404 Not Found"
        message = "Google 로그인 콜백을 찾을 수 없어요."
        if (environ["REQUEST_METHOD"] == "GET" and environ["PATH_INFO"] == CALLBACK_PATH
                and environ.get("HTTP_HOST") == origin.netloc):
            query = parse_qs(environ.get("QUERY_STRING", ""))
            states = query.get("state", [])
            if len(states) == 1 and compare_digest(states[0].encode(), state.encode()):
                codes = query.get("code", [])
                code = codes[0] if len(codes) == 1 and not query.get("error") else ""
                received = True
                status = "200 OK"
                message = "SMA 탭으로 돌아가 Google Calendar 연결 상태를 확인해 주세요."
            else:
                status = "400 Bad Request"
                message = "Google 로그인 요청이 만료되었거나 다른 탭에서 시작되었어요."
        page = f"<!doctype html><html lang='ko'><meta charset='utf-8'><title>SMA Google 로그인</title><p>{message}</p></html>"
        start_response(status, [("Content-Type", "text/html; charset=utf-8"), ("Cache-Control", "no-store"),
                                ("Referrer-Policy", "no-referrer")])
        return [page.encode("utf-8")]

    try:
        server = make_server("127.0.0.1", origin.port, receive, handler_class=CallbackHandler)
    except OSError:
        raise UserError(f"Google 로그인에 필요한 로컬 포트 {origin.port}를 열 수 없어요.") from None
    with server:
        server.timeout = 1
        try:
            opened = webbrowser.open(url, new=2)
        except (OSError, webbrowser.Error):
            opened = False
        if not opened:
            raise UserError("기본 브라우저에서 Google 로그인 창을 열지 못했어요.")
        deadline = monotonic() + 180
        while not received and monotonic() < deadline:
            server.handle_request()
    if not code:
        raise UserError("Google 로그인과 캘린더 승인이 완료되지 않았어요. 다시 로그인해 주세요.")
    try:
        flow.fetch_token(code=code, timeout=12)
        credentials = flow.credentials
        granted = credentials.granted_scopes or credentials.scopes or ()
        if credentials.token and credentials.refresh_token and set(SCOPES).issubset(granted):
            return credentials
    except (OAuth2Error, RequestException, ValueError, Warning):
        pass
    raise UserError("Google 캘린더 접근을 승인하지 못했어요. 계정과 캘린더 권한을 확인해 주세요.")
