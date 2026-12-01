import io
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Optional
from urllib.parse import quote
import wave

import numpy as np
import pygame
from pynput import keyboard as pynput_kb
import pystray
from PIL import Image, ImageDraw
import requests
import sounddevice as sd
import websocket

IS_MAC = sys.platform == "darwin"

if not IS_MAC:
    try:
        import pygetwindow as gw
    except ImportError:
        gw = None
else:
    gw = None

try:
    import av
    HAS_PYAV = True
except ImportError:
    HAS_PYAV = False

if IS_MAC:
    CONFIG_DIR = os.path.join(
        os.path.expanduser("~"), "Library", "Application Support", "ParrotVoice"
    )
else:
    CONFIG_DIR = os.path.join(
        os.environ.get("APPDATA") or os.path.expanduser("~"), "ParrotVoice"
    )

CONFIG_FILE = os.path.join(CONFIG_DIR, "parrot_config.json")
LOG_FILE = os.path.join(CONFIG_DIR, "parrot.log")
LEGACY_CONFIG_FILE = "parrot_config.json"

log = logging.getLogger("parrot")


def setup_logging() -> None:
    """Пише лог у файл, бо під pythonw та PyInstaller --windowed sys.stdout відсутній."""
    handlers: list[logging.Handler] = []
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        handlers.append(logging.FileHandler(LOG_FILE, encoding="utf-8"))
    except OSError:
        pass
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    if not handlers:
        handlers.append(logging.NullHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


DEFAULT_CONFIG = {
    "server_url": "http://127.0.0.1:8765",
    "user_key": "",
    "record_hotkey": "f8" if IS_MAC else "f9",
    "cancel_hotkey": "esc",
    "auto_play_chat": True,
    "ignore_own_messages": True,
}


def load_config() -> dict:
    for path in (CONFIG_FILE, LEGACY_CONFIG_FILE):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            log.exception("Не вдалося прочитати конфіг %s", path)
            continue
        if not isinstance(data, dict):
            log.warning("Конфіг %s має некоректний формат", path)
            continue
        return {**DEFAULT_CONFIG, **data}
    return DEFAULT_CONFIG.copy()


def save_config(cfg: dict) -> bool:
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        tmp_path = CONFIG_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, CONFIG_FILE)
        return True
    except OSError:
        log.exception("Не вдалося зберегти конфіг %s", CONFIG_FILE)
        return False


def encode_compressed_audio(audio_np: np.ndarray, sample_rate: int) -> tuple[bytes, str, str]:
    """Стискає запис в OGG (Opus/Vorbis) ~18-25 КБ за 5 сек; якщо PyAV немає — у легкий WAV."""
    if HAS_PYAV:
        for codec_name, rate in (("libopus", 16000), ("libvorbis", sample_rate)):
            try:
                out_buf = io.BytesIO()
                container = av.open(out_buf, mode="w", format="ogg")
                stream = container.add_stream(codec_name, rate=rate)
                stream.layout = "mono"
                stream.bit_rate = 24000

                mono_samples = audio_np.reshape(1, -1)
                frame = av.AudioFrame.from_ndarray(mono_samples, format="s16", layout="mono")
                frame.sample_rate = sample_rate

                for packet in stream.encode(frame):
                    container.mux(packet)
                for packet in stream.encode(None):
                    container.mux(packet)
                container.close()

                compressed = out_buf.getvalue()
                if compressed:
                    return compressed, "parrot_voice.ogg", "audio/ogg"
            except Exception:
                log.debug("Кодек %s недоступний, пробую наступний", codec_name, exc_info=True)
                continue

    if HAS_PYAV:
        log.warning("Стиснення OGG не вдалося — надсилаю WAV")
    wav_buffer = io.BytesIO()
    with wave.open(wav_buffer, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(audio_np.tobytes())
    return wav_buffer.getvalue(), "parrot_voice.wav", "audio/wav"


def play_beep(freq_hz: int, duration_ms: int = 120, volume: float = 0.25):
    """Генерує чистий звуковий сигнал у навушники без зовнішніх аудіофайлів."""
    try:
        sample_rate = 44100
        t = np.linspace(0, duration_ms / 1000.0, int(sample_rate * duration_ms / 1000.0), False)
        wave_data = np.sin(freq_hz * 2 * np.pi * t) * volume
        fade = np.linspace(1.0, 0.0, len(wave_data))
        audio = np.int16(wave_data * fade * 32767)
        stereo = np.column_stack((audio, audio))
        sound = pygame.sndarray.make_sound(stereo)
        sound.play()
    except Exception:
        log.exception("Не вдалося відтворити сигнал %s Гц", freq_hz)


DISCORD_TITLE_RE = re.compile(r"#([^|]+?)\s*\|\s*(.+)$")
DISCORD_SUFFIX_RE = re.compile(r"\s*[-—–]\s*Discord\s*$", re.IGNORECASE)


def _get_window_titles() -> list[str]:
    if IS_MAC:
        script = (
            'tell application "System Events"\n'
            '  if exists (process "Discord") then\n'
            '    return name of every window of process "Discord"\n'
            '  end if\n'
            'end tell\n'
            'return ""'
        )
        try:
            res = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                timeout=1.5,
            )
            if res.returncode == 0 and res.stdout.strip():
                return [t.strip() for t in res.stdout.split(",") if t.strip()]
        except Exception:
            log.debug("Не вдалося отримати заголовок вікна Discord через osascript", exc_info=True)
        return []

    if gw is not None:
        try:
            return gw.getAllTitles()
        except Exception:
            log.debug("Не вдалося отримати список вікон Windows", exc_info=True)
    return []


