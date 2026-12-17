import requests,json,time,hashlib,threading
from vault import load
from potential_raise import config
base='https://open.feishu.cn/open-apis/'
lock=threading.Lock()
cached=('',0)
def tenant():
    global cached
    with lock:
        if time.time()<cached[1]:return cached[0]
        v=load()
        r=requests.post(base+'auth/v3/tenant_access_token/internal',json={'app_id':v['appId'],'app_secret':v['appSecret']},timeout=12).json()
        cached=r['tenant_access_token'],time.time()+int(r.get('expire',7200))-180
        return cached[0]
def request(method,path,body):
    try:
        r=requests.request(method,base+path,headers={'Authorization':'Bearer '+tenant()},json=body,timeout=15).json()
        if r.get('code')!=0:return {'ok':False,'error':'飞书接口错误 '+str(r.get('code'))}
        return {'ok':True,'message_id':(r.get('data') or {}).get('message_id','')}
    except Exception:return {'ok':False,'error':'飞书请求未确认，请核对群消息与权限'}
def send(obj,kind,receive_id,idem_key,**kw):
    if not receive_id or receive_id!=config.load_live_config()['cardReceiveId']:return {'ok':False,'error':'收件群未配置'}
    return request('POST','im/v1/messages?receive_id_type=chat_id',{'receive_id':receive_id,'msg_type':kind,'content':json.dumps(obj,ensure_ascii=False),'uuid':hashlib.sha256(idem_key.encode()).hexdigest()[:40]})
def send_card(card,**kw):return send(card,'interactive',**kw)
def send_text(text,**kw):return send({'text':text},'text',**kw)
def update_card(card,message_id='',token='',**kw):
    if message_id:return request('PATCH','im/v1/messages/'+message_id,{'content':json.dumps(card,ensure_ascii=False)})
    if token:return request('POST','interactive/v1/card/update',{'token':token,'card':card})
    return {'ok':False,'error':'无消息编号'}
