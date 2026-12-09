import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

import requests
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials

from .config import Settings
from .domain import KST, Busy, Draft, Plan, Route, UserError
from .kakao_routes import lookup_kakao_route

SCOPES = ["https://www.googleapis.com/auth/calendar.events.owned"]
CALENDAR_API = "https://www.googleapis.com/calendar/v3"
ROUTES_API = "https://routes.googleapis.com/directions/v2:computeRoutes"
ROUTE_FAILURE = (
    "지도에서 경로를 확인할 수 없어요. 출발지·목적지·교통수단을 더 정확히 "
    "알려주거나, 지도에서 확인한 소요시간을 '소요 45'처럼 입력해주세요."
)


def route_link(draft: Draft) -> str:
    params = {
        "api": "1", "origin": draft.origin, "destination": draft.destination,
        "travelmode": {"DRIVE": "driving", "TRANSIT": "transit", "WALK": "walking",
                       "BICYCLE": "bicycling"}[draft.travel],
    }
    return "https://www.google.com/maps/dir/?" + urlencode(params)


def google_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def duration_seconds(value: str) -> float:
    if not re.fullmatch(r"\d+(?:\.\d+)?s", value):
        raise ValueError("Invalid route duration")
    return float(value.removesuffix("s"))


def lookup_route(draft: Draft, settings: Settings) -> Route | None:
    if draft.travel == "NONE":
        return None
    link = route_link(draft)
    if draft.manual_minutes:
        return Route(draft.manual_minutes, "사용자 입력", link=link)
    if settings.route_provider == "kakao" and draft.travel in {"DRIVE", "TRANSIT"}:
        return lookup_kakao_route(draft, settings.kakao_rest_key)
    if not settings.maps_key:
        raise UserError("자동 경로 조회는 아직 연결되지 않았어요. 오른쪽 지도 링크에서 걸리는 시간을 확인한 뒤 ‘3시간’처럼 알려주세요.")

    target = draft.route_target()
    body = {
        "origin": {"address": draft.origin}, "destination": {"address": draft.destination},
        "travelMode": draft.travel, "regionCode": "KR", "languageCode": "ko",
    }
    fields = "routes.duration,geocodingResults.origin.partialMatch,geocodingResults.destination.partialMatch"
    if draft.travel == "TRANSIT":
        if draft.basis == "departure":
            body["departureTime"] = google_time(draft.start_at())
        else:
            body["arrivalTime"] = google_time(target)
        fields += ",routes.legs.steps.staticDuration,routes.legs.steps.transitDetails.stopDetails.departureTime"
    if draft.travel == "DRIVE":
        body["routingPreference"] = "TRAFFIC_UNAWARE"
    try:
        response = requests.post(
            ROUTES_API, json=body,
            headers={"X-Goog-Api-Key": settings.maps_key, "X-Goog-FieldMask": fields},
            timeout=15,
        )
        response.raise_for_status()
        payload = response.json()
        result = payload["routes"][0]
        matches = payload.get("geocodingResults", {})
        partial = [label for field, label in (("origin", "출발지"), ("destination", "목적지"))
                   if matches.get(field, {}).get("partialMatch")]
        if partial:
            places = "와 ".join(partial)
            raise UserError(f"Google 지도에서 {places} 이름이 일부만 일치해요. 정확한 장소 이름이나 주소를 알려주세요.")
        minutes = max(1, math.ceil(duration_seconds(result["duration"]) / 60))
        departure = None
        if draft.travel == "TRANSIT":
            preceding = 0.0
            for leg in result.get("legs", []):
                for step in leg.get("steps", []):
                    stop = step.get("transitDetails", {}).get("stopDetails", {})
                    if scheduled := stop.get("departureTime"):
                        departure = datetime.fromisoformat(scheduled).astimezone(KST) - timedelta(
                            seconds=math.ceil(preceding / 60) * 60
                        )
                        break
                    if "staticDuration" not in step:
                        break
                    preceding += duration_seconds(step["staticDuration"])
                if departure is not None:
                    break
        source = "Google Maps Routes API"
        if draft.travel == "DRIVE":
            source += " · 실시간 교통 미포함"
        if draft.travel == "TRANSIT" and departure is None:
            source += (" · 요청 출발 시각 기준" if draft.basis == "departure"
                       else " · 도착 목표에서 소요시간을 뺀 출발 추정")
        return Route(minutes, source, departure, link)
    except requests.HTTPError as error:
        status = error.response.status_code if error.response is not None else None
        if status in (401, 403):
            raise UserError("Google Routes가 조회를 거절했어요. 설정에서 키와 Routes API 권한을 확인하거나, 지도에서 본 소요시간을 알려주세요.") from None
        if status == 429:
            raise UserError("Google Routes 조회 한도에 걸렸어요. 잠시 뒤 다시 조회하거나, 지도에서 본 소요시간을 알려주세요.") from None
        raise UserError(ROUTE_FAILURE) from None
    except (requests.RequestException, KeyError, ValueError, IndexError, TypeError):
        raise UserError(ROUTE_FAILURE) from None


