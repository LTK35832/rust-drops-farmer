"""Rust Drops Farmer: окно, трей, автозапуск."""
from __future__ import annotations

import argparse
import hashlib
import io
import os
import queue
import socket
import sys
import threading
import time
import tkinter as tk
import urllib.request
from pathlib import Path
from tkinter import messagebox, ttk

from config import APP_NAME, Settings, data_dir
from core import Manager
from version import VERSION

try:
    import pystray
except Exception:  # без трея тоже работаем
    pystray = None
try:
    from PIL import Image, ImageDraw, ImageFont, ImageTk
except Exception:
    Image = ImageDraw = ImageFont = ImageTk = None

LOCK_PORT = 47653
FACEPUNCH = {
    "twitch": "https://twitch.facepunch.com/connect",
    "kick": "https://kick.facepunch.com/connect",
}

BG, CARD, CARD2, FG, MUTED = "#14161b", "#1d2028", "#262a34", "#e8eaf0", "#8b91a1"
ACCENT = {"twitch": "#9146ff", "kick": "#53fc18"}
RUST = "#cd412b"
STATUS_COLOR = {
    "off": "#5b6070", "starting": "#e0b84a", "searching": "#e0b84a", "connecting": "#e0b84a",
    "watching": "#3ddc84", "need_login": "#ef6a5b", "error": "#ef6a5b", "waiting": "#5aa9ff",
}


# ───────────────────────────── Системное ─────────────────────────────

def set_keep_awake(on: bool):
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(
            ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))
    except Exception:
        pass


def launch_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --minimized'
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    interp = pyw if pyw.exists() else exe
    return f'"{interp}" "{Path(__file__).resolve()}" --minimized'


def set_autostart(enabled: bool):
    if sys.platform != "win32":
        return
    import winreg
    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                         r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE)
    try:
        if enabled:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, launch_command())
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass
    finally:
        winreg.CloseKey(key)


