#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AutoClicker — автокликер на Python (аналог oriash93/AutoClicker).

Возможности:
  • интервал: часы / минуты / секунды / миллисекунды + случайное отклонение (±мс)
  • кнопка мыши: левая / правая / средняя
  • тип клика: одиночный / двойной
  • повтор: до остановки или N раз
  • позиция: текущая позиция курсора или заданная точка (можно выбрать кликом по экрану)
  • глобальные горячие клавиши (по умолчанию F6 — старт, F7 — стоп, F8 — старт/стоп), меняются в окне
  • «поверх всех окон», сворачивание в трей, сохранение настроек между запусками

Зависимости: pynput (обязательно), pystray + Pillow (для трея, необязательно).
"""

import json
import queue
import random
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

# На Windows включаем DPI-awareness до создания окон, иначе при масштабе 125%/150%
# координаты Tk и реальные координаты курсора не совпадут.
if sys.platform == "win32":
    import ctypes

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

from pynput import keyboard, mouse  # noqa: E402

try:
    import pystray
    from PIL import Image, ImageDraw

    HAS_TRAY = True
except Exception:
    HAS_TRAY = False


APP_NAME = "AutoClicker"
SETTINGS_PATH = Path.home() / ".autoclicker_settings.json"
MIN_INTERVAL_MS = 1
POLL_MS = 30

DEFAULTS = {
    "hours": 0,
    "minutes": 0,
    "seconds": 0,
    "milliseconds": 100,
    "random_offset_ms": 0,
    "button": "left",
    "click_type": "single",
    "repeat_mode": "infinite",  # infinite | count
    "repeat_count": 10,
    "position_mode": "current",  # current | custom
    "x": 0,
    "y": 0,
    "hotkey_start": "f6",
    "hotkey_stop": "f7",
    "hotkey_toggle": "f8",
    "always_on_top": False,
    "minimize_to_tray": False,
}

BUTTONS = {
    "left": ("Левая", mouse.Button.left),
    "right": ("Правая", mouse.Button.right),
    "middle": ("Средняя", mouse.Button.middle),
}
CLICK_TYPES = {
    "single": ("Одиночный", 1),
    "double": ("Двойной", 2),
}
HOTKEY_ACTIONS = {
    "hotkey_start": "Старт",
    "hotkey_stop": "Стоп",
    "hotkey_toggle": "Старт / Стоп",
}


# ---------------------------------------------------------------- утилиты

def load_settings() -> dict:
    settings = dict(DEFAULTS)
    try:
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        settings.update({k: v for k, v in data.items() if k in DEFAULTS})
    except Exception:
        pass
    return settings


def save_settings(settings: dict) -> None:
    try:
        SETTINGS_PATH.write_text(
            json.dumps(settings, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    except OSError:
        pass


def interval_ms(cfg: dict) -> int:
    return (
        cfg["hours"] * 3_600_000
        + cfg["minutes"] * 60_000
        + cfg["seconds"] * 1000
        + cfg["milliseconds"]
    )


def key_to_str(key):
    """Превращает клавишу pynput в строку-идентификатор ('f6', 'a', 'space', 'vk123')."""
    if isinstance(key, keyboard.Key):
        return key.name
    if isinstance(key, keyboard.KeyCode):
        vk = getattr(key, "vk", None)
        if sys.platform == "win32" and vk is not None:
            # Буквы и цифры берём по виртуальному коду — так раскладка (RU/EN) не важна.
            if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
                return chr(vk).lower()
            if 0x60 <= vk <= 0x69:
                return f"num{vk - 0x60}"
        if key.char and key.char.isprintable():
            return key.char.lower()
        if vk is not None:
            return f"vk{vk}"
    return None


def key_display(name) -> str:
    if not name:
        return "—"
    if len(name) <= 3:
        return name.upper()
    return name.replace("_", " ").title()


def resource_path(name: str) -> Path:
    """Путь к файлу из assets — и при обычном запуске, и внутри собранного .exe."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / "assets" / name


