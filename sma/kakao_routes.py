from datetime import datetime, timedelta
import math
from urllib.parse import quote

import requests

from .domain import KST, Draft, Route, UserError

LOCAL_API = "https://dapi.kakao.com/v2/local/search"
TRANSIT_API = "https://dapi.kakao.com/v2/routing/publictraffic"
DRIVE_API = "https://apis-navi.kakaomobility.com/v1"
ROUTE_ERROR = "카카오에서 경로를 찾지 못했어요. 정확한 주소나 장소명을 알려주거나, 지도에서 본 소요 시간을 ‘45분 걸려’처럼 입력해 주세요."


def get_kakao(url: str, key: str, params: dict) -> dict:
    response = requests.get(url, params=params, headers={"Authorization": f"KakaoAK {key}"}, timeout=12)
    if response.status_code in (401, 403):
        raise UserError("카카오가 경로 조회를 거절했어요. REST API 키와 앱의 카카오맵 사용 설정·권한을 확인해 주세요.")
    if response.status_code == 429 or (response.status_code == 400 and response.json().get("code") == -10):
        raise UserError("카카오 도로·지도 조회 한도에 도달했어요. 지도에서 확인한 소요 시간을 입력해 주세요.")
    response.raise_for_status()
    return response.json()


def find_place(name: str, key: str, label: str = "장소") -> tuple[float, float, str]:
    query = {"query": name, "size": 5}
    try:
        keyword = get_kakao(f"{LOCAL_API}/keyword.json", key, query)["documents"]
        normalized = "".join(name.casefold().split())
        candidates = [place for place in keyword if "".join(place["place_name"].casefold().split()) == normalized]
        if not candidates:
            addresses = get_kakao(f"{LOCAL_API}/address.json", key, query)["documents"]
            candidates = addresses or keyword
        places = {(float(place["x"]), float(place["y"])): place for place in candidates}
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError):
        raise UserError(f"카카오맵에서 {label} 정보를 조회하지 못했어요. 잠시 뒤에 다시 시도해 주세요.") from None
    if len(places) == 1:
        (longitude, latitude), place = places.popitem()
        return longitude, latitude, place.get("road_address_name") or place.get("address_name") or name
    if places:
        raise UserError(f"카카오맵에 {label} ‘{name}’ 후보가 여러 곳 있어요. 지역명이나 도로명 주소를 함께 알려주세요.")
    raise UserError(f"카카오맵에서 {label} ‘{name}’을 찾지 못했어요. 정확한 장소명이나 주소를 알려주세요.")


def route_minutes(seconds: int) -> int:
    if not isinstance(seconds, int) or seconds <= 0:
        raise ValueError("Invalid Kakao duration")
    return math.ceil(seconds / 60)


def driving_time(key: str, params: dict, departure: datetime, now: datetime) -> int:
    if departure > now + timedelta(minutes=1):
        url = f"{DRIVE_API}/future/directions"
        params = {**params, "departure_time": departure.strftime("%Y%m%d%H%M")}
    else:
        url = f"{DRIVE_API}/directions"
    routes = get_kakao(url, key, params)["routes"]
    for route in routes:
        if route["result_code"] == 0:
            return route_minutes(route["summary"]["duration"])
    raise UserError(ROUTE_ERROR)


def lookup_kakao_route(draft: Draft, key: str) -> Route:
    if not key:
        raise UserError("카카오 REST API 키를 연결해 주세요. 지도에서 본 소요 시간을 직접 입력해도 돼요.")
    try:
        sx, sy, _ = find_place(draft.origin, key, "출발지")
        ex, ey, _ = find_place(draft.destination, key, "목적지")
        origin = f"{quote(draft.origin, safe='')},{sy},{sx}"
        destination = f"{quote(draft.destination, safe='')},{ey},{ex}"
        link_base = "https://map.kakao.com/link/by"
        if draft.travel == "TRANSIT":
            result = get_kakao(TRANSIT_API, key, {"start_x": sx, "start_y": sy, "end_x": ex, "end_y": ey})
            if result["status"] != "OK" or not result.get("routes"):
                raise UserError(ROUTE_ERROR)
            minutes = route_minutes(result["routes"][0]["properties"]["totalTime"])
            return Route(minutes, "카카오맵 대중교통 · 지정 시각의 시간표 미반영",
                         link=f"{link_base}/traffic/{origin}/{destination}")

        params = {"origin": f"{sx},{sy}", "destination": f"{ex},{ey}", "summary": "true"}
        now = datetime.now(KST)
        target = draft.start_at() if draft.basis == "departure" else draft.route_target()
        minutes = driving_time(key, params, target, now)
        source = "카카오모빌리티 자동차 · 예상 소요 시간"
        if draft.basis != "departure":
            predicted = target - timedelta(minutes=minutes)
            minutes = max(minutes, driving_time(key, params, predicted, now))
            source += " · 도착 목표에서 출발 역산"
        return Route(minutes, source, link=f"{link_base}/car/{origin}/{destination}")
    except (requests.RequestException, ValueError, KeyError, TypeError, IndexError, AttributeError):
        raise UserError(ROUTE_ERROR) from None
