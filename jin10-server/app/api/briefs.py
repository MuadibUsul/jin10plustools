from __future__ import annotations
import shutil
import json
import uuid
import logging
from datetime import date, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, Response
from urllib.parse import quote
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, tuple_
from sqlalchemy.orm import aliased

from app.db.models import BriefAudit, BriefConfig, BriefIssue, BriefJob, BriefVersion, BriefDataCheck, Role, Team, utcnow
from app.services.team_settings import update_notes
from app.deps import CurrentUser, DbSession, Editor
from app.briefs.policy import CATEGORIES, CHINA
from app.briefs.service import owned, find_issue, enqueue, issue_out, issues_out_batch, job_out, append_version, artifact_path, delivered_image, prepare_chart_notes_revision, edition_payload, root_for
from app.briefs.delivery import complete_body
from app.services.image_delivery import download_name

router=APIRouter(prefix='/api/briefs',tags=['fixed briefs'])
log=logging.getLogger('plus.briefs-api')


class JobRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    category: Literal[*CATEGORIES]
    issue_date: date
    action: Literal['produce','refresh','render','ai']='produce'
    expected_version: int | None = Field(default=None, ge=1)


class ManualComputeRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    category: Literal['token_cost', 'gpu_rental']
    issue_date: date
    data_date: date
    token_price: str | None = None
    a100: str | None = None
    h100: str | None = None
    b200: str | None = None
    token_change_pct: str | None = None
    a100_change_pct: str | None = None
    h100_change_pct: str | None = None
    b200_change_pct: str | None = None
    source_note: str = Field(default='', max_length=200)


class EditRequest(BaseModel):
    base_version: int=Field(ge=1)
    title: str=Field(min_length=1,max_length=300)
    dynamic_body: str=Field(min_length=1,max_length=20000)
    fixed_notes: str|None=Field(default=None,max_length=2000)
    notes_as_default: bool=False


class ConfirmRequest(BaseModel):
    version: int=Field(ge=1)


class ConfigRequest(BaseModel):
    enabled: bool
    data_enabled:bool|None=None


def get_issue(db,user,id,lock=False):
    item=owned(db,user.team_id,id,lock)
    if item is None:raise HTTPException(404,'稿件不存在')
    return item


def visible(db,user,item):
    result=issue_out(db,item)
    if user.role==Role.VIEWER:
        result['versions']=[v for v in result['versions'] if v['number']==item.confirmed_version]
    return result


@router.get('/categories')
def categories(db:DbSession,user:CurrentUser):
    config=db.get(BriefConfig,user.team_id)
    return {'categories':[{'id':key,'label':label,'image_required':key!='oil_etf'} for key,label in CATEGORIES.items()],
            'schedule_enabled':False,'window':'固定快讯手动触发；后台数据补查按策略运行',
            'data_collection_enabled':bool(config and config.data_enabled),
            'date_policy':'固定快讯由编辑手动触发；A股、银行间及美股按各自市场日历取前一交易日，AI指标按自然日。',
            'can_edit':user.role in (Role.ADMIN,Role.EDITOR),'can_configure':user.role==Role.ADMIN}


@router.get('/data-status')
def data_status(db:DbSession,user:CurrentUser,date:date|None=None):
    from app.briefs.policy import expected_date
    day=date or datetime.now(CHINA).date();items=[];targets={}
    for category,label in CATEGORIES.items():
        try:targets[category]=expected_date(category,day)
        except ValueError as exc:
            items.append({'category':category,'label':label,'status':'blocked','error':str(exc)})
    non_oil_pairs=[(cat,t) for cat,t in targets.items() if cat!='oil_etf']
    checks_by_cat={}
    if non_oil_pairs:
        ranked=(
            select(
                BriefDataCheck,
                func.row_number().over(
                    partition_by=(BriefDataCheck.category,BriefDataCheck.data_date),
                    order_by=BriefDataCheck.created_at.desc(),
                ).label('rn'),
            )
            .where(
                BriefDataCheck.team_id==user.team_id,
                tuple_(BriefDataCheck.category,BriefDataCheck.data_date).in_(non_oil_pairs),
            )
            .subquery()
        )
        check_alias=aliased(BriefDataCheck,ranked)
        for row in db.scalars(select(check_alias).where(ranked.c.rn==1)):
            checks_by_cat[row.category]=row
    if 'oil_etf' in targets:
        oil_latest=db.scalar(select(BriefDataCheck).join(BriefJob,BriefDataCheck.job_id==BriefJob.id).where(
            BriefDataCheck.team_id==user.team_id,BriefDataCheck.category=='oil_etf',
            BriefJob.team_id==user.team_id,BriefJob.issue_date==day).order_by(
            BriefDataCheck.created_at.desc()).limit(1))
        if oil_latest is not None:
            checks_by_cat['oil_etf']=oil_latest
            if oil_latest.report.get('current_data_valid'):targets['oil_etf']=oil_latest.data_date
    blocked_by_cat={item['category']:item for item in items}
    ordered_items=[]
    for category,label in CATEGORIES.items():
        if category in blocked_by_cat:
            ordered_items.append(blocked_by_cat[category]);continue
        target=targets[category]
        latest=checks_by_cat.get(category)
        ordered_items.append({'category':category,'label':label,'target_date':target.isoformat(),
            'status':latest.status if latest else 'not_collected',
            'checked_at':latest.created_at.isoformat() if latest else None,
            'report':latest.report if latest else {'target_date':target.isoformat(),'metrics':{},'limitations':[]},
            'manual_only':category in ('token_cost','gpu_rental')})
    return {'items':ordered_items}


@router.get('/health')
def production_health(db:DbSession,user:CurrentUser):
    from app.services.production_health import production_status
    return production_status(db,user.team_id)


@router.get('/data-series')
def data_series(db:DbSession,user:CurrentUser,category:Literal[*CATEGORIES],
                series:Annotated[str,Query(min_length=1,max_length=80)],start:date,end:date,
                as_of:datetime|None=None,limit:Annotated[int,Query(ge=1,le=5000)]=5000):
    if start>end:raise HTTPException(422,'开始日期不能晚于结束日期')
    if as_of is not None and as_of.tzinfo is None:raise HTTPException(422,'回溯时间必须包含时区')
    from app.briefs.data_reliability import read_series
    return read_series(db,user.team_id,category,series,start,end,as_of=as_of,limit=limit)


@router.put('/config')
def config(body:ConfigRequest,db:DbSession,user:Editor):
    if user.role!=Role.ADMIN:raise HTTPException(403,'仅管理员可修改后台数据采集设置')
    if body.enabled:
        raise HTTPException(422,'固定快讯已改为手动触发，不能启用定时生产')
    item=db.get(BriefConfig,user.team_id)
    if not item:item=BriefConfig(team_id=user.team_id);db.add(item)
    item.enabled=False;item.updated_at=utcnow()
    if body.data_enabled is not None:item.data_enabled=body.data_enabled
    from app.services.business_history import record
    record(db,db.get(Team,user.team_id),user.id)
    db.commit()
    return {'enabled':False,'data_enabled':item.data_enabled}


@router.get('/issues')
def issues(db:DbSession,user:CurrentUser,day:Annotated[date|None,Query(alias='date')]=None):
    day=day or datetime.now(CHINA).date()
    rows=db.scalars(select(BriefIssue).where(BriefIssue.team_id==user.team_id,BriefIssue.issue_date==day)).all()
    items=issues_out_batch(db, list(rows))
    if user.role==Role.VIEWER:
        issue_map={str(r.id): r for r in rows}
        for item in items:
            confirmed=issue_map[item['id']].confirmed_version
            item['versions']=[v for v in item['versions'] if v['number']==confirmed]
    return {'date':day,'items':items}


@router.get('/issues/{id}')
def detail(id:uuid.UUID,db:DbSession,user:CurrentUser):
    return visible(db,user,get_issue(db,user,id))


@router.post('/jobs',status_code=202)
def jobs(body:JobRequest,db:DbSession,user:Editor):
    now=datetime.now(CHINA)
    if body.issue_date>now.date():raise HTTPException(422,'不能处理未来日期')
    active=db.scalars(select(BriefJob).where(BriefJob.team_id==user.team_id,
        BriefJob.issue_date==body.issue_date,BriefJob.category==body.category,
        BriefJob.status.in_(['queued','running','waiting']))).first()
    if active and active.action == 'reconcile' and active.status in ('queued', 'waiting'):
        active.status = 'skipped'
        active.active_key = None
        active.error = '编辑发起人工任务，已让出队列'
        db.flush()
        active = None
    if active and active.action!=body.action:
        names={'produce':'生成稿件','refresh':'重新取数','render':'重新制图','ai':'补跑AI文案','reconcile':'后台数据补查'}
        raise HTTPException(409,f"该栏目正在执行{names.get(active.action,active.action)}，请等待当前任务结束后再{names.get(body.action,body.action)}")
    render_base_version = None
    if body.action == 'render':
        issue = find_issue(db, user.team_id, body.issue_date, body.category)
        if issue is None or not issue.version:
            raise HTTPException(409, '尚无可重绘稿件，请先生成')
        render_base_version = issue.version
        if body.expected_version is not None and body.expected_version != render_base_version:
            raise HTTPException(409, '稿件已更新，请基于最新版本重新制图')
    elif body.expected_version is not None:
        raise HTTPException(422, '只有重新制图可以指定稿件版本')
    job=enqueue(db,user.team_id,body.issue_date,body.category,action=body.action,
                user_id=user.id,unique=True,render_base_version=render_base_version)
    if job.action != body.action or job.render_base_version != render_base_version:
        raise HTTPException(409, '该栏目已有其他任务，请等待结束后重试')
    db.commit()
    try:
        from app.api.worker_schedule import wake_worker_if_allowed
        wake_worker_if_allowed()
    except RuntimeError:
        log.exception('Brief job was queued but the Vercel Daemon could not be woken')
    return job_out(job)


