import codecs
import os
import re
import socket
import sys
import threading
import time
from typing import Optional

import state

if os.name == "nt":
    import ctypes
    import msvcrt
else:
    import select
    import termios
    import tty

CHUNK_SIZE = 4096
DOWNLOAD_DIR = "downloads"
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

_input_active = False
_input_buffer: list[str] = []


# ==========================================
# 1. ANTI-GARBLE CONSOLE UI
# ==========================================
def _enable_windows_ansi() -> None:
    """Enables ANSI escape codes (\\033[K) in the Windows console."""
    if os.name != "nt":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def safe_print(text: str = "") -> None:
    """Prints text above the active '> ' input line without breaking typed text."""
    with state.screen_lock:
        if _input_active:
            sys.stdout.write("\r\033[K")
            sys.stdout.write(f"{text}\n")
            sys.stdout.write(f"> {''.join(_input_buffer)}")
        else:
            sys.stdout.write(f"{text}\n")
        sys.stdout.flush()


def print_system_notice(message: str, level: str = "INFO") -> None:
    """Prints standardized system notices ([*] info, [!] warning/error)."""
    prefix = "[!]" if level.upper() in ("WARN", "ERROR") else "[*]"
    safe_print(f"{prefix} {message}")


def print_chat_message(sender: str, message: str) -> None:
    """Prints a formatted chat line safely."""
    safe_print(f"[{sender}] {message}")


def print_peer_table() -> None:
    """Displays online users (/list) with number, name, IP, port, status, and unread count."""
    peers = state.get_peers_snapshot()
    with state.state_lock:
        unread_snapshot = dict(state.unread_counts)

    lines = [
        "",
        "=" * 68,
        f"{'No.':<4} | {'Name':<14} | {'IP Address':<16} | {'Port':<6} | {'Status':<8} | {'Unread':<6}",
        "-" * 68,
    ]
    if not peers:
        lines.append("  [*] No other users online right now.")
    else:
        for idx, (name, info) in enumerate(peers.items(), start=1):
            unread = unread_snapshot.get(name, 0)
            unread_str = str(unread) if unread > 0 else "-"
            lines.append(
                f"{idx:<4} | {name:<14} | {info['ip']:<16} | {info['port']:<6} | "
                f"{info['status']:<8} | {unread_str:<6}"
            )
    lines.extend(["=" * 68, ""])
    safe_print("\n".join(lines))


def _finish_input_locked(write_newline: bool = True) -> None:
    """Resets active input state under `screen_lock`."""
    global _input_active
    if _input_active:
        _input_active = False
        _input_buffer.clear()
        if write_newline:
            sys.stdout.write("\n")
            sys.stdout.flush()


def _read_line_windows() -> str:
    """Reads one line character-by-character on Windows via msvcrt.getwch()."""
    global _input_active
    with state.screen_lock:
        _input_buffer.clear()
        _input_active = True
        sys.stdout.write("> ")
        sys.stdout.flush()

    try:
        while state.running:
            if not msvcrt.kbhit():
                time.sleep(0.01)
                continue

            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):
                msvcrt.getwch()  # Consume extended key code (arrows, F-keys)
                continue
            if ch in ("\r", "\n"):
                with state.screen_lock:
                    line = "".join(_input_buffer)
                    _finish_input_locked(write_newline=True)
                    return line
            if ch in ("\x08", "\x7f"):
                with state.screen_lock:
                    if _input_buffer:
                        _input_buffer.pop()
                        sys.stdout.write(f"\r\033[K> {''.join(_input_buffer)}")
                        sys.stdout.flush()
                continue
            if ch == "\x03":
                raise KeyboardInterrupt
            if ch in ("\x04", "\x1a"):
                raise EOFError
            if ch.isprintable():
                with state.screen_lock:
                    _input_buffer.append(ch)
                    sys.stdout.write(ch)
                    sys.stdout.flush()
        raise EOFError
    finally:
        with state.screen_lock:
            _finish_input_locked(write_newline=True)


