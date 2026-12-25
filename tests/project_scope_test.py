import sys,json,tempfile
from pathlib import Path
from contextlib import ExitStack
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"lines/03-roi3-global"))
from potential_raise import runner as r, config as cfg, matcher, callback, archive, collector

def test_scope():
    assert not collector.invalid_token_response(40105,{"message":"项目权限不足"})
    assert collector.invalid_token_response(40105,{"message":"access_token 无效"})
    config=dict(cfg.DEFAULTS,ownerNoteKeyword="demo",ebpId="12345",potentialDayThreshold=2000)
    def accounts(line,**kw):
        return dict(accounts=[dict(advertiser_id=x) for x in (["11","22","33","44"] if line=="universal" else ["22"])],source="ebp_9223_"+line+"_live")
    def scan(items,day,token,line,**kw):
        if line=="normal":return [],[dict(advertiser_id="22",line=line,error="code=40105")]
        return [dict(advertiser_id=a,material_id="700",material_name="剧名-素材",line=line,cost_today=3000) for a in ("11","22")],[]
    projects=[dict(advertiser_id=a,project_id="P"+a,origin_name="剧名") for a in ["11","22","33","44","55"]]
    def materials(aid,*args,**kwargs):
        if aid=="44":raise RuntimeError("project error")
        return [dict(material_id="700",material_name="剧名-素材")]
    def active(aid,*args,**kwargs):
        return [],"error" if aid=="33" else "official"
    with tempfile.TemporaryDirectory() as tmp,ExitStack() as ctx:
        ctx.enter_context(patch.dict(sys.modules,{"oe_global_monitor":object()}))
        root=Path(tmp)
        def stub(module,key,**kw):
            return ctx.enter_context(patch.object(module,key,**kw))
        stub(cfg,"RUNTIME_DIR",new=root)
        stub(cfg,"LATEST_REPORT_PATH",new=root/"latest.json")
        stub(cfg,"load_live_config",return_value=config)
        stub(r,"ensure_9223_ready",return_value={"logged_in":True})
        stub(r,"read_primary_access_token",return_value="demo")
        stub(r,"fetch_spending_accounts_9223",side_effect=accounts)
        stub(r,"scan_org_materials_gmv",side_effect=scan)
        stub(r,"load_pending_batches",return_value={})
        stub(r,"load_cooldowns",return_value={})
        stub(r,"_collect_in_flight_project_ids",return_value=(set(),set()))
        stub(r,"fetch_active_raise_tasks",side_effect=active)
        stub(r,"save_snapshots",side_effect=AssertionError("partial snapshot"))
        stub(r,"_send_drama_card",side_effect=AssertionError("no send"))
        stub(r.ebp_guard,"check",return_value=None)
        stub(matcher,"get_cached_nodj_headers",return_value=({},False))
        stub(matcher,"fetch_nodj_roi3_projects_by_drama",return_value=projects)
        stub(matcher,"fetch_nodj_project_metrics_map",return_value={})
        stub(matcher,"fetch_project_video_materials",side_effect=materials)
        stub(archive,"fetch_project_delete_quota_map",return_value={})
        stub(archive,"fetch_drama_history_profiles",return_value={})
        stub(collector,"extract_drama_name",return_value="剧名")
        report=r.run_once(web=True)
        assert report["partial"] and report["project_scoped"] and report["web_count"]==1,report
        assert not (root/"latest.json").exists()
        assert report["potential_materials"][0]["org_cost_today"]==3000
        assert {p["project_id"] for p in report["blocked_projects"]}=={"P22","P33","P44","P55"}
        web=json.loads((root/"web-drafts.json").read_text("utf8"))
        draft=web["drafts"][0]
        assert [t["project_id"] for t in draft["bundle"]["targets"]]==["P11"]
        def check(pid):
            return callback.resolve_web_draft(draft["ticket"],"console","potential_batch_confirm",[pid],["700"],dict(budget=300,hours=3,adjust_material_switch="OFF"))
        assert check("P11") and not check("P22")
        r.record("preview.json",dict(report,verified_accounts=[]))
        assert not check("P11")
        r.record("preview.json",dict(report,generated_at="2099-01-01"))
        assert not check("P11")
        r.fetch_spending_accounts_9223.side_effect=lambda **kw:dict(accounts(**kw),source="cache_fallback")
        result=r.run_once(web=True)
        assert not result["project_scoped"] and not json.loads((root/"web-drafts.json").read_text("utf8"))
        r.fetch_spending_accounts_9223.side_effect=accounts
        result=r.run_once(live=True,confirmed=True)
        assert not result["project_scoped"] and not result["sent_cards"]
        r.fetch_spending_accounts_9223.side_effect=lambda **kw: accounts(**kw) if kw["line"]=="universal" else (_ for _ in ()).throw(RuntimeError("missing list"))
        result=r.run_once(web=True)
        assert not result["project_scoped"] and not json.loads((root/"web-drafts.json").read_text("utf8"))
        r.fetch_spending_accounts_9223.side_effect=accounts
        matcher.get_cached_nodj_headers.side_effect=RuntimeError("offline")
        result=r.run_once(web=True)
        assert not result["project_scoped"] and not json.loads((root/"web-drafts.json").read_text("utf8"))
    print("PASS mixed accounts, cross-line failure, project errors, selected IDs, stale scans, cache, no dispatch")
if __name__=="__main__":test_scope()
