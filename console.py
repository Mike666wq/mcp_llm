"""Local desktop console: same manager, same checks as agents. No shell or unbounded input.

Run by double-clicking console.cmd, or: .venv\\Scripts\\pythonw.exe -X utf8 console.py
"""
import json
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from pathlib import Path

import anyio
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from golden_engine import read_log

ROOT = Path(__file__).resolve().parent
POLL_MS = 5000
ACTIONS = {
    'start': ('model_start', {}),
    'stop': ('model_stop', {}),
    'restart': ('model_restart', {}),
}
STATE_TEXT = {
    'ready': '已就绪', 'loading': '加载中', 'unloading': '正在卸载', 'unloaded': '已卸载', 'offline': '服务未运行',
}


class Manager:
    """One short-lived MCP session per call. A cold start can take minutes."""

    def __init__(self, url, token):
        self.url, self.token = url, token

    async def call(self, name, arguments, timeout=940.0):
        headers = {'Authorization': 'Bearer ' + self.token, 'Accept': 'application/json, text/event-stream'}
        async with httpx.AsyncClient(headers=headers, timeout=timeout, trust_env=False) as http:
            async with streamable_http_client(self.url, http_client=http) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool(name, arguments)
                    if result.isError:
                        raise RuntimeError((result.content[0].text if result.content else '调用失败').strip())
                    data = result.structuredContent
                    if data is None and result.content:
                        data = json.loads(result.content[0].text)
                    if not isinstance(data, dict):
                        raise RuntimeError('管理器返回了无法识别的内容')
                    return data


def load_launcher():
    if str(ROOT) not in sys.path:
        sys.path.append(str(ROOT))
    import ssh_stdio
    return ssh_stdio


def settings_path():
    return ROOT / '.runtime' / 'settings.json'


def read_idle():
    try:
        value = json.loads(settings_path().read_text('utf-8')).get('idle_seconds')
        return value if type(value) is int else 900
    except (OSError, ValueError):
        return 900


def write_idle(seconds):
    path = settings_path()
    if path.exists():
        return
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_text(json.dumps({'idle_seconds': seconds}), 'utf-8')


