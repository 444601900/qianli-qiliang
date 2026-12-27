from http.server import HTTPServer,BaseHTTPRequestHandler
from unittest.mock import patch
from potential_raise import matcher as m,runner as r
import threading,sys,json,urllib.request,oe_global_monitor as mon
seen=[]
class Handler(BaseHTTPRequestHandler):
 def do_POST(self):
  body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
  seen.append((self.path,body))
  row=dict(projectId='12345',advertiserId='67890',projectName='测试-项目',statusFirst='PROJECT_STATUS_ENABLE',allStatCostTrend=10,allGmvTrend=20,originName='同剧甲')
  self.send_response(200);self.end_headers()
  self.wfile.write(json.dumps(dict(code=0,data=dict(list=[row]))).encode())
with HTTPServer(('127.0.0.1',0),Handler) as srv:
 def restrict(e,args):
  if e=='socket.connect' and args[1]!=srv.server_address:raise AssertionError('external access blocked')
 sys.addaudithook(restrict)
 threading.Thread(target=srv.serve_forever,daemon=True).start()
 req=urllib.request.Request
 def local(url,*a,**kw):
  assert url.startswith('https://nodj.youmanvideo.com/api/')
  return req(url.replace('https://nodj.youmanvideo.com','http://127.0.0.1:'+str(srv.server_port)),*a,**kw)
 def material(*a,**kw):return {'code':0,'data':{'video_material_list':[{'material_id':'123','material_name':'素材甲'}]}}
 try:
  with patch.object(urllib.request,'Request',side_effect=local),patch.object(m,'_call_oe_api_get',side_effect=material):
   projects=r.build_owner_inventory_for_dramas(['同剧甲'],{},'mock',owner_keyword='测试')
   assert seen[0][1]['originName']=='同剧甲' and seen[1][1]['statusFirst']==['PROJECT_STATUS_ENABLE']
   assert projects[0]['project_roi_today']==2
   out=r.match_and_group_by_drama([{'drama_name':'同剧甲','material_id':'123','material_name':'素材甲','org_score_today':3000}],projects)
   assert len(out)==1 and out[0]['targets'][0]['project_id']=='12345'
   assert not r.build_owner_inventory_for_dramas(['同剧甲'],{},'mock',owner_keyword='其他人')
   print('PASS loopback JSON body, metrics, material match, owner filter')
 finally:srv.shutdown()

