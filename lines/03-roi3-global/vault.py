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
def profile_env(v, create=False):
    import re
    app=v.get('appId','')
    if not re.fullmatch(r'cli_[A-Za-z0-9_-]+',app) or not v.get('appSecret'):
        raise ValueError('请先在第 03 步保存飞书 App ID 和 App Secret')
    exe=str(ROOT/'runtime/lark-cli.exe')
    private=ROOT/'data'/'feishu-cli'/app
    env={**os.environ,'LARKSUITE_CLI_NO_UPDATE_NOTIFIER':'1'}
    def command(*args,secret=None):
        return subprocess.run([exe,*args],env=env,input=secret,capture_output=True,
                              timeout=20,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    def profiles():
        r=command('profile','list')
        if r.returncode:
            raise ValueError(f'读取飞书配置失败（退出码 {r.returncode}），请检查当前 Windows 用户和配置目录')
        try:
            rows=json.loads(r.stdout)
            return [x for x in rows if x.get('name')=='raise-kit']
        except Exception:
            raise ValueError('飞书配置列表格式异常，请检查内置 CLI 版本') from None
    def matches(rows):
        return len(rows)==1 and rows[0].get('appId')==app and rows[0].get('brand')=='feishu'
    if not private.exists() and matches(profiles()):
        return env,False
    # Use an app-specific CLI home for new profiles. Leave unrelated profiles untouched.
    env['LARKSUITE_CLI_CONFIG_DIR']=str(private)
    if private.exists():
        rows=profiles()
        if matches(rows):return env,False
        if rows:raise ValueError('专用目录中已有其他应用，已停止以免覆盖。请核对第 03 步的 App ID')
    if not create:raise ValueError('请先为当前飞书应用创建专用配置')
    private.mkdir(parents=True,exist_ok=True)
    r=command('profile','add','--name','raise-kit','--brand','feishu','--app-id',app,
              '--app-secret-stdin',secret=v['appSecret'].encode())
    if not matches(profiles()):
        text=(r.stderr+r.stdout).lower()
        if b'permission denied' in text or b'access is denied' in text:
            raise ValueError('飞书配置目录不可写，请检查当前 Windows 用户权限')
        if b'already' in text:raise ValueError('飞书配置名或 App ID 冲突，原配置未覆盖')
        raise ValueError(f'飞书配置未建立（退出码 {r.returncode}），请检查应用信息和本机凭据存储')
    return env,True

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
    if op in ('profile','profileLogin'):
        env,created=profile_env(v,op=='profile')
        return {'message':('已新建' if created else '已复用')+'当前应用的专用配置。个人身份请登录多维表格，机器人可直接到看板配置。',
                'configDir':env.get('LARKSUITE_CLI_CONFIG_DIR','')}
    return {'token':bool(v.get('accessToken')),'appId':v.get('appId',''),'operator':v.get('operator',''),'secret':bool(v.get('appSecret'))}
if __name__=='__main__':
    try:print(json.dumps(dict(ok=True,**run())))
    except Exception as exc:
        if sys.argv[1] in ('profile','profileLogin'):
            error='无法读取本机飞书配置，请检查已保存的应用信息'
            if type(exc) is ValueError:error=str(exc)
            if isinstance(exc,subprocess.TimeoutExpired):error='飞书 CLI 响应超时，请检查本机凭据存储'
            if isinstance(exc,FileNotFoundError):error='内置 lark-cli.exe 缺失，请重新运行完整版'
            if isinstance(exc,PermissionError):error='无法写入飞书专用目录或运行 CLI，请检查目录权限'
            print(json.dumps({'ok':False,'error':error}))
            sys.exit()
        print(json.dumps({'ok':False,'error':{'save':'保存失败，检查新应用的 App Secret 和 Windows 用户权限','testToken':'无法验证，请检查网络、Token 有效期和用户信息接口权限','testBot':'验证失败，请检查应用 ID、密钥和网络','testNodj':'未识别登录，请在专用窗口打开全域项目列表后重试'}.get(sys.argv[1],'无法解密，请使用保存凭据的 Windows 用户')}))
