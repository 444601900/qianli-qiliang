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
