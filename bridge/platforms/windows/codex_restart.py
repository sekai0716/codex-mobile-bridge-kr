"""Close one explicitly approved Windows Codex GUI after an unavailable Quit menu."""
import ctypes
import json
import subprocess
import time
from ctypes import wintypes as wt

from .codex_quit import CHANGED, PENDING, _observe, helper_path
from .force_exit import _Native, _verify_identity
from .package_runtime import is_codex_gui, require_gui_identity


class _Process(ctypes.Structure):
    _fields_ = [('pid', wt.DWORD), ('birth', wt.FILETIME)]


class _App(ctypes.Structure):
    _fields_ = [('process', _Process), ('name', wt.WCHAR * 256), ('service', wt.WCHAR * 64),
                ('kind', wt.DWORD), ('status', wt.DWORD), ('session', wt.DWORD), ('restartable', wt.BOOL)]


def _normal_close(identity, check):
    # Register a process, never a file or a service. RmForceShutdown is not used.
    rm = ctypes.WinDLL('rstrtmgr.dll')
    session, needed, count, reasons = wt.DWORD(), wt.DWORD(), wt.DWORD(1), wt.DWORD()
    birth = identity['created']
    target = _Process(identity['pid'], wt.FILETIME(birth & 0xffffffff, birth >> 32))
    app = _App()
    code = rm.RmStartSession(ctypes.byref(session), 0, ctypes.create_unicode_buffer(33))
    if code:
        raise ctypes.WinError(code)
    try:
        code = rm.RmRegisterResources(session, 0, None, 1, ctypes.byref(target), 0, None)
        if code:
            raise ctypes.WinError(code)
        code = rm.RmGetList(session, ctypes.byref(needed), ctypes.byref(count),
                            ctypes.byref(app), ctypes.byref(reasons))
        if (code or count.value != 1 or reasons.value or app.service or app.session != identity['session']
                or app.process.pid != target.pid or app.process.birth.dwLowDateTime != target.birth.dwLowDateTime
                or app.process.birth.dwHighDateTime != target.birth.dwHighDateTime):
            raise ValueError(CHANGED)
        check()
        return rm.RmShutdown(session, 0, None)
    finally:
        rm.RmEndSession(session)


def _check_dialog(executable, owner):
    result = subprocess.run([str(helper_path()), str(owner['pid']), '--check-dialog', str(executable),
                             str(owner['created'])], stdin=subprocess.DEVNULL, capture_output=True,
                            creationflags=subprocess.CREATE_NO_WINDOW, timeout=5, check=False)
    if result.returncode or json.loads(result.stdout) != {'pid': owner['pid'], 'quitState': 'clear', 'reason': ''}:
        raise ValueError(PENDING)


def _exited(native, handle, timeout):
    deadline = time.monotonic() + timeout
    while native.alive(handle):
        if time.monotonic() >= deadline:
            return False
        time.sleep(.2)
    return True


def close_for_restart(executable, owner, audit, report):
    _close_main(executable, owner, audit, report)
    # Electron helpers often outlive their parent. Observe them, never kill them.
    original = {'main': owner['pid'], 'created': owner['created']}
    _observe(executable, original, time.monotonic() + 25)


def _close_main(executable, owner, audit, report):
    """Hold the original process object until exit. Never terminate children or use a PID-only kill."""
    if not is_codex_gui(executable):
        raise ValueError(CHANGED)
    pid = owner['pid']
    native = _Native()
    held = native.open(pid, terminate=False)

    def verify(handle):
        identity = _verify_identity(native, handle, pid, executable)
        if identity['created'] != owner['created']:
            raise ValueError(CHANGED)
        require_gui_identity(executable, pid)
        return identity

    def guard():
        audit()
        verify(held)
        _check_dialog(executable, owner)

    try:
        identity = verify(held)
        report(shutdownMethod='restartManager')
        code = _normal_close(identity, guard)
        report(restartManagerCode=code)
        if _exited(native, held, 10):
            return
        guard()
        handle = native.open(pid, terminate=True)
        try:
            verify(handle)
            if native.alive(held) and native.alive(handle):
                native.terminate(handle)
                report(shutdownMethod='terminateMain')
        finally:
            native.close(handle)
        if not _exited(native, held, 10):
            raise ValueError(PENDING)
    except (OSError, ValueError, subprocess.SubprocessError):
        # The GUI may exit while a new audit or dialog check is in progress.
        if native.alive(held):
            raise
    finally:
        native.close(held)
