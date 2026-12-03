import json
import logging
import os
from collections import Counter
from collections.abc import Iterable
from datetime import date, datetime, timezone

from googleapiclient.errors import HttpError

from gcsa.event import Event
from gcsa.google_calendar import GoogleCalendar
from google.oauth2.service_account import Credentials

logger = logging.getLogger(__name__)


class GoogleCalendarWrapper:
    def __init__(self, calendar_id: str):
        self._google_calendar = GoogleCalendar(
            credentials=self._get_service_account_credentials(),  # type: ignore
        )
        self._secondary_calendar = calendar_id

    def _get_service_account_credentials(self) -> Credentials:
        try:
            service_account_info = json.loads(str(os.getenv("G_SERVICE_ACCOUNT_JSON")))
        except Exception:
            logger.exception(
                "Invalid or missing G_SERVICE_ACCOUNT_JSON environment variable"
            )
            raise

        scopes = ["https://www.googleapis.com/auth/calendar"]
        creds = Credentials.from_service_account_info(
            service_account_info, scopes=scopes
        )
        logger.debug("Service account credentials loaded for calendar wrapper")
        return creds

    def get_events(self, time_min: datetime) -> Iterable[Event]:
        return self._google_calendar.get_events(
            time_min=time_min, calendar_id=self._secondary_calendar
        )

    def add_event(self, event: Event) -> None:
        try:
            self._google_calendar.add_event(event, calendar_id=self._secondary_calendar)
            logger.debug(
                "Added event to calendar %s: %s", self._secondary_calendar, event
            )
        except Exception:
            logger.exception(
                "Failed to add event to calendar %s: %s",
                self._secondary_calendar,
                event,
            )
            raise

    def cleanup_calendar(self, start_date: datetime) -> None:
        """Cleanup calendar by removing all events after a certain date"""
        events = self.get_events(time_min=start_date)
        for event in events:
            try:
                self._google_calendar.delete_event(
                    event, calendar_id=self._secondary_calendar
                )
                logger.debug(
                    "Deleted event from calendar %s: %s",
                    self._secondary_calendar,
                    event,
                )
            except Exception:
                logger.exception(
                    "Failed to delete event %s from calendar %s",
                    event,
                    self._secondary_calendar,
                )
                # continue deleting other events even if one fails
                continue

    @staticmethod
    def _event_key(event: Event) -> tuple:
        """Key describing what an event looks like, used to detect changes."""

        def norm(value) -> str:
            if isinstance(value, datetime):
                return value.astimezone(timezone.utc).isoformat()
            if isinstance(value, date):
                return value.isoformat()
            return str(value)

        return (
            (event.summary or "").strip(),
            norm(event.start),
            norm(event.end),
            (event.description or "").strip(),
            str(event.color_id or ""),
        )

    def sync(
        self, desired: list[Event], time_min: datetime, allow_empty: bool = False
    ) -> None:
        """Make the calendar (from `time_min` on) contain exactly `desired`.

        Unchanged events are left alone; only events that disappeared or
        changed are deleted, and only new or changed ones are added. Nothing
        is ever deleted before the new data is ready, so a failed run cannot
        leave the calendar empty.
        """
        existing = list(self.get_events(time_min=time_min))
        if not desired and existing and not allow_empty:
            logger.warning(
                "No events received for calendar %s but %d exist; "
                "skipping sync to avoid wiping the calendar",
                self._secondary_calendar,
                len(existing),
            )
            return
        wanted = Counter(self._event_key(e) for e in desired)
        to_delete = []
        for event in existing:
            key = self._event_key(event)
            if wanted[key] > 0:
                wanted[key] -= 1
            else:
                to_delete.append(event)
        to_add = []
        for event in desired:
            key = self._event_key(event)
            if wanted[key] > 0:
                wanted[key] -= 1
                to_add.append(event)
        for event in to_delete:
            try:
                self._google_calendar.delete_event(
                    event, calendar_id=self._secondary_calendar
                )
            except Exception:
                logger.exception("Failed to delete event %s", event)
        for event in to_add:
            try:
                self.add_event(event)
            except Exception:
                logger.exception("Failed to add event %s", event)
        logger.info(
            "Calendar %s synced: %d unchanged, %d deleted, %d added",
            self._secondary_calendar,
            len(existing) - len(to_delete),
            len(to_delete),
            len(to_add),
        )

    def add_if_absent(self, event: Event) -> bool:
        """Insert an event with a fixed `event_id`; skip it if it exists."""
        try:
            self._google_calendar.add_event(event, calendar_id=self._secondary_calendar)
        except HttpError as exc:
            if exc.resp.status == 409:
                return False
            raise
        logger.info("Added event %s", event)
        return True
