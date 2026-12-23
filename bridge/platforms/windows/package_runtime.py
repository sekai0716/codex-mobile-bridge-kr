"""Launch the registered Codex GUI with its package policy and query OS-issued identity."""
import ctypes
from ctypes import wintypes as w
from pathlib import Path
import subprocess
from types import SimpleNamespace


FAMILY = 'OpenAI.Codex_2p2nqsd0c76g0'
APP_ID = FAMILY + '!App'


def is_codex_gui(executable):
    """Recognize the Store layout, even after Windows removed an old version."""
    path = Path(executable)
    package = path.parent.parent.name.casefold()
    return (path.name.casefold() in ('chatgpt.exe', 'codex.exe') and path.parent.name.casefold() == 'app'
            and package.startswith('openai.codex_') and package.endswith('__'+FAMILY.split('_')[1]))


def require_gui_identity(executable, pid):
    if is_codex_gui(executable) and process_app_id(pid) != APP_ID:
        raise ValueError('실행 중인 앱이 공식 Codex 데스크톱인지 확인할 수 없습니다.')


def package_name(pid):
    return _process_identity(pid, 'GetPackageFullName')


def process_app_id(pid):
    return _process_identity(pid, 'GetApplicationUserModelId')


def _process_identity(pid, api):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    query = getattr(kernel, api)
    query.argtypes = [w.HANDLE, ctypes.POINTER(w.UINT), w.LPWSTR]
    query.restype = w.LONG
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = w.UINT()
        error = query(handle, ctypes.byref(size), None)
        if error != 122 or not size.value:
            raise OSError(error, 'Package identity unavailable')
        name = ctypes.create_unicode_buffer(size.value)
        error = query(handle, ctypes.byref(size), name)
        if error:
            raise OSError(error, 'Package identity query failed')
        return name.value
    finally:
        kernel.CloseHandle(handle)


def verify_packages(application, *pids):
    expected = next((p.name for p in Path(application).parents if (p/'AppxManifest.xml').is_file()), None)
    if not expected or not all(package_name(pid).casefold() == expected.casefold() for pid in pids):
        raise ValueError('Codex Windows package identity mismatch')
    return expected


class _Startup(ctypes.Structure):
    _fields_ = [('cb', w.DWORD), ('reserved', w.LPWSTR), ('desktop', w.LPWSTR), ('title', w.LPWSTR),
                *((name, w.DWORD) for name in ('x','y','w','h','cols','rows','fill','flags')),
                ('show', w.WORD), ('reservedSize', w.WORD), ('reservedData', ctypes.c_void_p),
                ('input', w.HANDLE), ('output', w.HANDLE), ('error', w.HANDLE)]


class _StartupEx(ctypes.Structure):
    _fields_ = [('startup', _Startup), ('attributes', ctypes.c_void_p)]


class _ProcessInfo(ctypes.Structure):
    _fields_ = [('process', w.HANDLE), ('thread', w.HANDLE), ('pid', w.DWORD), ('tid', w.DWORD)]


def start_registered_gui(alias, application, cwd, environment):
    """Only the OS-registered GUI alias is activated. No process handles are inherited."""
    from .discovery_ext import application_user_model_id
    if alias.name.casefold() != 'chatgpt-desktop.exe' or application_user_model_id(application) != APP_ID:
        raise ValueError('Codex Windows execution alias or package registration changed')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    ptr = ctypes.c_void_p
    init = kernel.InitializeProcThreadAttributeList
    init.argtypes = [ptr, w.DWORD, w.DWORD, ctypes.POINTER(ctypes.c_size_t)]
    update = kernel.UpdateProcThreadAttribute
    update.argtypes = [ptr, w.DWORD, ctypes.c_size_t, ptr, ctypes.c_size_t, ptr, ptr]
    delete = kernel.DeleteProcThreadAttributeList
    delete.argtypes = [ptr]
    delete.restype = None
    create = kernel.CreateProcessW
    create.argtypes = [w.LPCWSTR, w.LPWSTR, ptr, ptr, w.BOOL, w.DWORD, ptr, w.LPCWSTR,
                       ctypes.POINTER(_StartupEx), ctypes.POINTER(_ProcessInfo)]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    size = ctypes.c_size_t()
    init(None, 1, 0, ctypes.byref(size))
    if not size.value:
        raise ctypes.WinError(ctypes.get_last_error())
    attrs = ctypes.create_string_buffer(size.value)
    if not init(attrs, 1, 0, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        policy = w.DWORD(2)  # PROCESS_CREATION_DESKTOP_APP_BREAKAWAY_DISABLE_PROCESS_TREE
        if not update(attrs, 0, 0x00020012, ctypes.byref(policy), ctypes.sizeof(policy), None, None):
            raise ctypes.WinError(ctypes.get_last_error())
        startup, info = _StartupEx(), _ProcessInfo()
        startup.startup.cb = ctypes.sizeof(startup)
        startup.attributes = ctypes.cast(attrs, ptr)
        args = ctypes.create_unicode_buffer(subprocess.list2cmdline([str(application)]))
        block = ctypes.create_unicode_buffer('\0'.join(k+'='+environment[k] for k in sorted(environment, key=str.upper))+'\0')
        flags = 0x00080000 | 0x00000400 | subprocess.CREATE_NEW_PROCESS_GROUP
        if not create(str(alias), args, None, None, False, flags, block, str(cwd),
                      ctypes.byref(startup), ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            verify_packages(application, info.pid)
            return SimpleNamespace(pid=info.pid)
        finally:
            kernel.CloseHandle(info.thread)
            kernel.CloseHandle(info.process)
    finally:
        delete(attrs)