class Window:
    def __init__(self, root):
        self.root = root
        self.launcher = load_launcher()
        self.manager = None
        self.busy = False
        self.after_id = None
        self.lines = queue.Queue()
        root.title('Golden Qwen4 · 本机控制台')
        root.minsize(820, 600)
        width = min(1040, root.winfo_screenwidth() - 80)
        height = min(680, root.winfo_screenheight() - 120)
        root.geometry(f'{width}x{height}+40+40')
        root.protocol('WM_DELETE_WINDOW', self.close)

        top = ttk.Frame(root, padding=(16, 14, 16, 6))
        top.pack(fill='x')
        self.state = ttk.Label(top, text='检查中…', font=('Segoe UI', 17, 'bold'))
        self.state.pack(side='left')
        self.detail = ttk.Label(top, text='', foreground='#555', justify='left')
        self.detail.pack(side='left', padx=(14, 0), fill='x', expand=True)
        self.stats = ttk.Label(root, text='', foreground='#666', padding=(16, 0, 16, 4), justify='left')
        self.stats.pack(fill='x')

        buttons = ttk.Frame(root, padding=(16, 4, 16, 4))
        buttons.pack(fill='x')
        self.autoscroll = tk.BooleanVar(value=True)
        self.engine_log = tk.BooleanVar(value=True)
        self.actions = {}
        for key, text in (('start', '启动 / 预热'), ('stop', '卸载释放'), ('restart', '重新加载')):
            button = ttk.Button(buttons, text=text, command=lambda k=key: self.act(k))
            button.pack(side='left', padx=(0, 8))
            self.actions[key] = button
        ttk.Button(buttons, text='刷新', command=self.refresh).pack(side='left', padx=(0, 16))
        ttk.Checkbutton(buttons, text='跟随引擎日志', variable=self.engine_log).pack(side='left')
        ttk.Checkbutton(buttons, text='自动滚动', variable=self.autoscroll).pack(side='left', padx=(10, 0))
        ttk.Button(buttons, text='打开日志目录',
                   command=lambda: self.open_path(ROOT / '.runtime')).pack(side='right')

        idle = ttk.Frame(root, padding=(16, 4, 16, 8))
        idle.pack(fill='x')
        ttk.Label(idle, text='空闲回收（分钟，0 = 关闭）:').pack(side='left')
        self.idle = tk.StringVar(value=str(read_idle() // 60))
        ttk.Spinbox(idle, from_=1, to=1440, width=6, textvariable=self.idle).pack(side='left', padx=(8, 8))
        ttk.Button(idle, text='应用', command=self.apply_idle).pack(side='left')

        self.action = ttk.Label(root, text='', padding=(16, 2, 16, 6), foreground='#2b6a4d')
        self.action.pack(fill='x')

        body = ttk.Frame(root, padding=(16, 0, 16, 16))
        body.pack(fill='both', expand=True)
        self.log = tk.Text(body, height=20, wrap='none', font=('Consolas', 10), background='#111315',
                           foreground='#d8dee6', insertbackground='#d8dee6', relief='flat', padx=10, pady=8)
        scroll = ttk.Scrollbar(body, orient='vertical', command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        self.log.pack(fill='both', expand=True)
        self.log.configure(state='disabled')

        self.shown_log = None
        self.show('等待管理器连接…')
        self.refresh()
        self.root.after(120, self.follow_engine_log)
        self.root.after(150, self.pump)

    def pump(self):
        self.drain()
        self.root.after(150, self.pump)

    def follow_engine_log(self):
        """Mirror the engine's own log so a failed load is visible without Explorer."""
        try:
            if self.engine_log.get():
                tail = read_log(tail=120)
                if tail and tail != self.shown_log:
                    self.shown_log = tail
                    self.log.configure(state='normal')
                    self.log.delete('1.0', 'end')
                    self.log.insert('end', tail + '\n')
                    if self.autoscroll.get():
                        self.log.see('end')
                    self.log.configure(state='disabled')
        except Exception:
            pass
        self.root.after(1000, self.follow_engine_log)

    def show(self, text, error=False):
        self.lines.put((text, error))

    def drain(self):
        while True:
            try:
                text, error = self.lines.get_nowait()
            except queue.Empty:
                return
            stamp = time.strftime('%H:%M:%S')
            self.action.configure(text=f'{stamp}  {text}',
                                  foreground='#a33a2a' if error else '#2b6a4d')
            if error:
                self.status_error(text)

    def status_error(self, text):
        self.detail.configure(text=text[:160], foreground='#a33a2a')

    def run_remote(self, name, arguments, done):
        def work():
            try:
                data = anyio.run(lambda: self.manager.call(name, arguments))
                done(data, None)
            except Exception as exc:
                message = str(exc) or type(exc).__name__
                message = message if len(message) < 300 else message[:300] + '…'
                self.lines.put((f'失败：{message}', True))
                done(None, message)
        threading.Thread(target=work, daemon=True).start()

    def ensure_manager(self):
        if self.manager is not None:
            return True
        try:
            token = self.launcher.ensure_manager()
            self.manager = Manager('http://127.0.0.1:8765/mcp', token)
            self.show('已连接本机管理器，空闲策略生效')
            return True
        except Exception as exc:
            self.show(f'无法启动管理器：{exc}', True)
            self.state.configure(text='管理器未运行')
            return False

    def refresh(self):
        if self.busy:
            return
        if not self.ensure_manager():
            self.schedule(POLL_MS * 2)
            return
        self.busy = True
        self.paint({'state': '检查中'}, None, pending=True)

        def done(data, error):
            self.busy = False
            self.paint(data, error)
            self.schedule(POLL_MS)
        self.run_remote('model_status', {}, done)

    def paint(self, data, error=None, pending=False):
        state = (data or {}).get('state', '未知')
        label = STATE_TEXT.get(state, state)
        if (data or {}).get('state') == 'loading':
            percent = (data or {}).get('load_percent')
            if isinstance(percent, (int, float)) and not isinstance(percent, bool):
                label += f' {percent:.0f}%'
        self.state.configure(text=label)
        if pending:
            self.detail.configure(text='正在读取状态…', foreground='#555')
        elif data:
            parts = []
            model = data.get('model')
            if model:
                parts.append(str(model))
            resident = data.get('resident_mib')
            if isinstance(resident, (int, float)):
                parts.append(f'驻留 {resident / 1024:.1f} GiB')
            gpu = data.get('gpu_used_mib')
            if isinstance(gpu, (int, float)):
                total = data.get('gpu_total_mib')
                parts.append(f'显存 {gpu} / {total} MiB' if isinstance(total, (int, float)) else f'显存 {gpu} MiB')
            ram = data.get('ram_available_mib')
            if isinstance(ram, (int, float)):
                parts.append(f'可用内存 {ram / 1024:.1f} GiB')
            busy = f"活动 {data.get('active', 0)} · 排队 {data.get('mcp_pending', 0)}"
            remaining = data.get('idle_remaining_seconds')
            if data.get('managed') and isinstance(remaining, int):
                busy += f' · 空闲 {remaining // 60} 分 {remaining % 60:02d} 秒后回收'
            elif data.get('managed'):
                busy += ' · 已接管（未启用自动回收）'
            elif data.get('loaded'):
                busy += ' · 未接管（手动启动）'
            self.detail.configure(text='  '.join(parts), foreground='#555')
            self.stats.configure(text=busy)
            self.controls(data)
        elif error:
            self.status_error(error)

    def controls(self, data):
        state = data.get('state')
        loaded = bool(data.get('loaded'))
        active = data.get('active', 0)
        for key, button in self.actions.items():
            enabled = True
            if self.busy or active:
                enabled = False
            elif key in ('stop', 'restart') and (state in ('offline', 'unloaded') or not loaded):
                enabled = False
            elif key == 'start' and state in ('loading', 'unloading'):
                enabled = False
            button.configure(state='normal' if enabled else 'disabled')

    def schedule(self, delay):
        self.cancel_poll()
        self.after_id = self.root.after(delay, self.refresh)

    def cancel_poll(self):
        if self.after_id is not None:
            try:
                self.root.after_cancel(self.after_id)
            except tk.TclError:
                pass
            self.after_id = None

    def act(self, key):
        if self.busy:
            return
        name, arguments = ACTIONS[key]
        if key in ('stop', 'restart') and not messagebox.askokcancel(
                '确认', '卸载后下一次请求需要重新加载模型，可能等待数十秒。继续吗？'):
            return
        self.busy = True
        self.controls({'state': 'busy', 'loaded': True})
        self.cancel_poll()
        self.show({'start': '正在启动并等待模型就绪…', 'stop': '正在卸载模型…', 'restart': '正在重新加载模型…'}[key])

        def done(data, error):
            self.busy = False
            if data:
                self.show({'start': '模型已就绪，空闲计时开始',
                           'stop': '模型已卸载，资源已释放',
                           'restart': '模型已重新加载并接管'}[key])
                self.paint(data)
            self.schedule(1200)
        self.run_remote(name, arguments, done)

    def apply_idle(self):
        try:
            minutes = int(self.idle.get())
        except ValueError:
            messagebox.showerror('输入无效', '请输入 1～1440 之间的整数分钟')
            return
        if not 1 <= minutes <= 1440:
            messagebox.showerror('输入无效', '请输入 1～1440 之间的整数分钟')
            return
        if not self.ensure_manager():
            return
        seconds = minutes * 60

        def done(data, error):
            if data:
                self.show(f"空闲回收已设为 {minutes} 分钟")
                self.paint(data)
        self.run_remote('model_configure', {'idle_seconds': seconds}, done)

    def open_path(self, path):
        try:
            subprocess.Popen(['explorer.exe', str(path)], close_fds=True)
        except OSError as exc:
            self.show(f'无法打开目录：{exc}', True)

    def close(self):
        self.cancel_poll()
        self.root.destroy()


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use('vista')
    except tk.TclError:
        pass
    window = Window(root)

    root.mainloop()


if __name__ == '__main__':
    main()
