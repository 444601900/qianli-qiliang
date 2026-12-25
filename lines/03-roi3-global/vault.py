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

class SourceError(RuntimeError):
    pass

def dashboard_roots():
    home=Path.home()
    roots=[home/name for name in ("Desktop","Documents","Downloads")]
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as k:
            for name in ("Desktop","Personal","{374DE290-123F-4565-9164-39C4925E467B}"):
                try:roots.append(Path(os.path.expandvars(winreg.QueryValueEx(k,name)[0])))
                except OSError:pass
    except (ImportError,OSError):pass
    return roots

def choose_dashboard_root():
    # A local Windows folder picker. No request-supplied path is evaluated.
    script = """
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Windows.Forms
$d=New-Object System.Windows.Forms.FolderBrowserDialog
$d.ShowNewFolderButton=$false
$d.Description='Select DramaRunOnly or its parent folder'
if ($d.ShowDialog() -eq 'OK') { [Console]::Write($d.SelectedPath) }
$d.Dispose()
"""
    exe=Path(os.environ["SystemRoot"])/"System32"/"WindowsPowerShell"/"v1.0"/"powershell.exe"
    try:
        r=subprocess.run([str(exe),"-NoProfile","-STA","-NonInteractive","-Command",script],
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=95,creationflags=subprocess.CREATE_NO_WINDOW,check=True)
        return r.stdout.decode("utf8").strip()
    except (OSError,ValueError,subprocess.SubprocessError):
        raise SourceError("文件夹选择未完成，请重试或手动填写路径") from None

def find_dashboards(roots,limit=3500,seconds=5):
    """Identify dashboard installations by both scripts. Read file metadata only."""
    import time, stat
    from collections import deque
    from datetime import datetime,timezone,timedelta
    deadline=time.monotonic()+seconds
    def regular(p,directory):
        try:
            st=p.lstat()
            return (not getattr(st,"st_file_attributes",0)&stat.FILE_ATTRIBUTE_REPARSE_POINT
                    and (stat.S_ISDIR if directory else stat.S_ISREG)(st.st_mode))
        except OSError:return False
    queue=deque()
    for root in roots:
        if (len(root.drive)==2 and root.is_absolute() and root.parent!=root
                and c.windll.kernel32.GetDriveTypeW(str(root.anchor)) in (2,3)
                and regular(root,True)):
            queue.append((root,0))
    seen=set()
    found={}
    skipped={".git","node_modules","__pycache__","venv",".venv","appdata","$recycle.bin","windows","program files","program files (x86)"}
    while queue and len(seen)<limit and time.monotonic()<deadline:
        base,depth=queue.popleft()
        if base in seen:continue
        seen.add(base)
        try:
            if base.name.lower().startswith("dramarunonly") or depth==0:
                folders=[base/"run",base/"local",base/"local"/"state"]
                target=folders[2]/"oe_token.json"
                if (all(regular(f,True) for f in folders) and
                    all(regular(f,False) for f in (folders[0]/"oe_token.py",folders[1]/"run_dashboard.mjs",target))):
                    info=target.stat()
                    if 0<info.st_size<=4194304:
                        found[target]=info.st_mtime
                    continue
            if depth>=5:continue
            with os.scandir(base) as entries:
                for item in entries:
                    if time.monotonic()>=deadline:return dashboard_results(found,True)
                    if item.name.casefold() in skipped or not item.is_dir(follow_symlinks=False):continue
                    child=Path(item.path)
                    if regular(child,True):
                        if child.name.lower().startswith("dramarunonly"):queue.appendleft((child,depth+1))
                        else:queue.append((child,depth+1))
        except OSError:continue
    return dashboard_results(found,bool(queue))

def dashboard_results(found,limited):
    from datetime import datetime,timezone,timedelta
    zone=timezone(timedelta(hours=8))
    rows=[dict(path=str(f),updated=datetime.fromtimestamp(stamp,zone).strftime("%Y-%m-%d %H:%M:%S"))
          for f,stamp in sorted(found.items(),key=lambda pair:pair[1],reverse=True)]
    return dict(candidates=rows,limited=limited)

def source_path(value):
    import re
    raw=str(value).strip().strip('"')
    src=Path(raw)
    if (not re.match(r"^[a-zA-Z]:[\\/]",raw) or ".." in src.parts or ":" in raw[2:]
            or [p.lower() for p in src.parts[-3:]]!=["local","state","oe_token.json"]):
        raise SourceError("请选择本机 DramaRunOnly 下的 local\\state\\oe_token.json，不能使用导出副本")
    return src

