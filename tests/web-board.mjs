import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import assert from 'node:assert/strict'
import {EventEmitter} from 'node:events'
import {readPotentialRaiseSnapshot,handlePotentialRaiseWrite} from '../console/potential-raise-board.mjs'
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

// RC9.4 checks: live active conflict fusion (including ALL_MATERIALS), partial 60s short cache, 504 timeout hint, UI markers & inline script syntax
const bjNowMs=Date.now()+8*3600*1000
const bjToday=new Date(bjNowMs).toISOString().slice(0,10)
const futureEnd=new Date(bjNowMs+2*3600*1000).toISOString().slice(0,19).replace('T',' ')
const pastEnd=new Date(bjNowMs-2*3600*1000).toISOString().slice(0,19).replace('T',' ')
write('active_raise_cache',{
  ok:true,date:bjToday,generated_at:new Date().toISOString(),active_count:2,
  tasks:[
    {task_id:'T_MAT',project_id:'P_HEIZI',is_active:true,adjust_material_switch:'ON',raise_budget:2999,plan_end_time:futureEnd,status_label:'调控中',materials:[{material_id:'M1'}]},
    {task_id:'T_ALL',project_id:'P_ALL',is_active:true,adjust_material_switch:'OFF',raise_budget:128888,plan_end_time:futureEnd,status_label:'调控中',materials_type:'ALL_MATERIALS',materials:[]},
    {task_id:'T_END',project_id:'P_GUAGUA',is_active:false,plan_end_time:futureEnd,materials:[{material_id:'M1'}]},
    {task_id:'T_EXP',project_id:'P_YUJIE',is_active:true,plan_end_time:pastEnd,materials:[{material_id:'M1'}]},
  ],
})
write('pending_batches',{batches:{tk_conf:{
  ticket:'tk_conf',status:'pending',kind:'card',expires_at:new Date(Date.now()+60000).toISOString(),
  bundle:{drama_name:'冲突剧',potential_materials:[{material_id:'M1'}],targets:[
    {project_id:'P_HEIZI',active_conflict_material_ids:['M0'],materials:[{material_id:'M1'},{material_id:'M2'}]},
    {project_id:'P_ALL',materials:[{material_id:'M1'}]},
    {project_id:'P_GUAGUA',materials:[{material_id:'M1'}]},
    {project_id:'P_YUJIE',materials:[{material_id:'M1'}]},
  ]},
}}})
const vConf=await snapshot()
const tMap=Object.fromEntries(vConf.pendingBatches.find(b=>b.ticket==='tk_conf').bundle.targets.map(t=>[t.project_id,t]))
assert.deepEqual(tMap.P_HEIZI.active_conflict_material_ids.sort(),['M0','M1'])
assert.equal(tMap.P_HEIZI.active_all_materials,false)
assert.equal(tMap.P_ALL.active_all_materials,true)
assert.deepEqual(tMap.P_GUAGUA.active_conflict_material_ids,[])
assert.deepEqual(tMap.P_YUJIE.active_conflict_material_ids,[])

// Partial 60s short cache & 504 timeout hint
const rcDir=path.join(dir,'range_cache')
fs.mkdirSync(rcDir,{recursive:true})
fs.writeFileSync(path.join(rcDir,'2026-12-26_2026-12-26.json'),JSON.stringify({
  ok:true,generated_at:new Date(Date.now()-90*1000).toISOString(),start_date:'2026-12-26',end_date:'2026-12-26',
  partial:true,rate_limited_accounts:2,warnings:['账户 1 区间任务报表异常: code=40110'],tasks:[],
}))
let spawnCalls=0
const okSpawn=()=>{spawnCalls++;const ee=new EventEmitter();ee.stdout=new EventEmitter();ee.stderr=new EventEmitter();ee.kill=()=>{};setTimeout(()=>{ee.stdout.emit('data',Buffer.from(JSON.stringify({ok:true,start_date:'2026-12-26',end_date:'2026-12-26',partial:false,tasks:[]})+'\n'));ee.emit('close',0)},5);return ee}
const rRef=await handlePotentialRaiseWrite('/api/potential-raise/active/range',{startDate:'2026-12-26',endDate:'2026-12-26'},'shadow',{repoRoot,spawnFn:okSpawn})
assert.equal(rRef.status,200)
assert.equal(spawnCalls,1,'超过 60s 的残缺缓存不应锁定 30 分钟')
const hangSpawn=()=>{const ee=new EventEmitter();ee.stdout=new EventEmitter();ee.stderr=new EventEmitter();ee.kill=()=>{};return ee}
const rTo=await handlePotentialRaiseWrite('/api/potential-raise/active/range',{startDate:'2026-12-24',endDate:'2026-12-24'},'shadow',{repoRoot,spawnFn:hangSpawn,timeoutMs:40})
assert.equal(rTo.status,504)
assert.equal(rTo.body.timed_out,true)
assert.match(String(rTo.body.error||''),/查询超时.*40110/)

const prHtml=fs.readFileSync(path.resolve('console/public/potential-raise.html'),'utf8')
for(const mk of ['所选均在跑 · 不可选','全量在跑 · 不可选','仅新起','起量中：','pendingProjOverrides','js-retry-range']){
  assert.ok(prHtml.includes(mk),'missing marker: '+mk)
}
const inlineScripts=[...prHtml.matchAll(/<script(?:\s+[^>]*)?>([\s\S]*?)<\/script>/gi)].filter(m=>!/\bsrc\s*=/i.test(m[0].slice(0,m[0].indexOf('>')))).map(m=>m[1])
for(const code of inlineScripts){assert.doesNotThrow(()=>new Function(code))}
console.log('PASS RC9.4 conflict fusion, short cache, 504 timeout hint, UI markers and inline script syntax')
