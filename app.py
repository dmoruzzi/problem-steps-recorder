from pynput import mouse, keyboard
from threading import Thread, Timer, Event, Lock
from collections import deque
import time
import win32gui
import win32process
import psutil
import win32clipboard
import ctypes
from datetime import datetime
from sqlalchemy import (
    create_engine,
    Column,
    Integer,
    String,
    Float,
    DateTime,
    ForeignKey,
    Text,
    event,
)
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.exc import OperationalError

DEBOUNCE_SECONDS = 0.5

Base = declarative_base()

engine = create_engine(
    "sqlite:///events.db",
    connect_args={"check_same_thread": False, "timeout": 5},
    pool_pre_ping=True,
)


@event.listens_for(engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.close()


Session = sessionmaker(bind=engine)
db_lock = Lock()


class Keystroke(Base):
    __tablename__ = "keystrokes"

    id = Column(Integer, primary_key=True)
    raw_keys = Column(String)
    interpreted_output = Column(String)
    process_name = Column(String)
    window_title = Column(String)
    timestamp = Column(DateTime, default=datetime.utcnow, index=True)


class MouseClick(Base):
    __tablename__ = "mouse_clicks"

    id = Column(Integer, primary_key=True)
    x = Column(Integer)
    y = Column(Integer)
    button = Column(String)
    action = Column(String)
    process_name = Column(String)
    window_title = Column(String)
    timestamp = Column(DateTime, default=datetime.utcnow, index=True)


class ClipSave(Base):
    __tablename__ = "clip_save"

    id = Column(Integer, primary_key=True)
    content = Column(Text)
    content_type = Column(String)
    process_name = Column(String)
    window_title = Column(String)
    timestamp = Column(DateTime, default=datetime.utcnow, index=True)


class ClipPaste(Base):
    __tablename__ = "clip_paste"

    id = Column(Integer, primary_key=True)
    clip_save_id = Column(Integer, ForeignKey("clip_save.id"))
    process_name = Column(String)
    window_title = Column(String)
    timestamp = Column(DateTime, default=datetime.utcnow, index=True)


Base.metadata.create_all(engine)

key_buffer = deque()
debounce_timer = None
current_app = None
last_clipboard_content = None
clipboard_stop_event = Event()
last_clip_save_id = None


def get_clipboard_content():
    try:
        win32clipboard.OpenClipboard()
        try:
            content = win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT)
            content_type = "text"
        except Exception:
            try:
                content = win32clipboard.GetClipboardData(win32clipboard.CF_HDROP)
                content_type = "files"
            except Exception:
                content = None
                content_type = None
        finally:
            win32clipboard.CloseClipboard()
        return content, content_type
    except Exception:
        return None, None


def save_clipboard():
    global last_clipboard_content, last_clip_save_id
    content, content_type = get_clipboard_content()
    if content is not None and content != last_clipboard_content:
        last_clipboard_content = content
        title, process_name = get_active_window_info()
        clip_save = ClipSave(
            content=content,
            content_type=content_type,
            process_name=process_name,
            window_title=title,
        )
        with db_lock:
            session = Session()
            try:
                session.add(clip_save)
                session.commit()
                last_clip_save_id = clip_save.id
                print(f"Saved clipboard: type={content_type} [{process_name}: {title}]")
            except OperationalError as e:
                print(f"Database error saving clipboard: {e}")
                session.rollback()
            finally:
                session.close()


def clipboard_monitor():
    while not clipboard_stop_event.is_set():
        save_clipboard()
        time.sleep(0.2)


def get_active_window_info():
    hwnd = win32gui.GetForegroundWindow()
    title = win32gui.GetWindowText(hwnd)
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    process_name = psutil.Process(pid).name()
    return title, process_name


def submit_keys():
    global debounce_timer, current_app
    if key_buffer:
        raw_keys = "".join(key_buffer)
        interpreted_output = interpret_keys(raw_keys)
        key_buffer.clear()
        title, process_name = get_active_window_info()
        keystroke = Keystroke(
            raw_keys=raw_keys,
            interpreted_output=interpreted_output,
            process_name=process_name,
            window_title=title,
        )
        with db_lock:
            session = Session()
            try:
                session.add(keystroke)
                session.commit()
                print(
                    f"Saved keystrokes: raw='{raw_keys}' interpreted='{interpreted_output}' [{process_name}: {title}]"
                )
            except OperationalError as e:
                print(f"Database error saving keystrokes: {e}")
                session.rollback()
            finally:
                session.close()
    debounce_timer = None


