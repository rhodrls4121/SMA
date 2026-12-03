from dataclasses import dataclass
from datetime import date as CalendarDate
from datetime import datetime, time, timedelta
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

KST = ZoneInfo("Asia/Seoul")
MODE_NAMES = {
    "TRANSIT": "대중교통", "DRIVE": "자동차", "WALK": "도보",
    "BICYCLE": "자전거", "NONE": "이동 없음",
}
Mode = Literal["TRANSIT", "DRIVE", "WALK", "BICYCLE", "NONE"]
MEAL_NAMES = {"before_departure": "출발 전", "after_arrival": "도착 후", "none": "생략"}
WEEKDAYS = "월화수목금토일"
UNSPECIFIC_PLACES = {"집", "우리 집", "본가", "학교", "회사", "숙소", "캠퍼스", "현재 위치"}


class UserError(Exception):
    """An error that the app can explain without exposing request details."""


class Task(BaseModel):
    title: str = Field(min_length=1, max_length=100, pattern=r"\S")
    minutes: int = Field(ge=5, le=240)


class Draft(BaseModel):
    title: str | None = Field(default=None, max_length=150)
    date: CalendarDate | None = None
    start: time | None = None
    end: time | None = None
    basis: Literal["event", "departure", "arrival"] = "event"
    arrival_target: time | None = None
    ambiguous_arrival: time | None = None
    travel: Mode | None = None
    origin: str | None = Field(default=None, max_length=200)
    destination: str | None = Field(default=None, max_length=200)
    tasks: list[Task] | None = Field(default=None, max_length=8)
    manual_minutes: int | None = Field(default=None, ge=1, le=1440)
    arrival_buffer: int | None = Field(default=None, ge=0, le=120)
    reminder: int = Field(default=10, ge=0, le=1440)
    item_reminders: dict[Literal["이동", "식사", "일정"], Annotated[int, Field(ge=0, le=1440)]] = Field(default_factory=dict)
    meal: Literal["before_departure", "after_arrival", "none"] | None = None
    meal_minutes: int = Field(default=30, ge=5, le=240)
    visit_minutes: int = Field(default=90, ge=5, le=720)

    def missing(self) -> list[tuple[str, str]]:
        if self.basis == "arrival":
            questions = []
            if not self.title:
                questions.append(("title", "어떤 일정이나 할 일을 계획할까요?"))
            if not self.date:
                questions.append(("date", "언제 갈 예정인가요?"))
            if self.ambiguous_arrival:
                hour = self.ambiguous_arrival.strftime("%H:%M").lstrip("0")
                questions.append(("arrival_period", f"도착 목표 {hour}은 오전인가요, 오후인가요?"))
            elif not self.arrival_target:
                questions.append(("arrival_target", "몇 시까지 도착해야 하나요?"))
            if not self.destination or self.destination in UNSPECIFIC_PLACES:
                questions.append(("destination", "어디에 도착해야 하나요?"))
            if not self.origin or self.origin in UNSPECIFIC_PLACES:
                questions.append(("origin", "어디에서 출발하나요?"))
            if self.travel in {None, "NONE"}:
                questions.append(("travel", "어떤 교통수단으로 갈 예정인가요?"))
            return questions
        departure = self.basis == "departure"
        questions = [
            ("title", "어떤 일정이나 할 일을 계획할까요?"),
            ("date", "언제 하거나 출발할 예정인가요?"),
            ("start", "몇 시에 출발할 예정인가요?" if departure else "몇 시에 시작하나요?"),
        ]
        if not departure:
            questions.append(("end", "몇 시에 끝나나요?"))
        missing = []
        for field, question in questions:
            value = getattr(self, field)
            if value is None or (isinstance(value, str) and not value.strip()):
                missing.append((field, question))
            elif field in {"start", "end"} and value.tzinfo:
                missing.append((field, "시각을 한국 시간 HH:MM으로 알려주세요."))
        if not departure and self.start and self.end and not self.start.tzinfo and not self.end.tzinfo and self.end <= self.start:
            missing.append(("end", "종료 시각을 시작 시각보다 늦게 알려주세요."))
        if self.travel is None or (departure and self.travel == "NONE"):
            missing.append(("travel", "어떤 교통수단으로 갈 예정인가요?" if departure else "이동 수단이 있나요? 온라인이면 이동 없다고 알려주세요."))
        if departure or self.travel not in {None, "NONE"}:
            for field, question in (("origin", "어디에서 출발하나요?"), ("destination", "어느 지역이나 역까지 이동하나요?")):
                place = (getattr(self, field) or "").strip()
                if not place or place in UNSPECIFIC_PLACES:
                    missing.append((field, question))
        return missing

    def start_at(self) -> datetime:
        return datetime.combine(self.date, self.arrival_target if self.basis == "arrival" else self.start, KST)

    def route_target(self) -> datetime:
        buffer = self.arrival_buffer if self.arrival_buffer is not None else (0 if self.basis == "arrival" else 10)
        return self.start_at() - timedelta(minutes=buffer)

    def reminder_for(self, kind: str) -> int:
        return self.item_reminders.get(kind, self.reminder)

    def times(self) -> tuple[datetime, datetime]:
        return (
            self.start_at(),
            datetime.combine(self.date, self.end, KST),
        )


