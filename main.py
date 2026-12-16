# -*- coding: utf-8 -*-
"""AutoTyper 1.0 · 单文件、离线的 Windows 桌面输入辅助工具。"""
import sys
import os
import time
import math
import json
import codecs
import tempfile
import ctypes as C
from ctypes import wintypes as W
from pathlib import Path
from collections import deque
from dataclasses import dataclass

if sys.platform != "win32":
    raise SystemExit("请在 Windows 11 桌面环境运行 AutoTyper。")

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
except ImportError:
    raise SystemExit("缺少 Tkinter。请通过 Python 安装程序添加 Tcl/Tk。")

BASE = Path(__file__).resolve().parent
SETTINGS = BASE / "config.json"
DEFAULT = dict(theme="light", speed=10, delay=5, resume=3, opacity=94,
               start_key="F8", pause_key="F9", stop_key="F10")
LIMITS = dict(speed=(1, 100), delay=(1, 60), resume=(0, 60), opacity=(50, 100))
KEYS = ("start_key", "pause_key", "stop_key")
OPTIONS = tuple("F%d" % i for i in range(1, 12))
STATES = dict(countdown="准备输入", typing="输入中", paused="已暂停", resuming="准备继续",
              completed="已完成", stopped="已停止", failed="发送失败", cancelled="未启动")
ACTIVE = ("countdown", "typing", "paused", "resuming")


def number(value, low, high, name):
    s = str(value).strip()
    if not s.isdecimal() or len(s) > 12 or not low <= int(s) <= high:
        raise ValueError(f"{name}须为 {low}～{high} 之间的整数")
    return int(s)


def clean_config(data):
    if not isinstance(data, dict):
        raise ValueError("配置格式错误")
    out = DEFAULT.copy()
    for k, v in DEFAULT.items():
        entry = data.get(k, v)
        if k in LIMITS:
            entry = number(entry, *LIMITS[k], k)
        elif k in KEYS and entry not in OPTIONS:
            raise ValueError("快捷键须在 F1～F11 中选择")
        elif k == "theme" and entry not in ("light", "dark"):
            raise ValueError("主题无效")
        out[k] = entry
    if len(set(out[k] for k in KEYS)) != 3:
        raise ValueError("三个快捷键必须互不相同")
    return out


def read_config():
    try:
        return clean_config(json.loads(SETTINGS.read_text(encoding="utf-8-sig"))), ""
    except FileNotFoundError:
        return DEFAULT.copy(), ""
    except (OSError, ValueError, TypeError):
        return DEFAULT.copy(), "配置损坏或不可读，已使用默认值。请核对设置。"


