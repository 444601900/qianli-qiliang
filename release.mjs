import fs from 'node:fs'
import {execFileSync} from 'node:child_process'
import {generateKeyPairSync,sign,verify} from 'node:crypto'
import {gzipSync} from 'node:zlib'
import {join} from 'node:path'

process.chdir(import.meta.dirname)
const privateFile=join(process.env.LOCALAPPDATA,'DramaRaisePublisher','signing.bin')
const pub='launcher/public.pem'
const dp=(op,input)=>execFileSync('python',['launcher/protect.py',op],{input})
if(process.argv[2]==='--init'){
  if(fs.existsSync(pub)||fs.existsSync(privateFile))throw Error('Signing identity already exists')
  const key=generateKeyPairSync('ed25519')
  fs.mkdirSync(join(process.env.LOCALAPPDATA,'DramaRaisePublisher'),{recursive:true})
  fs.writeFileSync(privateFile,dp('seal',key.privateKey.export({type:'pkcs8',format:'pem'})),{flag:'wx'})
  fs.writeFileSync(pub,key.publicKey.export({type:'spki',format:'pem'}),{flag:'wx'})
  process.exit(0)
}
const git=(...args)=>execFileSync('git',args,{encoding:'utf8'})
const serial=Number(process.argv[2])
if(!Number.isSafeInteger(serial)||serial<2)throw Error('Usage: node release.mjs <increasing integer starting at 2>')
if(git('status','--porcelain').trim())throw Error('Commit reviewed source first')
const {version:tag,serial:expected}=JSON.parse(git('show','HEAD:version.json'))
if(serial!==expected||!/^RC\d+\.\d+(\.\d+)?$/.test(tag))throw Error('请核对 version.json 中的版本名和发布序号')
const sections=git('show','HEAD:CHANGELOG.md').split('## '+tag+'\n')
const notes=sections.length===2?sections[1].split('\n## ')[0].trim():''
if(!/^- \S/.test(notes))throw Error('请在 CHANGELOG.md 中填写 '+tag+' 本次更新内容')
const files={}
for(const name of JSON.parse(git('show','HEAD:module.json'))){
  const data=git('show','HEAD:'+name).replaceAll('__RELEASE_VERSION__',tag)
  if(name.endsWith('.py'))execFileSync('python',['-c','import sys;compile(sys.stdin.buffer.read(),"module","exec")'],{input:data})
  if(name.endsWith('.mjs')||name.endsWith('.js'))execFileSync(process.execPath,['--input-type=module','--check'],{input:data})
  files[name]=name==='app.mjs'?data.replace('"__RELEASE_NOTES__"',()=>JSON.stringify(notes)):data
}
const commit=git('rev-parse','HEAD').trim()
const payload=gzipSync(JSON.stringify({format:1,serial,version:tag,commit,notes,files}))
const signature=sign(null,payload,dp('open',fs.readFileSync(privateFile)))
if(!verify(null,payload,fs.readFileSync(pub),signature))throw Error('Wrong publisher')
if(fs.existsSync('channel.json')){
  const old=JSON.parse(fs.readFileSync('channel.json'))
  if(!(serial>old.serial))throw Error('Version must increase')
}
const channel=JSON.stringify({serial,version:tag,signature:signature.toString('base64'),payload:payload.toString('base64')})
if(channel.length>950000)throw Error('Package too large')
fs.writeFileSync('channel.json',channel+'\n')
console.log('Signed '+tag,commit)
if(process.argv[3]==='--push'){
  if(git('branch','--show-current').trim()!=='main'||git('remote','get-url','origin').trim()!=='https://github.com/444601900/qianli-qiliang.git')throw Error('Check branch and origin before publishing')
  git('add','--','channel.json')
  git('commit','-m','Publish signed '+tag,'--','channel.json')
  git('push','origin','main')
  execFileSync('gh',['release','create',tag,'--target',git('rev-parse','HEAD').trim(),'--title','潜力起量独立模块 '+tag,'--prerelease','--notes-file','-'],{input:notes,stdio:['pipe','inherit','inherit']})
}
