import re
from datetime import date, timedelta

from .domain import WEEKDAYS

DATE_PATTERN = re.compile(
    r"(?P<iso>\d{4}-\d{2}-\d{2})"
    r"|(?P<calendar>(?:(?P<year>\d{4})년\s*)?(?P<month>\d{1,2})월\s*(?P<day>\d{1,2})일)"
    r"|(?<![가-힣])(?P<relative>오늘|내일|모레|글피)"
    r"|(?<![가-힣])(?:(?P<week>이번|다음|다다음|지난)\s*주\s*|(?P<previous>지난|저번)\s*)?(?P<weekday>[월화수목금토일])요일"
)
RELATIVE_DAYS = {"오늘": 0, "내일": 1, "모레": 2, "글피": 3}
WEEK_OFFSETS = {"이번": 0, "다음": 1, "다다음": 2, "지난": -1}
TIME_PATTERN = re.compile(
    r"(?<!\d)(?:(?P<period>오전|오후|아침|낮|저녁|밤|새벽)\s*)?"
    r"(?:(?P<hour>\d{1,2}):(?P<minute>\d{2})"
    r"|(?P<korean_hour>\d{1,2})\s*시(?!간)(?:\s*(?:(?P<half>반)|(?P<korean_minute>\d{1,2})\s*분))?)"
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


def clock_value(match: re.Match, period: str | None = None) -> str | None:
    hour = int(match["hour"] or match["korean_hour"])
    minute = 30 if match["half"] else int(match["minute"] or match["korean_minute"] or 0)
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


def simple_datetime_edit(text: str, today: date, pending: str | None) -> dict:
    """Parse only an isolated date or time reply. Complete sentences go to the model."""
    dates = date_mentions(text, today)
    clocks = list(TIME_PATTERN.finditer(text))
    if len(dates) > 1 or len(clocks) > 1 or not (dates or clocks):
        return {}
    fragments = [match.span() for match, _ in dates] + [match.span() for match in clocks]
    remainder = text
    for start, end in sorted(fragments, reverse=True):
        remainder = remainder[:start] + " " + remainder[end:]
    if not re.fullmatch(r"[\s.!?]*(?:(?:에|로|으로|야|이야|요|이요|입니다|해줘|바꿔줘|바꿔|맞아)[\s.!?]*)*", remainder):
        return {}
    patch = {"date": dates[0][1]} if dates else {}
    if clocks:
        if pending not in {"start", "end"} or (value := clock_value(clocks[0])) is None:
            return {}
        patch[pending] = value
    return patch