def get_active_discord_location() -> tuple[Optional[str], Optional[str]]:
    """
    Зчитує назву відкритого сервера та каналу із заголовка вікна Discord:
    '#channel | Server Name - Discord' -> (guild_name, channel_name)
    """
    for title in _get_window_titles():
        if "#" not in title or "|" not in title:
            continue
        if not IS_MAC and "discord" not in title.lower():
            continue
        cleaned = DISCORD_SUFFIX_RE.sub("", title).strip()
        match = DISCORD_TITLE_RE.search(cleaned)
        if match:
            channel_name = match.group(1).strip()
            guild_name = match.group(2).strip()
            if channel_name and guild_name:
                return guild_name, channel_name
    return None, None


def as_text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def normalize_key_name(key) -> str:
    if hasattr(key, "name") and key.name:
        return key.name.lower()
    if hasattr(key, "char") and key.char:
        return key.char.lower()
    return str(key).replace("Key.", "").lower()


class ParrotClientApp:
    def __init__(self):
        try:
            pygame.mixer.init(frequency=44100, size=-16, channels=2)
        except Exception:
            log.exception("Не вдалося ініціалізувати аудіо — сигнали та відтворення можуть не працювати")
        self.config = load_config()

        self.is_recording = False
        self.recorded_frames: list[np.ndarray] = []
        self.sample_rate = 16000
        self.stream: Optional[sd.InputStream] = None

        self.playback_queue: list[dict] = []
        self.playback_lock = threading.Lock()
        self.target_guild: Optional[str] = None
        self.target_channel: Optional[str] = None
        self.last_spoken_author: Optional[str] = None
        self.last_spoken_time: float = 0.0
        self.kb_listener: Optional[pynput_kb.Listener] = None
        self.active_ws = None

        self.verified_user_id: str = ""
        self.verified_username: str = ""

        self.start_hotkey_listener()
        threading.Thread(target=self.playback_worker, daemon=True).start()
        threading.Thread(target=self.ws_listener_worker, daemon=True).start()
        threading.Thread(target=self.hotkey_watchdog, daemon=True).start()

    def start_hotkey_listener(self):
        if self.kb_listener:
            try:
                self.kb_listener.stop()
            except Exception:
                log.exception("Не вдалося зупинити старий лістенер клавіатури")

        def on_press(key):
            try:
                pressed = normalize_key_name(key)
                default_rec = "f8" if IS_MAC else "f9"
                rec_key = as_text(self.config.get("record_hotkey")).lower() or default_rec
                cancel_key = as_text(self.config.get("cancel_hotkey")).lower() or "esc"

                if pressed == rec_key:
                    self.toggle_recording()
                elif pressed == cancel_key:
                    self.cancel_recording()
            except Exception:
                log.exception("Помилка обробки гарячої клавіші")

        self.kb_listener = pynput_kb.Listener(on_press=on_press)
        self.kb_listener.daemon = True
        self.kb_listener.start()

    def hotkey_watchdog(self):
        while True:
            time.sleep(10)
            try:
                if self.kb_listener is None or not self.kb_listener.is_alive():
                    log.warning("Лістенер гарячих клавіш не працює — перезапускаю")
                    self.start_hotkey_listener()
            except Exception:
                log.exception("Не вдалося перезапустити лістенер клавіатури")

    def toggle_recording(self):
        if not self.is_recording:
            self.start_recording()
        else:
            self.stop_and_send_recording()

    def start_recording(self):
        user_key = as_text(self.config.get("user_key"))
        if not user_key:
            log.warning("Запис не розпочато: не вказано особистий ключ (user_key)")
            play_beep(220, 220)
            return

        guild_name, channel_name = get_active_discord_location()
        if not guild_name or not channel_name:
            log.info("Запис не розпочато: не знайдено відкритий текстовий канал Discord")
            play_beep(220, 200)
            return

        self.target_guild = guild_name
        self.target_channel = channel_name
        self.recorded_frames = []
        self.is_recording = True

        play_beep(880, 90)
        threading.Timer(0.11, lambda: play_beep(1174, 110)).start()

        timer = threading.Timer(0.24, self._open_input_stream)
        timer.daemon = True
        timer.start()

    def _open_input_stream(self):
        if not self.is_recording:
            return
        try:
            self.stream = sd.InputStream(
                samplerate=self.sample_rate,
                channels=1,
                dtype="int16",
                callback=self._audio_callback,
            )
            self.stream.start()
            if not self.is_recording:
                self._close_stream()
        except Exception:
            self.stream = None
            self.is_recording = False
            log.exception("Не вдалося відкрити мікрофон")
            play_beep(220, 250)

    def _audio_callback(self, indata, frames, time_info, status):
        if status:
            log.debug("Статус аудіовходу: %s", status)
        if self.is_recording:
            self.recorded_frames.append(indata.copy())

    def _close_stream(self):
        if not self.stream:
            return
        try:
            self.stream.stop()
            self.stream.close()
        except Exception:
            log.exception("Не вдалося закрити мікрофон")
        self.stream = None

    def cancel_recording(self):
        if not self.is_recording:
            return

        self.is_recording = False
        self._close_stream()
        self.recorded_frames = []

        play_beep(440, 100)
        threading.Timer(0.11, lambda: play_beep(260, 180)).start()

    def stop_and_send_recording(self):
        self.is_recording = False
        self._close_stream()

        play_beep(784, 130)

        if not self.recorded_frames or not self.target_guild or not self.target_channel:
            log.info("Запис порожній — нічого не відправляю")
            return

        audio_np = np.concatenate(self.recorded_frames, axis=0)
        self.recorded_frames = []

        audio_bytes, filename, mime_type = encode_compressed_audio(audio_np, self.sample_rate)

        threading.Thread(
            target=self.upload_audio,
            args=(audio_bytes, filename, mime_type, self.target_guild, self.target_channel),
            daemon=True,
        ).start()

    def upload_audio(
        self,
        audio_bytes: bytes,
        filename: str,
        mime_type: str,
        guild_name: str,
        channel_name: str,
    ):
        user_key = as_text(self.config.get("user_key"))
        if not user_key:
            log.error("Аплоад скасовано: порожній user_key")
            play_beep(220, 250)
            return

        url = f"{self.config['server_url'].rstrip('/')}/upload_voice"
        try:
            files = {"audio": (filename, audio_bytes, mime_type)}
            data = {
                "guild_name": guild_name,
                "channel_name": channel_name,
                "key": user_key,
            }
            headers = {"Authorization": f"Bearer {user_key}"}
            resp = requests.post(url, data=data, files=files, headers=headers, timeout=45)
            if resp.status_code != 200:
                log.error("Аплоад відхилено (%s): %s", resp.status_code, resp.text[:500])
                play_beep(220, 250)
        except Exception:
            log.exception("Не вдалося відправити аудіо на %s", url)
            play_beep(220, 250)

    @staticmethod
    def _parse_ws_event(raw) -> Optional[dict]:
        try:
            event = json.loads(raw)
        except (TypeError, ValueError):
            log.warning("WS: некоректна подія (не JSON): %r", raw)
            return None
        return event if isinstance(event, dict) else None

    def ws_listener_worker(self):
        while True:
            user_key = as_text(self.config.get("user_key"))
            if not user_key:
                time.sleep(3)
                continue

            ws = None
            try:
                ws_base = (
                    self.config["server_url"]
                    .rstrip("/")
                    .replace("https://", "wss://")
                    .replace("http://", "ws://")
                )
                key_q = quote(user_key)
                ws_url = f"{ws_base}/ws?key={key_q}"

                ws = websocket.WebSocket()
                ws.connect(ws_url, timeout=20)
                ws.settimeout(30)
                self.active_ws = ws
                log.info("WS підключено до сервера")

                while True:
                    try:
                        raw = ws.recv()
                    except websocket.WebSocketTimeoutException:
                        ws.ping()
                        continue
                    if not raw:
                        log.info("WS закрито сервером")
                        break
                    event = self._parse_ws_event(raw)
                    if not event:
                        continue
                    ev_type = event.get("type")
                    if ev_type == "auth_ok":
                        self.verified_user_id = as_text(event.get("user_id"))
                        self.verified_username = as_text(event.get("username")).lower()
                        log.info(
                            "WS авторизовано: user_id=%s (%s)",
                            self.verified_user_id,
                            self.verified_username,
                        )
                    elif ev_type == "new_audio":
                        self.handle_incoming_audio(event)
                    elif ev_type == "manual_play":
                        audio_url = event.get("audio_url")
                        if not isinstance(audio_url, str) or not audio_url:
                            log.warning("manual_play без audio_url — пропускаю")
                            continue
                        with self.playback_lock:
                            self.playback_queue.insert(0, {
                                "audio_url": audio_url,
                                "manual": True,
                            })
            except Exception as exc:
                log.warning("WS: помилка з'єднання (%s) — повтор через 5 с", exc)
                log.debug("Деталі помилки WS", exc_info=True)
            finally:
                self.active_ws = None
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:
                        log.debug("Не вдалося коректно закрити WS", exc_info=True)
            time.sleep(5)

    def handle_incoming_audio(self, event: dict):
        if not self.config.get("auto_play_chat", True):
            return

        active_guild, active_ch = get_active_discord_location()
        if not active_guild or not active_ch:
            return

        if (
            as_text(event.get("guild_name")).lower() != active_guild.lower()
            or as_text(event.get("channel_name")).lower() != active_ch.lower()
        ):
            return

        if self.config.get("ignore_own_messages", True):
            ev_uid = as_text(event.get("author_id"))
            if self.verified_user_id and ev_uid and ev_uid == self.verified_user_id:
                return
            ev_username = as_text(event.get("author_username")).lower()
            if self.verified_username and ev_username and ev_username == self.verified_username:
                return

        with self.playback_lock:
            self.playback_queue.append(event)

    def _play_url_blocking(self, url: str, allow_interrupt_on_mute: bool = True):
        resp = requests.get(url, timeout=25)
        if resp.status_code != 200:
            log.warning("Не вдалося завантажити аудіо %s: HTTP %s", url, resp.status_code)
            return
        audio_stream = io.BytesIO(resp.content)
        pygame.mixer.music.load(audio_stream)
        pygame.mixer.music.play()
        while pygame.mixer.music.get_busy():
            if allow_interrupt_on_mute and not self.config.get("auto_play_chat", True):
                pygame.mixer.music.stop()
                break
            time.sleep(0.08)

    def playback_worker(self):
        while True:
            item = None
            with self.playback_lock:
                if self.playback_queue:
                    item = self.playback_queue.pop(0)

            if not item:
                time.sleep(0.15)
                continue

            while self.is_recording:
                time.sleep(0.15)

            try:
                audio_url = item.get("audio_url")
                if not isinstance(audio_url, str) or not audio_url:
                    log.warning("Пропускаю подію без audio_url")
                    continue

                if item.get("manual"):
                    self._play_url_blocking(audio_url, allow_interrupt_on_mute=False)
                    continue

                author_id = as_text(item.get("clean_author")) or as_text(item.get("author"))
                author_tts_url = item.get("author_tts_url")
                is_already_named = item.get("is_voice_original", False)
                now = time.monotonic()

                need_announce_author = (
                    not is_already_named
                    and isinstance(author_tts_url, str)
                    and author_tts_url
                    and (
                        author_id != self.last_spoken_author
                        or (now - self.last_spoken_time) > 45.0
                    )
                )

                if need_announce_author:
                    self._play_url_blocking(author_tts_url, allow_interrupt_on_mute=True)

                self._play_url_blocking(audio_url, allow_interrupt_on_mute=True)
                self.last_spoken_author = author_id
                self.last_spoken_time = time.monotonic()

            except Exception:
                log.exception("Помилка відтворення")

    def open_settings_window(self):
        win = tk.Tk()
        win.title("Parrot Voice Client — Settings")
        win.geometry("440x340")
        win.resizable(False, False)

        # Підтримка Cmd+V / Cmd+C / Cmd+A у вікні Tkinter на macOS
        if IS_MAC:
            win.bind_class("TEntry", "<Command-v>", lambda e: e.widget.event_generate("<<Paste>>"))
            win.bind_class("TEntry", "<Command-c>", lambda e: e.widget.event_generate("<<Copy>>"))
            win.bind_class("TEntry", "<Command-a>", lambda e: e.widget.select_range(0, "end"))

        pad = {"padx": 12, "pady": 6}

        ttk.Label(win, text="Parrot Server URL:").pack(anchor="w", **pad)
        server_var = tk.StringVar(value=self.config["server_url"])
        ttk.Entry(win, textvariable=server_var, width=52).pack(**pad)

        ttk.Label(win, text="Personal Key (type /key in Discord to get it):").pack(anchor="w", **pad)
        key_var = tk.StringVar(value=self.config.get("user_key", ""))
        ttk.Entry(win, textvariable=key_var, width=52, show="*").pack(**pad)

        keys_frame = ttk.Frame(win)
        keys_frame.pack(fill="x", **pad)

        default_rec = "f8" if IS_MAC else "f9"
        ttk.Label(keys_frame, text="Record Start/Stop Key:").grid(row=0, column=0, sticky="w")
        rec_var = tk.StringVar(value=self.config.get("record_hotkey", default_rec))
        ttk.Entry(keys_frame, textvariable=rec_var, width=16).grid(row=0, column=1, padx=8)

        ttk.Label(keys_frame, text="Cancel / Re-record Key:").grid(row=1, column=0, sticky="w", pady=4)
        cancel_var = tk.StringVar(value=self.config["cancel_hotkey"])
        ttk.Entry(keys_frame, textvariable=cancel_var, width=16).grid(row=1, column=1, padx=8, pady=4)

        autoplay_var = tk.BooleanVar(value=self.config["auto_play_chat"])
        ttk.Checkbutton(
            win, text="Auto-Play Chat (listen to open channel in background)", variable=autoplay_var
        ).pack(anchor="w", **pad)

        def on_save():
            new_key = key_var.get().strip()
            if not new_key:
                messagebox.showwarning(
                    "Parrot",
                    "Введіть особистий ключ! Отримати його можна командою /key у Discord.",
                )
                return

            self.config["server_url"] = server_var.get().strip()
            self.config["user_key"] = new_key
            self.config["record_hotkey"] = rec_var.get().strip().lower() or default_rec
            self.config["cancel_hotkey"] = cancel_var.get().strip().lower() or "esc"
            self.config["auto_play_chat"] = autoplay_var.get()
            self.config.pop("username", None)

            if not save_config(self.config):
                messagebox.showerror("Parrot", f"Не вдалося зберегти налаштування:\n{CONFIG_FILE}")
                return

            self.verified_user_id = ""
            self.verified_username = ""
            if self.active_ws:
                try:
                    self.active_ws.close()
                except Exception:
                    log.debug("Не вдалося закрити WS для перепідключення", exc_info=True)

            log.info("Налаштування збережено: %s", CONFIG_FILE)
            messagebox.showinfo("Parrot", "Settings saved!")
            win.destroy()

        ttk.Button(win, text="Save & Apply", command=on_save).pack(pady=10)
        win.mainloop()

    def run_tray(self):
        img = Image.new("RGB", (64, 64), color=(34, 139, 34))
        draw = ImageDraw.Draw(img)
        draw.ellipse((12, 12, 52, 52), fill=(255, 215, 0))

        def toggle_autoplay(icon, item):
            self.config["auto_play_chat"] = not self.config["auto_play_chat"]
            save_config(self.config)
            icon.update_menu()

        menu = pystray.Menu(
            pystray.MenuItem(
                "Auto-Play Chat",
                toggle_autoplay,
                checked=lambda item: self.config["auto_play_chat"],
            ),
            pystray.MenuItem(
                "Settings",
                lambda icon, item: threading.Thread(target=self.open_settings_window, daemon=True).start(),
            ),
            pystray.MenuItem("Exit", lambda icon, item: icon.stop()),
        )

        icon = pystray.Icon("Parrot", img, "Parrot Voice Client", menu)
        mode_info = "OGG Opus стиснення" if HAS_PYAV else "WAV 16kHz"
        log.info("Клієнт запущено (%s)", mode_info)
        if not as_text(self.config.get("user_key")):
            threading.Thread(target=self.open_settings_window, daemon=True).start()
        icon.run()


if __name__ == "__main__":
    setup_logging()
    log.info("Parrot Voice Client запускається (platform=%s)", sys.platform)
    try:
        app = ParrotClientApp()
        app.run_tray()
    except Exception:
        log.exception("Критична помилка під час запуску")
        raise