def _read_line_posix() -> str:
    """Reads one line character-by-character on Linux/macOS via raw fd + select."""
    global _input_active
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    decoder = codecs.getincrementaldecoder(sys.stdin.encoding or "utf-8")("replace")

    def _read_byte(timeout: float) -> Optional[bytes]:
        ready, _, _ = select.select([fd], [], [], timeout)
        return os.read(fd, 1) if ready else None

    with state.screen_lock:
        _input_buffer.clear()
        _input_active = True
        sys.stdout.write("> ")
        sys.stdout.flush()

    try:
        tty.setcbreak(fd)
        while state.running:
            raw = _read_byte(0.05)
            if raw is None:
                continue
            if not raw or raw == b"\x04":
                raise EOFError
            if raw == b"\x03":
                raise KeyboardInterrupt
            if raw in (b"\r", b"\n"):
                with state.screen_lock:
                    line = "".join(_input_buffer)
                    _finish_input_locked(write_newline=True)
                    return line
            if raw in (b"\x7f", b"\x08"):
                with state.screen_lock:
                    if _input_buffer:
                        _input_buffer.pop()
                        sys.stdout.write(f"\r\033[K> {''.join(_input_buffer)}")
                        sys.stdout.flush()
                continue
            if raw == b"\x1b":
                seq1 = _read_byte(0.05)
                if seq1 == b"[":
                    code = _read_byte(0.05)
                    if code in (b"1", b"3", b"4", b"7", b"8"):
                        _read_byte(0.05)  # Consume trailing '~'
                elif seq1 == b"O":
                    _read_byte(0.05)
                continue

            for ch in decoder.decode(raw, final=False):
                if ch.isprintable():
                    with state.screen_lock:
                        _input_buffer.append(ch)
                        sys.stdout.write(ch)
                        sys.stdout.flush()
        raise EOFError
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        with state.screen_lock:
            _finish_input_locked(write_newline=True)


def read_user_input(prompt_text: str = "> ") -> str:
    """Reads one input line without letting background prints corrupt typed text."""
    if sys.stdin.isatty() and sys.stdout.isatty():
        _enable_windows_ansi()
        return _read_line_windows() if os.name == "nt" else _read_line_posix()
    return input(prompt_text)


def run_console_loop(command_handler) -> None:
    """Main keyboard input loop."""
    _enable_windows_ansi()
    while state.running:
        try:
            user_input = read_user_input("> ").strip()
        except (KeyboardInterrupt, EOFError):
            state.running = False
            break
        if user_input:
            command_handler(user_input)


# ==========================================
# 2. CHAT HISTORY & UNREAD COUNTER
# ==========================================
def handle_incoming_message(sender: str, message: str) -> None:
    """Stores an incoming message and prints it or increments unread count."""
    formatted = f"[{sender}] {message}"
    is_active = False
    unread_total = 0

    with state.state_lock:
        state.chat_history.setdefault(sender, []).append(formatted)
        if state.current_partner == sender:
            is_active = True
        else:
            unread_total = state.unread_counts.get(sender, 0) + 1
            state.unread_counts[sender] = unread_total

    if is_active:
        print_chat_message(sender, message)
    else:
        print_system_notice(f"New message from {sender} ({unread_total} unread)")


def log_outgoing_message(recipient: str, message: str) -> None:
    """Records and displays an outgoing message."""
    sender_name = state.my_name or "Me"
    with state.state_lock:
        state.chat_history.setdefault(recipient, []).append(f"[{sender_name}] {message}")
    print_chat_message(sender_name, message)


def open_chat_view(partner: str) -> None:
    """Switches active chat partner, clears unread counter, and replays history."""
    with state.state_lock:
        prev_unread = state.unread_counts.get(partner, 0)
        peer_info = state.online_peers.get(partner)
        state.current_partner = partner
        state.unread_counts[partner] = 0
        history_snapshot = list(state.chat_history.get(partner, []))

    endpoint = f" ({peer_info['ip']}:{peer_info['port']})" if peer_info else ""
    unread_tag = f" — {prev_unread} unread" if prev_unread > 0 else ""

    lines = [
        "",
        "-" * 54,
        f"[*] Chatting with {partner}{endpoint}{unread_tag} (type /leave to return to lobby)",
        "-" * 54,
        *(history_snapshot or ["  (No messages yet. Say hi!)"]),
        "-" * 54,
        "",
    ]
    safe_print("\n".join(lines))


