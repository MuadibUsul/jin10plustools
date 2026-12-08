from __future__ import annotations

import logging
from typing import Literal
from datetime import datetime, time
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, Header, HTTPException

from app.config import get_settings

router = APIRouter(prefix='/api/internal/worker-schedule', tags=['internal'])
log = logging.getLogger('plus.worker-schedule')
BEIJING = ZoneInfo('Asia/Shanghai')


def in_work_window(now: datetime | None = None) -> bool:
    now = now or datetime.now(BEIJING)
    local_time = now.astimezone(BEIJING).time().replace(tzinfo=None)
    return now.astimezone(BEIJING).weekday() < 5 and (
        time(8, 0) <= local_time < time(10, 0)
        or time(22, 0) <= local_time < time(23, 30)
    )


def set_worker_instances(count: int) -> None:
    settings = get_settings()
    if not settings.vercel_api_token or not settings.vercel_project_id or not settings.vercel_team_id:
        raise RuntimeError('Worker scheduler is missing its Vercel API configuration')

    try:
        response = httpx.put(
            f'https://api.vercel.com/v1/projects/{settings.vercel_project_id}/daemons/worker/instances',
            params={'target': 'production', 'teamId': settings.vercel_team_id},
            headers={'Authorization': f'Bearer {settings.vercel_api_token}'},
            json={'sin1': count},
            timeout=20,
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        log.exception('Could not scale Vercel worker daemon to %s instance(s)', count)
        raise RuntimeError('Could not update worker capacity') from exc


def wake_worker_if_allowed() -> bool:
    """Wake the on-demand Daemon only inside the configured Beijing windows."""
    if not in_work_window():
        log.info('Ignoring worker wake request outside its Beijing work windows')
        return False
    set_worker_instances(1)
    return True


@router.get('/{action}')
def scale_worker(action: Literal['start', 'stop'], authorization: str | None = Header(default=None)):
    settings = get_settings()
    if not settings.cron_secret or authorization != f'Bearer {settings.cron_secret}':
        raise HTTPException(status_code=404, detail='Not found')
    count = 1 if action == 'start' and in_work_window() else 0
    try:
        set_worker_instances(count)
    except RuntimeError:
        if not settings.vercel_api_token or not settings.vercel_project_id or not settings.vercel_team_id:
            log.error('Worker scheduler is missing its Vercel API configuration')
            raise HTTPException(status_code=503, detail='Worker scheduler is not configured') from None
        raise HTTPException(status_code=502, detail='Could not update worker capacity') from None
    return {'worker_instances': count}
