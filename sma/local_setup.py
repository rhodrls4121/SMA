import ctypes
from ctypes import wintypes
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import sys
from threading import Lock, Thread
from urllib.parse import urlencode
from uuid import uuid4

from google_auth_oauthlib.flow import InstalledAppFlow
from .providers import SCOPES

MAP_ISSUE = "https://console.cloud.google.com/apis/credentials"
MAP_GUIDE = "https://developers.google.com/maps/documentation/routes/get-api-key"
CAL_GUIDE = "https://developers.google.com/workspace/calendar/api/quickstart/python"
CAL_PERSONAL = "https://console.cloud.google.com/auth/overview/personal"
CAL_ENABLE = "https://console.cloud.google.com/apis/library/calendar-json.googleapis.com"
MAP_DEMO = "https://developers.google.com/maps/demo-key"
MUSEUM = "국립중앙박물관"
MUSEUM_ADDRESS = "서울특별시 용산구 서빙고로 137"
MUSEUM_SOURCE = "https://www.museum.go.kr/MUSEUM/contents/M0106010000.do"
MAP_KEY = re.compile(r"AIza[A-Za-z0-9_-]{30,64}\Z")
CAL_ID = re.compile(r"[A-Za-z0-9._+%#-]{1,200}@[A-Za-z0-9.-]{1,150}\Z")
GOOGLE_CLIENT = re.compile(r"[A-Za-z0-9_-]{10,160}\.apps\.googleusercontent\.com\Z")
AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"

class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

def dpapi(data, protect):
    src_buf = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(src_buf, ctypes.POINTER(ctypes.c_ubyte)))
    result = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    operation = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    operation.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    operation.restype = wintypes.BOOL
    if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise OSError("Windows could not access the protected settings.")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel.LocalFree(result.data)

def allowed_request(req, port):
    if req is None or req.client is None or req.client.host not in {"127.0.0.1", "::1"}:
        return False
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    host = req.headers.get("host", "").lower()
    origin = req.headers.get("origin", "")
    return host in hosts and (not origin or origin == f"http://{host}")

def normalize_places(value):
    return re.sub(r"국\s*중\s*박", MUSEUM, value)

def map_result(value):
    query = normalize_places((value or "").strip())[:120]
    if not query:
        return "검색할 장소를 적어줘. 예: 국중박"
    url = "https://www.google.com/maps/search/?" + urlencode({"api": "1", "query": query})
    if query == MUSEUM:
        return f"**{MUSEUM}** · {MUSEUM_ADDRESS}\n\n[지도에서 보기]({url}) · [박물관 공식 안내]({MUSEUM_SOURCE})"
    return f"[Google 지도에서 장소 검색]({url}) · 링크를 열면 검색어가 Google 지도에 전달돼요."

def museum_lookup(text):
    cleaned = normalize_places(text)
    return MUSEUM in cleaned and bool(re.search(r"어디|위치|주소|알아[?？]?$", cleaned.strip()))

def desktop_config(raw):
    value = json.loads(raw)
    if not isinstance(value, dict) or not isinstance(value.get("installed"), dict):
        raise ValueError("desktop client required")
    data = value["installed"]
    if not GOOGLE_CLIENT.fullmatch(str(data.get("client_id", ""))) or not re.fullmatch(
        r"[A-Za-z0-9_-]{8,160}", str(data.get("client_secret", ""))
    ):
        raise ValueError("invalid desktop client")
    # Never use token/auth endpoints, redirect destinations or scopes supplied by the browser.
    return {"installed": {"client_id": data["client_id"], "client_secret": data["client_secret"],
                          "auth_uri": AUTH_URI, "token_uri": TOKEN_URI,
                          "redirect_uris": ["http://localhost"]}}