def show_offline_unread_messages(peer_name: str) -> bool:
    """Shows and clears unread messages saved from a peer who has gone offline."""
    target_lower = peer_name.strip().lower()
    matched_key = None
    saved_lines: list[str] = []

    with state.state_lock:
        for name, count in state.unread_counts.items():
            if name.lower() == target_lower and count > 0:
                matched_key = name
                state.unread_counts[name] = 0
                saved_lines = list(state.chat_history.get(name, [])[-count:])
                break

    if not matched_key or not saved_lines:
        return False

    lines = [
        f"[!] User '{matched_key}' is offline (cannot open active chat). "
        f"Showing {len(saved_lines)} saved unread message(s):",
        "-" * 54,
        *saved_lines,
        "-" * 54,
    ]
    safe_print("\n".join(lines))
    return True


# ==========================================
# 3. FILE SAVING & FORMATTING HELPERS
# ==========================================
def format_size(num_bytes: int) -> str:
    """Formats bytes into B / KB / MB / GB."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


def sanitize_filename(filename: str) -> str:
    """Strips directory paths and illegal/reserved characters across Windows & POSIX."""
    raw_name = filename.replace("\\", "/").split("/")[-1]
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw_name).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        return "received_file.bin"
    stem, ext = os.path.splitext(cleaned)
    if stem.upper() in _WINDOWS_RESERVED:
        cleaned = f"_{stem}{ext}"
    return cleaned


def _unique_path(base_dir: str, safe_name: str) -> str:
    """Finds `<stem>_<k><ext>` when an existing target file cannot be replaced."""
    stem, ext = os.path.splitext(safe_name)
    counter = 1
    while True:
        candidate = os.path.join(base_dir, f"{stem}_{counter}{ext}")
        if not os.path.exists(candidate):
            return candidate
        counter += 1


def receive_file_payload(
    sock: socket.socket, filename: str, file_size: int, sender_name: str = "Peer"
) -> bool:
    """
    Reads exact `file_size` bytes into a temporary `.part` file in `downloads/`,
    then atomically renames it on completion. Deletes `.part` on error.
    """
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    safe_name = sanitize_filename(filename)
    dest_path = os.path.join(DOWNLOAD_DIR, safe_name)
    temp_path = os.path.join(DOWNLOAD_DIR, f".{safe_name}.{threading.get_ident()}.part")
    size_label = format_size(file_size)

    print_system_notice(f"Receiving file '{safe_name}' ({size_label}) from {sender_name}...")

    received_bytes = 0
    last_milestone = 0
    transfer_ok = False

    try:
        with open(temp_path, "wb") as f:
            while received_bytes < file_size:
                if not state.running:
                    raise ConnectionError("Shutting down")
                chunk = sock.recv(min(CHUNK_SIZE, file_size - received_bytes))
                if not chunk:
                    raise ConnectionError("Peer disconnected mid-transfer")
                f.write(chunk)
                received_bytes += len(chunk)

                if file_size > 0:
                    percent = int((received_bytes / file_size) * 100)
                    if percent >= last_milestone + 20 and percent < 100:
                        last_milestone = (percent // 20) * 20
                        print_system_notice(f"Receiving '{safe_name}': {last_milestone}%")

        final_path = dest_path
        try:
            os.replace(temp_path, final_path)
        except OSError:
            final_path = _unique_path(DOWNLOAD_DIR, safe_name)
            os.replace(temp_path, final_path)

        transfer_ok = True
        with state.state_lock:
            state.chat_history.setdefault(sender_name, []).append(
                f"[*] Received file '{safe_name}' ({size_label}) -> {final_path}"
            )
        print_system_notice(f"Received '{safe_name}' (100%) -> saved to {final_path}")
        return True

    except Exception as exc:
        if state.running:
            print_system_notice(
                f"File receive aborted for '{safe_name}' ({exc}). Cleaning up incomplete file.",
                "ERROR",
            )
        return False

    finally:
        if not transfer_ok and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass
