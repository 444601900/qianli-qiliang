import time
from datetime import datetime
from guard import guard
import oe_retry_queue as rq,oe_global_monitor as mon
from potential_raise import callback as cb,matcher
from potential_raise.collector import beijing_now,read_primary_access_token
def attempt(it,now):
    pid=it['project_id'];aid=it['advertiser_id']
    if rq.exhausted(it,now):return False,'','重试已过期'
    if not it.get('schedule_name') or not it.get('raise_options'):return False,'','缺少原始参数'
    tasks=mon.official_project_tasks(aid,pid,attempts=1)
    active=[]
    for row in tasks:
        info=row.get('raise_info') or row
        if (info.get('schedule_name') or info.get('scheduleName'))==it['schedule_name']:
            return True,str(info.get('schedule_id') or info.get('scheduleId') or ''),''
        t=matcher.normalize_official_raise_task_row(row)
        if matcher._is_task_row_active(t,now):active.append(t)
    cand=dict(it['candidate'],advertiser_id=aid,project_id=pid)
    if active:
        if cb.should_stop_existing_on_create(it['raise_options']):return False,'','现有任务正在运行，请人工复核后再关停'
        keep,_,all_used=cb.filter_dedup_materials_for_project(cand['materials'],active,now=now)
        if all_used or not keep:return False,'','素材已起量'
        cand['materials']=keep
    res=cb._execute_create_with_raise_options(mon,{},cand,schedule_name=it['schedule_name'],raise_options=it['raise_options'],fast=True,token=read_primary_access_token())
    if not res.get('success'):raise RuntimeError(res.get('fail_reason') or res.get('error') or '未确认成功')
    return True,str(res.get('schedule_id') or ''),''
def tick():
    now=beijing_now()
    with guard():
        for it in rq.load().get('items',{}).values():
            if it.get('status')!='pending' or not it.get('batch_ticket') or datetime.fromisoformat(it['next_attempt_at'])>now:continue
            try:ok,sid,err=attempt(it,now)
            except Exception as exc:
                if rq.classify_error(str(exc))=='retryable' and not rq.exhausted(it,now):
                    rq.save_item(rq.mark_retry(it,str(exc),now));return
                ok,sid,err=False,'',str(exc)[:200]
            it['status']='done' if ok else 'failed'
            rq.save_item(it)
            cb.on_batch_retry_update(it['batch_ticket'],it['project_id'],ok=ok,schedule_id=sid,error=err,attempts=it['attempts']+1)
            rq.remove(it['ticket']);return
def loop():
    while True:
        time.sleep(1)
        try:tick()
        except Exception:pass