def make_icon(size: int = 64):
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((2, 2, size - 3, size - 3), radius=size // 5, fill=RUST)
    try:
        font = ImageFont.truetype("arialbd.ttf", int(size * 0.66))
    except Exception:
        try:
            font = ImageFont.truetype("arial.ttf", int(size * 0.66))
        except Exception:
            font = ImageFont.load_default()
    d.text((size / 2, size / 2 + 1), "R", fill="white", font=font, anchor="mm")
    return img


class SingleInstance:
    """Одна копия программы. Если запущена другая версия, новая просит старую закрыться и занимает её место."""

    def __init__(self, on_cmd):
        self.on_cmd = on_cmd
        self.sock = None
        self.first = self._bind()
        self.replaced = False
        if self.first:
            return
        try:
            c = socket.create_connection(("127.0.0.1", LOCK_PORT), timeout=2)
            c.sendall(("ver:" + VERSION).encode())
            c.close()
        except Exception:
            pass
        for _ in range(60):          # ждём до 30 секунд, пока старая копия закроется
            time.sleep(0.5)
            if self._bind():
                self.first = self.replaced = True
                return

    def _bind(self) -> bool:
        sk = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sk.bind(("127.0.0.1", LOCK_PORT))
            sk.listen(4)
        except OSError:
            sk.close()
            return False
        self.sock = sk
        threading.Thread(target=self._serve, daemon=True).start()
        return True

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
                data = conn.recv(64).decode(errors="ignore")
                conn.close()
                self.on_cmd(data)
            except Exception:
                return


# ───────────────────────────── Карточка площадки ─────────────────────────────

class PlatformCard(tk.Frame):
    def __init__(self, master, app: "App", key: str, title: str):
        super().__init__(master, bg=CARD, highlightthickness=1, highlightbackground=CARD2)
        self.app, self.key, self.title_text = app, key, title
        accent = ACCENT[key]

        top = tk.Frame(self, bg=CARD)
        top.pack(fill="x", padx=14, pady=(10, 2))
        self.dot = tk.Label(top, text="●", fg=STATUS_COLOR["off"], bg=CARD, font=("Segoe UI", 12))
        self.dot.pack(side="left")
        tk.Label(top, text=title, fg=accent, bg=CARD, font=("Segoe UI Semibold", 13)).pack(side="left", padx=(6, 0))
        self.enabled = tk.BooleanVar(value=getattr(app.cfg, f"{key}_enabled"))
        ttk.Checkbutton(top, text="Вкл.", variable=self.enabled, style="Card.TCheckbutton",
                        command=self._toggle_enabled).pack(side="right")
        ttk.Button(top, text="Привязать Steam", style="Small.TButton",
                   command=lambda: app.mgr.open_url(key, FACEPUNCH[key])).pack(side="right", padx=(0, 8))
        ttk.Button(top, text="Войти", style="Small.TButton",
                   command=lambda: app.mgr.request_login(key)).pack(side="right", padx=(0, 6))

        self.status = tk.Label(self, text="Остановлено", fg=MUTED, bg=CARD, anchor="w",
                               font=("Segoe UI", 9), wraplength=520, justify="left")
        self.status.pack(fill="x", padx=14)

        info = tk.Frame(self, bg=CARD)
        info.pack(fill="x", padx=14, pady=(4, 0))
        tk.Label(info, text="Аккаунт", fg=MUTED, bg=CARD, font=("Segoe UI", 9), width=8, anchor="w").grid(row=0, column=0, sticky="w")
        self.account = tk.Label(info, text="—", fg=FG, bg=CARD, font=("Segoe UI", 9), anchor="w")
        self.account.grid(row=0, column=1, sticky="we")
        self.claimed = tk.Label(info, text="", fg=MUTED, bg=CARD, font=("Segoe UI", 9), anchor="e")
        self.claimed.grid(row=0, column=2, sticky="e")
        tk.Label(info, text="Сейчас", fg=MUTED, bg=CARD, font=("Segoe UI", 9), width=8, anchor="w").grid(row=1, column=0, sticky="w")
        self.drop = tk.Label(info, text="—", fg=FG, bg=CARD, font=("Segoe UI", 9), anchor="w")
        self.drop.grid(row=1, column=1, columnspan=2, sticky="we")
        info.columnconfigure(1, weight=1)

        bar = tk.Frame(self, bg=CARD)
        bar.pack(fill="x", padx=14, pady=(6, 12))
        self.pb = ttk.Progressbar(bar, style=f"{key}.Horizontal.TProgressbar", maximum=100, length=300)
        self.pb.pack(side="left", fill="x", expand=True)
        self.pct = tk.Label(bar, text="—", fg=FG, bg=CARD, width=6, anchor="e", font=("Segoe UI Semibold", 10))
        self.pct.pack(side="left", padx=(8, 0))

        self.render({"status": "off", "text": "Остановлено", "user": getattr(app.cfg, f"{key}_user"),
                     "channel": "", "drop": "", "percent": None})

    def _toggle_enabled(self):
        on = self.enabled.get()
        setattr(self.app.cfg, f"{self.key}_enabled", on)
        self.app.save()
        if self.app.running:
            (self.app.mgr.start if on else self.app.mgr.stop)(self.key)

    def render(self, st: dict):
        status = st.get("status", "off")
        self.dot.config(fg=STATUS_COLOR.get(status, MUTED))
        self.status.config(text=st.get("text", ""))
        user = st.get("user") or ""
        self.account.config(text=f"✓ {user}" if user else "не подключён",
                            fg="#3ddc84" if user else "#ef6a5b")
        self.drop.config(text=st.get("drop") or "—")
        pct = st.get("percent")
        if pct is None:
            if status in ("watching", "searching"):
                self.pb.config(mode="indeterminate")
                self.pb.start(14)
            else:
                self.pb.stop()
                self.pb.config(mode="determinate", value=0)
            self.pct.config(text="—")
        else:
            self.pb.stop()
            self.pb.config(mode="determinate", value=pct)
            self.pct.config(text=f"{pct:.0f}%")
        total = getattr(self.app.cfg, f"claimed_{self.key}")
        self.claimed.config(text=f"Получено: {total}")


# ───────────────────────────── Список скинов ─────────────────────────────

THUMB = 44


class SkinRow(tk.Frame):
    def __init__(self, master, panel: "SkinsPanel", key: str):
        super().__init__(master, bg=CARD)
        self.panel, self.key, self.img_url = panel, key, ""
        self.pic = tk.Label(self, bg=CARD2, width=THUMB // 8, height=THUMB // 16, bd=0)
        self.pic.grid(row=0, column=0, rowspan=2, padx=(0, 10), pady=3)
        self.name = tk.Label(self, text="", fg=FG, bg=CARD, anchor="w", font=("Segoe UI", 9))
        self.name.grid(row=0, column=1, sticky="we")
        self.bar = ttk.Progressbar(self, style=f"{key}.Horizontal.TProgressbar", maximum=100, length=200)
        self.bar.grid(row=1, column=1, sticky="we")
        self.state = tk.Label(self, text="", fg=MUTED, bg=CARD, anchor="e", width=11, font=("Segoe UI Semibold", 9))
        self.state.grid(row=0, column=2, rowspan=2, padx=(10, 0))
        self.columnconfigure(1, weight=1)

    def set(self, d: dict):
        self.name.config(text=d["name"])
        st, pct = d["status"], d.get("pct")
        self.bar.config(value=100 if st == "claimed" else (pct or 0))
        text, col = {
            "claimed": ("✓ получен", "#3ddc84"),
            "claimable": ("Забрать!", "#e0b84a"),
            "progress": (f"{(pct or 0):.0f}%", FG),
            "locked": ("не начат", MUTED),
        }[st]
        self.state.config(text=text, fg=col)
        url = d.get("img") or ""
        if url and url != self.img_url:
            self.img_url = url
            self.panel.app.request_thumb(url, self._got_photo)

    def _got_photo(self, photo):
        try:
            self.pic.config(image=photo, width=photo.width(), height=photo.height())
            self.pic.image = photo
        except Exception:
            pass


class SkinsPanel(tk.Frame):
    def __init__(self, master, app: "App"):
        super().__init__(master, bg=CARD, highlightthickness=1, highlightbackground=CARD2)
        self.app = app
        tk.Label(self, text="Скины", fg=FG, bg=CARD, font=("Segoe UI Semibold", 12)).pack(anchor="w", padx=14, pady=(10, 2))
        wrap = tk.Frame(self, bg=CARD)
        wrap.pack(fill="both", expand=True, padx=(14, 4), pady=(0, 10))
        self.canvas = tk.Canvas(wrap, bg=CARD, highlightthickness=0, height=120)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.canvas.yview)
        self.inner = tk.Frame(self.canvas, bg=CARD)
        self.win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self.win, width=e.width))
        self.canvas.configure(yscrollcommand=sb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.canvas.bind("<Enter>", lambda e: self.canvas.bind_all("<MouseWheel>", self._wheel))
        self.canvas.bind("<Leave>", lambda e: self.canvas.unbind_all("<MouseWheel>"))

        self.sections: dict[str, dict] = {}
        for key, title in (("twitch", "Twitch"), ("kick", "Kick")):
            frame = tk.Frame(self.inner, bg=CARD)
            frame.pack(fill="x", pady=(0, 8))
            head = tk.Label(frame, text=title, fg=ACCENT[key], bg=CARD, anchor="w", font=("Segoe UI Semibold", 10))
            head.pack(fill="x")
            empty = tk.Label(frame, text="Нет данных. Войдите в аккаунт и запустите добычу.", fg=MUTED, bg=CARD,
                             anchor="w", font=("Segoe UI", 9))
            empty.pack(fill="x", pady=2)
            body = tk.Frame(frame, bg=CARD)
            body.pack(fill="x")
            self.sections[key] = dict(title=title, head=head, empty=empty, body=body, rows={})

    def _wheel(self, e):
        self.canvas.yview_scroll(int(-e.delta / 120), "units")

    def update_drops(self, key: str, drops: list):
        sec = self.sections[key]
        rows: dict[str, SkinRow] = sec["rows"]
        names = [d["name"].lower() for d in drops]
        for n in list(rows):
            if n not in names:
                rows.pop(n).destroy()
        for r in rows.values():
            r.pack_forget()
        for d in drops:
            n = d["name"].lower()
            if n not in rows:
                rows[n] = SkinRow(sec["body"], self, key)
            rows[n].set(d)
            rows[n].pack(fill="x")
        got = sum(1 for d in drops if d["status"] == "claimed")
        sec["head"].config(text=f"{sec['title']} · получено {got} из {len(drops)}" if drops else sec["title"])
        if drops:
            sec["empty"].pack_forget()
        else:
            sec["empty"].pack(fill="x", pady=2, before=sec["body"])


# ───────────────────────────── Приложение ─────────────────────────────

class App:
    def __init__(self, minimized: bool):
        self.cfg_path = data_dir() / "settings.json"
        self.cfg = Settings.load(self.cfg_path)
        self.q: "queue.Queue" = queue.Queue()
        self.running = False
        self.states: dict[str, dict] = {}
        self.tray = None
        self.tray_hint_shown = False
        self.thumbs: dict = {}
        self.thumb_waiters: dict = {}
        self.quitting = False

        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(f"Rust Drops Farmer v{VERSION}")
        self.root.geometry(f"620x{min(880, max(660, self.root.winfo_screenheight() - 100))}")
        self.root.minsize(560, 620)
        self.root.configure(bg=BG)
        self._style()
        self._icon()

        self.single = SingleInstance(self._on_instance_msg)
        if not self.single.first:
            messagebox.showwarning(
                "Rust Drops Farmer",
                f"Уже работает другая копия программы (более старая версия).\n\n"
                f"Закройте её: значок в трее (около часов) → правая кнопка → «Выход», "
                f"затем запустите версию {VERSION} снова.")
            self.root.destroy()
            sys.exit(0)
        self.mgr = Manager(self.cfg, lambda k, kind, p: self.q.put((k, kind, p)))

        self._build()
        self._start_tray()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.bind("<Unmap>", self.on_unmap)
        self.root.after(200, self.pump)

        if not (minimized or self.cfg.start_minimized):
            self.show_window()
        known = self.cfg.twitch_user or self.cfg.kick_user
        if self.cfg.auto_start_farming and known:
            self.root.after(1500, self.start_all)

    def _on_instance_msg(self, data: str):
        """Сообщение от второго запуска. Другая версия: закрываемся, чтобы она заняла место."""
        if data.startswith("ver:") and data[4:] != VERSION:
            self.q.put(("app", "cmd", "quit"))
        else:
            self.q.put(("app", "cmd", "show"))

    # --- оформление ---
    def _style(self):
        st = ttk.Style(self.root)
        st.theme_use("clam")
        st.configure("Flat.TButton", background=CARD2, foreground=FG, borderwidth=0, padding=(12, 6),
                     font=("Segoe UI", 9))
        st.map("Flat.TButton", background=[("active", "#323746")])
        st.configure("Small.TButton", background=CARD2, foreground=FG, borderwidth=0, padding=(10, 4),
                     font=("Segoe UI", 9))
        st.map("Small.TButton", background=[("active", "#323746")])
        st.configure("Main.TButton", background=RUST, foreground="white", borderwidth=0, padding=(16, 10),
                     font=("Segoe UI Semibold", 11))
        st.map("Main.TButton", background=[("active", "#e0523b")])
        st.configure("Card.TCheckbutton", background=CARD, foreground=MUTED, font=("Segoe UI", 9))
        st.map("Card.TCheckbutton", background=[("active", CARD)])
        for k, col in ACCENT.items():
            st.configure(f"{k}.Horizontal.TProgressbar", troughcolor=CARD2, background=col,
                         bordercolor=CARD, lightcolor=col, darkcolor=col, thickness=14)

    def _icon(self):
        if ImageTk is None:
            return
        try:
            self._tk_icon = ImageTk.PhotoImage(make_icon(64))
            self.root.iconphoto(True, self._tk_icon)
        except Exception:
            pass

    def _build(self):
        head = tk.Frame(self.root, bg=BG)
        head.pack(fill="x", padx=18, pady=(12, 6))
        tk.Label(head, text="Rust Drops Farmer", fg=FG, bg=BG, font=("Segoe UI Semibold", 18)).pack(side="left")
        tk.Label(head, text=f"v{VERSION}", fg=MUTED, bg=BG, font=("Segoe UI", 10)).pack(side="left", padx=(8, 0), pady=(8, 0))
        ttk.Button(head, text="⚙ Настройки", style="Flat.TButton", command=self.open_settings).pack(side="right")

        self.cards = {
            "twitch": PlatformCard(self.root, self, "twitch", "Twitch"),
            "kick": PlatformCard(self.root, self, "kick", "Kick"),
        }
        for c in self.cards.values():
            c.pack(fill="x", padx=18, pady=4)
        self.skins = SkinsPanel(self.root, self)
        self.skins.pack(fill="both", expand=True, padx=18, pady=(6, 4))

        row = tk.Frame(self.root, bg=BG)
        row.pack(fill="x", padx=18, pady=(10, 6))
        self.main_btn = ttk.Button(row, text="▶  Запустить", style="Main.TButton", command=self.toggle)
        self.main_btn.pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Диагностика", style="Flat.TButton", command=self.diagnose).pack(side="left", padx=(8, 0))

        self.log = tk.Text(self.root, height=4, bg=CARD, fg=MUTED, bd=0, highlightthickness=0,
                           font=("Consolas", 9), wrap="word", state="disabled", padx=10, pady=8)
        self.log.pack(fill="x", padx=18, pady=(6, 16))
        self.write_log(f"Версия {VERSION}. Нажмите «Войти» у каждой площадки, затем «Запустить».")

    def write_log(self, line: str):
        stamp = time.strftime("%H:%M:%S")
        self.log.config(state="normal")
        self.log.insert("end", f"{stamp}  {line}\n")
        if int(self.log.index("end-1c").split(".")[0]) > 400:
            self.log.delete("1.0", "50.0")
        self.log.see("end")
        self.log.config(state="disabled")
        try:
            with open(data_dir() / "farmer.log", "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d')} {stamp}  {line}\n")
        except Exception:
            pass

    # --- миниатюры скинов ---
    def request_thumb(self, url: str, cb):
        if url in self.thumbs:
            cb(self.thumbs[url])
            return
        first = url not in self.thumb_waiters
        self.thumb_waiters.setdefault(url, []).append(cb)
        if first:
            threading.Thread(target=self._fetch_thumb, args=(url,), daemon=True).start()

    def _fetch_thumb(self, url: str):
        path = None
        try:
            cache = data_dir() / "img"
            cache.mkdir(exist_ok=True)
            f = cache / (hashlib.sha1(url.encode()).hexdigest() + ".png")
            if not f.exists():
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                raw = urllib.request.urlopen(req, timeout=15).read()
                im = Image.open(io.BytesIO(raw)).convert("RGBA")
                im.thumbnail((THUMB, THUMB))
                im.save(f)
            path = str(f)
        except Exception:
            pass
        self.q.put(("app", "thumb", (url, path)))

    # --- действия ---
    def save(self):
        self.cfg.save(self.cfg_path)

    def start_all(self):
        any_on = False
        for k in ("twitch", "kick"):
            if getattr(self.cfg, f"{k}_enabled"):
                self.mgr.start(k)
                any_on = True
        if any_on:
            self.running = True
            self.refresh_main_btn()
            if self.cfg.keep_awake:
                set_keep_awake(True)

    def stop_all(self):
        self.mgr.stop_all()
        self.running = False
        self.refresh_main_btn()
        set_keep_awake(False)

    def toggle(self):
        (self.stop_all if self.running else self.start_all)()

    def refresh_main_btn(self):
        self.main_btn.config(text="■  Остановить" if self.running else "▶  Запустить")

    def diagnose(self):
        if not self.running:
            messagebox.showinfo("Диагностика", "Сначала запустите добычу, затем нажмите «Диагностика».")
            return
        for k in ("twitch", "kick"):
            self.mgr.diagnose(k)
        self.write_log("Собираю диагностику (скриншоты и данные инвентаря)…")

    # --- сообщения от ядра ---
    def pump(self):
        try:
            while True:
                key, kind, payload = self.q.get_nowait()
                self.handle(key, kind, payload)
        except queue.Empty:
            pass
        if not self.quitting:
            self.root.after(200, self.pump)

    def handle(self, key, kind, payload):
        if kind == "state":
            self.states[key] = payload
            self.cards[key].render(payload)
            self.skins.update_drops(key, payload.get("drops") or [])
            self.update_tray_title()
        elif kind == "thumb":
            url, path = payload
            cbs = self.thumb_waiters.pop(url, [])
            if path:
                try:
                    photo = ImageTk.PhotoImage(Image.open(path))
                    self.thumbs[url] = photo
                    for cb in cbs:
                        cb(photo)
                except Exception:
                    pass
        elif kind == "log":
            self.write_log(str(payload))
        elif kind == "user":
            setattr(self.cfg, f"{key}_user", payload)
            self.save()
        elif kind == "claimed":
            self.save()
            self.cards[key].render(self.states.get(key, {}))
            self.notify(f"{self.cards[key].title_text}: получен дроп", f"Забрано: {payload}")
        elif kind == "diag":
            self.write_log(f"Диагностика сохранена: {payload}")
            try:
                os.startfile(payload)  # type: ignore[attr-defined]
            except Exception:
                pass
        elif kind == "cmd":
            {"show": self.show_window, "toggle": self.toggle, "quit": self.quit}.get(payload, lambda: None)()
        if self.running and not self.mgr.active():
            self.running = False
            self.refresh_main_btn()
            set_keep_awake(False)

    # --- окно и трей ---
    def hide_window(self):
        self.root.withdraw()

    def show_window(self):
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        self.root.focus_force()

    def on_unmap(self, _e):
        if self.cfg.minimize_to_tray and self.tray and self.root.state() == "iconic":
            self.hide_window()

    def on_close(self):
        if self.cfg.minimize_to_tray and self.tray:
            self.hide_window()
            if not self.tray_hint_shown:
                self.tray_hint_shown = True
                self.notify("Rust Drops Farmer", "Работаю в фоне. Значок в трее: открыть или выйти.")
        else:
            self.quit()

    def _start_tray(self):
        if pystray is None:
            return
        menu = pystray.Menu(
            pystray.MenuItem("Открыть", lambda *_: self.q.put(("app", "cmd", "show")), default=True),
            pystray.MenuItem("Запустить / остановить", lambda *_: self.q.put(("app", "cmd", "toggle"))),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Выход", lambda *_: self.q.put(("app", "cmd", "quit"))),
        )
        try:
            self.tray = pystray.Icon(APP_NAME, make_icon(64), f"Rust Drops Farmer v{VERSION}", menu)
            self.tray.run_detached()
        except Exception:
            self.tray = None

    def update_tray_title(self):
        if not self.tray:
            return
        parts = []
        for k, name in (("twitch", "Twitch"), ("kick", "Kick")):
            st = self.states.get(k)
            if st and st.get("status") != "off":
                p = st.get("percent")
                parts.append(f"{name}: {st.get('channel') or st.get('text', '')}" + (f" {p:.0f}%" if p is not None else ""))
        try:
            self.tray.title = (f"Rust Drops Farmer v{VERSION}\n" + "\n".join(parts))[:120] if parts else f"Rust Drops Farmer v{VERSION}"
        except Exception:
            pass

    def notify(self, title: str, msg: str):
        if self.tray:
            try:
                self.tray.notify(msg, title)
            except Exception:
                pass

    # --- настройки ---
    def open_settings(self):
        win = tk.Toplevel(self.root)
        win.title("Настройки")
        win.configure(bg=BG)
        win.geometry("520x620")
        win.transient(self.root)
        pad = dict(padx=16, pady=4)

        def lab(text):
            tk.Label(win, text=text, fg=MUTED, bg=BG, font=("Segoe UI", 9), anchor="w").pack(fill="x", padx=16, pady=(8, 0))

        def entry(value):
            v = tk.StringVar(value=value)
            tk.Entry(win, textvariable=v, bg=CARD, fg=FG, insertbackground=FG, bd=0,
                     highlightthickness=1, highlightbackground=CARD2, font=("Segoe UI", 10)).pack(fill="x", **pad)
            return v

        lab("Игра")
        game = entry(self.cfg.game)
        lab("Приоритетные каналы Twitch (через запятую, необязательно)")
        tw = entry(self.cfg.twitch_priority)
        lab("Приоритетные каналы Kick (через запятую, необязательно)")
        kk = entry(self.cfg.kick_priority)
        lab("Адрес категории на Kick (если автоподбор не находит стримы)")
        kurl = entry(self.cfg.kick_directory_url)

        lab("Браузер для просмотра")
        names_ru = {"auto": "Авто (Brave → Chrome → Edge)", "brave": "Brave", "chrome": "Google Chrome", "msedge": "Microsoft Edge"}
        rev = {v: k for k, v in names_ru.items()}
        br = tk.StringVar(value=names_ru.get(self.cfg.browser, names_ru["auto"]))
        ttk.Combobox(win, textvariable=br, values=list(names_ru.values()), state="readonly").pack(fill="x", **pad)

        flags = [
            ("minimize_to_tray", "Сворачивать в трей (окно закрывается в фон)"),
            ("start_minimized", "Запускаться свёрнутой"),
            ("autostart_windows", "Запускать вместе с Windows"),
            ("auto_start_farming", "Начинать добычу сразу при запуске"),
            ("keep_awake", "Не давать ПК уходить в сон во время добычи"),
            ("show_browser", "Показывать окно браузера (для отладки)"),
        ]
        vars_: dict[str, tk.BooleanVar] = {}
        box = tk.Frame(win, bg=BG)
        box.pack(fill="x", padx=16, pady=(12, 0))
        for name, text in flags:
            vars_[name] = tk.BooleanVar(value=getattr(self.cfg, name))
            c = tk.Checkbutton(box, text=text, variable=vars_[name], bg=BG, fg=FG, selectcolor=CARD2,
                               activebackground=BG, activeforeground=FG, font=("Segoe UI", 9), anchor="w",
                               highlightthickness=0, bd=0)
            c.pack(fill="x", anchor="w")

        nums = tk.Frame(win, bg=BG)
        nums.pack(fill="x", padx=16, pady=(12, 0))
        r = tk.IntVar(value=self.cfg.refresh_minutes)
        v = tk.IntVar(value=self.cfg.verify_minutes)
        tk.Label(nums, text="Проверять инвентарь, мин", fg=MUTED, bg=BG, font=("Segoe UI", 9)).grid(row=0, column=0, sticky="w")
        tk.Spinbox(nums, from_=1, to=30, textvariable=r, width=5, bg=CARD, fg=FG, buttonbackground=CARD2, bd=0, insertbackground=FG).grid(row=0, column=1, padx=8)
        tk.Label(nums, text="Ждать прогресс до смены канала, мин", fg=MUTED, bg=BG, font=("Segoe UI", 9)).grid(row=1, column=0, sticky="w", pady=(6, 0))
        tk.Spinbox(nums, from_=3, to=60, textvariable=v, width=5, bg=CARD, fg=FG, buttonbackground=CARD2, bd=0, insertbackground=FG).grid(row=1, column=1, padx=8, pady=(6, 0))

        def apply():
            c = self.cfg
            c.game = game.get().strip() or "Rust"
            c.twitch_priority, c.kick_priority = tw.get().strip(), kk.get().strip()
            c.kick_directory_url = kurl.get().strip()
            c.browser = rev.get(br.get(), "auto")
            for name, var in vars_.items():
                setattr(c, name, bool(var.get()))
            try:
                c.refresh_minutes = max(1, int(r.get()))
                c.verify_minutes = max(3, int(v.get()))
            except Exception:
                pass
            self.save()
            try:
                set_autostart(c.autostart_windows)
            except Exception as e:
                messagebox.showwarning("Автозапуск", f"Не удалось изменить автозапуск: {e}")
            for k in ("twitch", "kick"):
                self.mgr.set_visible(k, c.show_browser)
            set_keep_awake(self.running and c.keep_awake)
            win.destroy()

        ttk.Button(win, text="Сохранить", style="Main.TButton", command=apply).pack(side="bottom", pady=16)

    # --- выход ---
    def quit(self):
        if self.quitting:
            return
        self.quitting = True
        self.save()
        set_keep_awake(False)
        try:
            if self.tray:
                self.tray.stop()
        except Exception:
            pass
        self.root.withdraw()
        threading.Thread(target=self._shutdown, daemon=True).start()
        self.root.after(100, self._wait_shutdown)

    def _shutdown(self):
        self.mgr.shutdown(20)
        self._done = True

    def _wait_shutdown(self):
        if getattr(self, "_done", False):
            self.root.destroy()
        else:
            self.root.after(150, self._wait_shutdown)

    def run(self):
        self.root.mainloop()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minimized", action="store_true")
    args = ap.parse_args()
    App(args.minimized).run()


if __name__ == "__main__":
    main()