@router.post('/manual-compute',status_code=202)
def manual_compute(body:ManualComputeRequest,db:DbSession,user:Editor):
    from app.briefs.manual_compute import normalize

    today=datetime.now(CHINA).date()
    if body.issue_date>today:raise HTTPException(422,'不能处理未来生产日期')
    active=db.scalar(select(BriefJob).where(
        BriefJob.team_id==user.team_id, BriefJob.issue_date==body.issue_date,
        BriefJob.category==body.category,
        BriefJob.status.in_(['queued','running','waiting'])))
    if active:raise HTTPException(409,'该栏目正在生成，请等待当前任务结束后再录入')
    try:
        capture=normalize(body.category,body.data_date,body.issue_date,today,
            {'token':body.token_price,'a100':body.a100,'h100':body.h100,'b200':body.b200},
            {'token':body.token_change_pct,'a100':body.a100_change_pct,
             'h100':body.h100_change_pct,'b200':body.b200_change_pct},
            body.source_note,user.id)
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from exc
    job=enqueue(db,user.team_id,body.issue_date,body.category,action='produce',
                user_id=user.id,unique=True,manual_capture=capture)
    if job.manual_capture != capture:
        raise HTTPException(409,'该栏目刚开始执行其他任务，请稍后重新提交人工数据')
    db.commit()
    try:
        from app.api.worker_schedule import wake_worker_if_allowed
        wake_worker_if_allowed()
    except RuntimeError:
        log.exception('Manual data job was queued but the Vercel Daemon could not be woken')
    return job_out(job)


@router.get('/jobs/{id}')
def job(id:uuid.UUID,db:DbSession,user:CurrentUser):
    row=db.scalars(select(BriefJob).where(BriefJob.id==id,BriefJob.team_id==user.team_id)).first()
    if not row:raise HTTPException(404,'任务不存在')
    return job_out(row)


@router.get('/jobs/{id}/process')
def job_process(id:uuid.UUID,db:DbSession,user:CurrentUser):
    if user.role==Role.VIEWER:raise HTTPException(403,'仅编辑和管理员可检查生成详情')
    row=db.scalars(select(BriefJob).where(BriefJob.id==id,BriefJob.team_id==user.team_id)).first()
    if not row:raise HTTPException(404,'任务不存在')
    from app.briefs.process_details import for_job
    from app.briefs.service import root_for
    saved=db.scalars(select(BriefVersion).join(BriefIssue).where(BriefIssue.team_id==user.team_id,
        BriefIssue.issue_date==row.issue_date,BriefIssue.category==row.category).order_by(BriefVersion.number.desc())).all()
    payload=next((v.payload for v in saved if (v.payload.get('source_archive') or {}).get('job_id')==str(row.id)),None)
    return {'job':job_out(row),'details':for_job(row,root_for(row.team_id),payload)}


@router.get('/issues/{id}/versions')
def versions(id:uuid.UUID,db:DbSession,user:CurrentUser):
    return visible(db,user,get_issue(db,user,id))['versions']


@router.get('/issues/{id}/skill-preview')
def skill_preview(id:uuid.UUID,db:DbSession,user:CurrentUser,version:int=Query(ge=1)):
    get_issue(db,user,id)
    raise HTTPException(410,'独立AI预览已停用，文案由生成稿件流程统一处理')


