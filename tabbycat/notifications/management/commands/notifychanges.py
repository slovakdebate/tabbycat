import logging
import signal
import threading
import time

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections

from notifications.changes import BATCH_SIZE, tick

logger = logging.getLogger(__name__)

POLL_SECONDS = 10


class Command(BaseCommand):
    help = "Keeps notifying adjudicators whose assignment changes after the draw was released."

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true', help="Check once and exit")

    def handle(self, *args, **options):
        stop = threading.Event()
        previous = {sig: signal.signal(sig, lambda *_: stop.set()) for sig in (signal.SIGTERM, signal.SIGINT)}
        pending = {}
        try:
            while not stop.is_set():
                sent = 0
                # Without push keys it idles, so that the service isn't restarted over and over.
                if settings.ENABLE_PUSH_NOTIFICATIONS:
                    close_old_connections()
                    try:
                        sent = tick(pending, time.monotonic())
                    except Exception:
                        logger.exception("Checking for changed assignments failed")
                if options['once']:
                    break
                if sent < BATCH_SIZE:
                    stop.wait(POLL_SECONDS)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
