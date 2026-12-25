import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import assert from 'node:assert/strict'
import {readPotentialRaiseSnapshot} from '../console/potential-raise-board.mjs'
const repoRoot=fs.mkdtempSync(path.join(os.tmpdir(),'raise-board-test-'))
const dir=path.join(repoRoot,'data/runtime/potential_raise')
fs.mkdirSync(dir,{recursive:true})
fs.mkdirSync(path.join(repoRoot,'config'))
const write=(name,data)=>fs.writeFileSync(path.join(dir,name+'.json'),JSON.stringify(data))
fs.writeFileSync(path.join(repoRoot,'config/potential-raise.json'),JSON.stringify({ownerNoteKeyword:'demo',ebpId:'test'}))
const at=new Date().toISOString()
const draft={kind:'web',status:'pending',ticket:'web-demo',expires_at:new Date(Date.now()+60000).toISOString(),bundle:{targets:[],potential_materials:[]}}
const snapshot=()=>readPotentialRaiseSnapshot({repoRoot,retryQueuePath:path.join(dir,'retry.json'),probe9223Fn:async()=>({}),fetcher:async()=>new Response('{}')})
write('latest',{mode:'web',partial:false,generated_at:at})
write('web-drafts',{org:'test',owner:'demo',at,drafts:[draft]})
write('report-diagnostics',{groups:[{error:'40105'}]})
let v=await snapshot()
assert.equal(v.pendingBatches[0]?.ticket,draft.ticket)
assert.equal(v.summary.pendingBatchesCount,1)
assert.equal(v.reportDiagnostics.groups[0].error,'40105')
write('pending_batches',{batches:{'web-demo':{...draft,status:'confirmed'}}})
assert.equal((await snapshot()).pendingBatches.length,0)
write('pending_batches',{batches:{card:{...draft,kind:'card',ticket:'card'}}})
assert.equal((await snapshot()).pendingBatches.length,2)
write('preview',{partial:true,generated_at:new Date(Date.now()+10000).toISOString()})
assert.deepEqual((await snapshot()).pendingBatches.map(b=>b.ticket),['card'])
const when=new Date(Date.now()+15000).toISOString()
const scoped={mode:'web',ok:true,partial:true,project_scoped:true,scan_errors_count:1,generated_at:when,
  verified_accounts:['11','33'],failed_accounts:['22'],blocked_projects:[{project_id:'P33',reason:'素材读取失败'}]}
const drafts=['11','22','33','44'].map(id=>({...draft,ticket:'web-'+id,bundle:{targets:[{advertiser_id:id,project_id:'P'+id}]}}))
write('preview',scoped)
write('web-drafts',{at:when,org:'test',owner:'demo',drafts,scoped:true})
v=await snapshot()
assert.deepEqual(v.pendingBatches.map(b=>b.ticket),['web-11','card'])
assert.equal(v.manualScan.preview,false)
assert.equal(v.manualScan.projectScoped,true)
assert.equal(v.manualScan.blockedProjects[0].project_id,'P33')
write('preview',{...scoped,generated_at:new Date(Date.now()+20000).toISOString()})
assert.deepEqual((await snapshot()).pendingBatches.map(b=>b.ticket),['card'])
console.log('PASS web + Feishu, consumed, preview, diagnostics, mixed accounts and stale drafts')