@router.post('/issues/{id}/revisions',status_code=201)
def edit(id:uuid.UUID,body:EditRequest,db:DbSession,user:Editor):
    issue=get_issue(db,user,id,True)
    if body.base_version!=issue.version:raise HTTPException(409,'稿件已有新版本，请刷新后再保存')
    if not body.title.strip() or not body.dynamic_body.strip() or '\n' in body.title:
        raise HTTPException(422,'标题须为单行，标题和正文不能为空')
    previous=db.scalars(select(BriefVersion).where(BriefVersion.issue_id==id,BriefVersion.number==body.base_version)).one()
    payload=edition_payload(previous)
    edited_notes=body.fixed_notes.strip() if body.fixed_notes is not None else payload.get('fixed_notes','')
    if issue.category in ('token_cost','gpu_rental','liquidity') and body.fixed_notes is not None and not edited_notes:
        raise HTTPException(422,'图片注释不能为空')
    dynamic_body=(complete_body(issue.category,body.dynamic_body,edited_notes)
                  if issue.category in ('volume','us_structure','token_cost','gpu_rental','liquidity') else body.dynamic_body.strip())
    if not dynamic_body:
        raise HTTPException(422,'动态正文不能为空')
    staged=None
    if body.fixed_notes is not None:
        if issue.category in ('token_cost','gpu_rental','liquidity') and edited_notes != payload.get('chart_notes'):
            try:
                payload,staged=prepare_chart_notes_revision(issue,previous,edited_notes)
            except (ValueError,OSError) as exc:
                raise HTTPException(409,str(exc)) from None
        else:
            payload['fixed_notes']=edited_notes
    try:
        if body.notes_as_default and body.fixed_notes is not None:
            lock_team = db.get_bind().dialect.name == 'postgresql'
            team = db.get(Team, user.team_id, with_for_update=lock_team)
            update_notes(db, team, {issue.category: body.fixed_notes}, user.id)
            saved_settings = dict(team.settings or {})
            team.settings = {**saved_settings, 'settings_revision': saved_settings.get('settings_revision', 0) + 1}
        append_version(db,issue,payload,user_id=user.id,kind='edited',
                       title=body.title.strip(),body=dynamic_body)
        db.commit()
    except Exception:
        db.rollback()
        if staged is not None:shutil.rmtree(staged,ignore_errors=True)
        raise
    return issue_out(db,issue)


@router.post('/issues/{id}/confirm')
def confirm(id:uuid.UUID,body:ConfirmRequest,db:DbSession,user:Editor):
    issue=get_issue(db,user,id,True)
    if issue.version!=body.version:raise HTTPException(409,'只能确认当前版本，请刷新核对')
    version=db.scalars(select(BriefVersion).where(BriefVersion.issue_id==id,BriefVersion.number==body.version)).first()
    if not version or not version.payload.get('valid'):raise HTTPException(409,'数据或图片未通过基础校验')
    if issue.category=='volume':
        from app.briefs.service import root_for
        from app.briefs.volume_close import draft_block, mark_rejected_closes
        root=root_for(user.team_id).resolve()
        folder=(root/str(version.payload.get('artifact_dir') or '')).resolve()
        if not folder.is_relative_to(root):raise HTTPException(409,'稿件来源路径无效')
        try:block=draft_block(version.payload,folder,db=db,team_id=user.team_id)
        except (ValueError,OSError,KeyError,TypeError):
            raise HTTPException(409,'稿件数据快照未通过收盘时点核验，请重新生成') from None
        if block:
            message,matched=block
            mark_rejected_closes(db,user.team_id,matched)
            db.commit()
            raise HTTPException(409,message)
    reliability=version.payload.get('data_reliability') or {}
    if reliability.get('publication_digest'):
        source_day=date.fromisoformat(version.payload['data_date'])
        latest=db.scalar(select(BriefDataCheck).where(BriefDataCheck.team_id==user.team_id,
            BriefDataCheck.category==issue.category,BriefDataCheck.data_date==source_day,
            BriefDataCheck.report['current_data_valid'].as_boolean().is_(True),
            BriefDataCheck.report['publication_digest'].as_string().is_not(None)).order_by(
            BriefDataCheck.created_at.desc()).limit(1))
        saved_digest=reliability['publication_digest']
        digest_version=latest.report.get('publication_digest_version',1) if latest else None
        latest_digest=latest.report.get('publication_digest') if latest else None
        if latest and digest_version in (1,2) and issue.category in ('liquidity','token_cost','gpu_rental'):
            from app.briefs.product_inputs import archived_check_digest,VERSION
            try:latest_digest=archived_check_digest(db,latest)
            except (ValueError,OSError,KeyError,TypeError):latest_digest=None
            if not latest_digest:raise HTTPException(409,'旧来源校验缺少可复核的成品输入，请重新补查或生成后确认')
            digest_version=VERSION
        if latest and digest_version in (2,3) and reliability.get('publication_digest_version')!=digest_version:
            from app.briefs.product_inputs import publication_digest
            from app.briefs.service import root_for
            folder=(root_for(user.team_id)/version.payload.get('artifact_dir','')).resolve()
            if not folder.is_relative_to(root_for(user.team_id).resolve()):raise HTTPException(409,'稿件来源路径无效')
            try:saved_digest=publication_digest(issue.category,folder,edition_payload(version),version=digest_version)
            except (ValueError,OSError,KeyError,TypeError):raise HTTPException(409,'旧稿缺少完整成品输入，请重新生成') from None
            if not saved_digest:raise HTTPException(409,'旧稿缺少可复核的成品输入，请重新生成')
        if latest_digest and latest_digest!=saved_digest:
            raise HTTPException(409,'来源数据已有修订，请重新生成并核对后确认')
    for name in version.payload.get('images',[]):
        try:artifact_path(issue,version,name)
        except ValueError as e:raise HTTPException(409,str(e)) from None
    issue.confirmed_version=version.number;issue.confirmed_by=user.id;issue.confirmed_at=utcnow()
    db.add(BriefAudit(issue_id=id,action='confirmed',version=version.number,user_id=user.id));db.commit()
    return issue_out(db,issue)


