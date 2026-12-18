import fs from 'node:fs'
import {join,resolve} from 'node:path'
import {fork,execFile,execFileSync} from 'node:child_process'
import {randomUUID,verify} from 'node:crypto'
import {gunzipSync} from 'node:zlib'

const root=resolve(import.meta.dirname,'..')
const base=JSON.parse(fs.readFileSync(join(root,'launcher/base.json')))
const pub=fs.readFileSync(join(root,'launcher/public.pem'))
const dir=join(root,'data','updates')
const active=join(dir,'active.json'),pending=join(dir,'pending.json'),secret=join(dir,'github.bin')
const enabled=join(dir,'auto.flag')
const configured=()=>fs.existsSync(enabled)||fs.existsSync(secret)
const rejected=join(dir,'rejected.txt')
const endpoint='https://api.github.com/repos/444601900/qianli-qiliang/contents/channel.json?ref=main'
const label=n=>'RC8.'+n

function write(file,data){
  const tmp=file+'.'+randomUUID()
  try{
    fs.writeFileSync(tmp,data,{flag:'wx',flush:true})
    fs.renameSync(tmp,file)
  }finally{fs.rmSync(tmp,{force:true})}
}
export function decode(raw){
  if(raw.length>1000000)throw Error('size')
  const envelope=JSON.parse(raw)
  const bytes=Buffer.from(envelope.payload,'base64')
  if(!verify(null,bytes,pub,Buffer.from(envelope.signature,'base64')))throw Error('signature')
  const p=JSON.parse(gunzipSync(bytes,{maxOutputLength:4000000}))
  if(p.format!==1||!Number.isSafeInteger(p.serial)||p.serial<=1||p.serial!==envelope.serial||
     !/^[0-9a-f]{40}$/.test(p.commit)||Object.keys(p.files).length!==Object.keys(base.files).length||
     Object.keys(base.files).some(k=>!Object.hasOwn(p.files,k)||typeof p.files[k]!=='string'))throw Error('format')
  return p
}
function read(file){
  try{return decode(fs.readFileSync(file))}catch{return null}
}
function install(pkg){
  // Only write paths pinned by the local EXE. Remote paths never reach the filesystem.
  for(const name of Object.keys(base.files)){
    const file=join(root,name)
    let body=pkg.files[name].replace(/__RC7_LOCAL_(\d+)__/g,(_,i)=>{
      if(!base.terms[i])throw Error('缺少本地预设')
      return base.terms[i]
    })
    fs.mkdirSync(join(file,'..'),{recursive:true})
    for(let parent=join(file,'..');parent!==root;parent=join(parent,'..')){
      if(fs.lstatSync(parent).isSymbolicLink())throw Error('程序目录包含链接')
    }
    if(fs.existsSync(file)&&!fs.lstatSync(file).isSymbolicLink()&&fs.readFileSync(file,'utf8')===body)continue
    write(file,body)
  }
}
function protect(op,input){
  return execFileSync(join(root,'runtime/python.exe'),['-B',join(root,'launcher/protect.py'),op],
    {input,windowsHide:true,timeout:5000,stdio:['pipe','pipe','ignore']})
}
function systemDownload(key){
  return new Promise((ok,no)=>{
    const script=`
$ErrorActionPreference='Stop'
try {
  $r=[Net.HttpWebRequest]::Create('${endpoint}')
  $r.AllowAutoRedirect=$false
  $r.UserAgent='RaiseKit-RC8'
  $r.Accept='application/vnd.github.raw+json'
  $key=[Console]::ReadLine()
  if($key){$r.Headers['Authorization']='Bearer '+$key}
  $res=$r.GetResponse()
  if([int]$res.StatusCode -ne 200){exit 1}
  $res.GetResponseStream().CopyTo([Console]::OpenStandardOutput())
} catch [Net.WebException] {if($_.Exception.Response){exit ([int]$_.Exception.Response.StatusCode)};exit 1}
`
    const proc=execFile(join(process.env.SystemRoot,'System32/WindowsPowerShell/v1.0/powershell.exe'),
      ['-NoProfile','-NonInteractive','-Command',script],
      {encoding:'buffer',maxBuffer:1000000,timeout:20000,windowsHide:true},
      (err,out)=>{
        if(!err)return ok(new Response(out))
        if(err.code>=400&&err.code<=599)return ok(new Response(null,{status:err.code}))
        no(err)
      })
    proc.stdin.on('error',()=>{})
    proc.stdin.end(key+'\n')
  })
}
let checking=false
let result=process.env.RAISE_UPDATE_NOTE||''
const current=Number(process.env.RAISE_SERIAL||1)
export function status(){
  const pkg=read(pending)
  const next=pkg?.serial
  return {version:label(current),configured:configured(),checking,
    pending:next>current?(pkg.version||label(next)):'',message:result}
}
export async function update(op,token=''){
  await perform(op,token)
  return status()
}
async function perform(op,token=''){
  if(op==='updateInfo'||checking)return status()
  if(op==='updateOff'){
    fs.rmSync(enabled,{force:true})
    fs.rmSync(secret,{force:true})
    fs.rmSync(pending,{force:true})
    result='已关闭更新并删除本机 GitHub 授权和待安装包'
    return status()
  }
  checking=true
  let stage="解密已保存令牌，请用原 Windows 用户或重新填写"
  try{
    const key=token||(fs.existsSync(secret)?protect('open',fs.readFileSync(secret)).toString():'')
    if(key&&!/^github_pat_[A-Za-z0-9_]{20,250}$/.test(key)){
      result='请使用 GitHub 细粒度令牌，公开仓库请留空'
      return
    }
    stage='连接 api.github.com，请检查网络或系统代理'
    const headers={Accept:'application/vnd.github.raw+json','User-Agent':'RaiseKit-RC8'}
    if(key)headers.Authorization='Bearer '+key
    const response=await fetch(endpoint,{redirect:'error',signal:AbortSignal.timeout(15000),headers})
      .catch(async err=>{
        try{return await systemDownload(key)}catch{throw err}
      })
    if(!response.ok){result='GitHub 返回 '+response.status+'，请检查仓库读取权限、令牌有效期和请求额度';return status()}
    const chunks=[]
    let size=0
    for await(const chunk of response.body){
      if((size+=chunk.length)>1000000)throw Error('size')
      chunks.push(chunk)
    }
    const raw=Buffer.concat(chunks)
    let pkg
    try{pkg=decode(raw)}catch{result='更新包签名或内容校验失败，已拒绝安装';return status()}
    if(token){
      stage='Windows 加密令牌'
      const sealed=protect('seal',Buffer.from(key))
      stage='写入本机授权'
      write(secret,sealed)
    }
    stage='保存自动检查设置'
    if(!fs.existsSync(enabled))write(enabled,'on')
    stage='写入待安装包'
    const highest=Math.max(current,read(pending)?.serial||0)
    if(fs.existsSync(rejected)&&fs.readFileSync(rejected,'utf8')===String(pkg.serial)){
      result='此版本曾启动失败，已暂停安装并等待更高版本'
    }else if(pkg.serial>highest){
      write(pending,raw)
      result='已验证并下载更新。完成当前操作后退出程序，再打开 RC8。'
    }else result=pkg.serial===highest?'已检查，暂无更新版本':'已忽略低版本更新包'
  }catch(err){
    const code=String(err.cause?.code||err.code||err.name)
    result='检查失败 · '+stage+'（'+(/^[A-Za-z0-9_]+$/.test(code)?code:'ERROR')+'）'
  }
  finally{checking=false}
  return status()
}
export function startChecks(){
  if(process.argv.includes('--test'))return
  const check=()=>{if(configured())void update('updateCheck')}
  setTimeout(check,1500).unref()
  setInterval(check,6*3600000).unref()
}

