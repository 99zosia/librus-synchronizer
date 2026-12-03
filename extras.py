"""Homework and new messages/announcements synchronized to Google Calendar."""

import hashlib
import logging
import re
from datetime import date, datetime, timedelta

from gcsa.event import Event
from librus_apix.announcements import get_announcements
from librus_apix.client import Client
from librus_apix.homework import get_homework, homework_detail

from google_calendar_wrapper import GoogleCalendarWrapper
from librus_messages_api import LibrusMessagesApi
from librus_synchronizer import TZ

logger = logging.getLogger(__name__)

DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
# how far back announcements are still treated as new
ANNOUNCEMENT_DAYS = 3


def _parse_date(value: str) -> date | None:
    match = DATE_RE.search(value or "")
    if not match:
        return None
    return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _event_id(prefix: str, *parts: str) -> str:
    # Google event ids may only use characters a-v and 0-9
    digest = hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()
    return prefix + digest


def sync_homework(client: Client, calendar: GoogleCalendarWrapper) -> None:
    """Homework as all-day events on the due date."""
    today = datetime.now(TZ).date()
    date_from = today - timedelta(days=14)
    date_to = today + timedelta(days=90)
    homework = get_homework(client, date_from.isoformat(), date_to.isoformat())
    logger.info("Fetched %d homework item(s)", len(homework))

    events = []
    for hw in homework:
        due = _parse_date(hw.completion_date)
        if due is None:
            logger.warning("Skipping homework without due date: %r", hw)
            continue
        subject = _clean(hw.lesson)
        topic = _clean(hw.subject)
        summary = "Zadanie domowe: " + " – ".join(p for p in (subject, topic) if p)
        lines = []
        try:
            details = homework_detail(client, hw.href) if hw.href else {}
            for key, value in details.items():
                key, value = _clean(key).rstrip(":"), value.strip()
                if value:
                    lines.append(f"{key}: {value}")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Unable to fetch homework details: %s", exc)
        if not lines:
            lines = [
                f"Przedmiot: {subject}",
                f"Temat: {topic}",
                f"Nauczyciel: {_clean(hw.teacher)}",
                f"Zadane: {_clean(hw.task_date)}",
            ]
        events.append(
            Event(
                summary=summary,
                description="\n".join(lines),
                start=due,
                default_reminders=True,
            )
        )
    time_min = datetime.combine(date_from, datetime.min.time(), tzinfo=TZ)
    calendar.sync(events, time_min, allow_empty=True)


def _notification_slot() -> tuple[datetime, datetime]:
    """A short event starting a few minutes from now (so it can still ring)."""
    now = datetime.now(TZ).replace(second=0, microsecond=0)
    start = now + timedelta(minutes=10 - now.minute % 5)
    return start, start + timedelta(minutes=15)


def notify_messages(client: Client, calendar: GoogleCalendarWrapper) -> None:
    """One short event per new unread message / recent announcement.

    Messages are only listed, never opened, so they stay unread in Librus.
    Every message/announcement gets a fixed event id, so it is added once.
    """
    start, end = _notification_slot()

    with LibrusMessagesApi(client) as api:
        unread = api.list_inbox(unread_only=True)
    logger.info("Unread messages: %d", len(unread))
    for item in unread:
        message_id = str(item.get("messageId") or "")
        if not message_id:
            continue
        topic = _clean(str(item.get("topic") or "(bez tematu)"))
        sender = _clean(str(item.get("senderName") or ""))
        sent = _clean(str(item.get("sendDate") or "")).replace("T", " ")
        event = Event(
            summary=f"Wiadomość: {topic}" + (f" ({sender})" if sender else ""),
            description=(
                f"Nowa wiadomość w Librusie\nOd: {sender}\nWysłana: {sent}\n\n"
                "Treść przeczytasz w Librusie (wiadomość nadal jest nieprzeczytana)."
            ),
            start=start,
            end=end,
            event_id=_event_id("msg", message_id),
            default_reminders=True,
        )
        calendar.add_if_absent(event)

    today = datetime.now(TZ).date()
    for announcement in get_announcements(client):
        published = _parse_date(announcement.date)
        if published is None or (today - published).days > ANNOUNCEMENT_DAYS:
            continue
        title = _clean(announcement.title) or "(bez tytułu)"
        event = Event(
            summary=f"Ogłoszenie: {title}",
            description=(
                f"Autor: {_clean(announcement.author)}\n"
                f"Data: {announcement.date}\n\n{announcement.description.strip()}"
            ),
            start=start,
            end=end,
            event_id=_event_id("ann", title, announcement.date),
            default_reminders=True,
        )
        calendar.add_if_absent(event)