@router.post('/issues/{id}/unconfirm')
def unconfirm(id:uuid.UUID,db:DbSession,user:Editor):
    issue=get_issue(db,user,id,True)
    if issue.confirmed_version:
        db.add(BriefAudit(issue_id=id,action='unconfirmed',version=issue.confirmed_version,user_id=user.id))
    issue.confirmed_version=None;issue.confirmed_by=None;issue.confirmed_at=None;db.commit()
    return issue_out(db,issue)


@router.get('/issues/{id}/files/{number}/{name}')
def file(id:uuid.UUID,number:int,name:str,db:DbSession,user:CurrentUser):
    issue=get_issue(db,user,id)
    if user.role==Role.VIEWER and number!=issue.confirmed_version:raise HTTPException(403,'只读账号仅可下载已确认稿')
    version=db.scalars(select(BriefVersion).where(BriefVersion.issue_id==id,BriefVersion.number==number)).first()
    if not version:raise HTTPException(404,'版本不存在')
    try:path,media_type=delivered_image(issue,version,name)
    except ValueError as e:raise HTTPException(404,str(e)) from None
    return FileResponse(path,media_type=media_type,filename=download_name(issue.issue_date,version.title,path.suffix),
                        headers={'Cache-Control':'private, no-cache'})


@router.get('/issues/{id}/history/{number}/{metric}.csv')
def barometer_history(id:uuid.UUID,number:int,metric:Literal['buffett','erp'],db:DbSession,user:CurrentUser):
    issue=get_issue(db,user,id)
    if issue.category!='us_barometer':raise HTTPException(404,'该栏目没有此历史指标')
    if user.role==Role.VIEWER and number!=issue.confirmed_version:raise HTTPException(403,'只读账号仅可下载已确认稿')
    version=db.scalars(select(BriefVersion).where(BriefVersion.issue_id==id,BriefVersion.number==number)).first()
    if not version:raise HTTPException(404,'版本不存在')
    root=root_for(issue.team_id).resolve()
    folder=(root/(version.payload or {}).get('artifact_dir','')).resolve()
    source=(folder/'us-snapshot.json').resolve()
    if not folder.is_relative_to(root) or source.parent!=folder:
        raise HTTPException(409,'所选版本缺少历史数据快照')
    try:
        from app.services.storage import read_bytes
        raw_snapshot=read_bytes(source)
        if raw_snapshot is None:
            raise ValueError('历史数据快照不存在')
        snapshot=json.loads(raw_snapshot.decode('utf-8'))
        if snapshot['target']!=version.payload.get('data_date'):
            raise ValueError('快照数据日与稿件版本不符')
        from app.briefs.engines.us_barometer.run import history_csv
        content=history_csv(snapshot,metric)
    except (ValueError,KeyError,TypeError) as exc:
        raise HTTPException(409,f'历史数据无法导出：{exc}') from None
    label='巴菲特指数' if metric=='buffett' else '股权风险溢价'
    filename=f'{version.payload["data_date"].replace("-", "")}_{label}_历史数据.csv'
    return Response(content,media_type='text/csv; charset=utf-8',headers={
        'Content-Disposition':f"attachment; filename*=UTF-8''{quote(filename)}",
        'Cache-Control':'private, no-cache'})
