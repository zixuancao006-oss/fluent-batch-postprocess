"""Only inspect top-level windows of the Fluent instance launched by this job."""
from __future__ import annotations
import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import os
import threading
import time
import tkinter as tk
from tkinter import ttk

@dataclass(frozen=True)
class Candidate:
    handle: int
    pid: int
    title: str
    klass: str
    width: int
    height: int
    visible: bool
    minimized: bool
    on_screen: bool
    owned: bool

    @property
    def main(self):
        label = (self.title+' '+self.klass).casefold()
        if self.owned or self.klass=='#32770' or not self.title.strip():
            return False
        if any(k in label for k in ('license','licensing','launcher','splash','warning','error',
                                    'notification','consolewindowclass','许可证','错误','警告','启动器')):
            return False
        return self.minimized or (self.width>=450 and self.height>=275)

    @property
    def identified(self):
        return self.main and 'fluent' in self.title.casefold()

    @property
    def shown(self):
        return self.visible and not self.minimized and self.on_screen

def select(rows, confirmed=None):
    allowed = [r for r in rows if r.main and (r.identified or r.handle==confirmed)]
    return max(allowed,key=lambda r:(r.shown, r.handle==confirmed, r.visible, r.width*r.height),default=None)

def session_id(pid):
    val = wt.DWORD()
    if ct.windll.kernel32.ProcessIdToSessionId(pid,ct.byref(val)):
        return val.value
    return None

class WindowsFluentWindow:
    def __init__(self, cortex_pid, host_pid=None):
        self.pids = {p for p in (cortex_pid,host_pid) if isinstance(p,int) and p>0}
        if not self.pids:
            raise RuntimeError('Fluent 没有返回本轮进程编号。未执行求解。')
        self.confirmed = None
        self._user = u = ct.WinDLL("user32",use_last_error=True)
        self._visit = ct.WINFUNCTYPE(wt.BOOL,wt.HWND,wt.LPARAM)
        h,b,i = wt.HWND,wt.BOOL,ct.c_int
        for name,types,result in (
            ('EnumWindows',[self._visit,wt.LPARAM],b),
            ('GetWindowThreadProcessId',[h,ct.POINTER(wt.DWORD)],wt.DWORD),
            ('GetWindowTextW',[h,wt.LPWSTR,i],i),('GetClassNameW',[h,wt.LPWSTR,i],i),
            ('GetWindowRect',[h,ct.POINTER(wt.RECT)],b),('GetWindow',[h,wt.UINT],h),
            ('IsWindowVisible',[h],b),('IsIconic',[h],b),('ShowWindowAsync',[h,i],b),
            ('MonitorFromWindow',[h,wt.DWORD],wt.HANDLE),
            ('SetWindowPos',[h,h,i,i,i,i,wt.UINT],b),('SetForegroundWindow',[h],b)):
            fn=getattr(u,name)
            fn.argtypes=types
            fn.restype=result

    def windows(self):
        rows=[]
        u=self._user
        @self._visit
        def check(h,_):
            pid=wt.DWORD()
            u.GetWindowThreadProcessId(h,ct.byref(pid))
            if pid.value not in self.pids:
                return True
            title,klass=ct.create_unicode_buffer(512),ct.create_unicode_buffer(128)
            u.GetWindowTextW(h,title,len(title))
            u.GetClassNameW(h,klass,len(klass))
            rect=wt.RECT()
            if u.GetWindowRect(h,ct.byref(rect)):
                rows.append(Candidate(h,pid.value,title.value,klass.value,
                    rect.right-rect.left,rect.bottom-rect.top,bool(u.IsWindowVisible(h)),
                    bool(u.IsIconic(h)),bool(u.MonitorFromWindow(h,0)),bool(u.GetWindow(h,4))))
            return True
        u.EnumWindows(check,0)
        return rows

    def reveal(self,*,foreground=True):
        r=select(self.windows(),self.confirmed)
        if r is None:
            return False
        u=self._user
        if r.minimized or not r.visible:
            u.ShowWindowAsync(r.handle,9)
        elif not r.on_screen:
            u.SetWindowPos(r.handle,None,32,32,0,0,0x0015)
        if foreground:
            u.SetForegroundWindow(r.handle)
        return True

    def is_showing(self):
        r=select(self.windows(),self.confirmed)
        return bool(r and r.shown)

