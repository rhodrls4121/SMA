import re
from datetime import date, time, timedelta

from .domain import WEEKDAYS

DATE_PATTERN = re.compile(
    r"(?P<iso>\d{4}-\d{2}-\d{2})"
    r"|(?P<calendar>(?:(?P<year>\d{4})년\s*)?(?P<month>\d{1,2})월\s*(?P<day>\d{1,2})일)"
    r"|(?<![가-힣])(?P<relative>오늘|내일|모레|글피)"
    r"|(?<![가-힣])(?:(?P<week>이번|다음|다다음|지난)\s*주\s*|(?P<previous>지난|저번)\s*)?(?P<weekday>[월화수목금토일])요일"
)
RELATIVE_DAYS = {"오늘": 0, "내일": 1, "모레": 2, "글피": 3}
WEEK_OFFSETS = {"이번": 0, "다음": 1, "다다음": 2, "지난": -1}
KOREAN_HOURS = {word: hour for hour, word in enumerate(
    ("한", "두", "세", "네", "다섯", "여섯", "일곱", "여덟", "아홉", "열", "열한", "열두"), 1
)}
TIME_PATTERN = re.compile(
    r"(?<!\d)(?:(?P<period>오전|오후|아침|낮|저녁|밤|새벽)\s*)?"
    r"(?:(?P<hour>\d{1,2}):(?P<minute>\d{2})"
    r"|(?P<korean_hour>\d{1,2}|(?<![가-힣])(?:열두|열한|다섯|여섯|일곱|여덟|아홉|열|한|두|세|네))"
    r"\s*시(?!간)(?:\s*(?:(?P<half>반)|(?P<korean_minute>\d{1,2})\s*분))?)"
)


def date_mentions(text: str, today: date) -> list[tuple[re.Match, date]]:
    dates = []
    for match in DATE_PATTERN.finditer(text):
        try:
            if match["iso"]:
                resolved = date.fromisoformat(match["iso"])
            elif match["calendar"]:
                resolved = date(int(match["year"] or today.year), int(match["month"]), int(match["day"]))
            elif match["relative"]:
                resolved = today + timedelta(days=RELATIVE_DAYS[match["relative"]])
            else:
                weekday = WEEKDAYS.index(match["weekday"])
                delta = weekday - today.weekday()
                if match["previous"]:
                    delta = delta % 7 - 7
                elif match["week"]:
                    delta += 7 * WEEK_OFFSETS[match["week"]]
                else:
                    delta %= 7
                resolved = today + timedelta(days=delta)
        except ValueError:
            continue
        dates.append((match, resolved))
    return dates


def resolve_date(text: str, today: date) -> date | None:
    dates = date_mentions(text, today)
    if not dates:
        return None
    if len({value for _, value in dates}) == 1:
        return dates[0][1]
    if len(dates) == 2:
        between = text[dates[0][0].end():dates[1][0].start()]
        if re.fullmatch(r"\s*(?:은|는|이|가)?\s*(?:말고|대신|에서)\s*", between):
            return dates[1][1]
    return None


def clock_parts(match: re.Match) -> tuple[int, int]:
    value = match["hour"] or match["korean_hour"]
    hour = KOREAN_HOURS[value] if value in KOREAN_HOURS else int(value)
    minute = 30 if match["half"] else int(match["minute"] or match["korean_minute"] or 0)
    return hour, minute


def clock_value(match: re.Match, period: str | None = None) -> str | None:
    hour, minute = clock_parts(match)
    period = match["period"] or period
    if period:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if period in {"오후", "낮", "저녁", "밤"} else 0)
    elif match["korean_hour"] and 1 <= hour <= 12:
        return None
    return f"{hour:02}:{minute:02}" if hour <= 23 and minute <= 59 else None


def mentioned_times(text: str) -> list[str]:
    values = []
    previous = None
    for match in TIME_PATTERN.finditer(text):
        period = None
        if previous and re.search(r"~|–|-|부터", text[previous.end():match.start()]):
            period = previous["period"]
        if value := clock_value(match, period):
            values.append(value)
        previous = match
    return values


