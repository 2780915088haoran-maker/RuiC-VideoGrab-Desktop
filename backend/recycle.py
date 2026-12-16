"""Send a single, pre-validated media file to the Windows Recycle Bin."""
import ctypes
import os
from uuid import UUID


def recycle_file(path):
    if os.name != 'nt':
        raise OSError('当前系统没有可用的 Windows 回收站')
    from ctypes import POINTER, byref, c_int, c_long, c_uint, c_void_p, c_wchar_p
    ole = ctypes.OleDLL('ole32')
    ole.CoUninitialize.restype = None
    shell = ctypes.OleDLL('shell32')
    guid = ctypes.c_ubyte * 16
    def iid(value):
        return guid.from_buffer_copy(UUID(value).bytes_le)
    def method(obj, slot, *types):
        table = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
        return ctypes.WINFUNCTYPE(c_long, c_void_p, *types)(table[slot])
    def check(hr):
        if hr < 0:
            raise OSError(f'回收站操作失败 (0x{hr & 0xffffffff:08X})')

    # The indices follow the IFileOperation vtable in ShObjIdl_core.h.
    cls = iid('3ad05575-8857-4850-9277-11b85bdb8e09')
    operation_id = iid('947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8')
    shell_item = iid('43826d1e-e718-42ee-bc55-a1e261c37bfe')
    op, item = c_void_p(), c_void_p()
    ole.CoInitializeEx(None, 2)  # Dedicated STA thread for Shell UI objects.
    try:
        ole.CoCreateInstance(byref(cls), None, 1, byref(operation_id), byref(op))
        shell.SHCreateItemFromParsingName(c_wchar_p(str(path)), None, byref(shell_item), byref(item))
        # RECYCLEONDELETE, ADDUNDORECORD, EARLYFAILURE and no Shell dialog.
        flags = 0x00080000 | 0x20000000 | 0x00100000 | 0x0400 | 0x0010 | 0x0004
        check(method(op, 5, c_uint)(op, flags))
        check(method(op, 18, c_void_p, c_void_p)(op, item, None))
        check(method(op, 21)(op))
        aborted = c_int()
        check(method(op, 22, POINTER(c_int))(op, byref(aborted)))
        if aborted.value or os.path.lexists(path):
            raise OSError('文件仍在原位置，未完成回收')
    finally:
        if item: method(item, 2)(item)
        if op: method(op, 2)(op)
        ole.CoUninitialize()