class NativeWait:
    """A worker waits for a visible GUI; Tk owns all dialogs. Never change the launch mode."""
    def __init__(self,window,base,driver):
        self.window=window
        self.cancel=threading.Event()
        self.retry=threading.Event()
        self.finished=threading.Event()
        self.choice=None
        self.description='正在检查本轮窗口'
        self.candidates={}
        self.driver=driver or 'auto'
        self.logfile=Path(base)/'native-logs'/datetime.now().strftime('%Y%m%d-%H%M%S-%f.log')
        self.saved=True

    def log(self,text):
        try:
            self.logfile.parent.mkdir(exist_ok=True,parents=True)
            with self.logfile.open('a',encoding='utf8') as f:
                f.write(datetime.now().isoformat(timespec='seconds')+' '+text+'\n')
        except OSError:
            self.saved=False

    def run(self,notify,prompt,*,after=15,interval=.5):
        started=time.monotonic()
        last_notice=last_reveal=-100
        previous=None
        asked=False
        stable=None
        desk=session_id(os.getpid())
        targets={pid:session_id(pid) for pid in self.window.pids}
        mismatch=desk is not None and all(v is not None and v!=desk for v in targets.values())
        self.log(f'ui=gui driver={self.driver} batch_session={desk} Fluent_PID_to_session={targets}')
        try:
            while not self.cancel.is_set():
                elapsed=time.monotonic()-started
                rows=self.window.windows()
                if previous!=rows:
                    self.log('本轮窗口 '+repr(rows))
                    previous=rows
                if self.choice is not None:
                    choice,self.choice=self.choice,None
                    if any(r.handle==choice and r.shown and r.main for r in rows):
                        self.window.confirmed=choice
                        self.log('用户核对本轮主窗口 '+str(choice))
                r=select(rows,self.window.confirmed)
                current = r.handle if r and r.shown and not mismatch else None
                # Two consecutive observations keep short-lived launch windows out.
                verified = current is not None and current == stable
                stable = current
                if verified:
                    self.window.confirmed=r.handle
                    self.window.reveal()
                    if self.window.is_showing() and not self.cancel.is_set():
                        self.log('已验证可见主窗口 '+str(r.handle))
                        return
                if self.retry.is_set() or elapsed-last_reveal>=3:
                    last_reveal=elapsed
                    self.retry.clear()
                    self.window.reveal(foreground=False)
                self.candidates={f'PID {a.pid} · {a.title[:100]} [{a.handle}]':a.handle
                                 for a in rows if a.main and a.shown and not mismatch}
                if mismatch:
                    detail='批处理和 Fluent 位于不同 Windows 会话，请取消本轮并在同一交互桌面启动。'
                elif self.candidates:
                    detail='有可见窗口但标题未识别，请核对下方的进程和标题。'
                elif rows:
                    detail='仅检测到辅助窗口、最小化或不可见窗口，请检查服务器任务栏和弹窗。'
                else:
                    detail='当前桌面还没有本轮 Fluent 窗口，请保持远程桌面连接。'
                self.description=f'等待 {int(elapsed)} 秒 · 绘图模式 {self.driver} · 本轮进程 {sorted(targets)}\n{detail}'
                if elapsed-last_notice>=5:
                    notify(self.description)
                    last_notice=elapsed
                if not asked and (elapsed>=after or mismatch):
                    prompt(self)
                    asked=True
                self.cancel.wait(interval)
            self.log('用户取消，未进入本项读入和迭代')
            raise RuntimeError('已取消等待本轮原生窗口，本项未开始迭代。')
        finally:
            self.finished.set()

    def dialog(self,root):
        if self.finished.is_set():
            return
        win=tk.Toplevel(root)
        win.title('等待 Fluent 原生窗口')
        win.transient(root)
        pane=ttk.Frame(win,padding=16)
        pane.pack(fill='both',expand=True)
        msg=ttk.Label(pane,wraplength=590,justify='left')
        msg.pack(anchor='w')
        ttk.Label(pane,text='仍在自动检测同一实例，等待期间可能占用许可。未检测到主窗口前不会迭代。').pack(anchor='w',pady=7)
        combo=ttk.Combobox(pane,state='readonly',width=70)
        combo.pack(fill='x')
        def confirm():
            self.choice=self.candidates.get(combo.get())
        verify=ttk.Button(pane,text='我已核对并看到选中的 Fluent 主窗口',command=confirm)
        verify.pack(anchor='w',pady=5)
        def stop():
            self.cancel.set()
        win.protocol('WM_DELETE_WINDOW',stop)
        controls=ttk.Frame(pane)
        controls.pack(fill='x',pady=5)
        ttk.Button(controls,text='重新检测并恢复窗口',command=self.retry.set).pack(side='left')
        ttk.Button(controls,text='查看诊断日志',command=lambda:os.startfile(self.logfile),
                   state='normal' if self.saved and self.logfile.exists() else 'disabled').pack(side='left',padx=6)
        ttk.Button(controls,text='取消本轮',command=stop).pack(side='right')
        def refresh():
            if self.finished.is_set() or self.cancel.is_set():
                win.destroy()
                return
            msg.configure(text=self.description)
            available=tuple(self.candidates)
            if tuple(combo['values'])!=available:
                combo.configure(values=available)
                combo.set(available[0] if len(available)==1 else '')
            verify.configure(state='normal' if combo.get() in available else 'disabled')
            win.after(400,refresh)
        refresh()