def simple_datetime_edit(text: str, today: date, pending: str | None, *, relative_to: date | None = None,
                         keep_ambiguous: bool = False) -> dict:
    """Parse only an isolated date or time reply. Complete sentences go to the model."""
    dates = date_mentions(text, today)
    if relative_to and (relative := re.search(r"(?:다음\s*날|이튿날|그날|당일|같은\s*날)", text)):
        dates.append((relative, relative_to + timedelta(days=int(relative[0] not in {"그날", "당일", "같은 날", "같은날"}))))
    clocks = list(TIME_PATTERN.finditer(text))
    if len(dates) > 1 or len(clocks) > 1 or not (dates or clocks):
        return {}
    fragments = [match.span() for match, _ in dates] + [match.span() for match in clocks]
    remainder = text
    for start, end in sorted(fragments, reverse=True):
        remainder = remainder[:start] + " " + remainder[end:]
    if not re.fullmatch(r"[\s.!?]*(?:(?:에|로|으로|야|이야|요|이요|입니다|해줘|바꿔줘|바꿔|맞아)[\s.!?]*)*", remainder):
        return {}
    day = dates[0][1] if dates else None
    date_field = "end_date" if pending == "end" else "date"
    patch = {date_field: day} if day else {}
    if clocks:
        if pending not in {"start", "end", "arrival_target"}:
            return {}
        value = clock_value(clocks[0])
        if value is None:
            hour, minute = clock_parts(clocks[0])
            if keep_ambiguous and pending in {"start", "end"} and not clocks[0]["period"] and 1 <= hour <= 12 and minute <= 59:
                return {"pending_clock": {"field": pending, "clock": time(hour, minute), "day": day}}
            return {}
        patch[pending] = value
    return patch


def resolve_period(text: str, clock: time) -> time | None:
    period = re.fullmatch(r"(오전|오후|아침|낮|저녁|밤|새벽)(?:이요|요|이야|야|입니다|가\s*맞아(?:요)?)?[.!\s]*", text)
    if period:
        hour = clock.hour % 12 + (12 if period[1] in {"오후", "낮", "저녁", "밤"} else 0)
        return clock.replace(hour=hour)
    return None


def arrival_edit(text: str, pending: str | None, ambiguous: time | None, *, travel_deadline: bool = False) -> dict:
    if ambiguous and (value := resolve_period(text, ambiguous)):
        return {"arrival_target": value, "ambiguous_arrival": None}

    clocks = list(TIME_PATTERN.finditer(text))
    arrival_word = r"도착|도달"
    matches = [
        match for match in clocks
        if re.search(r"(?:도착|도달)(?:\s*(?:목표|기준))?(?:\s*(?:시각|시간))?\s*(?:은|는|을|를|으로|로)?\s*[:：]?\s*$", text[:match.start()])
        or re.match(rf"\s*(?:까지(?:는)?|에(?:는)?|이면)?\s*(?:꼭\s*)?(?:{arrival_word})", text[match.end():])
    ]
    if not matches and travel_deadline and len(clocks) == 1:
        matches = [match for match in clocks if re.match(r"\s*까지(?:는)?", text[match.end():])]
    if not matches and pending in {"arrival_target", "arrival_period"} and len(clocks) == 1:
        match = clocks[0]
        remainder = DATE_PATTERN.sub("", text[:match.start()] + " " + text[match.end():])
        if re.fullmatch(r"[\s.!?,]*(?:(?:까지|로|에|요|야|이야|맞아|바꿔\s*줘|바꿔|해\s*줘)[\s.!?,]*)*", remainder):
            matches = [match]
    if len(matches) != 1:
        return {}
    match = matches[0]
    patch = {"basis": "arrival", "arrival_target": None, "ambiguous_arrival": None}
    if value := clock_value(match):
        patch["arrival_target"] = value
    elif match["korean_hour"] and not match["period"]:
        hour, minute = clock_parts(match)
        if 1 <= hour <= 12 and minute <= 59:
            patch["ambiguous_arrival"] = time(hour, minute)
    return patch if patch["arrival_target"] or patch["ambiguous_arrival"] else {}