# RC9.4 checks: materials_type passthrough, range pruning + 60s short cache, shared 40110 cooldown, card conflict badge
import tempfile,time
from datetime import datetime,timedelta
from pathlib import Path
from potential_raise import active_monitor as am,cards,collector as pr_col,config as cfg
now_dt=datetime(2026,12,27,10,0,0,tzinfo=pr_col.BJ_TZ)
with tempfile.TemporaryDirectory() as td:
 tdp=Path(td)
 act_cache=tdp/'active_raise_cache.json'
 snaps=tdp/'snaps.json'
 hist=tdp/'batch_history.jsonl'
 latest=tdp/'latest.json'
 range_dir=tdp/'range_cache'
 hist.write_text('\n'.join([
  json.dumps({'at':'2026-12-10T10:00:00+08:00','drama_name':'老剧','results':[{'ok':True,'project_id':'P_OLD','advertiser_id':'A_OLD','task_id':'T_OLD'}]},ensure_ascii=False),
  json.dumps({'at':'2026-12-26T14:00:00+08:00','drama_name':'昨日剧','results':[{'ok':True,'project_id':'P_HIST','advertiser_id':'A_HIST','task_id':'T_HIST'}]},ensure_ascii=False),
 ])+'\n',encoding='utf-8')
 latest.write_text('{}',encoding='utf-8')
 def fake_nodj(path,_body,_headers):
  if 'pageProject' in path:
   return {'code':0,'data':{'list':[
    {'projectId':'P_POS','advertiserId':'A_POS','name':'测试#1#A-1_测试剧_黑子漫剧社#20261226','allStatCostTrend':500,'allGmvTrend':600},
    {'projectId':'P_ZERO','advertiserId':'A_ZERO','name':'测试#2#A-2_零耗剧_御姐漫剧屋#20261226','allStatCostTrend':0},
   ]}}
  return {'code':0,'data':{'list':[]}}
 def fake_mt_api(path,params,_token):
  if 'report/custom/get' in path and params.get('data_topic')=='UNI_PROJECT_DATA':
   return {'code':0,'data':{'rows':[{'dimensions':{'cdp_project_id':'P_POS','material_adjustment_id':'77230001','material_adjustment_name':'全量起量'},'metrics':{'all_stat_cost_trend':'150','all_billing_gmv_24h_trend':'180','all_show_cnt_trend':'500','all_click_cnt_trend':'25'}}],'page_info':{'total_page':1}}}
  if 'tools_material_raise/get' in path:
   return {'code':0,'data':{'list':[{'schedule_id':77230001,'project_id':'P_POS','material_adjust_status_first':'ADJUSTING','materials_type':'ALL_MATERIALS','material_ids':[111001,111002],'raise_info':{'schedule_name':'全量起量','adjust_material_switch':'OFF','raise_budget':128888,'adjust_duration':3,'start_time':'2026-12-27 09:00:00','plan_end_time':'2026-12-27 12:00:00','real_end_time':None}}],'page_info':{'total_page':1}}}
  return {'code':0,'data':{'rows':[],'page_info':{'total_page':1}}}
 res_mt=am.refresh_active_raise_monitor(now=now_dt,cache_path=act_cache,snapshots_path=snaps,history_path=hist,latest_path=latest,nodj_headers={'authorization':'Bearer mock'},token='mock',api_get_fn=fake_mt_api,nodj_post_fn=fake_nodj)
 assert len(res_mt['tasks'])==1 and res_mt['tasks'][0]['material_type']=='ALL_MATERIALS' and res_mt['tasks'][0]['material_ids']==['111001','111002']
 # Range pruning + partial 60s short cache
 queried=[]; fail_once={'flag':True}
 def fake_rng_api(_path,params,_token):
  aid=str(params.get('advertiser_id') or '')
  if params.get('data_topic')=='UNI_PROJECT_DATA':
   queried.append(aid)
   if aid=='A_HIST' and fail_once['flag']:return {'code':40110,'message':'开发者频控'}
   if aid=='A_POS':
    return {'code':0,'data':{'rows':[{'dimensions':{'cdp_project_id':'P_POS','material_adjustment_id':'T_POS','material_adjustment_name':'起量1'},'metrics':{'all_stat_cost_trend':300,'all_billing_gmv_24h_trend':360,'all_show_cnt_trend':1000,'all_click_cnt_trend':50}}],'page_info':{'total_page':1}}}
  return {'code':0,'data':{'rows':[],'page_info':{'total_page':1}}}
 r1=am.query_raise_tasks_range('2026-12-26','2026-12-26',now=now_dt,active_cache_path=tdp/'missing_act.json',range_cache_dir=range_dir,history_path=hist,latest_path=latest,nodj_headers={'authorization':'Bearer mock'},token='mock',api_get_fn=fake_rng_api,nodj_post_fn=fake_nodj)
 assert set(queried)=={'A_POS','A_HIST'} and 'A_OLD' not in queried and 'A_ZERO' not in queried
 assert r1['partial'] and r1['failed_accounts']==1 and r1['rate_limited_accounts']==1 and r1['pruned_zero_cost_accounts']==1 and r1['cache_ttl_sec']==am.RANGE_PARTIAL_CACHE_TTL_SEC
 r_hit=am.query_raise_tasks_range('2026-12-26','2026-12-26',now=now_dt+timedelta(seconds=30),active_cache_path=tdp/'missing_act.json',range_cache_dir=range_dir,history_path=hist,latest_path=latest,nodj_headers={'authorization':'Bearer mock'},token='mock',api_get_fn=fake_rng_api,nodj_post_fn=fake_nodj)
 assert r_hit['cache_hit']
 fail_once['flag']=False
 r2=am.query_raise_tasks_range('2026-12-26','2026-12-26',now=now_dt+timedelta(seconds=75),active_cache_path=tdp/'missing_act.json',range_cache_dir=range_dir,history_path=hist,latest_path=latest,nodj_headers={'authorization':'Bearer mock'},token='mock',api_get_fn=fake_rng_api,nodj_post_fn=fake_nodj)
 assert (not r2['cache_hit']) and (not r2['partial']) and r2['failed_accounts']==0 and r2['cache_ttl_sec']==am.RANGE_HISTORY_CACHE_TTL_SEC
# Shared cooldown
pr_col._reset_rate_limit_state()
t0=time.monotonic(); pr_col._trigger_rate_cooldown(0.08); pr_col._throttle(0.0)
assert time.monotonic()-t0>=0.06
pr_col._reset_rate_limit_state()
# Card conflict badge
exp=pr_col.beijing_now()+timedelta(minutes=25)
card=cards.build_drama_batch_card({'drama_name':'冲突测试剧','potential_materials':[{'material_id':'M1','material_name':'主潜力','org_cost_today':3500,'gmv_1h_delta':800}],'targets':[{'project_id':'7717618111340593188','advertiser_id':'1883976155757835','aweme_name':'黑子漫剧社','active_conflict_material_ids':['M1'],'materials':[{'material_id':'M1'},{'material_id':'M2'}]}]},'tk_conf',exp,cfg.DEFAULTS)
card_str=json.dumps(card,ensure_ascii=False)
assert '已有1条素材在跑' in card_str and '新起1/在跑1' in card_str
print('PASS RC9.4 active conflict, materials_type, range pruning, short cache, cooldown, card badge')

