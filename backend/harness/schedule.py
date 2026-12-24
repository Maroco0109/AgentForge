"""When a scheduled hook runs. Times are wall-clock times in the hook's own time zone."""

import calendar
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DEFAULT_ZONE = "Asia/Seoul"
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_NAMES = "월화수목금토일"


class Schedule(BaseModel):
    """Weekly on some days, or monthly on one day. A short month uses its last day."""

    model_config = ConfigDict(extra="forbid")

    days: list[Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]] = Field(
        default_factory=list
    )
    day_of_month: int | None = Field(default=None, ge=1, le=31)
    time: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    timezone: str = DEFAULT_ZONE

    @field_validator("timezone")
    @classmethod
    def known_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (OSError, ValueError, KeyError):
            raise ValueError(f"unknown time zone: {value!r}") from None
        return value

    @model_validator(mode="after")
    def one_kind(self):
        if bool(self.days) == (self.day_of_month is not None):
            raise ValueError("use either days or day_of_month")
        self.days = [d for d in DAYS if d in self.days]
        return self

    def matches(self, day: date) -> bool:
        if self.days:
            return DAYS[day.weekday()] in self.days
        return day.day == min(self.day_of_month, calendar.monthrange(day.year, day.month)[1])

    def next_after(self, moment: datetime) -> datetime:
        """The first run strictly after a moment. Both are aware times; the result is in UTC."""
        zone = ZoneInfo(self.timezone)
        at, day = time.fromisoformat(self.time), moment.astimezone(zone).date()
        while True:
            if self.matches(day):
                run = datetime.combine(day, at, zone).astimezone(UTC)
                if run > moment:
                    return run
            day += timedelta(days=1)

    def text(self) -> str:
        if self.day_of_month:
            when = f"매월 {self.day_of_month}일"
        elif len(self.days) == 7:
            when = "매일"
        else:
            when = f"매주 {'·'.join(DAY_NAMES[DAYS.index(d)] for d in self.days)}요일"
        return f"{when} {self.time} ({self.timezone})"


def date_text(day: date) -> str:
    return f"{day.isoformat()} ({DAY_NAMES[day.weekday()]})"


def local(moment: datetime, zone: str = DEFAULT_ZONE) -> datetime:
    """Database times are UTC without a zone. Show them in the user's zone."""
    return moment.replace(tzinfo=UTC).astimezone(ZoneInfo(zone))


def today(zone: str = DEFAULT_ZONE) -> date:
    return datetime.now(ZoneInfo(zone)).date()