def calendar_event(plan: Plan, index: int) -> dict:
    entry = plan.entries[index]
    event_id = hashlib.sha256(f"{plan.id}:{index}".encode()).hexdigest()
    event = {
        "id": event_id,
        "summary": entry.title,
        "start": {"dateTime": google_time(entry.start), "timeZone": "Asia/Seoul"},
        "end": {"dateTime": google_time(entry.end), "timeZone": "Asia/Seoul"},
        "reminders": {
            "useDefault": False,
            "overrides": [{"method": "popup", "minutes": entry.reminder}]
            if entry.reminder is not None else [],
        },
        "extendedProperties": {"private": {"smaPlanId": plan.id}},
    }
    if entry.location:
        event["location"] = entry.location
    return event


class GoogleCalendar:
    def __init__(self, settings: Settings, *, user_credentials: Credentials | None = None):
        self.settings = settings
        self.user_credentials = user_credentials

    def session(self) -> AuthorizedSession:
        if self.user_credentials is not None:
            return AuthorizedSession(self.user_credentials)
        if not self.settings.calendar_id or (self.settings.calendar_id == "primary" and not self.settings.token_json):
            raise UserError("Google 캘린더가 연결되지 않았어요. 상단의 ‘Google로 로그인’에서 연결해 주세요.")
        try:
            info = json.loads(self.settings.token_json) if self.settings.token_json else json.loads(
                self.settings.token_path.read_text(encoding="utf-8-sig")
            )
            credentials = Credentials.from_authorized_user_info(info, SCOPES)
        except (OSError, ValueError, TypeError, AttributeError):
            raise UserError("Google 캘린더 로그인이 필요해요. 상단의 ‘Google로 로그인’에서 연결해 주세요.") from None
        return AuthorizedSession(credentials)

    @property
    def url(self) -> str:
        calendar_id = "primary" if self.user_credentials is not None else self.settings.calendar_id
        return f"{CALENDAR_API}/calendars/{quote(calendar_id, safe='')}/events"

    def busy(self, start: datetime, end: datetime) -> Busy:
        occupied = []
        params = {"timeMin": google_time(start), "timeMax": google_time(end),
                  "singleEvents": "true", "maxResults": 250,
                  "fields": "nextPageToken,items(start,end,transparency,status)"}
        try:
            with self.session() as session:
                while True:
                    response = session.get(self.url, params=params, timeout=12)
                    response.raise_for_status()
                    page = response.json()
                    for item in page.get("items", []):
                        if item.get("status") == "cancelled" or item.get("transparency") == "transparent":
                            continue
                        times = [item[part].get("dateTime") or item[part]["date"]
                                 for part in ("start", "end")]
                        occupied.append(tuple(datetime.fromisoformat(t).replace(tzinfo=KST)
                                              if len(t) == 10 else datetime.fromisoformat(t).astimezone(KST)
                                              for t in times))
                    if not page.get("nextPageToken"):
                        break
                    params["pageToken"] = page["nextPageToken"]
        except requests.HTTPError as error:
            status = error.response.status_code if error.response is not None else None
            if status in (401, 403):
                raise UserError("Google 캘린더 접근이 거절됐어요. 다시 로그인하고 캘린더 권한을 확인해 주세요.") from None
            if status == 404:
                raise UserError("연결한 Google 캘린더를 찾을 수 없어요. 로그인 계정을 확인해 주세요.") from None
            if status == 429:
                raise UserError("Google 캘린더 조회 한도에 걸렸어요. 잠시 뒤 ‘다시 조회’해주세요.") from None
            raise UserError("Google 캘린더 조회에 실패했어요. 잠시 뒤 ‘다시 조회’해주세요.") from None
        except GoogleAuthError:
            raise UserError("Google 캘린더 인증에 실패했어요. 상단의 ‘Google로 로그인’에서 다시 연결해 주세요.") from None
        except (requests.RequestException, ValueError, TypeError, KeyError):
            raise UserError("Google 캘린더 일정을 확인할 수 없어요. 연결 상태를 확인하고 ‘다시 조회’해주세요.") from None
        return occupied

    def save(self, plan: Plan) -> list[str]:
        links = []
        with self.session() as session:
            for i, entry in enumerate(plan.entries):
                data = calendar_event(plan, i)
                try:
                    response = session.post(self.url, params={"sendUpdates": "none"},
                                            json=data, timeout=15)
                    if response.status_code == 409:
                        response = session.get(f"{self.url}/{data['id']}", timeout=12)
                        response.raise_for_status()
                        if response.json().get("extendedProperties", {}).get("private", {}).get("smaPlanId") != plan.id:
                            raise UserError("Google Calendar의 일정 ID가 충돌했어요.")
                    response.raise_for_status()
                    if link := response.json().get("htmlLink"):
                        links.append(link)
                except (requests.RequestException, GoogleAuthError, ValueError):
                    raise UserError(
                        f"{i + 1}번째 항목에서 Calendar 저장 요청을 완료하지 못했어요. 같은 제안을 "
                        "다시 확정하면 앞서 저장된 항목을 확인하고 이어서 처리합니다."
                    ) from None
        return links