def save_config(data):
    # 仅白名单内的界面参数可以落盘，原子替换避免中断破坏旧配置。
    raw = json.dumps(clean_config(data), ensure_ascii=False, indent=2) + "\n"
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False,
                                         dir=SETTINGS.parent, prefix=".prefs-") as f:
            name = f.name
            f.write(raw)
        os.replace(name, SETTINGS)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def normalize(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    if any((ord(c) < 32 and c != "\n") or 127 <= ord(c) <= 159 for c in text):
        raise ValueError("检测到不支持的控制字符，请检查 TXT 编码或格式。")
    return text


def decode_text(raw, choose):
    if not raw:
        raise ValueError("文件为空，不能开始输入。")
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        raise ValueError("请先将 UTF-16 文本另存为 UTF-8。")
    kinds = (("utf-8-sig", "UTF-8 BOM"),) if raw.startswith(codecs.BOM_UTF8) else (
        ("utf-8", "UTF-8"), ("gbk", "GBK"))
    found = {}
    format_error = None
    for codec, label in kinds:
        try:
            txt = normalize(raw.decode(codec, errors="strict"))
        except UnicodeDecodeError:
            continue
        except ValueError as exc:
            format_error = exc
            continue
        if txt and txt not in found.values():
            found[label] = txt
    if not found:
        if format_error:
            raise format_error
        raise ValueError("没有可用文本，请检查文件是否为空或编码是否正确。")
    enc = next(iter(found)) if len(found) == 1 else choose(found)
    if enc not in found:
        raise ValueError("尚未确认编码，请重新读取。")
    return found[enc], enc


@dataclass
class Document:
    path: Path
    text: str = ""
    encoding: str = ""
    error: str = ""
    state: str = "等待输入"
    start: str = "1"
    completed: bool = False

    def load(self, choose):
        self.text, self.encoding, self.error, self.start = "", "", "", "1"
        self.completed = False
        self.state = "读取失败"
        try:
            self.text, self.encoding = decode_text(self.path.read_bytes(), choose)
            self.state = "等待输入"
        except OSError:
            self.error = "无法读取文件。请检查文件位置、占用情况和读取权限。"
        except ValueError as exc:
            self.error = str(exc)

    @property
    def lines(self):
        return self.text.count("\n") + 1 if self.text else 0


class Job:
    """单个任务使用不可变的正文与起点，时间基准和输入端可分别测试。"""
    def __init__(self, text, start, rate, delay, resume, port, clock=time.perf_counter):
        if not text:
            raise ValueError("文件为空")
        self.start = number(start, 1, len(text), "起始位置")
        self.rate = number(rate, 1, 100, "速度")
        self.resume = number(resume, 0, 60, "恢复倒计时")
        self.text, self.port, self.clock = text, port, clock
        self.total, self.sent = len(text) - self.start + 1, 0
        self.target = None
        self.reason = ""
        self.state = "countdown"
        self.deadline = clock() + number(delay, 1, 60, "开始倒计时")
        self.interval = 1.0 / self.rate

    @property
    def active(self):
        return self.state in ACTIVE

    @property
    def remaining(self):
        return (self.total - self.sent) / self.rate

    def finish(self, state, reason):
        self.state, self.reason = state, reason

    def stop(self):
        if self.active:
            self.sent = 0
            self.finish("stopped", "已急停，网页已有内容保留。")

    def pause(self, reason="已手动暂停"):
        if self.state in ("typing", "resuming"):
            self.finish("paused", reason)

    def toggle(self):
        if self.state != "paused":
            self.pause()
            return
        if not self.port.alive(self.target):
            self.finish("failed", "原窗口已关闭，任务终止。")
        elif not self.port.ready(self.target):
            self.reason = "请先回到原 Chrome 窗口，定位光标后再继续。"
        else:
            self.state, self.reason = "resuming", ""
            self.deadline = self.clock() + self.resume

    def tick(self):
        if not self.active:
            return
        try:
            now = self.clock()
            if self.state == "countdown":
                if now < self.deadline:
                    return
                self.target = self.port.target()
                if self.target is None or not self.port.ready(self.target):
                    self.finish("cancelled", "未找到前台 Chrome 窗口，或按键尚未松开。")
                    return
            if not self.port.alive(self.target):
                self.finish("failed", "原窗口已关闭，任务终止。")
                return
            if self.state == "paused":
                return
            if not self.port.ready(self.target):
                if self.state == "countdown":
                    self.finish("cancelled", "前台窗口已改变，请重新开始。")
                else:
                    self.pause("窗口或键鼠状态改变，已暂停。")
                return
            if now + 1e-9 < self.deadline:
                return
            self.state, self.reason = "typing", ""
            self.port.send(self.text[self.start - 1 + self.sent])
            self.sent += 1
            if self.sent == self.total:
                self.finish("completed", "发送完毕，请核对编辑框中的文字。")
            else:
                # 线程忙碌时不补发积压字符，避免突发连发。
                self.deadline = max(self.deadline + self.interval, now + self.interval * .75)
        except InterruptedError:
            self.pause("检测到人工操作或窗口切换，已暂停。")
        except OSError:
            self.finish("failed", "发送失败，已终止。请检查窗口、系统权限和末尾内容。")


# 只使用公开的 Windows 桌面接口。快捷键通过消息窗口接收。
u = C.WinDLL("user32", use_last_error=True)
k = C.WinDLL("kernel32", use_last_error=True)
mm = C.WinDLL("winmm")
PTR, UINT, DWORD, INT, BOOL = C.c_void_p, W.UINT, W.DWORD, C.c_int, W.BOOL
WP, LP, STR = C.c_size_t, C.c_ssize_t, W.LPCWSTR


def api(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype = result
    fn.argtypes = args
    return fn


fg = api(u, "GetForegroundWindow", PTR)
window_valid = api(u, "IsWindow", BOOL, PTR)
iconic = api(u, "IsIconic", BOOL, PTR)
pid_for = api(u, "GetWindowThreadProcessId", DWORD, PTR, C.POINTER(DWORD))
window_class = api(u, "GetClassNameW", INT, PTR, W.LPWSTR, INT)
open_process = api(k, "OpenProcess", PTR, DWORD, BOOL, DWORD)
query_exe = api(k, "QueryFullProcessImageNameW", BOOL, PTR, DWORD, W.LPWSTR, C.POINTER(DWORD))
close_handle = api(k, "CloseHandle", BOOL, PTR)
create_mutex = api(k, "CreateMutexW", PTR, PTR, BOOL, STR)
module = api(k, "GetModuleHandleW", PTR, STR)
asynckey = api(u, "GetAsyncKeyState", C.c_short, INT)
create_hwnd = api(u, "CreateWindowExW", PTR, DWORD, STR, STR, DWORD,
                  INT, INT, INT, INT, PTR, PTR, PTR, PTR)
destroy_hwnd = api(u, "DestroyWindow", BOOL, PTR)
set_proc = api(u, "SetWindowLongPtrW" if C.sizeof(PTR) == 8 else "SetWindowLongW",
               PTR, PTR, INT, PTR)
call_proc = api(u, "CallWindowProcW", LP, PTR, PTR, UINT, WP, LP)
reg_hot = api(u, "RegisterHotKey", BOOL, PTR, INT, UINT, UINT)
unreg_hot = api(u, "UnregisterHotKey", BOOL, PTR, INT)
set_hook = api(u, "SetWindowsHookExW", PTR, INT, PTR, PTR, DWORD)
unhook = api(u, "UnhookWindowsHookEx", BOOL, PTR)
next_hook = api(u, "CallNextHookEx", LP, PTR, INT, WP, LP)
send_input = api(u, "SendInput", UINT, UINT, PTR, INT)
WindowProc = C.WINFUNCTYPE(LP, PTR, UINT, WP, LP)
HookProc = C.WINFUNCTYPE(LP, INT, WP, LP)


class Key(C.Structure):
    _fields_ = [("vk", W.WORD), ("scan", W.WORD), ("flags", DWORD),
                ("time", DWORD), ("extra", WP)]


class Mouse(C.Structure):
    _fields_ = [("x", W.LONG), ("y", W.LONG), ("data", DWORD),
                ("flags", DWORD), ("time", DWORD), ("extra", WP)]


class Payload(C.Union):
    _fields_ = [("ki", Key), ("mi", Mouse)]


class Input(C.Structure):
    _fields_ = [("kind", DWORD), ("data", Payload)]


class KeySignal(C.Structure):
    _fields_ = [("vk", DWORD), ("scan", DWORD), ("flags", DWORD),
                ("time", DWORD), ("extra", WP)]


def acquire():
    handle = create_mutex(None, False, "Local\\AutoTyper_7EA161E6_Desktop")
    if not handle:
        raise C.WinError(C.get_last_error())
    if C.get_last_error() == 183:
        close_handle(handle)
        return None
    return handle


def identity(hwnd):
    if not hwnd or not window_valid(hwnd):
        return None
    pid = DWORD()
    tid = pid_for(hwnd, C.byref(pid))
    return (hwnd, pid.value, tid) if tid and pid.value else None


def chrome():
    target = identity(fg())
    if not target or iconic(target[0]):
        return None
    cls = C.create_unicode_buffer(128)
    if not window_class(target[0], cls, len(cls)) or not cls.value.startswith("Chrome_WidgetWin_"):
        return None
    handle = open_process(0x1000, False, target[1])
    if not handle:
        return None
    try:
        size = DWORD(32768)
        path = C.create_unicode_buffer(size.value)
        if query_exe(handle, 0, path, C.byref(size)) and Path(path.value).name.lower() == "chrome.exe":
            return target
    finally:
        close_handle(handle)
    return None


class WindowsPort:
    def __init__(self):
        self.messages = deque()
        self.registrations = []
        self.keys = ()
        self.bound = None
        self.interrupted = False
        self.aborting = False
        self.active_hooks = []
        self.timer = False
        self.hwnd = create_hwnd(0, "STATIC", "AutoTyper", 0, 0, 0, 0, 0, -3, None, None, None)
        if not self.hwnd:
            raise C.WinError(C.get_last_error())
        self.cb = WindowProc(self._message)
        self.old = set_proc(self.hwnd, -4, self.cb)
        if not self.old:
            destroy_hwnd(self.hwnd)
            raise C.WinError(C.get_last_error())
        self.mark = 0x41545950
        self._key_cb = HookProc(self._key)
        self._mouse_cb = HookProc(self._mouse)

    def _message(self, hwnd, msg, param, detail):
        if msg == 0x0312 and param in self.registrations:
            if param == 3 and self.active_hooks:
                self.aborting = True
            self.messages.append(param)
            return 0
        return call_proc(self.old, hwnd, msg, param, detail)

    def release_keys(self):
        for ident in self.registrations:
            unreg_hot(self.hwnd, ident)
        self.registrations.clear()
        self.messages.clear()

    def register(self, cfg):
        self.release_keys()
        self.keys = tuple(111 + int(cfg[key][1:]) for key in KEYS)
        for i, key in enumerate(self.keys, 1):
            if not reg_hot(self.hwnd, i, 0x4000, key):
                error = C.get_last_error()
                self.release_keys()
                if error == 5:
                    return "Windows 拒绝注册全局快捷键（错误 5），已禁用输入。请在普通桌面运行。"
                return f"{cfg[KEYS[i-1]]} 被占用或注册失败（错误 {error}），请在设置中更换。"
            self.registrations.append(i)
        return ""

    # 仅输入与恢复倒计时期间启用。只置暂停标志，不拦截、存储或还原按键内容。
    def _key(self, code, msg, data):
        if code == 0 and msg in (0x0100, 0x0104):
            event = KeySignal.from_address(data)
            if event.extra != self.mark and self.keys and event.vk == self.keys[-1]:
                self.aborting = True
            elif event.extra != self.mark and event.vk not in self.keys:
                self.interrupted = True
        return next_hook(None, code, msg, data)

    def _mouse(self, code, msg, data):
        if code == 0 and msg in (0x0201, 0x0204, 0x0207, 0x020B):
            self.interrupted = True
        return next_hook(None, code, msg, data)

    def arm(self):
        if self.active_hooks:
            return
        self.interrupted = False
        for kind, cb in ((13, self._key_cb), (14, self._mouse_cb)):
            hook = set_hook(kind, cb, module(None), 0)
            if not hook:
                self.disarm()
                raise OSError("键鼠保护启动失败")
            self.active_hooks.append(hook)
        # 仅在启动保护时检查是否已有按键未松开；不保留键值。
        self.interrupted = self.interrupted or any(
            asynckey(v) & 0x8000 for v in range(1, 255) if v not in self.keys)
        self.timer = mm.timeBeginPeriod(1) == 0

    def disarm(self):
        while self.active_hooks:
            unhook(self.active_hooks.pop())
        if self.timer:
            mm.timeEndPeriod(1)
            self.timer = False
        self.interrupted = False
        self.aborting = False

    def target(self):
        self.bound = chrome()
        return self.bound

    def alive(self, target):
        return bool(target and identity(target[0]) == target)

    def ready(self, target):
        if not target or fg() != target[0] or iconic(target[0]) or self.interrupted:
            return False
        return not any(asynckey(vk) & 0x8000 for vk in (1, 2, 4, 5, 6, 16, 17, 18, 91, 92))

    def _key_event(self, vk, scan, flags):
        return Input(1, Payload(ki=Key(vk, scan, flags, 0, self.mark)))

    def events(self, char):
        if char == "\n":
            return [self._key_event(vk, 0, flags) for vk, flags in
                    ((0x10, 0), (0x0D, 0), (0x0D, 2), (0x10, 2))]
        utf = char.encode("utf-16-le")
        return [self._key_event(0, utf[i] | (utf[i+1] << 8), flags)
                for i in range(0, len(utf), 2) for flags in (4, 6)]

    def send(self, char):
        events = self.events(char)
        batch = (Input * len(events))(*events)
        if not self.active_hooks:
            raise OSError("保护未启用")
        if (not self.ready(self.bound) or not self.alive(self.bound)
                or self.aborting or 3 in self.messages):
            raise InterruptedError()
        n = send_input(len(events), batch, C.sizeof(Input))
        if n != len(events):
            # 仅释放可能已经按下的键，绝不重发正文。
            if 0 < n < len(events):
                ups = ([events[-1]] if n in (1, 3) else events[2:]) if char == "\n" else (
                    [events[n]] if n % 2 else [])
                if ups:
                    send_input(len(ups), (Input * len(ups))(*ups), C.sizeof(Input))
            raise OSError("系统未接受完整键盘事件")

    def close(self):
        self.disarm()
        self.release_keys()
        if self.hwnd:
            set_proc(self.hwnd, -4, self.old)
            destroy_hwnd(self.hwnd)
            self.hwnd = None


DAY = dict(bg="#EFF3F6", card="#FFFFFF", panel="#F5F8FA", ink="#182E41",
           dim="#53697A", line="#D9E2E8", tint="#DFF3F0", accent="#006B62",
           primary="#00776B", hover="#006358", inverse="#FFFFFF",
           warn="#AC3F27", warnbg="#FDEDE8", muted="#8D9DAB")
NIGHT = dict(bg="#101920", card="#192934", panel="#213440", ink="#ECF3F6",
             dim="#ABC3D0", line="#324B59", tint="#143F40", accent="#6DE0C5",
             primary="#0A8174", hover="#026B62", inverse="#FFFFFF",
             warn="#FFAE93", warnbg="#462D2C", muted="#8099A7")


def duration(sec):
    minutes, seconds = divmod(math.ceil(sec), 60)
    return f"{minutes:02d}:{seconds:02d}"


def clip(text, n):
    return text if len(text) <= n else text[:n-5] + "…" + text[-4:]


class App:
    def __init__(self, root, port):
        self.root, self.port = root, port
        root.title("AutoTyper   /   文本输入助手")
        root.withdraw()
        self.scale = min(max(0.88, root.winfo_screenheight()/900),
                         root.winfo_screenwidth()/1050,
                         max(1, root.winfo_fpixels("1i")/96))
        s = self.s
        root.geometry(f"{s(1070)}x{s(704)}")
        root.minsize(s(944), s(600))
        self.docs = []
        self.pick = -1
        self.job = self.jobdoc = None
        self.modal = self.closing = self.refreshing = False
        self.cfg, note = read_config()
        self.hoterror = self.port.register(self.cfg)
        self.note = note
        self.persist_error = ""
        self.fields = {key: tk.StringVar(root, value=str(value))
                       for key, value in dict(start=1, speed=self.cfg["speed"],
                                             delay=self.cfg["delay"], resume=self.cfg["resume"]).items()}
        self.save_id = self.timer = None
        self.overlay = self.obj = None
        self.overlay_pos = None
        self.lastpaint = 0
        self.build()
        for var in self.fields.values():
            var.trace_add("write", self.changed)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.report_callback_exception = self.on_error
        root.deiconify()
        self.timer = root.after(16, self.pump)

    def s(self, value):
        return int(round(value * self.scale))

    def font(self, size, bold=False):
        return ("Microsoft YaHei UI", -self.s(size), "bold" if bold else "normal")

    @property
    def active(self):
        return self.job is not None and self.job.active

    @property
    def doc(self):
        return self.docs[self.pick] if 0 <= self.pick < len(self.docs) else None

    def panel(self, parent, kind="card", outline=False, **kw):
        return tk.Frame(parent, bg=self.c[kind], highlightthickness=int(outline),
                        highlightbackground=self.c["line"], **kw)

    def label(self, parent, text="", color="ink", size=14, bold=False, **kw):
        kw.setdefault("bg", parent["bg"])
        kw.setdefault("anchor", "w")
        return tk.Label(parent, text=text, fg=self.c[color], font=self.font(size, bold),
                        bd=0, padx=0, pady=0, **kw)

    def button(self, parent, text, command, kind="panel", px=11, py=7, lock=True):
        c = self.c
        color = dict(primary="inverse", warnbg="warn", tint="accent").get(kind, "ink")
        b = tk.Button(parent, text=text, command=command, font=self.font(13, True),
                      bg=c[kind], fg=c[color], disabledforeground=c["muted"],
                      cursor="hand2", padx=self.s(px), pady=self.s(py), bd=0, relief="flat",
                      activebackground=c["hover" if kind == "primary" else "tint"],
                      activeforeground=c["inverse" if kind == "primary" else "accent"],
                      highlightthickness=0, takefocus=1)
        if lock:
            self.controls.append(b)
        return b

    def build(self):
        if self.obj:
            self.obj.destroy()
        self.hide_overlay()
        self.c = c = DAY if self.cfg["theme"] == "light" else NIGHT
        self.controls = []
        self.root.configure(bg=c["bg"])
        s = self.s
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(".", font=self.font(13), background=c["card"], foreground=c["ink"],
                        fieldbackground=c["panel"], bordercolor=c["line"],
                        lightcolor=c["line"], darkcolor=c["line"], arrowcolor=c["dim"])
        style.configure("Treeview", rowheight=s(39), font=self.font(13),
                        background=c["card"], fieldbackground=c["card"], borderwidth=0)
        style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        style.map("Treeview", background=[("selected", c["tint"])],
                  foreground=[("selected", c["accent"])])
        style.configure("Treeview.Heading", font=self.font(12, True), padding=(2, s(7)),
                        background=c["panel"], foreground=c["dim"], relief="flat")
        style.map("Treeview.Heading", background=[("active", c["panel"])])
        style.configure("Vertical.TScrollbar", troughcolor=c["panel"], background=c["line"],
                        arrowsize=s(12), borderwidth=0, relief="flat")
        style.configure("Horizontal.TProgressbar", troughcolor=c["line"], background=c["primary"],
                        borderwidth=0, lightcolor=c["primary"], darkcolor=c["primary"])
        style.map("TCombobox", fieldbackground=[("readonly", c["panel"])],
                  foreground=[("readonly", c["ink"])])
        self.obj = base = self.panel(self.root, "bg")
        base.pack(fill="both", expand=True, padx=s(25), pady=s(19))
        top = self.panel(base, "bg")
        top.pack(fill="x", pady=(0, s(17)))
        logo = tk.Canvas(top, width=s(44), height=s(44), highlightthickness=0, bg=c["primary"])
        logo.pack(side="left", padx=(0, s(12)))
        for row in range(2):
            for col in range(4):
                x, y = 8+col*8, 11+row*8
                logo.create_rectangle(s(x), s(y), s(x+4), s(y+4), fill="white", outline="")
        logo.create_rectangle(s(12), s(28), s(32), s(32), fill="white", outline="")
        brand = self.panel(top, "bg")
        brand.pack(side="left")
        self.label(brand, "AutoTyper", size=23, bold=True).pack(anchor="w")
        self.label(brand, "本地文本输入助手    /    Windows  •  Chrome", "dim", 12).pack(anchor="w")
        self.button(top, "设置", self.settings, "card", 19, 8).pack(side="right")
        self.label(top, "离线运行   ·   仅保存偏好", "accent", 13, True).pack(side="right", padx=s(20))

        footer = self.panel(base, "bg")
        footer.pack(side="bottom", fill="x", pady=(s(13), 0))
        self.status = self.label(footer, "", "dim", 13)
        self.status.pack(side="left")
        self.label(footer, "换行  Shift + Enter     /     Tab  转 4 空格", "dim", 12).pack(side="right")
        actions = self.panel(base, "card", True)
        actions.pack(side="bottom", fill="x", pady=(s(12), 0))
        line = self.panel(actions)
        line.pack(fill="x", padx=s(18), pady=s(14))
        self.launch = self.button(line, "开始倒计时   "+self.cfg["start_key"],
                                  self.begin, "primary", 24, 10)
        self.launch.pack(side="right")
        self.halt = self.button(line, "急停   "+self.cfg["stop_key"], self.stop, "warnbg", 16, 10, False)
        self.halt.pack(side="right", padx=s(11))
        self.label(line, f'{self.cfg["pause_key"]}    暂停 / 继续', "dim", 13, True).pack(side="right", padx=s(10))
        self.estimate = self.label(line, "", "ink", 15, True)
        self.estimate.pack(side="left")
        fields = self.panel(base, "card", True)
        fields.pack(side="bottom", fill="x", pady=(s(14), 0))
        group = self.panel(fields)
        group.pack(fill="x", padx=s(18), pady=s(15))
        self.entries = {}
        for col, (key, caption, unit) in enumerate((
                ("start", "起始位置", "第 1 位起"), ("speed", "速度", "字符/秒"),
                ("delay", "开始倒计时", "秒"), ("resume", "恢复倒计时", "秒"))):
            group.columnconfigure(col, weight=1, uniform="opts")
            frame = self.panel(group)
            frame.grid(row=0, column=col, sticky="ew", padx=(0, s(8)))
            self.label(frame, caption, size=13, bold=True).pack(anchor="w", pady=(0, s(6)))
            e = tk.Entry(frame, textvariable=self.fields[key], font=self.font(16, True), bg=c["panel"],
                         fg=c["ink"], insertbackground=c["ink"], bd=0, justify="center",
                         highlightthickness=1, highlightbackground=c["line"], highlightcolor=c["accent"],
                         disabledbackground=c["bg"], disabledforeground=c["dim"], width=9, exportselection=False)
            e.pack(side="left", ipady=s(5))
            self.entries[key] = e
            self.controls.append(e)
            self.label(frame, unit, "dim", 12).pack(side="left", padx=s(8))

        area = self.panel(base, "bg")
        area.pack(fill="both", expand=True)
        area.grid_rowconfigure(0, weight=1)
        area.grid_columnconfigure(0, weight=44, uniform="panes")
        area.grid_columnconfigure(1, weight=56, uniform="panes")
        left = self.panel(area, "card", True)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, s(7)))
        right = self.panel(area, "card", True)
        right.grid(row=0, column=1, sticky="nsew", padx=(s(7), 0))
        lh = self.panel(left)
        lh.pack(fill="x", padx=s(15), pady=s(13))
        self.counter = self.label(lh, "文件列表", size=16, bold=True)
        self.counter.pack(side="left")
        self.button(lh, "＋ 添加 TXT", self.add, "tint", 12, 6).pack(side="right")
        tools = self.panel(left)
        tools.pack(side="bottom", fill="x", padx=s(10), pady=s(12))
        for label, action in (("重读", self.reload), ("上移", lambda:self.move(-1)),
                              ("下移", lambda:self.move(1)), ("移除", self.remove), ("清空", self.clear)):
            self.button(tools, label, action, "panel", 6, 6).pack(side="left", fill="x", expand=True, padx=s(3))
        frame = self.panel(left)
        frame.pack(fill="both", expand=True, padx=s(10))
        cols = ("name", "count", "lines", "state")
        self.tree = tree = ttk.Treeview(frame, columns=cols, show="headings", selectmode="browse", height=2)
        for key, heading, size, anchor in zip(cols, ("文件名", "字符", "行数", "状态"),
                                             (134, 64, 50, 90), ("w", "center", "center", "center")):
            tree.heading(key, text=heading, anchor=anchor)
            tree.column(key, width=s(size), minwidth=s(40), anchor=anchor, stretch=key=="name")
        self.scroll(frame, tree)
        tree.pack(fill="both", expand=True)
        tree.bind("<<TreeviewSelect>>", self.selected)
        self.empty = self.label(frame, "还没有文件\n点击「添加 TXT」选择一份或多份文本",
                                "dim", 13, justify="center", anchor="center")
        rh = self.panel(right)
        rh.pack(fill="x", padx=s(17), pady=s(17))
        self.title = self.label(rh, "文本预览", size=16, bold=True)
        self.title.pack(side="left")
        self.enc = self.label(rh, "", "dim", 12)
        self.enc.pack(side="right")
        self.desc = self.label(right, "", "dim", 12)
        self.desc.pack(side="bottom", fill="x", padx=s(18), pady=s(13))
        frame = self.panel(right, "panel")
        frame.pack(fill="both", expand=True, padx=s(16))
        self.preview = t = tk.Text(frame, wrap="char", bd=0, highlightthickness=0, bg=c["panel"],
                                   fg=c["ink"], font=self.font(15), height=2, width=10, spacing1=s(4),
                                   spacing3=s(4), padx=s(14), pady=s(10), insertwidth=0,
                                   exportselection=False, relief="flat", undo=False)
        t.tag_configure("first", background=c["primary"], foreground="#FFFFFF")
        t.tag_configure("hint", foreground=c["dim"])
        self.scroll(frame, t)
        t.pack(fill="both", expand=True)
        self.populate(self.pick)

    def scroll(self, parent, view):
        sc = ttk.Scrollbar(parent, orient="vertical", command=view.yview)
        sc.pack(side="right", fill="y")
        view.configure(yscrollcommand=sc.set)

    def values(self, d):
        return (d.path.name, f"{len(d.text):,}", str(d.lines), d.state)

    def populate(self, index):
        self.hide_overlay()
        self.tree.delete(*self.tree.get_children())
        for i, d in enumerate(self.docs):
            self.tree.insert("", "end", iid=str(i), values=self.values(d))
        self.counter.config(text=f"文件列表   {len(self.docs)}")
        self.pick = min(index, len(self.docs)-1)
        if self.pick >= 0:
            self.empty.place_forget()
            self.tree.selection_set(str(self.pick))
            self.tree.see(str(self.pick))
        else:
            self.empty.place(relx=.5, rely=.55, anchor="center")
        self.show_selected()

    def selected(self, event=None):
        sel = self.tree.selection()
        if not sel or int(sel[0]) == self.pick:
            return
        if self.active:
            self.tree.selection_set(str(self.pick))
            return
        self.pick = int(sel[0])
        self.hide_overlay()
        self.note = ""
        self.show_selected()

    def show_selected(self):
        self.refreshing = True
        d = self.doc
        self.fields["start"].set(d.start if d else "1")
        self.title.config(text=clip(d.path.name, 21) if d else "文本预览")
        self.enc.config(text=d.encoding if d else "只读")
        self.preview.config(state="normal")
        self.preview.delete("1.0", "end")
        if d and d.text:
            self.preview.insert("1.0", d.text)
        else:
            self.preview.insert("1.0", d.error if d else (
                "在左侧选择文件，核对文字与起始位置。\n\n"
                "开始倒计时后，切到 Chrome 并点击目标输入框。\n"
                "每次只发送选中的一份文本，完成后请自行核对。"), "hint")
        self.preview.config(state="disabled")
        self.refreshing = False
        self.changed()

    def dialog(self, func, *args, **kw):
        prior = self.modal
        self.modal = True
        try:
            return func(*args, **kw)
        finally:
            self.port.messages.clear()
            self.modal = prior

    def choose(self, found):
        a, b = list(found)
        txt = (f"同一份文件有两种解读，请检查样例。\n\n"
               f"是    {a}\n{found[a][:90]}\n\n否    {b}\n{found[b][:90]}\n\n"
               "取消将停止读取此文件。")
        ans = self.dialog(messagebox.askyesnocancel, "确认文本编码", txt, parent=self.root)
        return None if ans is None else a if ans else b

    def add(self):
        if self.active:
            return
        paths = self.dialog(filedialog.askopenfilenames, parent=self.root,
                            title="选择一份或多份 TXT", filetypes=[("文本文件", "*.txt")])
        if paths:
            self.load_paths(paths)

    def load_paths(self, paths):
        if self.active:
            return
        first, errors = None, []
        for path in paths:
            p = Path(path)
            if p.suffix.lower() != ".txt":
                errors.append("请选择 TXT 文件")
                continue
            index = next((i for i, d in enumerate(self.docs) if d.path == p), None)
            if index is None:
                index = len(self.docs)
                doc = Document(p)
                doc.load(self.choose)
                self.docs.append(doc)
                if doc.error:
                    errors.append(p.name + "    " + doc.error)
            if first is None:
                first = index
        self.note = ""
        self.populate(first if first is not None else self.pick)
        if errors:
            self.dialog(messagebox.showwarning, "部分文件未读取", "\n".join(errors[:5]), parent=self.root)

    def reload(self):
        if self.doc and not self.active:
            self.doc.load(self.choose)
            self.note = "文件已重新读取，起始位置已重置。" if not self.doc.error else ""
            self.populate(self.pick)

    def move(self, step):
        target = self.pick + step
        if self.doc and not self.active and 0 <= target < len(self.docs):
            self.docs[self.pick], self.docs[target] = self.docs[target], self.doc
            self.populate(target)

    def remove(self):
        if self.doc and not self.active:
            self.docs.pop(self.pick)
            self.note = ""
            self.populate(self.pick)

    def clear(self):
        if not self.active:
            self.docs.clear()
            self.note = ""
            self.populate(-1)

    def timing(self):
        return {k: number(self.fields[k].get(), *LIMITS[k], label)
                for k, label in (("speed", "速度"), ("delay", "开始倒计时"), ("resume", "恢复倒计时"))}

    def inputs(self):
        opts = self.timing()
        if not self.doc:
            raise ValueError("请先选择一份 TXT 文件。")
        if not self.doc.text:
            raise ValueError(self.doc.error or "文件为空")
        opts["start"] = number(self.fields["start"].get(), 1, len(self.doc.text), "起始位置")
        return opts

    def changed(self, *_):
        if self.refreshing or self.active or self.closing:
            return
        if self.doc:
            self.doc.start = self.fields["start"].get()
        if self.save_id:
            self.root.after_cancel(self.save_id)
        self.save_id = self.root.after(450, self.persist)
        self.preview.tag_remove("first", "1.0", "end")
        try:
            opts = self.inputs()
            start, total = opts["start"], len(self.doc.text)
            before = self.doc.text[:start-1]
            # Tk 8 在 Windows 中以 UTF-16 索引列，Tk 9 以 Unicode 码点索引。
            tail = before.rsplit("\n", 1)[-1]
            col = int(self.root.tk.call("string", "length", tail))
            where = f"{before.count(chr(10))+1}.{col}"
            self.preview.tag_add("first", where, where+" + 1 chars")
            self.preview.see(where)
            self.desc.config(text=f"起点  {start:,}  /  {total:,}     ·     {self.doc.lines:,} 行     ·     已按发送格式预览")
            count = total-start+1
            self.estimate.config(text=f"待发送   {count:,} 字符       预计   {duration(count/opts['speed'])}")
            issue = ""
        except ValueError as exc:
            issue = str(exc)
            self.desc.config(text=issue)
            self.estimate.config(text="待发送   —          预计   —")
        self.launch.config(state="disabled" if self.hoterror or issue else "normal")
        self.halt.config(state="disabled")
        problem = self.hoterror or self.persist_error or (issue if self.doc else "")
        self.status.config(text=problem or self.note or "输入过程中点击、按键或切换窗口将自动暂停。",
                           fg=self.c["warn" if problem else "dim"])

    def persist(self):
        self.save_id = None
        try:
            self.cfg.update(self.timing())
        except ValueError:
            pass
        try:
            save_config(self.cfg)
            self.persist_error = ""
        except OSError:
            self.persist_error = "无法保存偏好，请将程序解压到可写目录。"
            if not self.closing:
                self.status.configure(text=self.persist_error, fg=self.c["warn"])

    def settings(self):
        if self.active or self.modal:
            return
        self.dialog(self.settings_window)

    def settings_window(self):
        s = self.s
        dlg = tk.Toplevel(self.root)
        dlg.title("设置")
        dlg.configure(bg=self.c["card"])
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.grab_set()
        box = self.panel(dlg)
        box.pack(padx=s(26), pady=s(22))
        self.label(box, "界面与快捷键", size=19, bold=True).grid(row=0, column=0, columnspan=2, sticky="w")
        self.label(box, "全局按键需互不相同，保存后生效。", "dim", 13).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(5, s(12)))
        form = {}
        for row, (key, caption) in enumerate((("theme", "主题"), ("opacity", "悬浮窗透明度 (%)"),
                             ("start_key", "开始"), ("pause_key", "暂停 / 继续"), ("stop_key", "急停")), 2):
            self.label(box, caption).grid(row=row, column=0, sticky="w", pady=s(8), padx=(0, s(45)))
            val = self.cfg[key]
            if key == "theme":
                val = "浅色" if val == "light" else "深色"
            var = form[key] = tk.StringVar(dlg, str(val))
            if key == "opacity":
                widget = ttk.Spinbox(box, from_=50, to=100, textvariable=var, width=13, font=self.font(14))
            else:
                widget = ttk.Combobox(box, textvariable=var, state="readonly", width=13,
                                      values=("浅色", "深色") if key == "theme" else OPTIONS, font=self.font(14))
            widget.grid(row=row, column=1, sticky="ew", ipady=s(3))
        def apply():
            data = {key: var.get() for key, var in form.items()}
            data["theme"] = "light" if data["theme"] == "浅色" else "dark"
            try:
                data["opacity"] = number(data["opacity"], 50, 100, "透明度")
                options = clean_config({**self.cfg, **data})
            except ValueError as exc:
                messagebox.showwarning("设置无效", str(exc), parent=dlg)
                return
            self.hoterror = self.port.register(options)
            self.cfg = options
            self.persist()
            dlg.destroy()
            self.note = "设置已保存。" if not self.persist_error else ""
            self.build()
        bar = self.panel(box)
        bar.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(s(18), 0))
        self.button(bar, "保存设置", apply, "primary", px=22, lock=False).pack(side="right")
        self.button(bar, "取消", dlg.destroy, px=20, lock=False).pack(side="right", padx=s(10))
        dlg.geometry(f"+{max(0, self.root.winfo_rootx()+self.root.winfo_width()//2-s(190))}"
                     f"+{max(0, self.root.winfo_rooty()+self.root.winfo_height()//2-s(195))}")
        self.root.wait_window(dlg)

    def hide_overlay(self):
        if self.overlay:
            self.overlay.destroy()
            self.overlay = None

    def show_overlay(self):
        self.hide_overlay()
        s, c = self.s, self.c
        w = self.overlay = tk.Toplevel(self.root)
        w.withdraw()
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        w.attributes("-alpha", self.cfg["opacity"]/100)
        w.configure(bg=c["line"])
        box = self.panel(w)
        box.pack(fill="both", expand=True, padx=1, pady=1)
        head = self.panel(box, "tint")
        head.pack(fill="x")
        self.ol_title = self.label(head, clip(self.jobdoc.path.name, 17), "accent", 13, True)
        self.ol_title.pack(side="left", padx=s(14), pady=s(8))
        self.ol_close = self.button(head, "急停", self.overlay_action, "tint", 13, 6, False)
        self.ol_close.pack(side="right")
        inner = self.panel(box)
        inner.pack(fill="x", padx=s(15), pady=s(10))
        row = self.panel(inner)
        row.pack(fill="x")
        self.ol_state = self.label(row, size=17, bold=True)
        self.ol_state.pack(side="left")
        self.ol_ratio = self.label(row, color="accent", size=18, bold=True)
        self.ol_ratio.pack(side="right")
        self.ol_bar = ttk.Progressbar(inner, length=s(330), maximum=100)
        self.ol_bar.pack(fill="x", pady=s(9))
        self.ol_count = self.label(inner, size=13)
        self.ol_count.pack(fill="x")
        self.ol_eta = self.label(inner, color="dim", size=13)
        self.ol_eta.pack(fill="x", pady=(s(4), 0))
        self.ol_note = self.label(inner, color="accent", size=12, wraplength=s(330), justify="left")
        self.ol_note.pack(fill="x", pady=(s(6), 0))
        self.label(inner, f'{self.cfg["start_key"]} 开始      {self.cfg["pause_key"]} 暂停 / 继续      '
                   f'{self.cfg["stop_key"]} 急停', "dim", 12).pack(fill="x", pady=(s(6), 0))
        def down(event):
            self.drag = (event.x_root-w.winfo_x(), event.y_root-w.winfo_y())
        def move(event):
            x = min(self.root.winfo_screenwidth()-s(362), max(0, event.x_root-self.drag[0]))
            y = min(self.root.winfo_screenheight()-s(235), max(0, event.y_root-self.drag[1]))
            self.overlay_pos = (x, y)
            w.geometry(f"+{x}+{y}")
        for elem in (head, self.ol_title):
            elem.configure(cursor="fleur")
            elem.bind("<ButtonPress-1>", down)
            elem.bind("<B1-Motion>", move)
        x, y = self.overlay_pos or (self.root.winfo_screenwidth()-s(390), s(75))
        w.geometry(f"+{max(0,x)}+{max(0,y)}")
        w.deiconify()

    def overlay_action(self):
        if self.active:
            self.stop()
        else:
            self.hide_overlay()

    def begin(self):
        if self.modal or self.active or self.closing or self.hoterror:
            return
        try:
            opts = self.inputs()
        except ValueError as exc:
            self.status.config(text=str(exc), fg=self.c["warn"])
            return
        d = self.doc
        if d.completed and not self.dialog(messagebox.askyesno, "确认再次输入",
                "此文件已经完成过一次。确定要再次发送吗？", parent=self.root, default="no"):
            return
        if len(d.text) > 10000 and not self.dialog(messagebox.askyesno, "长文本提醒",
                f"转换后共 {len(d.text):,} 个字符，超过 10,000。确定继续吗？",
                parent=self.root, default="no"):
            return
        self.persist()
        self.jobdoc = d
        self.job = Job(d.text, opts["start"], opts["speed"], opts["delay"], opts["resume"], self.port)
        self.note = ""
        for elem in self.controls:
            elem.config(state="disabled")
        self.halt.config(state="normal")
        self.show_overlay()
        self.job.deadline = self.job.clock() + opts["delay"]
        self.paint()

    def paint(self):
        j = self.job
        if not j:
            return
        label = STATES[j.state]
        if j.state in ("countdown", "resuming"):
            label += f"    {max(0, math.ceil(j.deadline-j.clock()))} 秒"
        note = j.reason or dict(countdown="请切至 Chrome 并点入目标输入框。",
                               typing="手动按键、点击或切窗将暂停输入。",
                               resuming="请保持当前窗口和光标位置。").get(j.state, "")
        if j.state == "paused":
            note = note.rstrip("。") + f'。定位后按 {self.cfg["pause_key"]} 继续。'
        if self.jobdoc.state != STATES[j.state]:
            self.jobdoc.state = STATES[j.state]
            self.tree.item(str(self.pick), values=self.values(self.jobdoc))
        if self.overlay:
            ratio = j.sent * 100 / j.total
            self.ol_title.config(text=clip(self.jobdoc.path.name, 17))
            self.ol_state.config(text=label)
            self.ol_ratio.config(text="100%" if j.sent == j.total else f"{min(99.9,ratio):.1f}%")
            self.ol_bar["value"] = ratio
            position = min(j.start + j.sent, len(j.text))
            self.ol_count.config(text=f"本次已发  {j.sent:,} / {j.total:,}      原文位置  {position:,}")
            self.ol_eta.config(text=f"速度  {j.rate} 字符/秒      预计剩余  {duration(j.remaining)}"
                               if j.active else "本次任务已结束")
            self.ol_note.config(text=note)
            self.ol_close.config(text="急停" if j.active else "关闭")
        self.status.config(text=note, fg=self.c["accent"])
        self.estimate.config(text=f"{label}     {j.sent:,} / {j.total:,}")
        self.lastpaint = time.perf_counter()

    def finish(self):
        self.port.disarm()
        if self.job.state == "completed":
            self.jobdoc.completed = True
        self.paint()
        self.note = self.job.reason
        self.jobdoc = self.job = None
        for elem in self.controls:
            elem.config(state="normal")
        self.changed()

    def stop(self):
        if self.active:
            self.job.stop()
            self.finish()

    def cycle(self):
        p = self.port
        if self.modal:
            p.messages.clear()
            return
        if 3 in p.messages or getattr(p, "aborting", False):
            p.messages.clear()
            self.stop()
            return
        old = self.job.state if self.active else ""
        while p.messages:
            action = p.messages.popleft()
            if action == 3:
                p.messages.clear()
                self.stop()
                return
            elif action == 1:
                self.begin()
            elif action == 2 and self.active:
                self.job.toggle()
                if not self.job.active:
                    self.finish()
                    p.messages.clear()
                    return
        if not self.active:
            return
        j = self.job
        if j.state in ("resuming", "typing") or (j.state == "countdown" and j.clock() >= j.deadline):
            try:
                if not p.active_hooks:
                    p.arm()
            except OSError:
                j.finish("failed", "无法启用键鼠保护，本次任务已终止。")
        # 从未受保护的首次倒计时过渡到发送前，必须已成功启用保护。
        if j.state != "countdown" or p.active_hooks:
            j.tick()
        if getattr(p, "aborting", False) or 3 in p.messages:
            p.messages.clear()
            if j.active:
                j.stop()
        if not j.active:
            self.finish()
        else:
            if j.state == "paused":
                p.disarm()
            if j.state != old or time.perf_counter()-self.lastpaint > .085:
                self.paint()

    def pump(self):
        self.timer = None
        if self.closing:
            return
        try:
            self.cycle()
        except Exception:
            self.on_error(*sys.exc_info())
        if not self.closing:
            ms = 16
            if self.active:
                if self.job.state == "typing":
                    ms = min(6, max(1, int((self.job.deadline-self.job.clock())*1000)))
                else:
                    ms = 10
            self.timer = self.root.after(ms, self.pump)

    def on_error(self, *_):
        self.port.disarm()
        if self.job:
            self.job.finish("failed", "操作异常，任务已停止。请检查末尾文字。")
            self.finish()
        self.status.config(text="操作异常，已停止输入。请检查文件、窗口及设置。", fg=self.c["warn"])

    def close(self):
        if self.closing:
            return
        self.closing = True
        if self.timer:
            self.root.after_cancel(self.timer)
        if self.save_id:
            self.root.after_cancel(self.save_id)
        self.port.close()
        self.persist()
        self.job = self.jobdoc = None
        self.docs.clear()
        self.root.destroy()


def run():
    u.SetProcessDPIAware()
    try:
        lock = acquire()
    except OSError:
        messagebox.showerror("AutoTyper", "无法确认单实例运行，已取消启动。")
        return
    if not lock:
        messagebox.showinfo("AutoTyper", "已有一个 AutoTyper 正在运行，请使用原窗口。")
        return
    port = None
    try:
        root = tk.Tk()
        root.withdraw()
        try:
            port = WindowsPort()
        except OSError:
            messagebox.showerror("AutoTyper", "无法创建快捷键窗口，请在 Windows 桌面启动。", parent=root)
            return
        app = App(root, port)
        root.mainloop()
    finally:
        if port:
            port.close()
        close_handle(lock)


if __name__ == "__main__":
    run()
