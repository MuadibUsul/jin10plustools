"""Team-scoped production health, independent from API process liveness."""
import json
from datetime import datetime,timedelta,date,time as clock_time
from sqlalchemy import func, select, tuple_
from sqlalchemy.orm import aliased
from app.config import get_settings
from app.db.models import BriefIssue,BriefVersion,BriefJob,BriefConfig,BriefDataCheck,utcnow
from app.briefs.policy import AUTO_CATEGORIES,CATEGORIES,CHINA,expected_date
from app.briefs.trading_calendar import calendars,CalendarUnavailable


def calendar_status(today=None):
    today=today or datetime.now(CHINA).date();items=[]
    for market,spec in calendars().items():
        if not isinstance(spec,dict) or 'end' not in spec:continue
        remaining=(date.fromisoformat(spec['end'])-today).days
        items.append({'market':market,'verified_through':spec['end'],'days_remaining':remaining,
            'status':'expired' if remaining<0 else 'needs_update' if remaining<=90 else 'ok'})
    return items


def production_status(db,team_id,now=None):
    now=now or utcnow();local=now.astimezone(CHINA);alerts=[]
    path=get_settings().storage_dir/'.brief-worker-heartbeat.json'
    try:
        worker=json.loads(path.read_text(encoding='utf-8'))
        stamp=datetime.fromisoformat(worker['at']);worker['ready']=timedelta(0)<=now-stamp<timedelta(seconds=150)
    except (OSError,ValueError,KeyError,TypeError):worker={'ready':False,'state':'unknown'}
    local_time=local.time().replace(tzinfo=None)
    worker_window=local.weekday()<5 and (
        clock_time(8)<=local_time<clock_time(10)
        or clock_time(22)<=local_time<clock_time(23,30)
    )
    has_pending_worker_jobs=db.scalar(select(BriefJob.id).where(
        BriefJob.team_id==team_id,
        BriefJob.status.in_(['queued','waiting','running']),
    ).limit(1)) is not None
    if not worker['ready'] and worker_window and has_pending_worker_jobs:
        alerts.append({'code':'worker_heartbeat','message':'后台任务正在等待处理；请检查队列与 Worker'})
    if worker.get('draining'):alerts.append({'code':'worker_draining','message':'快讯队列处于部署维护状态；若发布已结束，请检查部署记录'})
    if (get_settings().storage_dir/'.brief-deployment-failure.json').exists():
        alerts.append({'code':'deployment_failed','message':'最近一次PLUS发布未完成，请检查部署失败记录和处理进程'})
    items=[]
    config=db.get(BriefConfig,team_id)
    collecting=bool(config and config.data_enabled)
    def aware(value):return value.replace(tzinfo=now.tzinfo) if value.tzinfo is None else value
    ranked_issues = (
        select(
            BriefIssue,
            func.row_number().over(
                partition_by=BriefIssue.category,
                order_by=BriefIssue.issue_date.desc(),
            ).label('rn'),
        )
        .where(
            BriefIssue.team_id==team_id,
            BriefIssue.category.in_(AUTO_CATEGORIES),
            BriefIssue.version>0,
        )
        .subquery()
    )
    issue_alias = aliased(BriefIssue, ranked_issues)
    latest_issues: dict[str, BriefIssue] = {
        row.category: row
        for row in db.scalars(select(issue_alias).where(ranked_issues.c.rn == 1))
    }
    version_pairs = [(issue.id, issue.version) for issue in latest_issues.values()]
    versions_by_issue = (
        {v.issue_id: v for v in db.scalars(select(BriefVersion).where(
            tuple_(BriefVersion.issue_id, BriefVersion.number).in_(version_pairs)))}
        if version_pairs else {}
    )
    pending_by_cat: dict[str, BriefJob] = {}
    for job in db.scalars(select(BriefJob).where(
            BriefJob.team_id==team_id,
            BriefJob.category.in_(AUTO_CATEGORIES),
            BriefJob.status.in_(['queued','waiting','running'])).order_by(BriefJob.created_at)):
        pending_by_cat.setdefault(job.category, job)
    for category in AUTO_CATEGORIES:
        issue=latest_issues.get(category)
        version=versions_by_issue.get(issue.id) if issue else None
        actual=(version.payload or {}).get('data_date') if version else None
        try:target=expected_date(category,local.date()).isoformat()
        except CalendarUnavailable as exc:
            alerts.append({'code':'calendar','category':category,'message':str(exc)});continue
        fresh=actual==target or (category=='liquidity' and actual==local.date().isoformat())
        item={'category':category,'data_date':actual,'target_date':target,'status':'current' if fresh else 'awaiting_source'}
        item['schedule_enabled']=False
        if category=='oil_etf':
            query=select(BriefDataCheck).where(BriefDataCheck.team_id==team_id,BriefDataCheck.category==category)
            attempt=db.scalar(query.order_by(BriefDataCheck.created_at.desc()).limit(1))
            checked=db.scalar(query.where(BriefDataCheck.report['current_data_valid'].as_boolean().is_(True)).order_by(
                BriefDataCheck.created_at.desc()).limit(1))
            recent=bool(checked and timedelta(0)<=now-aware(checked.created_at)<=timedelta(hours=26))
            item['last_verified_at']=checked.created_at.isoformat() if checked else None
            item['last_attempt_ok']=attempt.report.get('current_data_valid',False) if attempt else None
            item['status']='latest_available' if actual and recent else 'verification_stale' if actual else 'awaiting_source'
            if (scheduled or collecting) and item['status']=='verification_stale':
                alerts.append({'code':'source_verification_stale','category':category,'message':'原油发行方最近成功核查超过26小时或尚无可验证记录；请检查抓取任务'})
            elif (scheduled or collecting) and recent and item['last_attempt_ok'] is False and now-aware(checked.created_at)>timedelta(hours=2):
                alerts.append({'code':'source_check_failed','category':category,'message':'原油发行方最新核查失败，已保留最近可用数据；请检查取数任务'})
        pending=pending_by_cat.get(category)
        if pending:
            pending_time=pending.updated_at if pending.status=='running' else pending.next_attempt_at
            if pending_time.tzinfo is None:pending_time=pending_time.replace(tzinfo=now.tzinfo)
            if now-pending_time>timedelta(minutes=10):alerts.append({'code':'stalled_queue','category':category,'message':CATEGORIES[category]+'任务长时间未推进'})
        items.append(item)
    calendar=calendar_status(local.date())
    for item in calendar:
        if item['status']!='ok':alerts.append({'code':'calendar_expiry','market':item['market'],
            'message':item['market']+'日历核验有效至'+item['verified_through']+'，需要更新官方日历'})
    return {'status':'attention' if alerts else 'ok','checked_at':now.isoformat(),'worker':worker,
        'items':items,'calendars':calendar,'alerts':alerts}