class LocalSetup:
    def __init__(self, base, path=None):
        self.base = base
        self.enabled = sys.platform == "win32" and base.host in {"127.0.0.1", "localhost", "::1"} and not os.getenv("CODESPACES")
        self.path = path or (Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "SMA" / "api-settings.dpapi")
        self.lock = Lock()
        self.values = {}
        self.blocked = False
        self.busy = False
        self.revision = 0
        self.oauth_note = ""
        if self.enabled:
            try:
                if self.path.is_file():
                    self.values = json.loads(dpapi(self.path.read_bytes(), False))
            except (ValueError, OSError, TypeError):
                self.blocked = True

    def current(self):
        with self.lock:
            return replace(self.base, **self.values)

    def _save(self, fields):
        with self.lock:
            if self.blocked:
                raise OSError("protected settings unavailable")
            value = {**self.values, **fields}
            blob = dpapi(json.dumps(value).encode("utf-8"), True)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{uuid4().hex}.tmp")
            try:
                with tmp.open("xb") as f:
                    f.write(blob)
                tmp.replace(self.path)
            finally:
                tmp.unlink(missing_ok=True)
            self.values = value
            self.revision += 1

    def status(self):
        config = self.current()
        maps = ("키 입력됨 · 실제 경로 조회 전" if config.maps_key else
                f"미연결 · [시험용 Demo Key]({MAP_DEMO}) 또는 [일반 Routes 키 안내]({MAP_GUIDE}). 지도 링크는 키 없이 열려요.")
        cal = ("설정됨 · 실제 일정 조회 전" if config.calendar_id and config.calendar_id != "primary" and (config.token_json or config.token_path.is_file()) else
               f"미연결 · [개인용 OAuth 설정]({CAL_PERSONAL}) · [Calendar API 켜기]({CAL_ENABLE}). 연결 없이도 일정 파일을 받을 수 있어요.")
        parts = [f"**Google Routes:** {maps}", f"**Google Calendar:** {cal}"]
        if self.blocked:
            parts.append("이 Windows 계정에서 기존 암호화 설정을 읽지 못했어요. 기존 파일은 덮어쓰지 않아요.")
        if self.oauth_note:
            parts.append(self.oauth_note)
        return "\n\n".join(parts)

    def save_key(self, key, req):
        if not self.enabled or not allowed_request(req, self.base.port):
            return "", self.status(), "이 PC의 로컬 주소에서만 설정할 수 있어요."
        key = (key or "").strip()
        if not MAP_KEY.fullmatch(key):
            return "", self.status(), "Google Maps 키 형식이 맞지 않아요. 기존 키는 유지했어요."
        try:
            self._save({"maps_key": key})
        except OSError:
            return "", self.status(), "Windows 암호화 저장에 실패했어요."
        return "", self.status(), "키를 암호화해 저장했어요. 다음 경로 조회부터 적용돼요."

    def start_oauth(self, calendar_id, raw, req):
        if not self.enabled or not allowed_request(req, self.base.port):
            return "", "", self.status(), "이 PC의 로컬 주소에서만 설정할 수 있어요."
        cal = (calendar_id or "").strip()
        if not CAL_ID.fullmatch(cal) or len(raw or "") > 16000:
            return "", "", self.status(), "테스트 캘린더 ID와 데스크톱 앱용 JSON을 확인해줘."
        try:
            config = desktop_config(raw or "")
        except (ValueError, TypeError):
            return "", "", self.status(), "Google 데스크톱 앱용 OAuth JSON 형식이 아니에요."
        with self.lock:
            already = self.busy or self.blocked
            if not already:
                self.busy = True
                self.oauth_note = "브라우저에서 Google 승인을 완료한 뒤 ‘상태 새로고침’을 눌러줘."
        if already:
            return "", "", self.status(), "이미 인증 중이거나 기존 설정에 접근할 수 없어요."
        Thread(target=self._authorize, args=(config, cal), daemon=True).start()
        return "", "", self.status(), "Google 승인 창을 여는 중이에요. 실제 일정은 쓰지 않아요."

    def _authorize(self, config, cal):
        try:
            flow = InstalledAppFlow.from_client_config(config, SCOPES, autogenerate_code_verifier=True)
            token = flow.run_local_server(host="127.0.0.1", port=0, open_browser=True,
                                          authorization_prompt_message=None, timeout_seconds=120,
                                          access_type="offline", prompt="consent")
            if not token.refresh_token or not token.has_scopes(SCOPES):
                raise ValueError("invalid authorization")
            self._save({"calendar_id": cal, "token_json": token.to_json()})
            self.oauth_note = "Google 승인을 암호화해 저장했어요. 새 조회부터 적용돼요."
        except Exception:
            self.oauth_note = "Google 승인을 완료하지 못했어요. 테스트 사용자와 OAuth 설정을 확인해줘."
        finally:
            with self.lock:
                self.busy = False
