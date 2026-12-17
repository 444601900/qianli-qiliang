"""One persistent cooldown for both EBP account-list routes."""
import json
import time
from . import config as cfg

class Limited(RuntimeError):
    pass

def read():
    path = cfg.RUNTIME_DIR / "ebp-control.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text("utf8"))

def store(state):
    path = cfg.RUNTIME_DIR / "ebp-control.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), "utf8")
    tmp.replace(path)

def check():
    state = read()
    if state.get("until", 0) > time.time():
        raise Limited(state["message"])

def limited(line, page, retry=0):
    now = time.time()
    old = read()
    count = old.get("count", 0) + 1 if now-old.get("at", 0)<7200 else 1
    delay = max([300,600,1200,1800][min(count,4)-1],retry)
    name = "全域" if line=="universal" else "常规"
    message = f"巨量工作台限制了{name}账户列表第 {page} 页的查询频率。本轮已停止，未发起量卡。"
    store(dict(at=now, until=now+delay, count=count, message=message))
    raise Limited(message)

def complete():
    if read():
        store({})
