"""Find and restore only the Windows desktop window of our own local Fluent session."""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as wt
from time import monotonic, sleep


class WindowsFluentWindow:
    def __init__(self, cortex_pid: int):
        if not isinstance(cortex_pid, int) or cortex_pid <= 0:
            raise RuntimeError("Fluent 已启动，但未返回有效的本机窗口进程编号。")
        self.pid = cortex_pid
        self._user = ct.WinDLL("user32", use_last_error=True)
        self._visit = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        u = self._user
        signatures = {
            "EnumWindows": ([self._visit, wt.LPARAM], wt.BOOL),
            "GetWindowThreadProcessId": ([wt.HWND, ct.POINTER(wt.DWORD)], wt.DWORD),
            "GetWindowTextW": ([wt.HWND, wt.LPWSTR, ct.c_int], ct.c_int),
            "IsWindowVisible": ([wt.HWND], wt.BOOL),
            "IsIconic": ([wt.HWND], wt.BOOL),
            "ShowWindowAsync": ([wt.HWND, ct.c_int], wt.BOOL),
            "MonitorFromWindow": ([wt.HWND, wt.DWORD], wt.HANDLE),
            "SetWindowPos": ([wt.HWND, wt.HWND, ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.UINT], wt.BOOL),
            "SetForegroundWindow": ([wt.HWND], wt.BOOL),
        }
        for name, (args, result) in signatures.items():
            fn = getattr(u, name)
            fn.argtypes = args
            fn.restype = result

    def _find(self):
        candidates = []
        u = self._user

        @self._visit
        def visit(hwnd, _):
            pid = wt.DWORD()
            u.GetWindowThreadProcessId(hwnd, ct.byref(pid))
            if pid.value == self.pid:
                title = ct.create_unicode_buffer(256)
                u.GetWindowTextW(hwnd, title, len(title))
                # Ignore license notices, helper processes, and other open Fluent jobs.
                label = title.value.strip().casefold()
                if label.startswith(("fluent@", "ansys fluent", "fluent ")):
                    candidates.append((hwnd, bool(u.IsWindowVisible(hwnd))))
            return True

        u.EnumWindows(visit, 0)
        if not candidates:
            return None
        return max(candidates, key=lambda pair: pair[1])[0]

    def reveal(self, *, foreground=True) -> bool:
        hwnd = self._find()
        if hwnd is None:
            return False
        u = self._user
        if u.IsIconic(hwnd) or not u.IsWindowVisible(hwnd):
            u.ShowWindowAsync(hwnd, 9)  # SW_RESTORE
        elif not u.MonitorFromWindow(hwnd, 0):  # Disconnected display / off-screen.
            u.SetWindowPos(hwnd, None, 32, 32, 0, 0, 0x0015)  # NOSIZE | NOZORDER | NOACTIVATE
        if foreground:
            u.SetForegroundWindow(hwnd)
        return True

    def is_showing(self) -> bool:
        hwnd = self._find()
        if hwnd is None:
            return False
        u = self._user
        return bool(u.IsWindowVisible(hwnd) and not u.IsIconic(hwnd) and u.MonitorFromWindow(hwnd, 0))

    def wait_until_showing(self, seconds: float = 10.0) -> bool:
        deadline = monotonic() + seconds
        while True:
            if self.is_showing():
                return True
            self.reveal(foreground=False)
            if monotonic() >= deadline:
                return False
            sleep(0.25)
