"""Vercel Daemon entry point for the long-running PLUS workers."""

from __future__ import annotations

import logging
import signal
import threading
from datetime import datetime, time
from zoneinfo import ZoneInfo

from app.ai.jev_client import JevClient
from app.ai.worker import AnalysisWorker, has_eligible_pending
from app.briefs.worker import main as run_brief_worker
from app.config import get_settings
from app.db.session import get_session_factory
from app.api.worker_schedule import set_worker_instances
from app.vercel_startup import main as upgrade_schema

log = logging.getLogger('plus.vercel-worker')
BEIJING = ZoneInfo('Asia/Shanghai')


def _in_work_window(now: datetime | None = None) -> bool:
    now = now or datetime.now(BEIJING)
    local_time = now.time().replace(tzinfo=None)
    return now.weekday() < 5 and (
        time(8, 0) <= local_time < time(10, 0)
        or time(22, 0) <= local_time < time(23, 30)
    )


def _scale_down_at_window_end(stop: threading.Event, window_stop: threading.Event) -> None:
    while not stop.wait(1):
        if _in_work_window():
            continue
        # Stop claiming new work immediately. Scaling to zero then terminates the
        # daemon without waiting for a Hobby Cron invocation that may be delayed.
        window_stop.set()
        try:
            set_worker_instances(0)
            log.info('Worker scaled to zero outside its Beijing work windows')
            stop.set()
            return
        except RuntimeError:
            log.exception('Could not stop worker at the end of its work window; retrying shortly')
            stop.wait(5)


def _scale_to_zero(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            set_worker_instances(0)
            log.info('Worker scaled to zero after its queue became idle')
            stop.set()
            return
        except RuntimeError:
            log.exception('Could not scale idle worker to zero; retrying shortly')
            stop.wait(5)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    settings = get_settings()
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda _signum, _frame: stop.set())

    try:
        schema_upgraded = False
        log.info('Vercel worker windows: weekdays 08:00-10:00 and 22:00-23:30 Asia/Shanghai')
        while not stop.is_set():
            now = datetime.now(BEIJING)
            if not _in_work_window(now):
                try:
                    set_worker_instances(0)
                    log.info('Worker started outside its schedule and was scaled to zero')
                    return
                except RuntimeError:
                    log.exception('Could not scale worker to zero outside its schedule; retrying shortly')
                    stop.wait(30)
                continue

            window_stop = threading.Event()
            watcher = threading.Thread(
                target=_scale_down_at_window_end,
                args=(stop, window_stop),
                name='work-window-watch',
                daemon=True,
            )
            watcher.start()
            ai_worker = None
            try:
                if not schema_upgraded:
                    upgrade_schema()
                    schema_upgraded = True
                factory = get_session_factory()
                ai_client = JevClient.from_settings() if settings.ai_worker_enabled and settings.jev_api_key else None
                ai_worker = AnalysisWorker(
                    factory,
                    ai_client,
                    settings.ai_worker_interval_seconds,
                )
                ai_worker.start()
                run_brief_worker(window_stop, idle_check=lambda: has_eligible_pending(factory, ai_client))
                if not window_stop.is_set():
                    # The brief queue is empty. Do not keep a provisioned
                    # Daemon idling for the remainder of the 3.5-hour windows.
                    _scale_to_zero(stop)
                    return
            finally:
                window_stop.set()
                if ai_worker:
                    ai_worker.stop()
                watcher.join(timeout=2)
        log.info('Vercel worker daemon stopped')
    finally:
        stop.set()


if __name__ == '__main__':
    main()
