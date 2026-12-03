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
    if not settings.maps_key:
        raise UserError("Google Maps API 키가 없어요. 지도를 확인한 뒤 '소요 45'처럼 직접 입력할 수 있어요.")

    target = draft.start_at() - timedelta(minutes=draft.arrival_buffer)
    body = {
        "origin": {"address": draft.origin}, "destination": {"address": draft.destination},
        "travelMode": draft.travel, "regionCode": "KR", "languageCode": "ko",
    }
    fields = "routes.duration"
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
        result = response.json()["routes"][0]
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
    def __init__(self, settings: Settings):
        self.settings = settings

    def session(self) -> AuthorizedSession:
        if not self.settings.calendar_id or self.settings.calendar_id == "primary":
            raise UserError("SMA_CALENDAR_ID에 직접 만든 테스트 캘린더의 ID를 지정해주세요.")
        try:
            info = json.loads(self.settings.token_json) if self.settings.token_json else json.loads(
                self.settings.token_path.read_text(encoding="utf-8-sig")
            )
            credentials = Credentials.from_authorized_user_info(info, SCOPES)
        except (OSError, ValueError, TypeError, AttributeError):
            raise UserError("Calendar 인증 정보가 없거나 잘못됐어요. README의 OAuth 설정을 확인해주세요.") from None
        return AuthorizedSession(credentials)

    @property
    def url(self) -> str:
        return f"{CALENDAR_API}/calendars/{quote(self.settings.calendar_id, safe='')}/events"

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
        except (requests.RequestException, GoogleAuthError, ValueError, TypeError, KeyError):
            raise UserError("Google Calendar 일정을 조회할 수 없어요. 테스트 캘린더 ID와 OAuth 권한을 확인해주세요.") from None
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