# RC9.5 checks: single-drama Feishu card project checkers and partial project selection callback
from potential_raise import callback as pr_cb
proj_bundle={
 'drama_name':'项目勾选测试剧',
 'potential_materials':[
  {'material_id':'M1','material_name':'素材1','org_cost_today':2500,'gmv_1h_delta':500},
  {'material_id':'M2','material_name':'素材2','org_cost_today':1800,'gmv_1h_delta':300},
 ],
 'targets':[
  {'project_id':'P1','project_name':'测试#1#A-1_项目勾选测试剧_黑子漫剧社#20261227','advertiser_id':'A1','aweme_name':'黑子漫剧社','is_strong_subject':True,'project_cost_today':0,'materials':[{'material_id':'M1'},{'material_id':'M2'}]},
  {'project_id':'P2','project_name':'测试#2#A-2_项目勾选测试剧_御姐漫剧屋#20261227','advertiser_id':'A2','aweme_name':'御姐漫剧屋','project_cost_today':600,'active_conflict_material_ids':['M1'],'materials':[{'material_id':'M1'},{'material_id':'M2'}]},
  {'project_id':'P3','project_name':'测试#3#A-3_项目勾选测试剧_瓜瓜漫剧社#20261227','advertiser_id':'A3','aweme_name':'瓜瓜漫剧社','project_cost_today':350,'materials':[{'material_id':'M1'},{'material_id':'M2'}]},
 ],
}
pcard=cards.build_drama_batch_card(proj_bundle,'tk_proj_chk',exp,cfg.DEFAULTS)
pform=next(e for e in pcard['body']['elements'] if e.get('tag')=='form')
pcheckers={e['name']:e for e in pform['elements'] if e.get('tag')=='checker' and str(e.get('name') or '').startswith('p_')}
assert set(pcheckers.keys())=={'p_P1','p_P2','p_P3'}
assert pcheckers['p_P1']['checked'] is True
assert pcheckers['p_P2']['checked'] is False and '新起1/在跑1' in pcheckers['p_P2']['text']['content']
assert pcheckers['p_P3']['checked'] is True and '耗¥350' in pcheckers['p_P3']['text']['content']
assert '确认起量（已勾选项目）' in json.dumps(pcard,ensure_ascii=False)
with tempfile.TemporaryDirectory() as td_p:
 pfile=Path(td_p)/'pending.json'
 def _seed_p(tk):
  data=pr_cb.load_pending_batches(pfile)
  data.setdefault('batches',{})[tk]={'ticket':tk,'status':'pending','drama_name':'项目勾选测试剧','bundles':[proj_bundle],'bundle':proj_bundle,'expires_at':exp.isoformat()}
  pr_cb.save_pending_batches(data,pfile)
 _seed_p('tk_none')
 r_none=pr_cb.handle_potential_batch_action({'token':'t','message_id':'m','form_value':{'p_P1':False,'p_P2':False,'p_P3':False}},{'action':'potential_batch_confirm','ticket':'tk_none'},sync_mode=True,source='feishu',path=pfile,spawn_worker=False)
 assert (not r_none['ok']) and '请至少勾选 1 个项目' in r_none['error'] and pr_cb.load_pending_batches(pfile)['batches']['tk_none']['status']=='pending'
 _seed_p('tk_two')
 r_two=pr_cb.handle_potential_batch_action({'token':'t','message_id':'m','form_value':{'p_P1':True,'p_P2':False,'p_P3':True,'raise_preset':'exp_1000_6'}},{'action':'potential_batch_confirm','ticket':'tk_two'},sync_mode=True,source='feishu',path=pfile,spawn_worker=False)
 assert r_two['ok'] and pr_cb.load_pending_batches(pfile)['batches']['tk_two']['selected_project_ids']==['P1','P3'] and '2 个项目' in json.dumps(r_two['card'],ensure_ascii=False)
 _seed_p('tk_leg')
 r_leg=pr_cb.handle_potential_batch_action({'token':'t','message_id':'m','form_value':{'raise_preset':'exp_1000_6'}},{'action':'potential_batch_confirm','ticket':'tk_leg'},sync_mode=True,source='feishu',path=pfile,spawn_worker=False)
 assert r_leg['ok'] and pr_cb.load_pending_batches(pfile)['batches']['tk_leg']['selected_project_ids']==[] and '3 个项目' in json.dumps(r_leg['card'],ensure_ascii=False)
print('PASS RC9.5 single-drama Feishu card project checkers and partial project selection')
