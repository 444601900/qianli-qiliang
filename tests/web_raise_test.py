import sys, json, tempfile
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"lines/03-roi3-global"))
from potential_raise import callback, collector, runner, config as cfg

def test_web():
    now = collector.beijing_now()
    config = dict(cfg.DEFAULTS, ebpId="test", ownerNoteKeyword="demo")
    mats = [{"material_id": "m1"}, {"material_id": "m2"}]
    bundle = dict(push_eligible=True, drama_name="demo", potential_materials=mats,
                  targets=[dict(project_id="p", materials=mats)])
    report = dict(ok=True, generated_at=now.isoformat(), mode="web", partial=False,
                  scan_errors_count=0, drama_bundles=[bundle])
    assert not runner.web_drafts(dict(report, partial=True), config, now)
    assert not runner.web_drafts(dict(report, mode="live"), config, now)
    drafts = runner.web_drafts(report, config, now)
    ticket = drafts[0]["ticket"]
    with tempfile.TemporaryDirectory() as tmp, patch.object(cfg,"RUNTIME_DIR",Path(tmp)), patch.object(cfg,"LATEST_REPORT_PATH",Path(tmp)/"latest.json"), patch.object(cfg,"load_live_config",return_value=config):
        runner.record("latest.json",report)
        web = dict(drafts=drafts, at=now.isoformat(), org="test", owner="demo")
        runner.record("web-drafts.json",web)
        path=Path(tmp)/"pending.json"
        def submit(source="console", mids=None):
            return callback.handle_potential_batch_action({},dict(action="potential_batch_confirm",ticket=ticket),
                selected_project_ids=["p"],selected_material_ids=mids or ["m1"],path=path,
                raise_options_override=dict(adjust_material_switch="OFF",budget="300",hours="3"),
                source=source,spawn_worker=False)
        assert not submit("feishu")["ok"]
        assert not submit(mids=["unknown"])["ok"]
        runner.record("web-drafts.json",dict(web,owner="other"))
        assert not submit()["ok"]
        runner.record("web-drafts.json",dict(web,drafts=[dict(drafts[0],expires_at=now.isoformat())]))
        assert not submit()["ok"]
        runner.record("web-drafts.json",web)
        assert not path.exists()
        result=submit()
        assert result["ok"],result
        assert not submit()["ok"]
        entry=json.loads(path.read_text("utf8"))["batches"][ticket]
        assert entry["status"]=="processing" and entry["bundle"]["targets"][0]["materials"]==mats[:1]
        assert not entry["message_id"]
        runner.record("web-drafts.json",{})
        assert not callback.resolve_web_draft(ticket,"console","potential_batch_cancel",None,None,None)
    exc=collector.report_error(dict(code=40105,message="权限不足 Token abc123456789",request_id="demo_123"))
    err=dict(error=str(exc),line="normal",advertiser_id="123456789")
    groups=runner.diagnose_reports([err,err,dict(err,line="universal")])
    assert [x["count"] for x in groups]==[2,1] and groups[0]["sample"]=="6789"
    assert "40105" in str(groups) and "demo_123" in str(groups) and "123456789" not in str(groups)
    print("PASS web drafts, invalidation, scope, selection, duplicate, diagnostics")

if __name__=="__main__":
    test_web()