async function boot(pkg,note){
  install(pkg)
  const child=fork(join(root,'app.mjs'),process.argv.slice(2),{cwd:root,
    env:{...process.env,RAISE_SERIAL:String(pkg.serial),RAISE_UPDATE_NOTE:note}})
  const ready=await new Promise((ok,no)=>{
    const timer=setTimeout(()=>child.kill(),30000)
    child.once('error',no)
    child.once('exit',()=>{clearTimeout(timer);ok(false)})
    child.on('message',msg=>{if(msg==='ready'){clearTimeout(timer);ok(true)}})
  })
  if(!ready)throw Error('服务未就绪')
  return child
}
async function main(){
  fs.mkdirSync(dir,{recursive:true})
  if(process.argv.includes('--install-test'))return install(base)
  const saved=read(active)
  const last=saved?.serial>base.serial?saved:base
  const next=read(pending)
  let note='',child
  if(next&&next.serial>last.serial){
    try{
      child=await boot(next,'已更新至 '+(next.version||label(next.serial)))
    }catch{
      note='更新启动失败，已恢复 '+(last.version||label(last.serial))
      console.warn(note)
      try{write(rejected,String(next.serial))}catch{}
    }
    if(child){
      try{fs.renameSync(pending,active)}
      catch{console.warn('无法保存更新状态，下次启动将重新验证')}
    }
  }
  if(!child){
    if(fs.existsSync(pending)){
      if(!next)note='待安装包未通过校验，已保留当前版本'
      try{fs.rmSync(pending)}catch{}
    }
    child=await boot(last,note)
  }
  process.on('SIGINT',()=>child.kill('SIGINT'))
  process.on('SIGTERM',()=>child.kill())
  child.once('exit',code=>{process.exitCode=code??1})
}
if(resolve(process.argv[1])===import.meta.filename)await main()
