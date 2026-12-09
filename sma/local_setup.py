import ctypes
from ctypes import wintypes
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import sys
from threading import Lock, Thread
from urllib.parse import quote, urlencode, urlsplit
from uuid import uuid4

from .domain import UserError
from .hosted import HostedConfig
from .local_calendar import authorize_calendar

MAP_ISSUE = "https://console.cloud.google.com/apis/credentials"
MAP_GUIDE = "https://developers.google.com/maps/documentation/routes/get-api-key"
KAKAO_MAP_GUIDE = "https://developers.kakao.com/docs/ko/kakaomap/common"
MAP_DEMO = "https://developers.google.com/maps/demo-key"
MUSEUM = "국립중앙박물관"
MUSEUM_ADDRESS = "서울특별시 용산구 서빙고로 137"
MUSEUM_SOURCE = "https://www.museum.go.kr/MUSEUM/contents/M0106010000.do"
MAP_KEY = re.compile(r"AIza[A-Za-z0-9_-]{30,64}\Z")
KAKAO_KEY = re.compile(r"[A-Fa-f0-9]{32}\Z")
PLACE_QUESTION = re.compile(
    r"(?P<name>[가-힣A-Za-z0-9][^!?.？\n]{0,99}?)(?:의|은|는|이|가)?\s+"
    r"(?:어디(?:야|예요|인가요|에?\s*있(?:어(?:요)?|나요))?"
    r"|(?:도로명\s*)?(?:주소|위치)(?:는|가|를)?(?:\s*(?:알려\s*줘(?:요)?|뭐(?:야|예요)|어디(?:야|예요)?))?"
    r"|지도에서\s*(?:찾아|검색해)\s*줘(?:요)?)[.!?？ ]*"
)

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


def place_query(text):
    match = PLACE_QUESTION.fullmatch(normalize_places(text))
    return match["name"].strip() if match else None


def map_result(value, provider="google"):
    query = normalize_places((value or "").strip())[:120]
    if not query:
        return "검색할 장소를 적어줘. 예: 국중박"
    if provider == "kakao":
        brand = "카카오맵"
        url = "https://map.kakao.com/link/search/" + quote(query, safe="")
    else:
        brand = "Google 지도"
        url = "https://www.google.com/maps/search/?" + urlencode({"api": "1", "query": query})
    if query == MUSEUM:
        return f"[지도에서 보기]({url}) · [박물관 공식 안내]({MUSEUM_SOURCE})"
    return f"[{brand}에서 장소 보기]({url})"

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

    def map_status(self):
        config = self.current()
        if config.route_provider == "kakao":
            map_service = "카카오맵 · 카카오모빌리티"
            maps = ("키 입력됨 · 실제 경로 조회 전" if config.kakao_rest_key else
                    f"미연결 · [카카오맵 REST API 설정]({KAKAO_MAP_GUIDE})")
        else:
            map_service = "Google Routes"
            maps = ("키 입력됨 · 실제 경로 조회 전" if config.maps_key else
                    f"미연결 · [시험용 Demo Key]({MAP_DEMO}) 또는 [일반 Routes 키 안내]({MAP_GUIDE}). 지도 링크는 키 없이 열려요.")
        parts = [f"**{map_service}** · {maps}"]
        if self.blocked:
            parts.append("이 Windows 계정에서 암호화 설정을 읽지 못했어요.")
        return "\n\n".join(parts)

    def calendar_status(self):
        if self.oauth_note:
            return self.oauth_note
        config = self.current()
        if config.calendar_id == "primary" and config.token_json:
            return "Google Calendar 기본 캘린더에 연결했어요."
        if config.calendar_id and config.calendar_id != "primary" and (config.token_json or config.token_path.is_file()):
            return "설정한 Google Calendar에 연결했어요."
        return "Google Calendar 미연결"

    def save_key(self, key, req):
        if not self.enabled or not allowed_request(req, self.base.port):
            return "", self.map_status(), "이 PC의 로컬 주소에서만 설정할 수 있어요."
        key = (key or "").strip()
        kakao = self.base.route_provider == "kakao"
        pattern, name, label = (KAKAO_KEY, "kakao_rest_key", "카카오 REST API") if kakao else (MAP_KEY, "maps_key", "Google Routes API")
        if not pattern.fullmatch(key):
            return "", self.map_status(), f"{label} 키 형식을 확인해 주세요."
        try:
            self._save({name: key})
        except OSError:
            return "", self.map_status(), "Windows 암호화 저장에 실패했어요."
        return "", self.map_status(), "키를 암호화해 저장했어요. 다음 경로 조회부터 적용돼요."

    def start_oauth(self, req):
        if not self.enabled or not allowed_request(req, self.base.port):
            return "이 PC의 로컬 주소에서만 Google Calendar를 연결할 수 있어요."
        try:
            config = HostedConfig.from_env()
            origin = urlsplit(config.origin)
            if origin.scheme != "http" or origin.hostname not in {"localhost", "127.0.0.1"} or not origin.port or origin.port == self.base.port:
                raise ValueError("invalid local callback address")
        except ValueError:
            return "로컬 Google 로그인 설정이 필요해요. 기존 Google OAuth 클라이언트와 콜백 주소를 확인해 주세요."
        with self.lock:
            if self.blocked:
                return "이 Windows 계정에서 암호화 설정을 읽지 못했어요."
            if self.busy:
                return self.oauth_note
            self.busy = True
            self.oauth_note = "브라우저에서 Google 계정을 선택하고 Calendar 접근을 승인해 주세요."
        Thread(target=self._authorize, args=(config,), daemon=True).start()
        return self.calendar_status()

    def _authorize(self, config):
        note = "Google 캘린더 승인을 완료하지 못했어요. 다시 로그인해 주세요."
        try:
            token = authorize_calendar(config)
            self._save({"calendar_id": "primary", "token_json": token.to_json()})
            note = "Google Calendar 기본 캘린더에 연결했어요."
        except UserError as error:
            note = str(error)
        except (OSError, ValueError):
            pass
        finally:
            with self.lock:
                self.oauth_note = note
                self.busy = False
