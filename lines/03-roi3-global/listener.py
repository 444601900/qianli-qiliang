import lark_oapi as lark
from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse as Response
from vault import load
from potential_raise import callback,config
import sys,threading,os
from guard import guard
original=callback._run_batch_create
def execute(*a,**kw):
    with guard(900000):return original(*a,**kw)
callback._run_batch_create=execute
def watch():
    if not sys.stdin.readline():os._exit(0)
v=load()
def handle(data):
    try:
        with guard():return process(data)
    except RuntimeError:return Response({'toast':{'type':'warning','content':'正在执行其他操作，请稍后重试'}})
def process(data):
    try:
        e=data.event
        if not v.get('operator') or e.operator.open_id!=v['operator'] or e.context.open_chat_id!=config.load_live_config()['cardReceiveId']:raise ValueError()
        val=e.action.value
        b=callback.load_pending_batches(config.PENDING_BATCHES_PATH).get('batches',{}).get(val.get('ticket'),{})
        if not b or not e.context.open_message_id or b.get('message_id')!=e.context.open_message_id:raise ValueError()
        out=callback.handle_potential_batch_action({'token':e.token,'message_id':e.context.open_message_id,'form_value':e.action.form_value or {}},val) or {}
        r={'toast':out.get('toast') or {'type':'info','content':'请在看板查看结果'}}
        if out.get('card'):r['card']={'type':'raw','data':out['card']}
        return Response(r)
    except Exception:return Response({'toast':{'type':'error','content':'未确认执行，请核对群、操作者、卡片和看板记录'}})
connected=threading.Event()
class Client(lark.ws.Client):
    async def _connect(self):
        try:
            await super()._connect()
        except Exception as exc:
            code=getattr(exc,'code',None)
            print('KIT_ERROR',type(exc).__name__,code if isinstance(code,int) else 0,flush=True)
            raise
        if self._conn is not None:
            connected.set()
            print('KIT_CONNECTED',flush=True)
    async def _disconnect(self):
        if connected.is_set():
            connected.clear()
            print('KIT_DISCONNECTED',flush=True)
        await super()._disconnect()
if __name__=='__main__':
    threading.Thread(target=watch,daemon=True).start()
    if '--retry' in sys.argv:
        import retry
        def retry_connected():
            import time
            while True:
                connected.wait()
                time.sleep(1)
                if connected.is_set():
                    try:retry.tick()
                    except Exception:pass
        threading.Thread(target=retry_connected,daemon=True).start()
    h=lark.EventDispatcherHandler.builder('','').register_p2_card_action_trigger(handle).build()
    Client(v['appId'],v['appSecret'],event_handler=h,log_level=lark.LogLevel.ERROR).start()