@dataclass(frozen=True)
class Route:
    minutes: int
    source: str
    departure: datetime | None = None
    link: str | None = None


@dataclass(frozen=True)
class Entry:
    kind: str
    title: str
    start: datetime
    end: datetime
    reminder: int | None
    location: str | None = None

    @property
    def notify_at(self) -> datetime | None:
        if self.reminder is None:
            return None
        return self.start - timedelta(minutes=self.reminder)


Busy = list[tuple[datetime, datetime]]


@dataclass(frozen=True)
class Plan:
    id: str
    entries: tuple[Entry, ...]
    notices: tuple[str, ...]
    route: Route | None

    def table(self) -> list[list[str]]:
        return [
            [
                e.kind, e.title, e.start.strftime("%m-%d %H:%M"),
                e.end.strftime("%m-%d %H:%M"),
                e.notify_at.strftime("%m-%d %H:%M") if e.notify_at else "—",
            ]
            for e in self.entries
        ]


def make_plan(draft: Draft, route: Route | None, busy: Busy, now: datetime) -> Plan:
    start = draft.start_at()
    if start <= now:
        raise UserError("일정 시작 시각이 지났어요. 앞으로의 시각을 알려주세요.")
    entries = planned_entries(draft, route)
    notices: list[str] = []
    limit = entries[0].start
    if limit <= now:
        raise UserError("계산한 출발 시각이 지났어요. 일정 시각이나 이동 조건을 조정해주세요.")
    for entry in entries:
        if any(entry.start < right and left < entry.end for left, right in busy):
            notices.append(f"‘{entry.title}’ 시간에 기존 일정이 겹칩니다.")
    earliest = now.replace(second=0, microsecond=0)
    if earliest < now:
        earliest += timedelta(minutes=1)
    cursor = limit.replace(second=0, microsecond=0)
    # Allocate in reverse order so preparation tasks run in their requested order.
    for task in reversed(draft.tasks or []):
        duration = timedelta(minutes=task.minutes)
        candidate = cursor
        for left, right in sorted(busy, reverse=True):
            if candidate - duration < right and left < candidate:
                candidate = left.replace(second=0, microsecond=0)
        if candidate - duration < earliest:
            notices.append(f"‘{task.title}’({task.minutes}분)을 배치할 빈 시간이 없습니다.")
            continue
        entries.append(Entry("준비", task.title, candidate - duration, candidate, draft.reminder))
        cursor = candidate - duration

    result = []
    for entry in sorted(entries, key=lambda item: item.start):
        # A calendar cannot deliver a notification that would already have fired.
        if entry.notify_at is not None and entry.notify_at < now:
            if entry.start == now:
                entry = Entry(entry.kind, entry.title, entry.start, entry.end, None, entry.location)
                notices.append(f"‘{entry.title}’은 바로 시작하므로 알림 없이 표시합니다.")
            else:
                entry = Entry(entry.kind, entry.title, entry.start, entry.end, 0, entry.location)
                notices.append(f"‘{entry.title}’은 사전 알림 시각이 지나 시작 시각에 알립니다.")
        result.append(entry)
    return Plan(uuid4().hex, tuple(result), tuple(notices), route)


def planned_entries(draft: Draft, route: Route | None) -> list[Entry]:
    start = draft.start_at()
    entries = []
    if route is not None:
        duration = timedelta(minutes=route.minutes)
        if draft.basis == "departure":
            depart = max(start, route.departure or start)
        else:
            target = draft.route_target()
            depart = min(route.departure or target - duration, target - duration)
        entries.append(Entry("이동", f"{draft.title} 출발", depart, depart + duration,
                             draft.reminder_for("이동"), draft.destination))
    if draft.basis == "event":
        entries.append(Entry("일정", draft.title, start, draft.times()[1], draft.reminder, draft.destination))
    if draft.basis == "arrival" and entries:
        journey = entries[0]
        meal_duration = timedelta(minutes=draft.meal_minutes)
        visit = journey.end
        if draft.meal == "before_departure":
            entries.insert(0, Entry("식사", "출발 전 식사", journey.start - meal_duration,
                                    journey.start, draft.reminder_for("식사"), draft.origin))
        if draft.meal == "after_arrival":
            entries.append(Entry("식사", "도착 후 식사", journey.end,
                                 journey.end + meal_duration, draft.reminder_for("식사"), draft.destination))
            visit += meal_duration
        if draft.meal is not None:
            if draft.start is not None:
                requested = datetime.combine(draft.date, draft.start, KST)
                if requested < visit:
                    raise UserError(f"이동과 식사를 마친 뒤인 {visit:%H:%M}부터 방문할 수 있어요. 방문 시작 시각을 조정해주세요.")
                visit = requested
            end = (datetime.combine(draft.date, draft.end, KST) if draft.end is not None
                   else visit + timedelta(minutes=draft.visit_minutes))
            if end <= visit:
                raise UserError("방문 종료 시각을 방문 시작 시각보다 늦게 알려주세요.")
            entries.append(Entry("일정", draft.title, visit, end, draft.reminder_for("일정"), draft.destination))
    if not entries:
        raise UserError("출발 일정을 계산하려면 이동 시간을 확인해야 해요.")
    return entries
