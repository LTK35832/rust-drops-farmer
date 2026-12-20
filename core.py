"""Ядро: «фермеры» дропсов для Twitch и Kick.

Каждая площадка работает в своём браузере (Edge/Chrome с отдельным профилем).
Вход делается вручную один раз, дальше сессия хранится в профиле.
Окно браузера уезжает за пределы экрана, поэтому его не видно, но видео играет
по-настоящему, и просмотр засчитывается так же, как у обычного зрителя.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
import traceback
from contextlib import asynccontextmanager
from typing import Callable, Optional

from config import Settings, data_dir

Callback = Callable[[str, str, object], None]   # (platform, kind, payload)

TWITCH_DROPS_TAG = "c2542d6d-cd10-4532-919b-3d19f30a768b"   # тег «Drops Enabled»

# ───────────────────────────── JavaScript ─────────────────────────────

INIT_JS = r"""
try {
  localStorage.setItem('video-quality', '{"default":"160p30"}');
  localStorage.setItem('video-muted', '{"default":true}');
  localStorage.setItem('volume', '0');
} catch (e) {}
"""

INVENTORY_JS = r"""
() => {
  const clean = (s) => (s || '').replace(/\u00a0/g, ' ').trim();
  const items = [];
  const seen = new Set();
  const ctxOf = (el) => {
    let node = el, near = '', big = '';
    for (let i = 0; i < 9 && node.parentElement; i++) {
      node = node.parentElement;
      const t = clean(node.innerText);
      if (t.length > 600) break;
      if (!near && (t.match(/[A-Za-zА-Яа-я]/g) || []).length >= 8) near = t;
      if (t.length >= 12) big = t;
    }
    return { near: near || big, big };
  };
  const push = (pct, el) => {
    const c = ctxOf(el);
    const key = c.near.slice(0, 80) + '|' + Math.round(pct);
    if (seen.has(key)) return;
    seen.add(key);
    items.push({ pct: Math.max(0, Math.min(100, pct)), near: c.near.slice(0, 300), ctx: c.big.slice(0, 600) });
  };
  for (const b of document.querySelectorAll('[role="progressbar"]')) {
    const v = parseFloat(b.getAttribute('aria-valuenow'));
    if (isNaN(v)) continue;
    const mx = parseFloat(b.getAttribute('aria-valuemax')) || 100;
    push(v / mx * 100, b);
  }
  if (!items.length) {
    for (const el of document.querySelectorAll('[class*="progress" i]')) {
      for (const c of el.children) {
        const w = c.style && c.style.width;
        if (w && /%$/.test(w)) { push(parseFloat(w), el); break; }
      }
    }
  }
  const claim = Array.from(document.querySelectorAll('button')).filter(
    b => /^(claim( now)?|получить|забрать)$/i.test(clean(b.innerText))).length;
  return { items, claim, url: location.href,
           text: clean(document.body ? document.body.innerText : '').slice(0, 4000) };
}
"""

PLAY_JS = r"""
() => {
  const v = document.querySelector('video');
  if (!v) return null;
  v.muted = true; v.volume = 0;
  if (v.paused) { try { v.play(); } catch (e) {} }
  return { t: v.currentTime, paused: v.paused, ready: v.readyState, w: v.videoWidth };
}
"""

GATE_JS = r"""
() => {
  const sel = document.querySelector('[data-a-target="player-overlay-mature-accept"]');
  if (sel) { sel.click(); return 'mature'; }
  const re = /^(start watching|начать просмотр|i'?m 18\+?|i am 18\+?|yes, i am|accept|continue|got it|мне есть 18|принять|продолжить)$/i;
  for (const b of document.querySelectorAll('button')) {
    const t = (b.innerText || '').trim();
    if (t && t.length < 40 && re.test(t)) { b.click(); return t; }
  }
  return null;
}
"""

TWITCH_CARDS_JS = r"""
() => {
  const bad = new Set(['directory','videos','downloads','settings','drops','turbo','subscriptions',
    'wallet','inventory','friends','search','p','jobs','store','prime','login','signup','following',
    'categories','category','game','team','moderator','u','popout','embed','dashboard','broadcast']);
  const out = [];
  const add = (h) => {
    if (!h) return;
    const m = h.match(/^\/([A-Za-z0-9_]{3,25})(?:\?.*)?$/);
    if (!m) return;
    const n = m[1].toLowerCase();
    if (bad.has(n) || out.includes(n)) return;
    out.push(n);
  };
  document.querySelectorAll('a[data-a-target="preview-card-image-link"]').forEach(a => add(a.getAttribute('href')));
  if (!out.length) {
    const root = document.querySelector('main') || document;
    root.querySelectorAll('a[href^="/"]').forEach(a => add(a.getAttribute('href')));
  }
  return out;
}
"""

KICK_CARDS_JS = r"""
() => {
  const bad = new Set(['categories','category','browse','following','search','dashboard','drops','clips',
    'videos','support','terms-of-service','privacy-policy','community-guidelines','login','register',
    'subscriptions','settings','leaderboard','account','creator-dashboard','about','careers','dmca']);
  const out = [];
  const root = document.querySelector('main') || document;
  root.querySelectorAll('a[href^="/"]').forEach(a => {
    const m = (a.getAttribute('href') || '').match(/^\/([A-Za-z0-9_-]{3,30})\/?(?:\?.*)?$/);
    if (!m) return;
    const n = m[1].toLowerCase();
    if (bad.has(n) || out.includes(n)) return;
    out.push(n);
  });
  return out;
}
"""

KICK_USER_JS = r"""
async () => {
  try {
    const m = document.cookie.match(/(?:^|; )session_token=([^;]*)/);
    const h = { accept: 'application/json' };
    if (m) h['authorization'] = 'Bearer ' + decodeURIComponent(m[1]);
    const r = await fetch('/api/v1/user', { credentials: 'include', headers: h });
    if (!r.ok) return { ok: false, status: r.status, hasToken: !!m };
    const j = await r.json();
    return { ok: true, name: j.username || (j.streamer_channel && j.streamer_channel.slug) || 'user' };
  } catch (e) { return { ok: false, err: String(e) }; }
}
"""


DROPS_JS = r"""
(game) => {
  const clean = (s) => (s || '').replace(/\u00a0/g, ' ').trim();
  const g = (game || '').toLowerCase();
  const sig = /%|claim|получ|забр|minute|hour|мин|час|\bmin\b|\bhrs?\b|\d+\s?h\b/i;
  const big = (i) => { const r = i.getBoundingClientRect();
    return r.width >= 28 && r.height >= 28 && r.width <= 280 && (i.currentSrc || i.src); };
  const imgs = Array.from(document.querySelectorAll('img')).filter(big);
  const used = new Set(), out = [], cardEls = [];
  for (const img of imgs) {
    let node = img, card = null;
    for (let i = 0; i < 7 && node.parentElement; i++) {
      node = node.parentElement;
      const t = clean(node.innerText);
      if (t.length > 420) break;
      if (node.querySelectorAll('img').length && Array.from(node.querySelectorAll('img')).filter(big).length > 1) break;
      if (t.length >= 4 && (node.querySelector('[role="progressbar"]') || sig.test(t))) { card = node; break; }
    }
    if (!card || used.has(card)) continue;
    used.add(card);
    const text = clean(card.innerText);
    const lines = text.split(/\n+/).map(clean).filter(Boolean).slice(0, 8);
    let pct = null;
    const pb = card.querySelector('[role="progressbar"]');
    if (pb) { const v = parseFloat(pb.getAttribute('aria-valuenow'));
      if (!isNaN(v)) pct = v / (parseFloat(pb.getAttribute('aria-valuemax')) || 100) * 100; }
    if (pct === null) { const m = text.match(/(\d{1,3})\s*%/); if (m) pct = Math.min(100, +m[1]); }
    const claimed = /\b(claimed|получен|забран)/i.test(text);
    const claimable = Array.from(card.querySelectorAll('button')).some(
      b => /^(claim( now)?|получить|забрать)$/i.test(clean(b.innerText)));
    let anc = card, ingame = !g;
    for (let i = 0; i < 12 && anc && !ingame; i++) {
      anc = anc.parentElement;
      if (!anc) break;
      const t = clean(anc.innerText).toLowerCase();
      if (t.length > 3000) break;
      if (t.includes(g)) ingame = true;
    }
    cardEls.push({ card, idx: out.length });
    out.push({ alt: clean(img.alt), src: img.currentSrc || img.src, lines, pct, claimed, claimable, ingame });
  }
  // если на странице есть заголовки разделов с названием игры, решает ближайший заголовок выше карточки
  const heads = Array.from(document.querySelectorAll('h1,h2,h3,h4,h5,h6,[role="heading"]')).filter(
    h => clean(h.innerText) && !cardEls.some(c => c.card.contains(h) || h.contains(c.card)));
  if (g && heads.some(h => clean(h.innerText).toLowerCase().includes(g))) {
    for (const { card, idx } of cardEls) {
      let near = null;
      for (const h of heads) { if (h.compareDocumentPosition(card) & 4) near = h; }
      out[idx].ingame = !!near && clean(near.innerText).toLowerCase().includes(g);
    }
  }
  return out;
}
"""

EXPAND_JS = r"""
(game) => {
  const g = (game || '').toLowerCase();
  let n = 0;
  for (const el of document.querySelectorAll('[aria-expanded="false"]')) {
    if (n >= 6) break;
    if ((el.innerText || '').toLowerCase().includes(g)) { try { el.click(); n++; } catch (e) {} }
  }
  return n;
}
"""

CLAIM_NAME_RE = re.compile(r"^\s*(claim( now)?|получить|забрать)\s*$", re.I)

LAUNCH_ARGS = [
    "--autoplay-policy=no-user-gesture-required",
    "--mute-audio",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
    "--disable-features=CalculateNativeWinOcclusion,IntensiveWakeUpThrottling,TranslateUI",
    "--window-size=900,560",
]

OFFSCREEN = {"left": -32000, "top": -32000, "width": 900, "height": 560, "windowState": "normal"}
ONSCREEN = {"left": 60, "top": 40, "width": 1100, "height": 760, "windowState": "normal"}


def short(e: BaseException, n: int = 90) -> str:
    s = str(e).strip().splitlines()[0] if str(e).strip() else e.__class__.__name__
    return s[:n]


def pick_name(ctx: str, game: str) -> str:
    g = game.lower()
    for line in (l.strip() for l in ctx.splitlines()):
        if not line or re.fullmatch(r"\d{1,3}\s*%", line):
            continue
        if line.lower() == g:
            continue
        if re.match(r"^(claim|claimed|in progress|collected|expires|ends?|starts?|watch)\b", line, re.I):
            continue
        if re.search(r"[A-Za-zА-Яа-я]{3,}", line):
            return line[:70]
    return "Дроп"



_STATUS_RANK = {"claimed": 3, "claimable": 2, "progress": 1, "locked": 0}


def build_drops(cards: list, game: str) -> list[dict]:
    out: dict[str, dict] = {}
    for c in cards:
        if not c.get("ingame"):
            continue
        alt = (c.get("alt") or "").strip()
        name = alt if len(alt) >= 3 else pick_name("\n".join(c.get("lines") or []), game)
        if not name or name == "Дроп":
            continue
        pct = 100.0 if c.get("claimed") else c.get("pct")
        if c.get("claimed"):
            status = "claimed"
        elif c.get("claimable"):
            status = "claimable"
        elif pct is not None:
            status = "progress"
        else:
            status = "locked"
        d = dict(name=name[:70], img=c.get("src") or "", pct=pct, status=status)
        old = out.get(name.lower())
        if old is None or _STATUS_RANK[status] > _STATUS_RANK[old["status"]]:
            out[name.lower()] = d
    return list(out.values())


def sort_drops(drops: list[dict]) -> list[dict]:
    order = {"claimable": 0, "progress": 1, "locked": 2, "claimed": 3}
    return sorted(drops, key=lambda d: (order[d["status"]], -(d["pct"] or 0), d["name"].lower()))


# ───────────────────────────── Браузер ─────────────────────────────

def find_browsers() -> dict[str, str]:
    """Ищет установленные Chromium-браузеры (Windows): brave, chrome, msedge -> путь к exe."""
    found: dict[str, str] = {}
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", "")
    rel = {
        "brave": r"BraveSoftware\Brave-Browser\Application\brave.exe",
        "chrome": r"Google\Chrome\Application\chrome.exe",
        "msedge": r"Microsoft\Edge\Application\msedge.exe",
    }
    for name, r in rel.items():
        for base in (pf, pf86, local):
            if base and os.path.exists(os.path.join(base, r)):
                found[name] = os.path.join(base, r)
                break
    if "chrome" not in found:
        import shutil
        w = shutil.which("google-chrome") or shutil.which("chrome")
        if w:
            found["chrome"] = w
    return found



def _win_top_windows(pid: int) -> list:
    """Верхнеуровневые окна процесса (только Windows)."""
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    res: list = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        p = wintypes.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value == pid:
            res.append(hwnd)
        return True

    u.EnumWindows(cb, 0)
    return res


def set_taskbar_hidden(pid: int, hidden: bool, done: set) -> None:
    """Прячет (или возвращает) кнопки окон браузера на панели задач. Окно при этом остаётся живым."""
    if os.name != "nt" or not pid:
        return
    import ctypes
    u = ctypes.windll.user32
    GWL_EXSTYLE, TOOL, APP = -20, 0x00000080, 0x00040000
    get = getattr(u, "GetWindowLongPtrW", u.GetWindowLongW)
    setl = getattr(u, "SetWindowLongPtrW", u.SetWindowLongW)
    for hwnd in _win_top_windows(pid):
        buf = ctypes.create_unicode_buffer(64)
        u.GetClassNameW(hwnd, buf, 64)
        if buf.value != "Chrome_WidgetWin_1":
            continue
        if hidden and hwnd in done:
            continue
        style = get(hwnd, GWL_EXSTYLE)
        new = ((style | TOOL) & ~APP) if hidden else ((style & ~TOOL) | APP)
        if new == style:
            done.add(hwnd)
            continue
        visible = bool(u.IsWindowVisible(hwnd))
        if visible:
            u.ShowWindow(hwnd, 0)           # SW_HIDE: иначе Windows не обновит кнопку
        setl(hwnd, GWL_EXSTYLE, new)
        if visible:
            u.ShowWindow(hwnd, 4)           # SW_SHOWNOACTIVATE
        if hidden:
            done.add(hwnd)
        else:
            done.discard(hwnd)


def free_port() -> int:
    import socket
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        return sk.getsockname()[1]


def kill_stale(profile) -> None:
    """Закрывает «зависшие» браузеры, которые держат наш профиль (остались от прошлых запусков)."""
    if os.name != "nt":
        return
    import subprocess
    marker = str(profile).replace("'", "''")
    ps = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*" + marker +
          "*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       capture_output=True, timeout=20, creationflags=0x08000000)
    except Exception:
        pass


def reset_window_placement(profile) -> None:
    """Забывает сохранённое положение окна (оно могло остаться за пределами экрана)."""
    for pref in (profile / "Default" / "Preferences", profile / "Local State"):
        try:
            data = json.loads(pref.read_text(encoding="utf-8"))
        except Exception:
            continue
        changed = False
        br = data.get("browser")
        if isinstance(br, dict):
            for k in ("window_placement", "app_window_placement"):
                if k in br:
                    br.pop(k)
                    changed = True
        if changed:
            try:
                pref.write_text(json.dumps(data), encoding="utf-8")
            except Exception:
                pass


class BrowserHost:
    """Один постоянный браузер на площадку: одна «основная» вкладка (смотрим стрим)
    и временные вкладки для проверок."""

    def __init__(self, key: str, cfg: Settings, log: Callable[[str], None]):
        self.key, self.cfg, self.log = key, cfg, log
        self.pw = None
        self.browser = None
        self.proc = None
        self.ctx = None
        self.page = None
        self._dead = True
        self._hider = None
        self._hidden_done: set = set()
        self._next_visible = False
        self._lock = asyncio.Lock()

    async def ensure(self):
        async with self._lock:
            if self.ctx is not None and not self._dead:
                return
            await self._launch()

    async def relaunch(self, visible: bool):
        """Перезапускает браузер сразу с окном на экране (или скрытым). Сессия хранится в профиле."""
        async with self._lock:
            self._next_visible = visible
            await self._launch()

    def _exes(self) -> list:
        installed = find_browsers()
        pref = (self.cfg.browser or "auto").lower()
        names = ["brave", "chrome", "msedge"]
        order = ([pref] if pref in names else []) + [n for n in names if n != pref]
        exes = [(n, installed[n]) for n in order if n in installed]
        if not exes:
            raise RuntimeError("Не найден Brave, Google Chrome или Microsoft Edge. Установите один из них.")
        return exes

    async def plain_session(self, url: str, should_stop, timeout: float = 20 * 60) -> None:
        """Открывает САМЫЙ ОБЫЧНЫЙ браузер (без отладочного порта и управления) для входа в аккаунт.
        Защита Twitch и Steam замечает подключённое управление, поэтому здесь мы к браузеру не подключаемся.
        Метод возвращается, когда пользователь закрыл окно."""
        import subprocess
        async with self._lock:
            await self.close()
            profile = data_dir() / f"profile_{self.key}"
            profile.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(kill_stale, profile)
            reset_window_placement(profile)
            label, exe = self._exes()[0]
            cmd = [exe, f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
                   "--window-position=80,60", "--window-size=1100,760"]
            if os.environ.get("RDF_HEADLESS") == "1":
                cmd.append("--headless=new")
            cmd.append(url)
            kw = {"creationflags": 0x08000000} if os.name == "nt" else {}
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
            self.log(f"Открыт обычный браузер ({label}). Войдите в аккаунт, затем ЗАКРОЙТЕ окно браузера")
            end = time.time() + timeout
            while proc.poll() is None and time.time() < end and not should_stop():
                await asyncio.sleep(1)
            if proc.poll() is None:
                try:
                    proc.terminate()
                    await asyncio.to_thread(proc.wait, 8)
                except Exception:
                    pass
            await asyncio.to_thread(kill_stale, profile)

    async def _launch(self):
        """Запускает браузер как обычную программу (без флагов автоматизации, чтобы Twitch и Kick
        не отказывали во входе) и подключается к нему по отладочному порту."""
        await self.close()
        import subprocess
        import urllib.request
        from playwright.async_api import async_playwright
        visible = self._next_visible or self.cfg.show_browser
        self._next_visible = False

        profile = data_dir() / f"profile_{self.key}"
        profile.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(kill_stale, profile)
        reset_window_placement(profile)

        exes = self._exes()

        args_common = list(LAUNCH_ARGS)
        if visible:
            args_common += ["--window-position=80,60", "--window-size=1100,760"]
        else:
            args_common.append("--window-position=-32000,-32000")
        if os.environ.get("RDF_HEADLESS") == "1":
            args_common.append("--headless=new")

        self.pw = await async_playwright().start()
        last: Optional[BaseException] = None
        for label, exe in exes:
            port = free_port()
            cmd = [exe, f"--remote-debugging-port={port}", f"--remote-debugging-address=127.0.0.1",
                   f"--user-data-dir={profile}", *args_common, "about:blank"]
            kw = {}
            if os.name == "nt":
                kw["creationflags"] = 0x08000000   # без чёрного окна консоли
            try:
                self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
                ready = False
                for _ in range(60):
                    if self.proc.poll() is not None:
                        break
                    try:
                        urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1).read()
                        ready = True
                        break
                    except Exception:
                        await asyncio.sleep(0.5)
                if not ready:
                    raise RuntimeError("браузер не ответил на отладочный порт")
                self.browser = await self.pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
                self.ctx = self.browser.contexts[0] if self.browser.contexts else await self.browser.new_context()
                self.log(f"Браузер запущен: {label}" + (" (окно на экране)" if visible else ""))
                break
            except Exception as e:
                last = e
                self.log(f"{label}: не запустился ({short(e, 70)})")
                self._kill_proc()
        else:
            await self.close()
            raise RuntimeError(
                "Не удалось запустить браузер (Brave, Chrome или Edge). "
                f"Последняя ошибка: {short(last) if last else '—'}")

        self._dead = False
        self.browser.on("disconnected", lambda *_: setattr(self, "_dead", True))
        await self.ctx.add_init_script(INIT_JS)
        pages = [p for p in self.ctx.pages if not p.is_closed()]
        self.page = pages[0] if pages else await self.ctx.new_page()
        if visible:
            try:
                await self.page.bring_to_front()
            except Exception:
                pass
        else:
            self._start_hider()

    def _start_hider(self):
        if os.name != "nt" or self._hider is not None:
            return
        self._hidden_done = set()

        async def loop():
            while True:
                pid = self.proc.pid if self.proc is not None else 0
                try:
                    await asyncio.to_thread(set_taskbar_hidden, pid, True, self._hidden_done)
                except Exception:
                    pass
                await asyncio.sleep(1.5)

        self._hider = asyncio.ensure_future(loop())

    def _stop_hider(self, restore: bool):
        if self._hider is not None:
            self._hider.cancel()
            self._hider = None
        if restore and self.proc is not None:
            try:
                set_taskbar_hidden(self.proc.pid, False, self._hidden_done)
            except Exception:
                pass
        self._hidden_done = set()

    def _kill_proc(self):
        p, self.proc = self.proc, None
        if p is not None and p.poll() is None:
            try:
                p.terminate()
                p.wait(5)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass

    async def get_page(self):
        await self.ensure()
        if self.page is None or self.page.is_closed():
            self.page = await self.ctx.new_page()
        return self.page

    async def show(self, visible: bool):
        """Показывает окно браузера на экране или уводит его за экран."""
        if self.ctx is None or self.page is None or self.page.is_closed():
            return
        if visible:
            self._stop_hider(True)
        else:
            self._start_hider()
        try:
            cdp = await self.ctx.new_cdp_session(self.page)
            info = await cdp.send("Browser.getWindowForTarget")
            await cdp.send("Browser.setWindowBounds", {
                "windowId": info["windowId"], "bounds": ONSCREEN if visible else OFFSCREEN})
            await cdp.detach()
            if visible:
                await self.page.bring_to_front()
        except Exception as e:
            self.log(f"Не удалось переместить окно браузера: {short(e)}")

    async def close_watch(self):
        """Останавливает просмотр (пустая страница вместо стрима)."""
        p = self.page
        if p is not None and not p.is_closed():
            try:
                await p.goto("about:blank", timeout=15000)
            except Exception:
                pass

    @asynccontextmanager
    async def scratch(self):
        await self.ensure()
        p = await self.ctx.new_page()
        try:
            yield p
        finally:
            try:
                await p.close()
            except Exception:
                pass
            try:
                if self.page and not self.page.is_closed():
                    await self.page.bring_to_front()
            except Exception:
                pass

    async def close(self):
        self._stop_hider(False)
        browser, pw = self.browser, self.pw
        self.browser = self.ctx = self.page = self.pw = None
        self._dead = True
        if browser:
            try:
                await asyncio.wait_for(browser.close(), 8)
            except Exception:
                pass
        if pw:
            try:
                await asyncio.wait_for(pw.stop(), 10)
            except Exception:
                pass
        await asyncio.to_thread(self._kill_proc)


# ───────────────────────────── Фермер ─────────────────────────────

class Farmer:
    key = ""
    title = ""
    inventory_url = ""
    campaigns_url = ""
    login_url = ""
    home_url = ""

    def __init__(self, cfg: Settings, cb: Callback, login_first: bool = False):
        self.cfg, self.cb = cfg, cb
        self.state = dict(status="starting", text="Запуск…", user=cfg_user(cfg, self.key),
                          channel="", drop="", percent=None, drops=[])
        self.stop_ev = asyncio.Event()
        self.login_ev = asyncio.Event()
        if login_first:
            self.login_ev.set()
        self.host = BrowserHost(self.key, cfg, self.log)
        self.channel: Optional[str] = None
        self.blacklist: dict[str, float] = {}
        self._stall = 0

    # --- вспомогательное ---
    def log(self, msg: str):
        self.cb(self.key, "log", f"[{self.title}] {msg}")

    def set(self, **kw):
        self.state.update(kw)
        self.cb(self.key, "state", dict(self.state))

    async def nap(self, seconds: float) -> bool:
        """Спит, но просыпается сразу при остановке. True = нужно выходить."""
        try:
            await asyncio.wait_for(self.stop_ev.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
        return self.stop_ev.is_set()

    # --- то, что различается между площадками ---
    async def check_login(self, page=None) -> str:
        raise NotImplementedError

    def channel_url(self, slug: str) -> str:
        raise NotImplementedError

    async def find_candidates(self) -> list[str]:
        raise NotImplementedError

    # --- основной цикл ---
    async def run(self):
        try:
            while not self.stop_ev.is_set():
                try:
                    await self._session()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.log(f"Ошибка: {short(e, 200)}")
                    self.log(traceback.format_exc())
                    self.set(status="error", text=f"Ошибка: {short(e)}. Повтор через 30 с", channel="", percent=None)
                    await self.host.close()
                    if await self.nap(30):
                        break
        finally:
            await self.host.close()
            self.set(status="off", text="Остановлено", channel="", percent=None)

    async def _session(self):
        self.set(status="starting", text="Запускаю браузер…")
        await self.host.ensure()
        while not self.stop_ev.is_set():
            user = await self.check_login()
            if not user:
                await self.login_flow()
                continue
            self.set(user=user)
            self.cb(self.key, "user", user)
            await self.farm()

    async def login_flow(self):
        self.set(status="need_login", text="Нужен вход: нажмите «Войти»", user="", channel="", percent=None)
        await self.host.close_watch()
        while not self.stop_ev.is_set() and not self.login_ev.is_set():
            if await self.nap(1):
                return
        if self.stop_ev.is_set():
            return
        self.login_ev.clear()
        self.set(text="Войдите в аккаунт в открывшемся окне, затем ЗАКРОЙТЕ окно браузера")
        await self.host.plain_session(self.login_url, self.stop_ev.is_set)
        if self.stop_ev.is_set():
            return
        self.set(text="Проверяю вход…")
        user = ""
        try:
            user = await self.check_login()
        except Exception as e:
            self.log(f"Не удалось проверить вход: {short(e)}")
        if user:
            self.log(f"Аккаунт подключён: {user}")
        else:
            self.log("Вход не обнаружен. Нажмите «Войти», войдите и закройте окно браузера")

    async def farm(self):
        cfg = self.cfg
        self.channel = None
        self.blacklist.clear()
        last_refresh = 0.0
        last_score: Optional[float] = None
        last_change = time.time()
        fails = 0
        idle_round = 0
        first = True

        while not self.stop_ev.is_set():
            now = time.time()
            if first or now - last_refresh >= cfg.refresh_minutes * 60:
                first = False
                last_refresh = now
                inv = await self.read_inventory()
                if inv is None:               # вышли из аккаунта
                    return
                score = inv["score"]
                if last_score is None or score != last_score:
                    if last_score is not None:
                        fails = 0
                        idle_round = 0
                    last_score = score
                    last_change = now
                elif self.channel and now - last_change > cfg.verify_minutes * 60:
                    self.log(f"Нет прогресса на {self.channel}, пробую другой канал")
                    self.blacklist[self.channel] = now + 40 * 60
                    self.channel = None
                    last_change = now
                    fails += 1

                if inv["all_done"]:
                    await self.go_idle("Все доступные дропсы получены. Проверю позже", 20 * 60)
                    last_refresh = 0.0
                    if self.stop_ev.is_set():
                        return
                    continue

                if fails >= 3 and not inv["items"]:
                    idle_round += 1
                    wait = min(15 * idle_round, 60)
                    await self.go_idle(f"Нет прогресса, дропсов, похоже, нет. Проверю через {wait} мин", wait * 60)
                    fails = 0
                    last_refresh = 0.0
                    if self.stop_ev.is_set():
                        return
                    continue

            if self.channel is None:
                ok = await self.pick_and_open()
                if self.stop_ev.is_set():
                    return
                if not ok:
                    self.set(status="waiting", text="Нет подходящих стримов. Повтор через 2 мин", channel="")
                    await self.host.close_watch()
                    if await self.nap(120):
                        return
                    continue
                last_change = time.time()
            else:
                if not await self.healthy():
                    self.log(f"Канал {self.channel} не воспроизводится, меняю")
                    self.blacklist[self.channel] = time.time() + 15 * 60
                    self.channel = None
                    continue

            # пользователь мог выйти из аккаунта
            if await self.nap(30):
                return

    async def go_idle(self, text: str, seconds: float):
        self.channel = None
        self.set(status="waiting", text=text, channel="")
        await self.host.close_watch()
        await self.nap(seconds)

    # --- инвентарь ---
    async def read_inventory(self) -> Optional[dict]:
        game = self.cfg.game
        inv_cards: list = []
        camp_cards: list = []
        async with self.host.scratch() as p:
            await p.goto(self.inventory_url, wait_until="domcontentloaded", timeout=45000)
            try:
                await p.wait_for_selector('[role="progressbar"], button, img', timeout=15000)
            except Exception:
                pass
            await p.wait_for_timeout(4000)
            if not await self.check_login(p):
                return None
            claimed = await self.click_claims(p)
            if claimed:
                await p.wait_for_timeout(1500)
            data = await p.evaluate(INVENTORY_JS)
            try:
                inv_cards = await p.evaluate(DROPS_JS, game)
            except Exception as e:
                self.log(f"Не прочитал карточки скинов: {short(e)}")
            if self.campaigns_url:
                try:
                    await p.goto(self.campaigns_url, wait_until="domcontentloaded", timeout=45000)
                    await p.wait_for_timeout(5000)
                    if await p.evaluate(EXPAND_JS, game):
                        await p.wait_for_timeout(1500)
                    camp_cards = await p.evaluate(DROPS_JS, game)
                except Exception as e:
                    self.log(f"Страница кампаний не открылась: {short(e)}")

        drops = build_drops(inv_cards, game)
        known = {d["name"].lower() for d in drops}
        for d in build_drops(camp_cards, game):
            if d["name"].lower() not in known and d["status"] != "claimed":
                d["status"] = "locked" if d["status"] == "locked" else d["status"]
                drops.append(d)
        if not drops:   # запасной разбор: только полосы прогресса
            for i in data["items"]:
                if game.lower() in i["ctx"].lower() or not any(game.lower() in j["ctx"].lower() for j in data["items"]):
                    drops.append(dict(name=pick_name(i["near"], game), img="", pct=i["pct"],
                                      status="claimed" if i["pct"] >= 100 else "progress"))
        drops = sort_drops(drops)

        if claimed:
            self.add_claimed(claimed)
            self.cb(self.key, "claimed", claimed)
            self.log(f"Забрано дропсов: {claimed}")
        score = sum((d["pct"] or 0) for d in drops) + 10000 * self.claimed_count()

        active = [d for d in drops if d["status"] == "progress" and (d["pct"] or 0) < 100]
        current = max(active, key=lambda d: d["pct"] or 0) if active else None
        if current:
            self.set(drop=current["name"], percent=current["pct"], drops=drops)
        elif drops and all(d["status"] == "claimed" for d in drops):
            self.set(drop="Все дропсы собраны", percent=100, drops=drops)
        else:
            self.set(drop="Ждём первый прогресс…", percent=None, drops=drops)
        if not drops and (inv_cards or camp_cards):
            self.log(f"Скины {game} не найдены (карточек на странице: {len(inv_cards) + len(camp_cards)})")
        all_done = bool(drops) and all(d["status"] == "claimed" for d in drops) and not data["claim"]
        return dict(items=drops, score=score, all_done=all_done)

    def claimed_count(self) -> int:
        return self.cfg.claimed_twitch if self.key == "twitch" else self.cfg.claimed_kick

    def add_claimed(self, n: int):
        if self.key == "twitch":
            self.cfg.claimed_twitch += n
        else:
            self.cfg.claimed_kick += n

    async def click_claims(self, page) -> int:
        n = 0
        for _ in range(8):
            clicked = False
            for loc in (
                page.locator('[data-test-selector*="claim-button"]'),
                page.get_by_role("button", name=CLAIM_NAME_RE),
            ):
                try:
                    if await loc.count():
                        await loc.first.click(timeout=5000)
                        clicked = True
                        break
                except Exception:
                    continue
            if not clicked:
                break
            n += 1
            await page.wait_for_timeout(2500)
        return n

    # --- просмотр ---
    async def pick_and_open(self) -> bool:
        now = time.time()
        self.blacklist = {k: v for k, v in self.blacklist.items() if v > now}
        self.set(status="searching", text="Ищу стрим с дропсами…", channel="")
        try:
            cands = await self.find_candidates()
        except Exception as e:
            self.log(f"Не удалось получить список стримов: {short(e)}")
            cands = self.cfg.priority(self.key)
        cands = [c for c in cands if c not in self.blacklist][:12]
        if not cands:
            return False
        for c in cands:
            if self.stop_ev.is_set():
                return False
            try:
                ok = await self.open_channel(c)
            except Exception as e:
                self.log(f"{c}: {short(e)}")
                ok = False
            if ok:
                self.channel = c
                self._stall = 0
                self.set(status="watching", text=f"Смотрю {c}", channel=c)
                self.log(f"Смотрю канал {c}")
                return True
            self.blacklist[c] = time.time() + 15 * 60
        return False

    async def open_channel(self, slug: str) -> bool:
        self.set(status="searching", text=f"Открываю {slug}…", channel=slug)
        p = await self.host.get_page()
        await p.goto(self.channel_url(slug), wait_until="domcontentloaded", timeout=45000)
        ready = False
        for _ in range(12):
            await p.wait_for_timeout(3000)
            try:
                await p.evaluate(GATE_JS)
                r = await p.evaluate(PLAY_JS)
            except Exception:
                r = None
            if r and r["ready"] >= 2:
                ready = True
                break
        if not ready:
            return False
        r1 = await p.evaluate(PLAY_JS)
        await p.wait_for_timeout(5000)
        r2 = await p.evaluate(PLAY_JS)
        return bool(r1 and r2 and r2["t"] > r1["t"] + 1)

    async def healthy(self) -> bool:
        p = self.host.page
        if p is None or p.is_closed():
            return False
        try:
            await p.evaluate(GATE_JS)
            r = await p.evaluate(PLAY_JS)
        except Exception:
            r = None
        if r and r["ready"] >= 2 and not r["paused"] and r["t"] != getattr(self, "_last_t", None):
            self._stall = 0
        else:
            self._stall += 1
        self._last_t = r["t"] if r else None
        return self._stall < 4

    # --- диагностика ---
    async def diagnose(self) -> str:
        out = data_dir() / "diag" / time.strftime("%Y%m%d_%H%M%S")
        out.mkdir(parents=True, exist_ok=True)
        info: dict = {"platform": self.key, "state": self.state, "channel": self.channel}
        try:
            async with self.host.scratch() as p:
                await p.goto(self.inventory_url, wait_until="domcontentloaded", timeout=45000)
                await p.wait_for_timeout(6000)
                await p.screenshot(path=str(out / "inventory.png"))
                info["inventory"] = await p.evaluate(INVENTORY_JS)
                info["cards"] = await p.evaluate(DROPS_JS, self.cfg.game)
        except Exception as e:
            info["inventory_error"] = str(e)
        try:
            wp = self.host.page
            if wp and not wp.is_closed():
                await wp.screenshot(path=str(out / "watch.png"))
                info["watch_url"] = wp.url
                info["watch_video"] = await wp.evaluate(PLAY_JS)
        except Exception as e:
            info["watch_error"] = str(e)
        try:
            info["candidates"] = await self.find_candidates()
        except Exception as e:
            info["candidates_error"] = str(e)
        (out / "info.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(out)


def cfg_user(cfg: Settings, key: str) -> str:
    return cfg.twitch_user if key == "twitch" else cfg.kick_user


# ───────────────────────────── Twitch ─────────────────────────────

class TwitchFarmer(Farmer):
    key = "twitch"
    title = "Twitch"
    inventory_url = "https://www.twitch.tv/drops/inventory"
    campaigns_url = "https://www.twitch.tv/drops/campaigns"
    login_url = "https://www.twitch.tv/login"
    home_url = "https://www.twitch.tv/"

    async def check_login(self, page=None) -> str:
        await self.host.ensure()
        cookies = await self.host.ctx.cookies(["https://www.twitch.tv"])
        names = {c["name"]: c["value"] for c in cookies}
        if "auth-token" not in names:
            return ""
        return names.get("login") or "Twitch"

    def channel_url(self, slug: str) -> str:
        return f"https://www.twitch.tv/{slug}"

    async def find_candidates(self) -> list[str]:
        cands = list(self.cfg.priority("twitch"))
        slug = re.sub(r"[^a-z0-9]+", "-", self.cfg.game.lower()).strip("-") or "rust"
        found: list[str] = []
        async with self.host.scratch() as p:
            for url in (
                f"https://www.twitch.tv/directory/category/{slug}?tl={TWITCH_DROPS_TAG}",
                f"https://www.twitch.tv/directory/category/{slug}",
            ):
                await p.goto(url, wait_until="domcontentloaded", timeout=45000)
                try:
                    await p.wait_for_selector('a[data-a-target="preview-card-image-link"]', timeout=15000)
                except Exception:
                    pass
                await p.wait_for_timeout(1500)
                found = await p.evaluate(TWITCH_CARDS_JS)
                if found:
                    break
        for c in found:
            if c not in cands:
                cands.append(c)
        return cands


# ───────────────────────────── Kick ─────────────────────────────

class KickFarmer(Farmer):
    key = "kick"
    title = "Kick"
    inventory_url = "https://kick.com/drops/inventory"
    campaigns_url = "https://kick.com/drops/campaigns"
    login_url = "https://kick.com/"
    home_url = "https://kick.com/"

    async def _user_on(self, p) -> str:
        r = await p.evaluate(KICK_USER_JS)
        if r and r.get("ok"):
            return r.get("name") or "Kick"
        if r and r.get("hasToken"):
            return "Kick"
        return ""

    async def check_login(self, page=None) -> str:
        await self.host.ensure()
        if page is not None and "kick.com" in (page.url or ""):
            try:
                return await self._user_on(page)
            except Exception:
                return ""
        async with self.host.scratch() as p:
            await p.goto(self.home_url, wait_until="domcontentloaded", timeout=45000)
            await p.wait_for_timeout(3000)
            return await self._user_on(p)

    def channel_url(self, slug: str) -> str:
        return f"https://kick.com/{slug}"

    async def find_candidates(self) -> list[str]:
        cands = list(self.cfg.priority("kick"))
        slug = re.sub(r"[^a-z0-9]+", "-", self.cfg.game.lower()).strip("-") or "rust"
        urls = [self.cfg.kick_directory_url] if self.cfg.kick_directory_url.strip() else [
            f"https://kick.com/category/{slug}",
            f"https://kick.com/categories/gaming/{slug}",
        ]
        found: list[str] = []
        async with self.host.scratch() as p:
            for url in urls:
                await p.goto(url, wait_until="domcontentloaded", timeout=45000)
                await p.wait_for_timeout(6000)
                found = await p.evaluate(KICK_CARDS_JS)
                if found:
                    break
        for c in found:
            if c not in cands:
                cands.append(c)
        return cands


# ───────────────────────────── Менеджер ─────────────────────────────

class Manager:
    """Запускает фермеров в отдельном потоке с asyncio. Методы потокобезопасны."""

    def __init__(self, cfg: Settings, cb: Callback):
        self.cfg, self.cb = cfg, cb
        self.loop = asyncio.new_event_loop()
        self.farmers: dict[str, Farmer] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.thread = threading.Thread(target=self._run, name="farmers", daemon=True)
        self.thread.start()

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def _submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def active(self, key: Optional[str] = None) -> bool:
        keys = [key] if key else list(self.tasks)
        return any((t := self.tasks.get(k)) is not None and not t.done() for k in keys)

    # --- запуск / остановка ---
    def start(self, key: str, login: bool = False):
        self._submit(self._start(key, login))

    async def _start(self, key: str, login: bool):
        t = self.tasks.get(key)
        if t is not None and not t.done():
            if login:
                self.farmers[key].login_ev.set()
            return
        cls = TwitchFarmer if key == "twitch" else KickFarmer
        f = cls(self.cfg, self.cb, login)
        self.farmers[key] = f
        self.tasks[key] = asyncio.create_task(f.run())

    def stop(self, key: str):
        self._submit(self._stop(key))

    async def _stop(self, key: str):
        f, t = self.farmers.get(key), self.tasks.get(key)
        if f:
            f.stop_ev.set()
        if t and not t.done():
            try:
                await asyncio.wait_for(asyncio.shield(t), 15)
            except Exception:
                t.cancel()
                try:
                    await t
                except BaseException:
                    pass

    def stop_all(self):
        for k in list(self.tasks):
            self.stop(k)

    def shutdown(self, timeout: float = 20):
        futs = [self._submit(self._stop(k)) for k in list(self.tasks)]
        end = time.time() + timeout
        for f in futs:
            try:
                f.result(max(0.1, end - time.time()))
            except Exception:
                pass
        self.loop.call_soon_threadsafe(self.loop.stop)

    # --- действия ---
    def request_login(self, key: str):
        if self.active(key):
            self._submit(self._login(key))
        else:
            self.start(key, login=True)

    async def _login(self, key: str):
        self.farmers[key].login_ev.set()

    def set_visible(self, key: str, visible: bool):
        f = self.farmers.get(key)
        if f and self.active(key):
            self._submit(f.host.show(visible))

    def open_url(self, key: str, url: str):
        """Открывает страницу в браузере площадки (например, привязка на Facepunch)."""
        if not self.active(key):
            self.start(key)
        self._submit(self._open_url(key, url))

    async def _open_url(self, key: str, url: str):
        for _ in range(60):
            f = self.farmers.get(key)
            if f is not None:
                break
            await asyncio.sleep(1)
        else:
            return
        f.log("Открываю страницу привязки. Когда закончите, закройте окно браузера: добыча продолжится сама")
        await f.host.plain_session(url, f.stop_ev.is_set)

    def diagnose(self, key: str):
        f = self.farmers.get(key)
        if not f or not self.active(key):
            self.cb(key, "log", f"[{key}] Для диагностики сначала запустите добычу")
            return

        async def job():
            try:
                path = await f.diagnose()
                self.cb(key, "diag", path)
            except Exception as e:
                self.cb(key, "log", f"[{f.title}] Диагностика не удалась: {short(e)}")

        self._submit(job())
