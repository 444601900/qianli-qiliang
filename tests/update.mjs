import assert from 'node:assert/strict'
import fs from 'node:fs'
import {join} from 'node:path'
import {pathToFileURL} from 'node:url'
import {generateKeyPairSync,sign} from 'node:crypto'
import {gzipSync} from 'node:zlib'
import {execFileSync} from 'node:child_process'

// Run against a disposable extraction of the built package only.
const root=fs.mkdtempSync(join(process.cwd(),'rc8-check-'))
try{
  for(const d of ['launcher','data/updates','config','runtime'])fs.mkdirSync(join(root,d),{recursive:true})
  for(const name of ['bootstrap.mjs','protect.py'])fs.copyFileSync('launcher/'+name,join(root,'launcher',name))
  const keys=generateKeyPairSync('ed25519')
  fs.writeFileSync(join(root,'launcher/public.pem'),keys.publicKey.export({type:'spki',format:'pem'}))
  const app="process.send('ready');setTimeout(()=>process.exit(),100)"
  const base={format:1,serial:1,files:{'app.mjs':app},terms:[]}
  fs.writeFileSync(join(root,'launcher/base.json'),JSON.stringify(base))
  const config=join(root,'config/potential-raise.json')
  fs.writeFileSync(config,'preserved')
  const pending=join(root,'data/updates/pending.json')
  const active=join(root,'data/updates/active.json')
  const module=join(root,'launcher/bootstrap.mjs')
  const {decode}=await import(pathToFileURL(module))
  function signed(serial,files){
    const data=gzipSync(JSON.stringify({format:1,commit:'a'.repeat(40),serial,files}))
    return JSON.stringify({serial,payload:data.toString('base64'),signature:sign(null,data,keys.privateKey).toString('base64')})
  }
  const good=signed(2,{'app.mjs':app+'//v2'})
  const bad=JSON.parse(good)
  bad.signature=Buffer.alloc(64).toString('base64')
  assert.throws(()=>decode(JSON.stringify(bad)),/signature/)
  assert.throws(()=>decode(signed(3,{'../config/evil':'x'})),/format/)
  const run=()=>execFileSync(process.execPath,[module,'--test'],{cwd:root,timeout:10000})
  if(fs.existsSync('runtime/python.exe')){
    fs.rmdirSync(join(root,'runtime'))
    fs.symlinkSync(join(process.cwd(),'runtime'),join(root,'runtime'),'junction')
    const {update}=await import(pathToFileURL(module))
    const key='github_pat_'+'a'.repeat(40)
    global.fetch=async(url,opts)=>{
      assert.equal(opts.headers.Authorization,'Bearer '+key)
      assert.equal(opts.redirect,'error')
      return new Response(good)
    }
    const v=await update('updateCheck',key)
    assert.equal(v.pending,'RC8.2',v.message)
    assert.equal(fs.readFileSync(join(root,'data/updates/github.bin')).includes(key),false)
    assert.equal((await update('updateCheck')).configured,true)
    global.fetch=async()=>new Response('',{status:403})
    assert.match((await update('updateCheck')).message,/403/)
    await update('updateOff')
    assert.equal(fs.existsSync(pending),false)
    assert.equal(fs.existsSync(join(root,'data/updates/github.bin')),false)
    fs.unlinkSync(join(root,'runtime'))
    console.log('PASS mock download, DPAPI, 403, disable')
  }
  fs.writeFileSync(pending,good)
  run()
  assert.equal(fs.readFileSync(active,'utf8'),good)
  fs.writeFileSync(pending,signed(3,{'app.mjs':'process.exit(1)'}))
  run()
  assert.equal(fs.readFileSync(join(root,'app.mjs'),'utf8'),app+'//v2')
  assert.equal(fs.readFileSync(active,'utf8'),good)
  assert.equal(fs.existsSync(pending),false)
  fs.writeFileSync(pending,JSON.stringify(bad))
  run()
  assert.equal(fs.readFileSync(config,'utf8'),'preserved')
  assert.equal(fs.readFileSync(active,'utf8'),good)
  console.log('PASS signature, path allowlist, promotion, startup rollback, corrupt pending, config preservation')
}finally{fs.rmSync(root,{recursive:true,force:true})}