def expiry(value):
    from datetime import datetime, timezone, timedelta
    if value is None or value=="":return None
    try:
        if str(value).replace(".","",1).isdigit():
            n=float(value)
            return datetime.fromtimestamp(n/1000 if n>=10**12 else n,timezone.utc)
        dt=datetime.fromisoformat(str(value).replace("Z","+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone(timedelta(hours=8)))
    except (ValueError,OverflowError,OSError):
        raise SourceError("无法识别 expires_at 时间格式，请核对原看板文件") from None

def read_follow(value):
    import time,re
    from datetime import datetime, timezone, timedelta
    src=source_path(value)
    for attempt in range(3):
        try:
            with src.open("rb") as stream:
                changed=os.fstat(stream.fileno()).st_mtime
                buf=stream.read(4194305)
            if len(buf)>4194304:raise SourceError("授权文件超过 4 MB，请确认选择正确")
            record=json.loads(buf.decode("utf-8-sig"))
            if not isinstance(record,dict):raise ValueError()
            token=record.get("access_token") or record.get("accessToken")
            if not isinstance(token,str) or not re.fullmatch(r"[!-~]{1,4096}",token.strip()):
                raise SourceError("文件缺少有效的 Access Token，请检查 DramaRunOnly 看板")
            if record.get("accessToken") and str(record["accessToken"]).strip()!=token.strip():
                raise SourceError("文件内两个 Access Token 字段不一致，请核对原看板")
            end=expiry(record.get("expires_at"))
            zone=timezone(timedelta(hours=8))
            updated=datetime.fromtimestamp(changed,zone).strftime("%Y-%m-%d %H:%M:%S")
            until=end.astimezone(zone).strftime("%Y-%m-%d %H:%M:%S") if end else "文件未提供"
            desc=f"文件更新 {updated} · 到期 {until}（北京时间）"
            if end and end.timestamp()<=time.time():
                raise SourceError("Access Token 已过期，请打开 DramaRunOnly 看板并确认配额同步续期。"+desc)
            return token.strip(),desc
        except SourceError:raise
        except (ValueError,OSError,OverflowError):
            if attempt==2:raise SourceError("授权文件不可读或 JSON 格式异常，请检查路径、权限及原看板状态") from None
            time.sleep(0.1)

def source_info(v):
    src=v.get("oeFollow")
    meta=dict(following=bool(src),oeFollow=src or "",token=bool(v.get("accessToken")),sourceNote="")
    if src:
        try:
            _,meta["sourceNote"]=read_follow(src)
            meta["token"]=True
        except SourceError as e:
            meta.update(token=False,sourceNote=str(e))
    return meta

def set_source(v,op,data):
    if op=="followToken":
        src=source_path(data.get("oeFollow",""))
        _,note=read_follow(src)
        v["oeFollow"]=str(src)
        message="已启用只读跟随，请点击验证巨量 Token。"+note
    else:
        v.pop("oeFollow",None)
        message="已切回手动授权，请核对原有 Token 后再扫描"
    save(v)
    return {"message":message}

def run():
    op=sys.argv[1]
    if op=="findDashboards":return find_dashboards(dashboard_roots())
    if op=="pickDashboard":
        folder=choose_dashboard_root()
        if not folder:return dict(cancelled=True)
        return find_dashboards([Path(folder)])
    v=load()
    if op in ('followToken','manualToken'):return set_source(v,op,json.load(sys.stdin))
    if op=='exchange' and v.get('oeFollow'):raise SourceError("跟随模式不允许兑换授权，请先切回手动模式")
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
        if data.get('accessToken') and v.get('oeFollow'):raise SourceError("跟随模式不允许覆盖 Token，请先切回手动模式")
        if data.get('appId') and data['appId']!=v.get('appId') and not data.get('appSecret'):raise ValueError('新应用须填写密钥')
        for k in ['accessToken','appId','appSecret','operator']:
            if data.get(k):v[k]=data[k].strip()
        save(v)
    if op=='testBot':
        from card_gateway_client import tenant
        tenant();return {'message':'飞书应用验证通过，群权限需另行验证'}
    if op=='testToken':
        from potential_raise.collector import oe_api_get
        from potential_raise.collector import read_primary_access_token
        if v.get("oeFollow"):read_follow(v["oeFollow"])
        p=oe_api_get('/open_api/2/user/info/',{},read_primary_access_token(),attempts=1)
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
    return {**source_info(v),'appId':v.get('appId',''),'operator':v.get('operator',''),'secret':bool(v.get('appSecret'))}
if __name__=='__main__':
    try:print(json.dumps(dict(ok=True,**run())))
    except SourceError as exc:
        print(json.dumps({'ok':False,'error':str(exc)}))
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
