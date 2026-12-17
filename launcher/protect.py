"""Wrap one value using the current Windows account. No command line secrets."""
import ctypes as c
import sys


class Blob(c.Structure):
    _fields_ = [('size', c.c_uint32), ('buf', c.c_void_p)]


def transform(data, seal):
    b = c.create_string_buffer(data)
    x, y = Blob(len(data), c.addressof(b)), Blob()
    fn = c.windll.crypt32.CryptProtectData if seal else c.windll.crypt32.CryptUnprotectData
    if not fn(c.byref(x), None, None, None, None, 1, c.byref(y)):
        raise c.WinError()
    try:
        return c.string_at(y.buf, y.size)
    finally:
        c.windll.kernel32.LocalFree(c.c_void_p(y.buf))


if __name__ == '__main__':
    sys.stdout.buffer.write(transform(sys.stdin.buffer.read(), sys.argv[1] == 'seal'))
