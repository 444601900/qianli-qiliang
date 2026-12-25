from pathlib import Path
import json,sys,tempfile,time,io
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"lines"/"03-roi3-global"))
import vault
from potential_raise import collector as c

def rejected(f):
    try:f()
    except RuntimeError:return
    raise AssertionError("expected rejection")

def test_follow():
    with tempfile.TemporaryDirectory() as d, patch.object(vault,"path",Path(d)/"test.bin"):
        source=Path(d)/"新建文件夹"/"DramaRunOnly"/"local"/"state"/"oe_token.json"
        source.parent.mkdir(parents=True)
        def write(token):
            tmp=source.with_suffix(".tmp")
            tmp.write_text(json.dumps(dict(access_token=token,accessToken=token,refresh_token="never-copy",expires_at=time.time()+86400)),"utf-8-sig")
            tmp.replace(source)
        v={"accessToken":"old-manual"}
        write("first-test")
        before=source.read_bytes()
        def dashboard(base):
            for item in ["run/oe_token.py","local/run_dashboard.mjs"]:
                f=base/item
                f.parent.mkdir(exist_ok=True,parents=True)
                f.write_text("test")
        assert not vault.find_dashboards([Path(d)])["candidates"]
        dashboard(source.parents[2])
        with patch.object(Path,"open",side_effect=AssertionError("should read metadata only")):
            found=vault.find_dashboards([Path(d),Path(d)])
        assert len(found["candidates"])==1 and found["candidates"][0]["path"]==str(source)
        assert not found["limited"] and "first-test" not in str(found)
        other=Path(d)/"另一份"/"DramaRunOnly"
        dashboard(other)
        dst=other/"local/state/oe_token.json"
        dst.parent.mkdir()
        dst.write_bytes(before)
        vault.os.utime(dst,(time.time()+60,time.time()+60))
        assert [r["path"] for r in vault.find_dashboards([Path(d)])["candidates"]]==[str(dst),str(source)]
        assert vault.find_dashboards([Path(d)],limit=1)["limited"]
        assert len(vault.find_dashboards([other])["candidates"])==1
        vault.set_source(v,"followToken",{"oeFollow":str(source)})
        assert vault.load()=={"accessToken":"old-manual","oeFollow":str(source)}
        assert "first-test" not in str(vault.source_info(v))
        assert c.read_primary_access_token()=="first-test"
        assert source.read_bytes()==before
        rejected(lambda:vault.source_path(Path(d)/"oe_token.json"))
        rejected(lambda:vault.source_path(r"\\server\share\local\state\oe_token.json"))
        hits=[]
        def mock(req,**kw):
            sent=req.get_header("Access-token")
            hits.append((req.get_method(),sent))
            if sent=="first-test":write("rotated-test")
            return io.BytesIO(json.dumps({"code":0 if sent=="rotated-test" else 40105,"message":"Access Token 无效"}).encode())
        with patch.object(c.urllib.request,"urlopen",mock),patch.object(c,"_throttle"):
            assert c.oe_api_get("/test",{},"first-test")["code"]==0
            assert hits==[("GET","first-test"),("GET","rotated-test")]
            write("first-test")
            rejected(lambda:c.oe_api_post("/test",{},"old-manual"))
            assert hits[2:]==[("POST","first-test")]
            assert c.oe_api_get("/test",{},"old-manual")["code"]==0
            write("bad-test")
            rejected(lambda:c.oe_api_get("/test",{},"old-manual"))
            rejected(lambda:c.oe_api_get("/test",{},"old-manual"))
            assert len(hits)==5
            source.write_text('{"accessToken":"test","expires_at":"2000-01-01 12:00:00"}')
            assert not vault.source_info(v)["token"]
            rejected(c.read_primary_access_token)
            source.write_text("broken")
            rejected(c.read_primary_access_token)
            source.unlink()
            rejected(c.read_primary_access_token)
            vault.set_source(v,"manualToken",{})
            assert c.read_primary_access_token()=="old-manual"
            assert vault.expiry(1900000000000)==vault.expiry(1900000000)
        c._rejected_token=None
    print("PASS source binding, DPAPI, atomic rotation, one GET retry, no POST replay, expiry and manual recovery")
if __name__=="__main__":test_follow()
