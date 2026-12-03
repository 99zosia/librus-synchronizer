import logging
import os
import sys
from datetime import date

import requests
from dateutil.relativedelta import relativedelta
from librus_apix.client import Client, Token, new_client
from librus_apix.exceptions import MaintananceError
from retry import retry
from urllib3.exceptions import ConnectionError, MaxRetryError, ProtocolError

from google_calendar_wrapper import GoogleCalendarWrapper
from librus_synchronizer import LibrusSynchronizer
from logging_config import setup_logging

logger = logging.getLogger(__name__)

# Librus sometimes answers with an empty page or is briefly down: retry for
# a few minutes before giving up. Wrong credentials are not retried.
TEMPORARY_ERRORS = (
    MaxRetryError,
    ConnectionError,
    ProtocolError,
    requests.exceptions.RequestException,
    ValueError,  # includes JSONDecodeError (empty / HTML response)
    MaintananceError,
)


@retry(exceptions=TEMPORARY_ERRORS, tries=5, delay=60, logger=logger)
def __aquire_librus_token(client: Client) -> Token:
    """Aquire Librus token using environment variables LIBRUS_USERNAME and LIBRUS_PASSWORD."""
    return client.get_token(
        str(os.getenv("LIBRUS_USERNAME")), str(os.getenv("LIBRUS_PASSWORD"))
    )


def _optional_calendar(env_name: str) -> GoogleCalendarWrapper | None:
    calendar_id = os.getenv(env_name)
    return GoogleCalendarWrapper(calendar_id=calendar_id) if calendar_id else None


def main():
    # configure logging early; allow DEBUG by environment flag
    debug = os.getenv("DEBUG", "false").lower() in ("1", "true", "yes")
    log_file = os.getenv("LOG_FILE")
    setup_logging(debug=debug, log_file=log_file)

    logger.info("Starting Librus synchronizer (debug=%s)", debug)

    client: Client = new_client()
    _token: Token = __aquire_librus_token(client)
    client.token = _token
    calendar = GoogleCalendarWrapper(
        calendar_id=str(os.getenv("CALENDAR_ID")),
    )
    librus_synchronizer = LibrusSynchronizer(
        librus_client=client,
        calendar=calendar,
        tests_calendar=_optional_calendar("TESTS_CALENDAR_ID"),
    )
    today = date.today()
    next_month = today + relativedelta(months=1)

    failed = False
    try:
        librus_synchronizer.sync_schedule(
            [
                (str(today.month), str(today.year)),
                (str(next_month.month), str(next_month.year)),
            ]
        )
        logger.info("Finished synchronizing calendars for current and next month")
    except Exception:
        logger.exception("Unhandled error during calendar synchronization")
        failed = True

    # optional features; imported lazily so the schedule sync never depends
    # on them
    homework_calendar = _optional_calendar("HOMEWORK_CALENDAR_ID")
    if homework_calendar is not None:
        try:
            from extras import sync_homework

            sync_homework(client, homework_calendar)
        except Exception:
            logger.exception("Homework synchronization failed")
            failed = True

    messages_calendar = _optional_calendar("MESSAGES_CALENDAR_ID")
    if messages_calendar is not None:
        try:
            from extras import notify_messages

            notify_messages(client, messages_calendar)
        except Exception:
            logger.exception("Messages/announcements notification failed")
            failed = True

    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