def tray_image():
    try:
        return Image.open(resource_path("logo.png")).convert("RGBA").resize((64, 64), Image.LANCZOS)
    except Exception:
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((2, 2, 62, 62), 14, fill=(20, 22, 30, 255))
        d.ellipse((18, 14, 42, 38), outline=(139, 92, 246, 255), width=5)
        return img


def virtual_screen(root):
    """Прямоугольник всех мониторов: (x, y, ширина, высота)."""
    if sys.platform == "win32":
        u = ctypes.windll.user32
        return (
            u.GetSystemMetrics(76),  # SM_XVIRTUALSCREEN
            u.GetSystemMetrics(77),  # SM_YVIRTUALSCREEN
            u.GetSystemMetrics(78),  # SM_CXVIRTUALSCREEN
            u.GetSystemMetrics(79),  # SM_CYVIRTUALSCREEN
        )
    return 0, 0, root.winfo_screenwidth(), root.winfo_screenheight()


# ---------------------------------------------------------------- кликер

class Clicker:
    """Кликает в отдельном потоке; о завершении сообщает через очередь."""

    def __init__(self, events: queue.Queue):
        self.events = events
        self.mouse = mouse.Controller()
        self._stop = threading.Event()
        self._thread = None
        self.run_id = 0
        self.count = 0

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, cfg: dict, delay: float = 0.0) -> None:
        if self.running:
            return
        self._stop.clear()
        self.count = 0
        self.run_id += 1
        self._thread = threading.Thread(
            target=self._run, args=(cfg, delay, self.run_id), daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self, cfg: dict, delay: float, run_id: int) -> None:
        interval = interval_ms(cfg) / 1000
        jitter = cfg["random_offset_ms"] / 1000
        button = BUTTONS[cfg["button"]][1]
        clicks = CLICK_TYPES[cfg["click_type"]][1]
        limit = cfg["repeat_count"] if cfg["repeat_mode"] == "count" else None
        pos = (cfg["x"], cfg["y"]) if cfg["position_mode"] == "custom" else None
        finished = False

        # На Windows стандартная точность таймера ~15 мс — поднимаем до 1 мс.
        hires = False
        if sys.platform == "win32":
            try:
                ctypes.windll.winmm.timeBeginPeriod(1)
                hires = True
            except Exception:
                pass
        try:
            if delay and self._stop.wait(delay):
                return
            next_t = time.perf_counter()
            while not self._stop.is_set():
                if pos is not None:
                    self.mouse.position = pos
                self.mouse.click(button, clicks)
                self.count += 1
                if limit and self.count >= limit:
                    finished = True
                    break
                step = interval + (random.uniform(-jitter, jitter) if jitter else 0.0)
                next_t += max(step, MIN_INTERVAL_MS / 1000)
                wait = next_t - time.perf_counter()
                if wait < 0:  # отстали — не пытаемся «догонять» пачкой кликов
                    next_t = time.perf_counter()
                    wait = 0
                if self._stop.wait(wait):
                    break
        finally:
            if hires:
                ctypes.windll.winmm.timeEndPeriod(1)
            self.events.put(("stopped", run_id, self.count, finished))


# ---------------------------------------------------------------- интерфейс

