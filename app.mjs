import {createInterface} from 'node:readline'
import http from 'node:http'
import fs from 'node:fs'
import {join,resolve} from 'node:path'
import {spawn} from 'node:child_process'
import {randomBytes} from 'node:crypto'
import * as sql from './kernel/db/index.mjs'
import {decode as decodePackage,update as cloudUpdate,startChecks,status as updateStatus} from './launcher/bootstrap.mjs'
const ui=Object.fromEntries(['guide.html','potential-raise.html','subpage.js','subpage.css','v2-theme.css']
  .map(name=>[name,fs.readFileSync(join(import.meta.dirname,'console/public',name),'utf8')]))
const root=import.meta.dirname
process.chdir(root)
const host='127.0.0.1'
let port=19971,origin='http://'+host+':'+port
const prefix='/api/potential-raise/', key='/'+randomBytes(24).toString('hex')
const file='config/potential-raise.json', py=resolve('runtime/python.exe'), dir=resolve('lines/03-roi3-global')
const browser=[process.env.PROGRAMFILES,process.env['ProgramFiles(x86)'],process.env.LOCALAPPDATA].filter(Boolean).flatMap(x=>['Google/Chrome/Application/chrome.exe','Microsoft/Edge/Application/msedge.exe'].map(y=>join(x,y))).find(x=>fs.existsSync(x))
Object.assign(process.env,{RAISE_BROWSER:browser||'missing.exe',PYTHONUTF8:'1',PYTHONIOENCODING:'utf-8',NO_PROXY:'127.0.0.1,localhost',LARKSUITE_CLI_NO_UPDATE_NOTIFIER:'1'})
const defaults={"schemaVersion": 1, "enabled": true, "ebpId": "", "oeCdpPort": 19223, "nodjCdpPort": 19222, "ownerNoteKeyword": "", "enableUniversalLine": true, "enableNormalLine": true, "universalRouteName": "accountAdBiddingUniverseProductAccountSmart", "normalRouteName": "accountAdBiddingSuperiorAccountSmart", "minAccountCost": 0.0, "minMaterialMetricPerAccount": 100.0, "potentialDayThreshold": 2000.0, "potential1hDeltaThreshold": 500.0, "orgDramaTopK": 5, "raiseBudget": 128888.0, "raiseHours": 3.0, "raiseIntensitySwitch": "OFF", "exploreRaiseBudget": 1000.0, "exploreRaiseHours": 3.0, "existingTaskPolicy": "keep_and_coexist", "stopExistingTasksOnCreate": false, "dramaCooldownMinutes": 60, "cardExpireMinutes": 30, "manualScanCooldownSec": 90, "loginAlertRepeatMinutes": 30, "cardReceiveId": "", "cardReceiveIdType": "chat_id", "cardDispatchMode": "digest", "digestLowRoiFoldThreshold": 0.6, "consoleBaseUrl": "http://127.0.0.1:19971", "archiveAutoFinalizeIntervalMin": 60, "bitableEnabled": false, "bitableAppToken": "", "bitableTableId": "", "bitableUrl": "", "bitableAutoSync": false, "bitableSyncIdentity": "user"}
let recovered=false
function cfg(){
 try {
  if(!fs.existsSync(file)){
   fs.mkdirSync('config',{recursive:true})
   fs.writeFileSync(file,JSON.stringify(defaults,null,2),{flag:'wx'})
   recovered=true
  }
  const c=JSON.parse(fs.readFileSync(file,'utf8').replace(/^\uFEFF/,''))
  if(!c||typeof c!=='object'||Array.isArray(c))throw new SyntaxError()
  return {...defaults,...c}
 }catch(e){
  if(e instanceof SyntaxError)fail('配置格式异常，原文件已保留。请备份 config 下的 potential-raise.json 后修复或重命名，再刷新。')
  fail('无法读写配置，请完整解压到可写目录后重试（'+e.code+'）')
 }
}
function update(v){fs.writeFileSync(file+'.tmp',JSON.stringify({...cfg(),...v},null,2));fs.renameSync(file+'.tmp',file)}
function fail(s){throw new Error(s)}
function reply(res,v,status=200,type='application/json'){res.writeHead(status,{'Content-Type':type+'; charset=utf-8','Cache-Control':'no-store','X-Frame-Options':'DENY','X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer','Content-Security-Policy':"default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' https: data:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'"});res.end(typeof v==='string'?v:JSON.stringify(v))}
async function body(r){let s='';r.setEncoding('utf8');for await(const part of r){s+=part;if(s.length>8e6)fail('请求过大')}return JSON.parse(s||'{}')}
function start(handler,p){return new Promise((ok,no)=>{const srv=http.createServer(async(r,res)=>{try{await handler(r,res,new URL(r.url,origin))}catch(e){reply(res,{ok:false,error:e.message},400)}});srv.on('error',no);srv.listen(p,host,()=>ok(srv))})}
let board,db,ready=false,ws,link='未开启',busy='',timer,job='未启用',cli='未开始',cliBusy=false
const core=await start(async(r,res,u)=>{
 if(!u.pathname.startsWith(key+prefix)||r.headers.origin)fail('无权访问')
 const sub=u.pathname.slice((key+prefix).length),q=Object.fromEntries(u.searchParams)
 if(sub==='delete-quota'&&r.method==='GET'){
  const rawPids=q.projectIds||''
  const projectIds=rawPids?rawPids.split(',').map(x=>x.trim()).filter(Boolean):[]
  return reply(res,sql.getRaiseDeleteQuotaMap(db,{projectIds,windowDays:Number(q.days||7)}))
 }
 if(sub==='delete-events'&&r.method==='POST'){
  const b=await body(r)
  const events=Array.isArray(b?.events)?b.events:(b?.event?[b.event]:[])
  return reply(res,{ok:true,...sql.recordRaiseDeleteEvents(db,events)})
 }
 if(sub==='project-lock'&&r.method==='POST'){
  const b=await body(r)
  const action=String(b?.action||'lock').trim().toLowerCase()
  const pid=String(b?.projectId||b?.project_id||'').trim()
  if(!pid)return reply(res,{ok:false,error:'missing projectId'},400)
  if(action==='clear')return reply(res,{ok:true,...sql.clearRaiseProjectLock(db,pid)})
  return reply(res,{ok:true,lock:sql.upsertRaiseProjectLock(db,b)})
 }
 if(!sub.startsWith('archive'))fail('未知操作')
 const a=sub.slice('archive'.length)
 for(const k of ['days','limit','offset','winRoiThreshold'])if(k in q)q[k]=Number(q[k])
 if(r.method==='GET'){
  if(a==='/stats')return reply(res,{ok:true,...sql.getRaiseArchiveStats(db,q)})
  if(a==='/pending-finalize'){
   const tasks=sql.listPendingFinalizeRaiseTasks(db,q)
   return reply(res,{ok:true,count:tasks.length,tasks})
  }
  if(a!=='')fail('未知查询')
  const page=sql.queryRaiseTaskArchivePage(db,q)
  return reply(res,{ok:true,count:page.tasks.length,...page})
 }
 const b=await body(r)
 if(a==='/upsert')return reply(res,{ok:true,...sql.upsertRaiseTaskArchive(db,b.tasks)})
 if(a==='/mark-bitable')return reply(res,{ok:true,...sql.markRaiseArchiveBitableSynced(db,b.updates)})
 fail('未知操作')
},0)
process.env.DRAMA_OS_CORE_URL='http://'+host+':'+core.address().port+key
board=await import('./console/potential-raise-board.mjs')
function vault(op,b={}){return new Promise((ok,no)=>{
 const c=spawn(py,['-B','-X','utf8','-m','vault',op],{cwd:dir,windowsHide:true,timeout:115000})
 let s='';c.stdout.on('data',v=>s+=v);c.stderr.resume();c.stdin.on('error',()=>{});c.stdin.end(JSON.stringify(b))
 c.on('error',no);c.on('close',()=>{try{const v=JSON.parse(s);if(!v.ok)fail(v.error);ok(v)}catch(e){no(new Error(s?e.message:'授权组件无法启动，请检查解压目录'))}})
})}
async function pages(p){try{return await (await fetch('http://127.0.0.1:'+p+'/json/list',{signal:AbortSignal.timeout(1500)})).json()}catch{return []}}
async function login(kind){
 if(!browser)fail('请先安装 Chrome 或 Edge')
 const oe=kind==='oe',p=oe?19223:19222
 const id=oe?cfg().ebpId:''
 const url=oe?(!id?'https://business.oceanengine.com/':'https://business.oceanengine.com/ebp/account-manage/smart/ad/bidding/universe/product?ebpid='+id):'https://nodj.youmanvideo.com/#/index/ocean-module/ocean-project-management/roi3-project'
 const c=spawn(browser,['--user-data-dir='+resolve('data/'+kind+'-profile'),'--remote-debugging-port='+p,'--no-first-run','--no-default-browser-check','--new-window',url],{detached:true,stdio:'ignore'})
 await new Promise((ok,no)=>{c.once('spawn',ok);c.once('error',()=>no(new Error('无法启动浏览器，请检查 Chrome 或 Edge 是否可用。')))})
 c.unref()
 return {message:'已请求打开专用窗口，请完成登录并保留窗口，再刷新状态。'}
}
function stopWS(){if(ws)ws.kill();ws=null;link='未开启'}
let starting=false
async function listen(retry){
 if(ws||starting)fail('监听已启动或正在验证')
 starting=true
 link='验证机器人中'
 try{
  const v=await vault('info')
  if(!v.operator||!v.secret||!cfg().cardReceiveId)fail('请先保存机器人、群与确认人')
  await vault('testBot')
  link='连接中'
  const c=ws=spawn(py,['-B','-X','utf8','-u','-m','listener',...(retry===true?['--retry']:[])],{cwd:dir,windowsHide:true})
  let detail=''
  const timeout=setTimeout(()=>{
    if(ws===c){
     ws=null
     link='首次连接超时，已停止监听。'+(detail||'请检查飞书长连接网络、代理与应用设置')
     c.kill()
    }
  },45000)
  c.stderr.resume()
  createInterface({input:c.stdout}).on('line',line=>{
   if(ws!==c)return
   if(line==='KIT_CONNECTED'){clearTimeout(timeout);detail='';link='已连接'}
   if(line==='KIT_DISCONNECTED')link='重连中'
   const m=/^KIT_ERROR ([A-Za-z0-9_]+) (-?\d+)$/.exec(line)
   if(m){
    detail='飞书连接失败（'+m[1]+(m[2]==='0'?'':' '+m[2])+'），请检查长连接设置与网络'
    link=detail+'，等待重连'
   }
  })
  c.on('error',()=>{detail='无法启动监听进程，请检查内置 Python'})
  c.on('close',code=>{
   clearTimeout(timeout)
   if(ws===c){ws=null;link=detail||'监听已停止（退出码 '+code+'），请检查飞书应用与网络'}
  })
  return {message:'监听已启动，连接状态会自动刷新'}
 }catch(e){link='未启动 · '+e.message;throw e}
 finally{starting=false}
}
async function setupTable(login){
 if(cliBusy)fail('正在配置或授权中')
 cliBusy=true
 cli=login?'正在核对飞书应用':'正在检查专用配置'
 try{
  const v=await vault(login?'profileLogin':'profile')
  if(!login){cliBusy=false;cli=v.message;return {message:cli}}
  const env={...process.env}
  if(v.configDir)env.LARKSUITE_CLI_CONFIG_DIR=v.configDir
  const c=spawn(resolve('runtime/lark-cli.exe'),['--profile','raise-kit','auth','login','--domain','base'],{env,stdio:'inherit',windowsHide:false})
  cli='请按终端或浏览器提示操作'
  c.on('error',()=>{cli='无法启动飞书登录程序'})
  c.on('close',n=>{cliBusy=false;if(cli!=='无法启动飞书登录程序')cli=n?'授权未完成，请检查终端提示':'本次登录成功'})
  return {message:cli}
 }catch(e){cliBusy=false;cli=e.message;throw e}
}
let scan=null,priorProgress=0
function scanStatus(){
 if(!scan?.running)return scan
 const now=Date.now()
 try{
  const file='data/runtime/potential_raise/scan-progress.json'
  const stamp=fs.statSync(file).mtimeMs
  if(stamp!==priorProgress&&stamp>=scan.started-1000){
   scan.stage=String(JSON.parse(fs.readFileSync(file,'utf8')).stage||'准备扫描').slice(0,300)
   scan.changed=stamp
  }
 }catch{}
 return {...scan,seconds:Math.floor((now-scan.started)/1000),quiet:now-(scan.changed||scan.started)>90000}
}
function beginScan(source){
 if(busy||scan?.running)fail('已有操作进行中，请查看进度，不要重复提交')
 if(link!=='已连接')fail('请先连接飞书')
 try{priorProgress=fs.statSync('data/runtime/potential_raise/scan-progress.json').mtimeMs}catch{priorProgress=0}
 const task=scan={source,started:Date.now(),running:true,stage:'正在检查配置'}
 execute('scan',{confirmed:true,live:true}).then(({body})=>{
  const a=body.result
  const sent=a?.sent_cards?.filter(x=>x.send?.ok).length||0
  task.failed=!body.ok||!!body.preview
  task.stage=body.preview?'采集不完整，未发卡。'+(body.message||'请查看看板'):
    !body.ok?String(body.error||'扫描异常，请先核对群消息').slice(0,350):
    '扫描完成，潜力素材 '+(a?.potential_materials_count??0)+' 条，命中 '+(a?.matched_drama_bundles_count??0)+' 部剧，成功发送 '+sent+' 张卡'
 }).catch(e=>{task.failed=true;task.stage=e.message}).finally(()=>{
  task.seconds=Math.floor((Date.now()-task.started)/1000)
  task.running=false
 })
 return {message:'已开始扫描，请查看第 05 步进度',scan:scanStatus()}
}
async function execute(path,b){
 if(busy)fail('正在执行 '+busy+'，请稍后再试')
 busy=path
 try{
  if(path!=='config'&&!path.startsWith('bitable/')&&!path.startsWith('archive/')&&b.action!=='cancel'){
   const auth=await vault('info')
   if(auth.following&&!auth.token)fail(auth.sourceNote)
   if(!cfg().ownerNoteKeyword||!cfg().ebpId||!auth.token)fail('请在登录引导保存组织、负责人和巨量 Token')
  }
  if((path==='scan'&&b.live||path==='manual/dispatch'&&(b.dispatchMode||'card')==='card')&&link!=='已连接')fail('请先启动飞书卡片监听，确认已连接')
  if(path==='config'){
   cfg()
   delete b.consoleBaseUrl
   if(Object.hasOwn(b,'bitableUrl')){
    b.bitableEnabled=!!b.bitableUrl
    if(!b.bitableUrl){b.bitableAppToken='';b.bitableTableId='';b.bitableAutoSync=false}
   }
   if(b.bitableUrl&&!/^https:\/\/[\w.-]+\.feishu\.cn\//.test(b.bitableUrl))fail('请使用飞书多维表格链接')
  }
  const out=await board.handlePotentialRaiseWrite(prefix+path,b,'live',{timeoutMs:900000})
  if(out.body.ok===false&&out.status===200){out.status=409;out.body.error||=out.body.toast?.content||'操作没有完成，请核对记录'}
  if(path==='scan'&&out.body.result){
   const a=out.body.result
   if(a.universal_source==='error'||a.normal_source==='degraded'||a.ok===false||a.scan_errors_count>0||a.sent_cards?.some(v=>v.send?.ok===false)||[a.universal_source,a.normal_source].some(x=>x?.includes("fallback")))return {status:502,body:{...out.body,ok:false,error:(a.warnings||[]).join(' / ')||'扫描或发卡不完整，请检查登录及权限'}}
  }
  return out
 }finally{busy=''}
}
const releaseVersion='__RELEASE_VERSION__'
const releaseNotes="__RELEASE_NOTES__"
function updateDetails(state){
 let pendingNotes='',pending=state.pending
 if(state.pending){
  try{
   const pkg=decodePackage(fs.readFileSync('data/updates/pending.json'))
   if(['RC8.'+pkg.serial,pkg.version].includes(state.pending)){
    pending=pkg.version||state.pending
    pendingNotes=pkg.notes||''
   }
  }catch{}
 }
 const message=state.message==='已更新至 '+state.version?'已更新至 '+releaseVersion:state.message
 return {...state,version:releaseVersion,pending,message,releaseNotes,pendingNotes}
}
async function setup(b){
 const a=b.op
 if(['updateInfo','updateCheck','updateOff'].includes(a))return updateDetails(await cloudUpdate(a,a==='updateCheck'?b.githubToken:''))
 if(a==='feishuStatus')return {link,cli,job,cliBusy,starting,scan:scanStatus()}
 if(a==='info'){
  const v=await vault('info'),c=cfg(),oe=await pages(19223),nd=await pages(19222)
  const ids=new Set()
  for(const page of oe){
   try{
    const u=new URL(page.url)
    if(u.origin!=='https://business.oceanengine.com')continue
    const id=u.searchParams.get('ebpid')||u.searchParams.get('ebpId')
    if(/^\d{5,30}$/.test(id))ids.add(id)
   }catch{}
  }
  return {...v,recovered,detectedId:ids.size===1?[...ids][0]:'',ebpId:c.ebpId,ownerNoteKeyword:c.ownerNoteKeyword,cardReceiveId:c.cardReceiveId,link,job,cli,busy,browser:browser?.split('\\').pop()||'未检测到',oe:oe.some(p=>p.url?.startsWith('https://business.oceanengine.com/ebp/')),nodj:nd.some(p=>p.url?.startsWith('https://nodj.youmanvideo.com/'))}
 }
 if(a==='findDashboards'||a==='pickDashboard')return vault(a)
 if(a==='followToken'||a==='manualToken'){
  if(ws||timer||busy||starting||cliBusy)fail('切换授权来源前请先停止监听和定时扫描，等待当前操作完成')
  if(a==='followToken'&&(typeof b.oeFollow!=='string'||!b.oeFollow||b.oeFollow.length>1024))fail('请填写 DramaRunOnly 正在更新的授权文件完整路径')
  return vault(a,{oeFollow:b.oeFollow})
 }
 if(a==='exchange'){
  if(ws||timer||busy)fail('请先停止监听及定时扫描')
  if(!/^\d+$/.test(b.oeApp)||!b.code||!b.oeSecret)fail('请填写巨量应用 ID、Secret 和授权码')
  return vault(a,b)
 }
 if(a==='save'){
  if(ws||starting||cliBusy||timer||busy)fail('请先停止监听和定时扫描，等待当前操作完成')
  for(const [k,re] of Object.entries({ebpId:/^\d{5,30}$/,cardReceiveId:/^oc_[a-zA-Z0-9_-]+$/,operator:/^ou_[a-zA-Z0-9_-]+$/,appId:/^cli_[a-zA-Z0-9_-]+$/}))if(b[k]&&!re.test(b[k]))fail('请检查 '+k+' 的格式')
  if(b.ownerNoteKeyword&&b.ownerNoteKeyword.length>80)fail('负责人关键词过长')
  const old=cfg()
  if(['ownerNoteKeyword','ebpId'].some(k=>old[k]&&b[k]&&old[k]!==b[k])&&fs.existsSync('data/runtime/potential_raise/latest.json'))fail('已有扫描数据，更换负责人或组织请另解压一份，避免混用历史记录。')
  await vault(a,b)
  const v={};for(const k of ['cardReceiveId','ebpId','ownerNoteKeyword'])if(b[k])v[k]=b[k]
  if(v.ownerNoteKeyword!==undefined||v.ebpId!==undefined)fs.rmSync("data/runtime/potential_raise/nodj_auth_cache.bin",{force:true})
  update(v);recovered=false;return {message:'已保存到本机。点击对应的验证按钮检查授权。'}
 }
 if(['testBot','testNodj','testToken'].includes(a))return vault(a)
 if(a==='oe'||a==='nodj')return login(a)
 if(a==='listen')return listen(b.retry)
 if(a==='disconnect'){if(starting)fail('正在验证机器人，请稍后停止');if(timer)fail('请先停用定时扫描');stopWS();return {message:'已停止监听'}}
 if(a==='profile'||a==='lark')return setupTable(a==='lark')
 if(a==='schedule'){
  if(link!=='已连接')fail('请先连接飞书')
  const mins=Number(b.mins);if(!(mins>=5&&mins<=1440))fail('间隔应为 5 至 1440 分钟')
  clearInterval(timer);job='每 '+mins+' 分钟扫描并发卡'
  timer=setInterval(()=>{
   job='每 '+mins+' 分钟扫描并发卡'
   try{if(!cfg().enabled)fail('扫描配置已停用');beginScan('定时')}
   catch(e){job+=' · 本轮跳过，'+e.message}
  },mins*60000)
  return {message:job}
 }
 if(a==='stop'){clearInterval(timer);timer=null;job='未启用';return {message:'定时扫描已停止'}}
 if(a==='pushStart')return beginScan('手动')
 if(a==='push')return (await execute('scan',{confirmed:true,live:true})).body
 if(a==='exit'){if(busy||cliBusy)fail('有操作正在执行');stopWS();setTimeout(()=>process.exit(),350);return {message:'已退出，可以关闭页面'}}
 fail('未知操作')
}
async function handler(r,res,u){
 if(r.headers.host!==host+':'+port||!ready)fail('服务未就绪')
 const path=u.pathname.replace(/^\/p\/potential-raise\/api\//,'/api/')
 if(r.method==='GET'){
  const assets={'/':'guide.html','/p/potential-raise/':'potential-raise.html','/p/potential-raise':'potential-raise.html','/subpage.js':'subpage.js','/subpage.css':'subpage.css','/v2-theme.css':'v2-theme.css'}
  if(Object.hasOwn(assets,path)){const f=assets[path];return reply(res,ui[f],200,f.endsWith('js')?'text/javascript':f.endsWith('css')?'text/css':'text/html')}
  if(path==='/health')return reply(res,{ok:true,service:'RaiseKit',version:releaseVersion,launcher:['rc87','rc87feishu','rc88','rc89scan','rc891'].includes(process.env.RAISE_LAUNCHER_ID)?process.env.RAISE_LAUNCHER_ID:'legacy'})
  if(path===prefix+'status'){cfg();return reply(res,await board.readPotentialRaiseSnapshot())}
  if(path===prefix+'archive/list'||path===prefix+'archive/stats')return reply(res,await (path.endsWith('list')?board.readPotentialRaiseArchiveList:board.readPotentialRaiseArchiveStats)(Object.fromEntries(u.searchParams)))
 }else if(r.method==='POST'&&r.headers.origin===origin&&r.headers['content-type']?.startsWith('application/json')){
  const b=await body(r)
  if(path==='/setup')return reply(res,{ok:true,...await setup(b)})
  if(path.startsWith(prefix)){const result=await execute(path.slice(prefix.length),b);return reply(res,result.body,result.status)}
 }
 reply(res,{ok:false,error:'请使用本机引导页'},403)
}
for(;;){
 try{await start(handler,port);break}
 catch(err){
  if(!['EADDRINUSE','EACCES'].includes(err.code))throw err
  if(port===19976)throw Error('本机 19971 到 19976 端口均不可用，请检查占用情况')
  console.log('本机端口 '+port+' 不可用，尝试 '+(++port))
  origin='http://'+host+':'+port
 }
}
process.env.RAISE_CONSOLE_ORIGIN=origin
db=sql.initDatabase(resolve('data/raise.sqlite')).db
ready=true
process.send?.('ready')
startChecks()
console.log('潜力起量  |  '+origin+'  请保留此窗口，退出请使用引导页。')
if(!process.argv.includes('--test'))spawn('rundll32.exe',['url.dll,FileProtocolHandler',origin],{windowsHide:true})
process.on('disconnect',()=>{stopWS();process.exit()})
process.on('SIGINT',()=>{stopWS();process.exit()})

