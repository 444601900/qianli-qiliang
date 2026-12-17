import ctypes as c,contextlib,runpy,sys
k=c.windll.kernel32
k.CreateMutexW.restype=c.c_void_p
@contextlib.contextmanager
def guard(ms=0):
    h=c.c_void_p(k.CreateMutexW(None,False,'Local\\DramaPotentialRaiseKitV1'))
    if not h or k.WaitForSingleObject(h,ms) not in (0,128):
        if h:k.CloseHandle(h)
        raise RuntimeError('另一个操作正在处理，请稍后重试')
    try:yield
    finally:k.ReleaseMutex(h);k.CloseHandle(h)
if __name__=='__main__':
    with guard(1000):
        sys.argv=sys.argv[1:]
        runpy.run_module(sys.argv[0],run_name='__main__',alter_sys=True)
