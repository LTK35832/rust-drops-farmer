"""Настройки и пути приложения."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path

APP_NAME = "RustDropsFarmer"


def data_dir() -> Path:
    base = os.environ.get("APPDATA")
    root = Path(base) if base else Path.home() / ".local" / "share"
    p = root / APP_NAME
    p.mkdir(parents=True, exist_ok=True)
    return p


@dataclass
class Settings:
    game: str = "Rust"
    twitch_enabled: bool = True
    kick_enabled: bool = True
    twitch_priority: str = ""        # каналы через запятую
    kick_priority: str = ""
    kick_directory_url: str = ""     # пусто = автоподбор адреса категории Rust на Kick
    minimize_to_tray: bool = True
    start_minimized: bool = False
    autostart_windows: bool = False
    auto_start_farming: bool = True
    show_browser: bool = False       # показывать окно браузера (для отладки)
    keep_awake: bool = True          # не давать ПК засыпать, пока идёт добыча
    refresh_minutes: int = 3         # как часто проверять инвентарь и забирать дропсы
    verify_minutes: int = 8          # сколько ждать прогресса до смены канала
    browser: str = "auto"            # auto / brave / chrome / msedge
    twitch_user: str = ""            # последний известный аккаунт
    kick_user: str = ""
    claimed_twitch: int = 0
    claimed_kick: int = 0

    def priority(self, key: str) -> list[str]:
        raw = self.twitch_priority if key == "twitch" else self.kick_priority
        out: list[str] = []
        for part in raw.replace(";", ",").replace("\n", ",").split(","):
            name = part.strip().lower().rstrip("/").split("/")[-1].split("?")[0]
            if name and name not in out:
                out.append(name)
        return out

    @classmethod
    def load(cls, path: Path) -> "Settings":
        s = cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            known = {f.name for f in fields(cls)}
            for k, v in raw.items():
                if k in known:
                    setattr(s, k, v)
        except Exception:
            pass
        return s

    def save(self, path: Path) -> None:
        try:
            path.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
