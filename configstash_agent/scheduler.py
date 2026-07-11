import logging
import threading
import time
from datetime import datetime
from typing import Callable

from croniter import croniter

logger = logging.getLogger(__name__)

_HEARTBEAT_INTERVAL = 300  # 5 minutes


def run_on_schedule(
    cron_expr: str,
    job_fn: Callable[[], None],
    heartbeat_fn: Callable[[], None] | None = None,
    stop_event: threading.Event | None = None,
) -> None:
    """Block until stop_event is set: run job_fn on cron schedule, heartbeat every 5 min."""
    if stop_event is None:
        stop_event = threading.Event()

    if heartbeat_fn:
        _start_heartbeat_thread(heartbeat_fn, stop_event)

    logger.info("Scheduler started, cron: %s", cron_expr)

    while not stop_event.is_set():
        now = datetime.now()
        cron = croniter(cron_expr, now)
        next_dt = cron.get_next(datetime)
        wait = (next_dt - datetime.now()).total_seconds()

        logger.info("Next backup run at %s (in %.0fs)", next_dt.isoformat(timespec="seconds"), wait)
        if wait > 0:
            # Interruptible sleep — wakes immediately when stop_event fires
            stop_event.wait(timeout=wait)

        if stop_event.is_set():
            break

        try:
            job_fn()
        except Exception:
            logger.exception("Job raised an unhandled exception")

    logger.info("Scheduler stopped")


def _start_heartbeat_thread(heartbeat_fn: Callable[[], None], stop_event: threading.Event) -> None:
    def _loop() -> None:
        while not stop_event.is_set():
            try:
                heartbeat_fn()
            except Exception as e:
                logger.warning("Heartbeat error: %s", e)
            stop_event.wait(timeout=_HEARTBEAT_INTERVAL)

    t = threading.Thread(target=_loop, daemon=True, name="heartbeat")
    t.start()
    logger.debug("Heartbeat thread started (every %ds)", _HEARTBEAT_INTERVAL)