class App:
    def __init__(self):
        self.s = load_settings()
        self.events: queue.Queue = queue.Queue()
        self.clicker = Clicker(self.events)
        self.mouse = mouse.Controller()
        self.hotkeys = {k: self.s[k] for k in HOTKEY_ACTIONS}
        self.capturing = None
        self.tray_icon = None

        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.resizable(False, False)
        self._set_window_icon()

        self._build_ui()
        self._update_states()
        self._apply_topmost()

        self.kb_listener = keyboard.Listener(on_press=self._on_key)
        self.kb_listener.daemon = True
        self.kb_listener.start()

        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self.root.bind("<Unmap>", self._on_unmap)
        self.root.after(POLL_MS, self._poll)

    # ---------- иконка

    def _set_window_icon(self):
        if sys.platform == "win32":
            # Иначе на панели задач будет иконка python.exe, а не наша.
            try:
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("AutoClicker.App")
            except Exception:
                pass
            try:
                self.root.iconbitmap(default=str(resource_path("logo.ico")))
                return
            except Exception:
                pass
        try:
            self._icon_img = tk.PhotoImage(file=str(resource_path("logo.png")))
            self.root.iconphoto(True, self._icon_img)
        except Exception:
            pass

    # ---------- построение окна

    def _spin(self, parent, var, to, lo=0, width=6):
        return ttk.Spinbox(parent, from_=lo, to=to, textvariable=var, width=width)

    def _build_ui(self):
        s = self.s
        main = ttk.Frame(self.root, padding=10)
        main.grid(sticky="nsew")
        main.columnconfigure(0, weight=1)
        main.columnconfigure(1, weight=1)

        # Интервал
        f = ttk.LabelFrame(main, text="Интервал между кликами", padding=8)
        f.grid(row=0, column=0, columnspan=2, sticky="ew", pady=4)
        self.v_h = tk.StringVar(value=str(s["hours"]))
        self.v_m = tk.StringVar(value=str(s["minutes"]))
        self.v_s = tk.StringVar(value=str(s["seconds"]))
        self.v_ms = tk.StringVar(value=str(s["milliseconds"]))
        col = 0
        for var, to, unit in (
            (self.v_h, 999, "ч"),
            (self.v_m, 59, "мин"),
            (self.v_s, 59, "сек"),
            (self.v_ms, 999, "мс"),
        ):
            self._spin(f, var, to).grid(row=0, column=col, padx=(0, 2))
            ttk.Label(f, text=unit).grid(row=0, column=col + 1, padx=(0, 10), sticky="w")
            col += 2
        self.v_jitter = tk.StringVar(value=str(s["random_offset_ms"]))
        ttk.Label(f, text="Случайное отклонение ±").grid(
            row=1, column=0, columnspan=4, sticky="w", pady=(6, 0)
        )
        self._spin(f, self.v_jitter, 100000, width=8).grid(
            row=1, column=4, columnspan=2, sticky="w", pady=(6, 0)
        )
        ttk.Label(f, text="мс").grid(row=1, column=6, sticky="w", pady=(6, 0))

        # Параметры клика
        f = ttk.LabelFrame(main, text="Клик", padding=8)
        f.grid(row=1, column=0, sticky="nsew", pady=4, padx=(0, 4))
        ttk.Label(f, text="Кнопка мыши:").grid(row=0, column=0, sticky="w")
        self.v_button = tk.StringVar(value=BUTTONS[s["button"]][0])
        ttk.Combobox(
            f, textvariable=self.v_button, state="readonly", width=12,
            values=[v[0] for v in BUTTONS.values()],
        ).grid(row=0, column=1, padx=4, pady=2)
        ttk.Label(f, text="Тип клика:").grid(row=1, column=0, sticky="w")
        self.v_ctype = tk.StringVar(value=CLICK_TYPES[s["click_type"]][0])
        ttk.Combobox(
            f, textvariable=self.v_ctype, state="readonly", width=12,
            values=[v[0] for v in CLICK_TYPES.values()],
        ).grid(row=1, column=1, padx=4, pady=2)

        # Повторение
        f = ttk.LabelFrame(main, text="Повторение", padding=8)
        f.grid(row=1, column=1, sticky="nsew", pady=4, padx=(4, 0))
        self.v_repeat = tk.StringVar(value=s["repeat_mode"])
        ttk.Radiobutton(
            f, text="До остановки", value="infinite", variable=self.v_repeat,
            command=self._update_states,
        ).grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Radiobutton(
            f, text="Повторить", value="count", variable=self.v_repeat,
            command=self._update_states,
        ).grid(row=1, column=0, sticky="w")
        self.v_count = tk.StringVar(value=str(s["repeat_count"]))
        self.sp_count = self._spin(f, self.v_count, 10_000_000, lo=1, width=8)
        self.sp_count.grid(row=1, column=1, padx=4)
        ttk.Label(f, text="раз").grid(row=1, column=2, sticky="w")

        # Позиция
        f = ttk.LabelFrame(main, text="Позиция курсора", padding=8)
        f.grid(row=2, column=0, columnspan=2, sticky="ew", pady=4)
        self.v_pos = tk.StringVar(value=s["position_mode"])
        ttk.Radiobutton(
            f, text="Текущая позиция", value="current", variable=self.v_pos,
            command=self._update_states,
        ).grid(row=0, column=0, columnspan=6, sticky="w")
        ttk.Radiobutton(
            f, text="Точка:", value="custom", variable=self.v_pos,
            command=self._update_states,
        ).grid(row=1, column=0, sticky="w")
        self.v_x = tk.StringVar(value=str(s["x"]))
        self.v_y = tk.StringVar(value=str(s["y"]))
        ttk.Label(f, text="X").grid(row=1, column=1, padx=(6, 2))
        self.sp_x = self._spin(f, self.v_x, 100000, lo=-100000, width=7)
        self.sp_x.grid(row=1, column=2)
        ttk.Label(f, text="Y").grid(row=1, column=3, padx=(6, 2))
        self.sp_y = self._spin(f, self.v_y, 100000, lo=-100000, width=7)
        self.sp_y.grid(row=1, column=4)
        self.btn_pick = ttk.Button(f, text="Выбрать на экране…", command=self.pick_position)
        self.btn_pick.grid(row=1, column=5, padx=(10, 0))

        # Горячие клавиши
        f = ttk.LabelFrame(main, text="Горячие клавиши", padding=8)
        f.grid(row=3, column=0, sticky="nsew", pady=4, padx=(0, 4))
        self.hk_labels = {}
        for i, (action, title) in enumerate(HOTKEY_ACTIONS.items()):
            ttk.Label(f, text=title + ":").grid(row=i, column=0, sticky="w")
            lbl = ttk.Label(
                f, text=key_display(self.hotkeys[action]), width=10,
                anchor="center", relief="sunken",
            )
            lbl.grid(row=i, column=1, padx=4, pady=2)
            self.hk_labels[action] = lbl
            ttk.Button(
                f, text="Изменить", width=9,
                command=lambda a=action: self.capture_hotkey(a),
            ).grid(row=i, column=2)

        # Прочее
        f = ttk.LabelFrame(main, text="Окно", padding=8)
        f.grid(row=3, column=1, sticky="nsew", pady=4, padx=(4, 0))
        self.v_top = tk.BooleanVar(value=s["always_on_top"])
        ttk.Checkbutton(
            f, text="Поверх всех окон", variable=self.v_top, command=self._apply_topmost
        ).grid(row=0, column=0, sticky="w")
        self.v_tray = tk.BooleanVar(value=s["minimize_to_tray"] and HAS_TRAY)
        cb = ttk.Checkbutton(f, text="Сворачивать в трей", variable=self.v_tray)
        cb.grid(row=1, column=0, sticky="w")
        if not HAS_TRAY:
            cb.state(["disabled"])
            ttk.Label(f, text="(pip install pystray pillow)", foreground="gray").grid(
                row=2, column=0, sticky="w"
            )

        # Кнопки
        bf = ttk.Frame(main)
        bf.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(8, 4))
        bf.columnconfigure(0, weight=1)
        bf.columnconfigure(1, weight=1)
        self.btn_start = ttk.Button(bf, command=lambda: self.start(from_gui=True))
        self.btn_start.grid(row=0, column=0, sticky="ew", padx=(0, 4), ipady=4)
        self.btn_stop = ttk.Button(bf, command=self.stop, state="disabled")
        self.btn_stop.grid(row=0, column=1, sticky="ew", padx=(4, 0), ipady=4)
        self._refresh_button_texts()

        # Статус
        sf = ttk.Frame(main)
        sf.grid(row=5, column=0, columnspan=2, sticky="ew")
        sf.columnconfigure(0, weight=1)
        self.lbl_status = ttk.Label(sf, text="Остановлен")
        self.lbl_status.grid(row=0, column=0, sticky="w")
        self.lbl_cursor = ttk.Label(sf, text="", foreground="gray")
        self.lbl_cursor.grid(row=0, column=1, sticky="e")

        self.settings_frames = [w for w in main.winfo_children() if isinstance(w, ttk.LabelFrame)]

    # ---------- состояние элементов

    def _update_states(self):
        self.sp_count.state(["!disabled"] if self.v_repeat.get() == "count" else ["disabled"])
        custom = self.v_pos.get() == "custom"
        for w in (self.sp_x, self.sp_y):
            w.state(["!disabled"] if custom else ["disabled"])

    def _refresh_button_texts(self):
        self.btn_start.config(text=f"Старт ({key_display(self.hotkeys['hotkey_start'])})")
        self.btn_stop.config(text=f"Стоп ({key_display(self.hotkeys['hotkey_stop'])})")

    def _apply_topmost(self):
        self.root.attributes("-topmost", bool(self.v_top.get()))

    def _set_running(self, running: bool):
        self.btn_start.config(state="disabled" if running else "normal")
        self.btn_stop.config(state="normal" if running else "disabled")
        self.root.title(f"{APP_NAME} — работает" if running else APP_NAME)

    # ---------- чтение и проверка настроек

    @staticmethod
    def _int(var, lo=0, hi=None, default=0):
        try:
            v = int(float(var.get().strip().replace(",", ".")))
        except ValueError:
            v = default
        v = max(lo, v)
        if hi is not None:
            v = min(hi, v)
        var.set(str(v))
        return v

    def _gather(self) -> dict:
        btn_rev = {v[0]: k for k, v in BUTTONS.items()}
        ct_rev = {v[0]: k for k, v in CLICK_TYPES.items()}
        cfg = {
            "hours": self._int(self.v_h, hi=999),
            "minutes": self._int(self.v_m, hi=59),
            "seconds": self._int(self.v_s, hi=59),
            "milliseconds": self._int(self.v_ms, hi=999),
            "random_offset_ms": self._int(self.v_jitter),
            "button": btn_rev.get(self.v_button.get(), "left"),
            "click_type": ct_rev.get(self.v_ctype.get(), "single"),
            "repeat_mode": self.v_repeat.get(),
            "repeat_count": self._int(self.v_count, lo=1, default=1),
            "position_mode": self.v_pos.get(),
            "x": self._int(self.v_x, lo=-100000, hi=100000),
            "y": self._int(self.v_y, lo=-100000, hi=100000),
            "always_on_top": bool(self.v_top.get()),
            "minimize_to_tray": bool(self.v_tray.get()),
        }
        cfg.update(self.hotkeys)
        return cfg

    # ---------- управление

    def start(self, from_gui=False):
        if self.clicker.running or self.capturing:
            return
        cfg = self._gather()
        if interval_ms(cfg) < MIN_INTERVAL_MS:
            messagebox.showwarning(APP_NAME, "Интервал должен быть не меньше 1 мс.")
            return
        save_settings(cfg)
        # При старте кнопкой даём 0,3 с, чтобы первый клик не пришёлся на само окно.
        self.clicker.start(cfg, delay=0.3 if from_gui else 0.0)
        self._set_running(True)

    def stop(self):
        self.clicker.stop()

    def toggle(self):
        if self.clicker.running:
            self.stop()
        else:
            self.start()

    # ---------- горячие клавиши

    def _on_key(self, key):  # вызывается в потоке pynput
        name = key_to_str(key)
        if name:
            self.events.put(("key", name))

    def capture_hotkey(self, action):
        if self.clicker.running:
            return
        if self.capturing:
            self.hk_labels[self.capturing].config(text=key_display(self.hotkeys[self.capturing]))
        self.capturing = action
        self.hk_labels[action].config(text="Нажмите…")

    def _handle_key(self, name):
        if self.capturing:
            action, self.capturing = self.capturing, None
            if name != "esc":
                taken = [a for a, k in self.hotkeys.items() if k == name and a != action]
                if taken:
                    messagebox.showwarning(
                        APP_NAME,
                        f"Клавиша {key_display(name)} уже назначена на «{HOTKEY_ACTIONS[taken[0]]}».",
                    )
                else:
                    self.hotkeys[action] = name
                    save_settings(self._gather())
            self.hk_labels[action].config(text=key_display(self.hotkeys[action]))
            self._refresh_button_texts()
            return

        if name == self.hotkeys["hotkey_toggle"]:
            self.toggle()
        elif name == self.hotkeys["hotkey_start"]:
            self.start()
        elif name == self.hotkeys["hotkey_stop"]:
            self.stop()

    # ---------- выбор точки на экране

    def pick_position(self):
        if self.clicker.running:
            return
        self.root.withdraw()
        self.root.after(200, self._show_overlay)

    def _show_overlay(self):
        vx, vy, vw, vh = virtual_screen(self.root)
        ov = tk.Toplevel(self.root)
        ov.overrideredirect(True)
        ov.geometry(f"{vw}x{vh}+{vx}+{vy}")
        ov.attributes("-topmost", True)
        try:
            ov.attributes("-alpha", 0.3)
        except tk.TclError:
            pass
        ov.configure(bg="black", cursor="crosshair")
        tk.Label(
            ov, text="Кликните в точку, куда нужно кликать\nEsc или правая кнопка — отмена",
            fg="white", bg="black", font=("Segoe UI", 18),
        ).place(x=-vx + self.root.winfo_screenwidth() // 2, y=-vy + 60, anchor="n")

        def finish(pos):
            ov.grab_release()
            ov.destroy()
            if pos:
                self.v_x.set(str(pos[0]))
                self.v_y.set(str(pos[1]))
                self.v_pos.set("custom")
                self._update_states()
            self.root.deiconify()
            self.root.lift()

        ov.bind("<Button-1>", lambda e: finish((e.x_root, e.y_root)))
        ov.bind("<Button-3>", lambda e: finish(None))
        ov.bind("<Escape>", lambda e: finish(None))
        ov.focus_force()
        ov.grab_set()

    # ---------- трей

    def _on_unmap(self, event):
        if event.widget is self.root and self.v_tray.get() and HAS_TRAY:
            if self.root.state() == "iconic":
                self.root.after(0, self._hide_to_tray)

    def _hide_to_tray(self):
        if self.tray_icon is not None:
            return
        self.root.withdraw()
        img = tray_image()
        menu = pystray.Menu(
            pystray.MenuItem("Показать", lambda: self.events.put(("show",)), default=True),
            pystray.MenuItem("Старт / Стоп", lambda: self.events.put(("toggle",))),
            pystray.MenuItem("Выход", lambda: self.events.put(("quit",))),
        )
        self.tray_icon = pystray.Icon(APP_NAME, img, APP_NAME, menu)
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def _show_from_tray(self):
        if self.tray_icon is not None:
            self.tray_icon.stop()
            self.tray_icon = None
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    # ---------- главный цикл событий

    def _poll(self):
        try:
            while True:
                msg = self.events.get_nowait()
                kind = msg[0]
                if kind == "key":
                    self._handle_key(msg[1])
                elif kind == "stopped":
                    _, run_id, count, finished = msg
                    if run_id == self.clicker.run_id:
                        self._set_running(False)
                        self.lbl_status.config(
                            text=(f"Готово: {count} кликов" if finished
                                  else f"Остановлен · кликов: {count}")
                        )
                elif kind == "show":
                    self._show_from_tray()
                elif kind == "toggle":
                    self.toggle()
                elif kind == "quit":
                    self.quit()
                    return
        except queue.Empty:
            pass

        if self.clicker.running:
            self.lbl_status.config(text=f"Работает · кликов: {self.clicker.count}")
        try:
            x, y = self.mouse.position
            self.lbl_cursor.config(text=f"Курсор: {int(x)}, {int(y)}")
        except Exception:
            pass
        self.root.after(POLL_MS, self._poll)

    def quit(self):
        self.clicker.stop()
        save_settings(self._gather())
        try:
            self.kb_listener.stop()
        except Exception:
            pass
        if self.tray_icon is not None:
            self.tray_icon.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    App().run()