VK_MAP = {
    8: "[backspace]",
    9: "[tab]",
    13: "[enter]",
    16: "[shift]",
    17: "[ctrl]",
    18: "[alt]",
    20: "[caps_lock]",
    27: "[esc]",
    32: " ",
    33: "[page_up]",
    34: "[page_down]",
    35: "[end]",
    36: "[home]",
    37: "[left]",
    38: "[up]",
    39: "[right]",
    40: "[down]",
    45: "[insert]",
    46: "[delete]",
    91: "[cmd]",
    92: "[cmd]",
    93: "[menu]",
    112: "[f1]",
    113: "[f2]",
    114: "[f3]",
    115: "[f4]",
    116: "[f5]",
    117: "[f6]",
    118: "[f7]",
    119: "[f8]",
    120: "[f9]",
    121: "[f10]",
    122: "[f11]",
    123: "[f12]",
    160: "[shift]",
    161: "[shift_r]",
    162: "[ctrl_l]",
    163: "[ctrl_r]",
    164: "[alt_l]",
    165: "[alt_r]",
}


def interpret_keys(raw_keys):
    result = []
    tokens = raw_keys.split()
    for token in tokens:
        if token.startswith("[") and token.endswith("]"):
            key_name = token[1:-1]
            if key_name == "space":
                result.append(" ")
            elif key_name == "backspace":
                if result:
                    result.pop()
            elif key_name in (
                "shift",
                "ctrl_l",
                "ctrl_r",
                "alt_l",
                "alt_r",
                "cmd",
                "caps_lock",
            ):
                pass
            else:
                result.append(token)
        elif token.isdigit():
            vk = int(token)
            if vk == 8:
                if result:
                    result.pop()
            elif vk == 32:
                result.append(" ")
            elif vk == 13:
                result.append("\n")
            elif vk in VK_MAP:
                key_name = VK_MAP[vk]
                if key_name not in (
                    "[shift]",
                    "[shift_r]",
                    "[ctrl]",
                    "[ctrl_l]",
                    "[ctrl_r]",
                    "[alt]",
                    "[alt_l]",
                    "[alt_r]",
                    "[cmd]",
                    "[caps_lock]",
                ):
                    result.append(key_name)
            elif 48 <= vk <= 57:
                result.append(chr(vk))
            elif 65 <= vk <= 90:
                result.append(chr(vk).lower())
            elif 96 <= vk <= 105:
                result.append(str(vk - 96))
            elif 186 <= vk <= 192:
                chars = ";=,-./`"
                result.append(chars[vk - 186])
            elif 219 <= vk <= 222:
                chars = "[\\]'"
                result.append(chars[vk - 219])
    return "".join(result)


def reset_debounce_timer():
    global debounce_timer
    if debounce_timer:
        debounce_timer.cancel()
    debounce_timer = Timer(DEBOUNCE_SECONDS, submit_keys)
    debounce_timer.start()


def on_click(x, y, button, pressed):
    title, process_name = get_active_window_info()
    action = "pressed" if pressed else "released"
    click = MouseClick(
        x=int(x),
        y=int(y),
        button=str(button),
        action=action,
        process_name=process_name,
        window_title=title,
    )
    with db_lock:
        session = Session()
        try:
            session.add(click)
            session.commit()
            print(f"Saved mouse {action} at ({x}, {y}) with {button}")
        except OperationalError as e:
            print(f"Database error saving mouse click: {e}")
            session.rollback()
        finally:
            session.close()


def on_press(key):
    global current_app
    vk = (
        key.vk
        if hasattr(key, "vk") and key.vk is not None
        else (key.value.vk if hasattr(key, "value") else None)
    )
    if vk is not None:
        key_buffer.append(str(vk) + " ")
    else:
        key_buffer.append(f"[{key.name}] ")
    title, process_name = get_active_window_info()
    current_app = f"{process_name}: {title}"
    reset_debounce_timer()


def on_release(key):
    global last_clip_save_id
    if key == keyboard.Key.esc:
        if debounce_timer:
            debounce_timer.cancel()
        submit_keys()
        clipboard_stop_event.set()
        return False
    if key == keyboard.KeyCode.from_char("v") or (hasattr(key, "vk") and key.vk == 86):
        title, process_name = get_active_window_info()
        if last_clip_save_id is not None:
            clip_paste = ClipPaste(
                clip_save_id=last_clip_save_id,
                process_name=process_name,
                window_title=title,
            )
            with db_lock:
                session = Session()
                try:
                    session.add(clip_paste)
                    session.commit()
                    print(
                        f"Saved paste: clip_save_id={last_clip_save_id} [{process_name}: {title}]"
                    )
                except OperationalError as e:
                    print(f"Database error saving paste: {e}")
                    session.rollback()
                finally:
                    session.close()
    return None


clipboard_thread = Thread(target=clipboard_monitor, daemon=True)
clipboard_thread.start()

mouse_listener = mouse.Listener(on_click=on_click)
mouse_listener.start()

with keyboard.Listener(on_press=on_press, on_release=on_release) as keyboard_listener:  # type: ignore[arg-type]
    keyboard_listener.join()
