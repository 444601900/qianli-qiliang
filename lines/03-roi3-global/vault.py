import ctypes as c,json,sys,os,subprocess
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
path=ROOT/'data/vault.bin'
class Blob(c.Structure):
    _fields_=[('size',c.c_uint32),('buf',c.c_void_p)]
def dp(data,seal):
    b=c.create_string_buffer(data)
    x=Blob(len(data),c.addressof(b)); y=Blob()
    fn=c.windll.crypt32.CryptProtectData if seal else c.windll.crypt32.CryptUnprotectData
    if not fn(c.byref(x),None,None,None,None,1,c.byref(y)): raise c.WinError()
    try:return c.string_at(y.buf,y.size)
    finally:c.windll.kernel32.LocalFree(c.c_void_p(y.buf))
def load():
    return json.loads(dp(path.read_bytes(),False)) if path.exists() else {}
def save(v):
    path.parent.mkdir(exist_ok=True)
    tmp=path.with_suffix('.tmp')
    tmp.write_bytes(dp(json.dumps(v).encode(),True));tmp.replace(path)
def run():
    op=sys.argv[1];v=load()
    if op=='exchange':
        import requests
        x=json.load(sys.stdin)
        reply=requests.post('https://api.oceanengine.com/open_api/oauth2/access_token/',json={'app_id':int(x['oeApp']),'secret':x['oeSecret'],'auth_code':x['code']},allow_redirects=False,timeout=18).json()
        if reply.get('code')!=0 or not reply.get('data',{}).get('access_token'):
            return {'ok':False,'error':'换取失败，请检查应用和一次性授权码。平台代码 '+str(reply.get('code'))}
        v['accessToken']=reply['data']['access_token']
        save(v)
        return {'message':'已换取并加密保存 Access Token，请继续验证。未保存应用密钥和刷新令牌。'}
    if op=='save':
        data=json.load(sys.stdin)
        if data.get('appId') and data['appId']!=v.get('appId') and not data.get('appSecret'):raise ValueError('新应用须填写密钥')
        for k in ['accessToken','appId','appSecret','operator']:
            if data.get(k):v[k]=data[k].strip()
        save(v)
    if op=='testBot':
        from card_gateway_client import tenant
        tenant();return {'message':'飞书应用验证通过，群权限需另行验证'}
    if op=='testToken':
        from potential_raise.collector import oe_api_get
        p=oe_api_get('/open_api/2/user/info/',{},v['accessToken'],attempts=1)
        if p.get('code')!=0:raise ValueError()
        return {'message':'巨量用户信息读取成功，账户范围与起量权限需另行验证'}
    if op=='testNodj':
        import oe_global_monitor as mon
        from potential_raise.matcher import fetch_nodj_roi3_projects_by_drama
        if not mon.capture_auth():raise ValueError()
        return {'message':'已识别投放后台登录凭据，项目权限以实际查询为准'}
    if op=='profile':
        r=subprocess.run([str(ROOT/'runtime/lark-cli.exe'),'profile','add','--name','raise-kit','--brand','feishu','--app-id',v['appId'],'--app-secret-stdin'],input=v['appSecret'].encode(),capture_output=True,timeout=30)
        if r.returncode:raise ValueError()
        return {'message':'专用配置已建立，下一步登录多维表格'}
    return {'token':bool(v.get('accessToken')),'appId':v.get('appId',''),'operator':v.get('operator',''),'secret':bool(v.get('appSecret'))}
if __name__=='__main__':
    try:print(json.dumps(dict(ok=True,**run())))
    except Exception:
        print(json.dumps({'ok':False,'error':{'save':'保存失败，检查新应用的 App Secret 和 Windows 用户权限','profile':'创建失败，若已有 raise-kit 配置请直接登录。换应用请先处理旧配置','testToken':'无法验证，请检查网络、Token 有效期和用户信息接口权限','testBot':'验证失败，请检查应用 ID、密钥和网络','testNodj':'未识别登录，请在专用窗口打开全域项目列表后重试'}.get(sys.argv[1],'无法解密，请使用保存凭据的 Windows 用户')}))
