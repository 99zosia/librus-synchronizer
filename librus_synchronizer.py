import logging
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from gcsa.event import Event
from librus_apix.client import Client
from librus_apix.schedule import get_schedule, schedule_detail
from librus_apix.timetable import get_timetable

from google_calendar_wrapper import GoogleCalendarWrapper

logger = logging.getLogger(__name__)

TZ = ZoneInfo("Europe/Warsaw")

# Google Calendar event colours: 1 Lawenda, 3 Winogrono, 9 Jagoda
TESTS_COLOR = "3"
COLOR_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("9", ("nieobecno", "odwołane")),
    ("1", ("zastępstwo",)),
    (
        "3",
        (
            "sprawdzian",
            "kartkówk",
            "praca klasowa",
            "prace klasowe",
            "test",
            "dyktando",
            "odpowied",
            "prezentacj",
            "projekt",
        ),
    ),
]


def color_for(summary: str) -> str | None:
    text = summary.lower()
    for color_id, keywords in COLOR_RULES:
        if any(k in text for k in keywords):
            return color_id
    return None


class LibrusSynchronizer:
    def __init__(
        self,
        librus_client: Client,
        calendar: GoogleCalendarWrapper,
        tests_calendar: GoogleCalendarWrapper | None = None,
    ):
        self.calendar = calendar
        self.tests_calendar = tests_calendar
        self.librus_client = librus_client
        self._lesson_hours: dict[int, tuple[str, str]] | None = None

    @staticmethod
    def _parse_hhmm(value) -> tuple[int, int] | None:
        match = re.search(r"(\d{1,2}):(\d{2})", str(value or ""))
        if not match:
            return None
        return int(match.group(1)), int(match.group(2))

    def _get_lesson_hours(self) -> dict[int, tuple[str, str]]:
        """Map lesson number -> (start, end), read from the Librus timetable.

        Looks at the current week and a few following ones (in case the
        current week is a holiday). Returns an empty dict on failure, in
        which case all events stay all-day.
        """
        if self._lesson_hours is not None:
            return self._lesson_hours
        hours: dict[int, tuple[str, str]] = {}
        today = datetime.combine(datetime.now(TZ).date(), datetime.min.time())
        monday = today - timedelta(days=today.weekday())
        for week in range(4):
            try:
                timetable = get_timetable(
                    self.librus_client, monday + timedelta(weeks=week)
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Unable to fetch timetable: %s", exc)
                continue
            for day in timetable:
                for period in day:
                    start = self._parse_hhmm(period.date_from)
                    end = self._parse_hhmm(period.date_to)
                    if start and end and period.number not in hours:
                        hours[period.number] = (period.date_from, period.date_to)
            if hours:
                break
        logger.info("Lesson hours from timetable: %s", hours)
        self._lesson_hours = hours
        return hours

    def _event_times(self, librus_event, day: date):
        """Return (start, end) datetimes for an event tied to a lesson,
        or None if the event should stay an all-day event."""
        start = end = None
        number = getattr(librus_event, "number", None)
        if isinstance(number, int):
            lesson = self._get_lesson_hours().get(number)
            if lesson:
                start = self._parse_hhmm(lesson[0])
                end = self._parse_hhmm(lesson[1])
        if start is None:
            start = self._parse_hhmm(getattr(librus_event, "hour", None))
            if start is not None:
                end_dt = datetime.combine(day, datetime.min.time()) + timedelta(
                    hours=start[0], minutes=start[1] + 45
                )
                end = (end_dt.hour, end_dt.minute)
        if start is None or end is None:
            return None
        return (
            datetime(day.year, day.month, day.day, *start, tzinfo=TZ),
            datetime(day.year, day.month, day.day, *end, tzinfo=TZ),
        )

    def get_events_for_month(self, month: str, year: str) -> list[Event]:
        """Build and return a list of `gcsa.event.Event` objects for the
        given month/year using the configured `librus_client`.

        This method only prepares the events and does not modify the
        calendar. It can be used to inspect or test event generation before
        performing cleanup/add operations.
        """
        logger.debug("Fetching schedule for month=%s year=%s", month, year)
        schedule = get_schedule(self.librus_client, month, year)
        events = []
        for day in schedule:
            for librus_event in schedule[day]:
                logger.debug(
                    "Processing raw event: %s (day=%s)",
                    getattr(librus_event, "title", repr(librus_event)),
                    day,
                )
                description = self._get_description(librus_event)
                try:
                    day_int = int(day)
                    month_int = int(month)
                    year_int = int(year)
                except (TypeError, ValueError):
                    # if any of the date parts are invalid, skip this event
                    logger.warning(
                        "Skipping event with invalid date (%s): %s",
                        day,
                        repr(librus_event),
                    )
                    continue

                event_day = date(year_int, month_int, day_int)
                times = self._event_times(librus_event, event_day)
                summary = f"{librus_event.title}: {librus_event.subject}"
                if times:
                    gcsa_event = Event(
                        summary=summary,
                        description=description,
                        start=times[0],
                        end=times[1],
                        color_id=color_for(summary),
                    )
                else:
                    gcsa_event = Event(
                        summary=summary,
                        description=description,
                        start=event_day,
                        color_id=color_for(summary),
                    )
                events.append(gcsa_event)
                logger.info("Prepared event: %s", gcsa_event)

        return events

    def _get_description(self, librus_event) -> str | None:
        """Attempt to fetch detailed description via `schedule_detail`.

        Falls back to the description available in `librus_event.data` if any
        error occurs or the detailed description is missing.
        """
        try:
            # href is expected to contain something like "prefix/href"
            prefix, href = librus_event.href.split("/")
            details = schedule_detail(self.librus_client, prefix, href)
            # prefer the detailed description if present
            desc = details.get("Opis", librus_event.data.get("Opis", ""))
            logger.debug(
                "Fetched detailed description for href=%s: %s",
                librus_event.href,
                bool(desc),
            )
            return desc
        except (KeyError, ValueError) as exc:
            # Any problem retrieving details -> fallback
            logger.debug(
                "Unable to fetch detailed description for event=%s: %s",
                getattr(librus_event, "href", repr(librus_event)),
                exc,
            )
            return librus_event.data.get("Opis", "")

    def fill_calendar(self, month: str, year: str) -> None:
        """Generate events for the month, clean up calendar and add them.

        This method now prepares the event collection first (so callers can
        inspect it), then performs the calendar cleanup and adds events.
        """
        logger.info("Preparing events for calendar for %s-%s", month, year)
        events = self.get_events_for_month(month, year)

        # cleanup for the month start
        start_date = datetime(int(year), int(month), 1)
        logger.info("Cleaning up calendar starting from %s", start_date.isoformat())
        self.calendar.cleanup_calendar(start_date)
        if self.tests_calendar is not None:
            self.tests_calendar.cleanup_calendar(start_date)

        for event in events:
            # tests, quizzes, presentations go to the separate tests calendar
            target = self.calendar
            if self.tests_calendar is not None and event.color_id == TESTS_COLOR:
                target = self.tests_calendar
            try:
                target.add_event(event)
                logger.info("Event added to calendar: %s", event)
            except Exception:
                logger.exception("Failed to add event to calendar: %s", event)
