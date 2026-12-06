"""Build an iCalendar snapshot without account access or server-side files."""
from datetime import datetime, timezone
from hashlib import sha256
import re

from .domain import Plan


def _text(value: str) -> str:
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    normalized = re.sub(r"[\x00-\x09\x0b-\x1f\x7f]", "", normalized)
    return (normalized.replace("\\", "\\\\").replace(";", "\\;")
            .replace(",", "\\,").replace("\n", "\\n"))


def _utc(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("iCalendar requires timezone-aware schedule entries")
    return value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _fold(value: str) -> str:
    # iCalendar folds at 75 octets, not Unicode characters.
    lines = []
    current = ""
    size = 0
    for character in value:
        width = len(character.encode("utf-8"))
        if size + width > 75:
            lines.append(current)
            current, size = " ", 1
        current += character
        size += width
    return "\r\n".join([*lines, current])


def calendar_text(plan: Plan, *, now: datetime | None = None) -> str:
    if not plan.entries:
        raise ValueError("An empty plan cannot be exported")
    stamp = _utc(now or datetime.now(timezone.utc))
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//SMA//Schedule Export//KO",
             "CALSCALE:GREGORIAN"]
    for number, entry in enumerate(plan.entries):
        if entry.end <= entry.start:
            raise ValueError("Schedule end must follow start")
        uid = sha256(f"{plan.id}:{number}".encode("utf-8")).hexdigest()[:32]
        lines.extend([
            "BEGIN:VEVENT", f"UID:{uid}@sma.local", f"DTSTAMP:{stamp}",
            f"DTSTART:{_utc(entry.start)}", f"DTEND:{_utc(entry.end)}",
            f"SUMMARY:{_text(entry.title)}", f"CATEGORIES:{_text(entry.kind)}",
        ])
        if entry.location:
            lines.append(f"LOCATION:{_text(entry.location)}")
        if entry.reminder is not None:
            if type(entry.reminder) is not int or entry.reminder < 0:
                raise ValueError("Invalid reminder duration")
            trigger = f"-PT{entry.reminder}M" if entry.reminder else "PT0M"
            lines.extend(["BEGIN:VALARM", "ACTION:DISPLAY", f"TRIGGER:{trigger}",
                          f"DESCRIPTION:{_text(entry.title)}", "END:VALARM"])
        lines.append("END:VEVENT")
    return "\r\n".join(_fold(line) for line in [*lines, "END:VCALENDAR"]) + "\r\n"
