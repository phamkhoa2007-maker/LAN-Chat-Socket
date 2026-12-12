import os
import re
import shutil
import socket
import sys
import threading
import time
import weakref
from typing import Callable, Optional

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
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

# Per-socket lock so frames never interleave on the same TCP stream; weakref drops closed sockets automatically
_socket_send_locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_locks_guard = threading.Lock()


def _get_socket_lock(sock: socket.socket) -> threading.Lock:
    """Returns a dedicated send lock for a given TCP socket."""
    with _locks_guard:
        lock = _socket_send_locks.get(sock)
        if lock is None:
            lock = threading.Lock()
            _socket_send_locks[sock] = lock
        return lock


def _format_size(num_bytes: int) -> str:
    """Formats a byte count into a human-readable size string."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


def _sanitize_filename(filename: str) -> str:
    """Sanitizes an incoming or outgoing filename safely across Windows and POSIX."""
    raw_name = filename.replace("\\", "/").split("/")[-1]
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw_name).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        return "received_file.bin"
    stem, ext = os.path.splitext(cleaned)
    if stem.upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = f"_{stem}{ext}"
    return cleaned


# ==========================================
# 1. THREAD-SAFE CONSOLE OUTPUT HELPERS
# ==========================================
_input_active: bool = False
_prompt_text: str = "> "
_input_buffer: list[str] = []
_cursor_pos: int = 0
_rendered_cursor_row: int = 0
_command_history: list[str] = []
_history_index: int = 0
_history_draft: str = ""


def _enable_windows_ansi() -> bool:
    """Enables VT100/ANSI escape processing on Windows consoles."""
    if os.name != "nt":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        if handle in (0, -1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
            return False
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        enable_vt = 0x0004  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        if not (mode.value & enable_vt):
            if not kernel32.SetConsoleMode(handle, mode.value | enable_vt):
                return False
        return True
    except Exception:
        return False


def _get_terminal_cols() -> int:
    """Returns current terminal column width (minimum 1)."""
    return max(shutil.get_terminal_size((80, 24)).columns, 1)


def _clear_input_line_locked() -> None:
    """Clears the active prompt and typed buffer using ANSI cursor commands. Caller holds screen_lock."""
    global _rendered_cursor_row
    if _rendered_cursor_row > 0:
        sys.stdout.write(f"\x1b[{_rendered_cursor_row}A")
    sys.stdout.write("\r\x1b[0J")
    _rendered_cursor_row = 0


def _render_input_line_locked() -> None:
    """Renders prompt + active input buffer and positions the cursor accurately. Caller holds screen_lock."""
    global _rendered_cursor_row
    cols = _get_terminal_cols()
    full_text = _prompt_text + "".join(_input_buffer)
    total_len = len(full_text)
    sys.stdout.write(full_text)
    end_row = (total_len - 1) // cols if total_len > 0 else 0

    if _cursor_pos < len(_input_buffer):
        cursor_offset = len(_prompt_text) + _cursor_pos
        target_row = cursor_offset // cols
        target_col = cursor_offset % cols
        if end_row > target_row:
            sys.stdout.write(f"\x1b[{end_row - target_row}A")
        sys.stdout.write("\r")
        if target_col > 0:
            sys.stdout.write(f"\x1b[{target_col}C")
        _rendered_cursor_row = target_row
    else:
        _rendered_cursor_row = end_row


def _redraw_input_line_locked() -> None:
    """Clears and redraws the active input line. Caller holds screen_lock."""
    _clear_input_line_locked()
    _render_input_line_locked()
    sys.stdout.flush()


def safe_print(text: str = "") -> None:
    """Prints text safely without overwriting an active user input line."""
    with state.screen_lock:
        if _input_active:
            _clear_input_line_locked()
            sys.stdout.write(f"{text}\n")
            _render_input_line_locked()
            sys.stdout.flush()
        else:
            sys.stdout.write(f"{text}\n")
            sys.stdout.flush()


def print_system_notice(message: str, level: str = "INFO") -> None:
    """Prints standardized system notifications ([*] for info, [!] for warnings/errors)."""
    prefix = "[!]" if level.upper() in ("WARN", "ERROR") else "[*]"
    safe_print(f"{prefix} {message}")


def print_chat_message(sender: str, message: str) -> None:
    """Prints a formatted chat message safely."""
    safe_print(f"[{sender}] {message}")


def print_peer_table() -> None:
    """Displays a formatted table of online peers (/list), including unread counts."""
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
            ip = str(info.get("ip", "0.0.0.0"))
            port = str(info.get("port", "-"))
            status = str(info.get("status", "online"))
            unread = unread_snapshot.get(name, 0)
            unread_str = str(unread) if unread > 0 else "-"
            lines.append(
                f"{idx:<4} | {name:<14} | {ip:<16} | {port:<6} | {status:<8} | {unread_str:<6}"
            )

    lines.append("=" * 68)
    lines.append("")
    safe_print("\n".join(lines))


# ==========================================
# 2. CHAT HISTORY & UNREAD COUNTER
# ==========================================
def handle_incoming_message(sender: str, message: str) -> None:
    """
    Called by TCP Receiver Thread when a MSG frame arrives.
    Saves message to chat_history, displays immediately if chatting with `sender`,
    or increments unread_counts and displays a notice otherwise.
    """
    formatted_line = f"[{sender}] {message}"
    is_active_chat = False
    unread_total = 0

    with state.state_lock:
        state.chat_history.setdefault(sender, []).append(formatted_line)
        if state.current_partner == sender:
            is_active_chat = True
        else:
            unread_total = state.unread_counts.get(sender, 0) + 1
            state.unread_counts[sender] = unread_total

    if is_active_chat:
        print_chat_message(sender, message)
    else:
        print_system_notice(f"New message from {sender} ({unread_total} unread)")


def log_outgoing_message(recipient: str, message: str) -> None:
    """Saves an outgoing chat message to history and displays it on screen."""
    sender_name = state.my_name or "Me"
    formatted_line = f"[{sender_name}] {message}"

    with state.state_lock:
        state.chat_history.setdefault(recipient, []).append(formatted_line)

    print_chat_message(sender_name, message)


def open_chat_view(partner: str) -> None:
    """Switches active chat partner, resets unread counter, and replays chat history."""
    with state.state_lock:
        prev_unread = state.unread_counts.get(partner, 0)
        peer_info = state.online_peers.get(partner)
        state.current_partner = partner
        state.unread_counts[partner] = 0
        history_snapshot = list(state.chat_history.get(partner, []))

    endpoint_str = ""
    if peer_info is not None:
        endpoint_str = f" ({peer_info['ip']}:{peer_info['port']})"
    unread_str = f" — {prev_unread} unread" if prev_unread > 0 else ""

    lines = [
        "",
        "-" * 54,
        f"[*] Chatting with {partner}{endpoint_str}{unread_str} (type /leave to return to lobby)",
        "-" * 54,
    ]
    if not history_snapshot:
        lines.append("  (No messages yet. Say hi!)")
    else:
        lines.extend(history_snapshot)
    lines.append("-" * 54)
    lines.append("")
    safe_print("\n".join(lines))


# ==========================================
# 3. TCP FILE TRANSFER (SEND & RECEIVE)
# ==========================================
def validate_send_filepath(filepath: str) -> Optional[str]:
    """Validates and normalizes a local file path before launching a send thread."""
    expanded = os.path.expanduser(filepath)
    if not os.path.exists(expanded):
        print_system_notice(f"File not found: '{filepath}'", "ERROR")
        return None
    if os.path.isdir(expanded):
        print_system_notice(f"'{filepath}' is a directory, not a file.", "ERROR")
        return None
    if not os.path.isfile(expanded) or not os.access(expanded, os.R_OK):
        print_system_notice(f"Cannot read file: '{filepath}'", "ERROR")
        return None
    try:
        os.path.getsize(expanded)
    except OSError as exc:
        print_system_notice(f"Cannot access file '{filepath}': {exc}", "ERROR")
        return None
    return expanded


def _stream_file_over_socket(sock: socket.socket, filepath: str, partner_name: str) -> None:
    """Streams FILE|<safe_name>|<size>|<raw_bytes> over `sock` and logs completion."""
    safe_name = _sanitize_filename(os.path.basename(filepath))
    file_size = os.path.getsize(filepath)
    size_label = _format_size(file_size)
    header = f"FILE|{safe_name}|{file_size}|".encode("utf-8")
    send_lock = _get_socket_lock(sock)

    print_system_notice(f"Sending '{safe_name}' ({size_label}) to {partner_name}...")

    with send_lock:
        sock.sendall(header)
        sent_bytes = 0
        last_milestone = 0

        with open(filepath, "rb") as f:
            while True:
                if not state.running:
                    raise ConnectionError("Application shutting down")
                chunk = f.read(CHUNK_SIZE)
                if not chunk:
                    break
                sock.sendall(chunk)
                sent_bytes += len(chunk)

                if file_size > 0:
                    percent = int((sent_bytes / file_size) * 100)
                    if percent >= last_milestone + 20 and percent < 100:
                        last_milestone = (percent // 20) * 20
                        print_system_notice(f"Sending '{safe_name}': {last_milestone}%")

    if sent_bytes != file_size:
        raise OSError("Local file size changed during transfer")

    with state.state_lock:
        state.chat_history.setdefault(partner_name, []).append(
            f"[*] Sent file '{safe_name}' ({size_label})"
        )
    print_system_notice(f"Sending '{safe_name}': 100% Done!")


def _file_transfer_worker(
    filepath: str,
    partner_name: str,
    open_conn_fn: Callable[[], socket.socket],
    close_conn_fn: Optional[Callable[[socket.socket], None]],
) -> None:
    """Opens a dedicated TCP file connection, streams the file, and closes cleanly."""
    safe_name = _sanitize_filename(os.path.basename(filepath))
    sock: Optional[socket.socket] = None
    try:
        sock = open_conn_fn()
        _stream_file_over_socket(sock, filepath, partner_name)
        try:
            sock.shutdown(socket.SHUT_WR)
            sock.settimeout(2.0)
            sock.recv(1)
        except OSError:
            pass
    except (BrokenPipeError, ConnectionResetError, OSError) as exc:
        print_system_notice(
            f"File transfer failed for '{safe_name}' ({exc})", "ERROR"
        )
    finally:
        if sock is not None:
            if close_conn_fn is not None:
                close_conn_fn(sock)
            else:
                try:
                    sock.close()
                except OSError:
                    pass


def start_file_transfer(
    filepath: str,
    partner_name: str,
    open_conn_fn: Callable[[], socket.socket],
    close_conn_fn: Optional[Callable[[socket.socket], None]] = None,
) -> bool:
    """
    Validates `filepath` and spawns a dedicated File Sender Thread with its own TCP
    connection so bidirectional chat stays completely unblocked during transfer.
    """
    valid_path = validate_send_filepath(filepath)
    if valid_path is None:
        return False

    safe_name = _sanitize_filename(os.path.basename(valid_path))
    t = threading.Thread(
        target=_file_transfer_worker,
        args=(valid_path, partner_name, open_conn_fn, close_conn_fn),
        name=f"FileSender-{safe_name}",
        daemon=True,
    )
    t.start()
    return True


def _file_sender_worker(sock: socket.socket, filepath: str, partner_name: str) -> None:
    """Background thread worker that streams FILE|<filename>|<size>|<raw_bytes> on a provided socket."""
    safe_name = _sanitize_filename(os.path.basename(filepath))
    try:
        _stream_file_over_socket(sock, filepath, partner_name)
    except (BrokenPipeError, ConnectionResetError, OSError) as e:
        print_system_notice(
            f"File transfer failed for '{safe_name}' (connection lost: {e})", "ERROR"
        )


def start_file_send_thread(
    sock: socket.socket, filepath: str, partner_name: str = "Peer"
) -> bool:
    """
    Validates file existence and spawns a background File Sender Thread
    using an existing socket (kept for compatibility; prefer `start_file_transfer`).
    """
    if sock is None:
        print_system_notice("No active TCP connection to send file.", "WARN")
        return False

    valid_path = validate_send_filepath(filepath)
    if valid_path is None:
        return False

    t = threading.Thread(
        target=_file_sender_worker,
        args=(sock, valid_path, partner_name),
        daemon=True,
    )
    t.start()
    return True


def _resolve_unique_dest_path(base_dir: str, safe_name: str) -> str:
    """Finds a non-conflicting `<stem>_<k><ext>` path when the target path cannot be replaced."""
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
    Called by TCP Receiver Thread right after reading the 'FILE|<filename>|<size>|' header.
    Streams exact `file_size` bytes into a temporary `.part` file, then atomically moves it
    to `downloads/<safe_name>`. Deletes `.part` if the sender disconnects mid-transfer.
    """
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    safe_name = _sanitize_filename(filename)
    dest_path = os.path.join(DOWNLOAD_DIR, safe_name)
    temp_path = os.path.join(
        DOWNLOAD_DIR, f".{safe_name}.{threading.get_ident()}_{time.time_ns()}.part"
    )
    size_label = _format_size(file_size)

    print_system_notice(
        f"Receiving file '{safe_name}' ({size_label}) from {sender_name}..."
    )

    received_bytes = 0
    last_milestone = 0
    transfer_ok = False

    try:
        with open(temp_path, "wb") as f:
            while received_bytes < file_size:
                if not state.running:
                    raise ConnectionError("Transfer interrupted by shutdown")
                to_read = min(CHUNK_SIZE, file_size - received_bytes)
                chunk = sock.recv(to_read)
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
            final_path = _resolve_unique_dest_path(DOWNLOAD_DIR, safe_name)
            os.replace(temp_path, final_path)

        transfer_ok = True
        with state.state_lock:
            state.chat_history.setdefault(sender_name, []).append(
                f"[*] Received file '{safe_name}' ({size_label}) -> {final_path}"
            )
        print_system_notice(
            f"Received '{safe_name}' (100%) -> saved to {final_path}"
        )
        return True

    except Exception as e:
        print_system_notice(
            f"File receive aborted for '{safe_name}' ({e}). Cleaning up incomplete file.",
            "ERROR",
        )
        return False

    finally:
        # Must run AFTER `with open(...)` closes the handle (required on Windows)
        if not transfer_ok and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


# ==========================================
# 4. ANTI-GARBLE INPUT SESSION & LOOP
# ==========================================
def _begin_input_line_locked(prompt_text: str) -> None:
    """Initializes and renders a fresh active input prompt. Caller holds screen_lock."""
    global _input_active, _prompt_text, _cursor_pos, _rendered_cursor_row
    global _history_index, _history_draft
    _prompt_text = prompt_text
    _input_buffer.clear()
    _cursor_pos = 0
    _rendered_cursor_row = 0
    _history_index = len(_command_history)
    _history_draft = ""
    _input_active = True
    _render_input_line_locked()
    sys.stdout.flush()


def _abort_input_line_locked() -> None:
    """Resets active input state cleanly when interrupted or stopped. Caller holds screen_lock."""
    global _input_active, _cursor_pos, _rendered_cursor_row
    if _input_active:
        _input_active = False
        _input_buffer.clear()
        _cursor_pos = 0
        _rendered_cursor_row = 0
        sys.stdout.write("\n")
        sys.stdout.flush()


def _apply_edit_action_locked(action: str, char: str = "") -> Optional[str]:
    """Applies a single editing/navigation action to the input buffer. Caller holds screen_lock."""
    global _input_active, _cursor_pos, _rendered_cursor_row
    global _history_index, _history_draft

    if action == "enter":
        line = "".join(_input_buffer)
        _clear_input_line_locked()
        sys.stdout.write(f"{_prompt_text}{line}\n")
        sys.stdout.flush()
        _input_buffer.clear()
        _cursor_pos = 0
        _rendered_cursor_row = 0
        _input_active = False
        if line and (not _command_history or _command_history[-1] != line):
            _command_history.append(line)
        _history_index = len(_command_history)
        _history_draft = ""
        return line

    if action == "backspace":
        if _cursor_pos > 0:
            del _input_buffer[_cursor_pos - 1]
            _cursor_pos -= 1
            _redraw_input_line_locked()
    elif action == "delete":
        if _cursor_pos < len(_input_buffer):
            del _input_buffer[_cursor_pos]
            _redraw_input_line_locked()
    elif action == "left":
        if _cursor_pos > 0:
            _cursor_pos -= 1
            _redraw_input_line_locked()
    elif action == "right":
        if _cursor_pos < len(_input_buffer):
            _cursor_pos += 1
            _redraw_input_line_locked()
    elif action == "home":
        if _cursor_pos != 0:
            _cursor_pos = 0
            _redraw_input_line_locked()
    elif action == "end":
        if _cursor_pos != len(_input_buffer):
            _cursor_pos = len(_input_buffer)
            _redraw_input_line_locked()
    elif action == "up":
        if _command_history and _history_index > 0:
            if _history_index == len(_command_history):
                _history_draft = "".join(_input_buffer)
            _history_index -= 1
            _input_buffer[:] = list(_command_history[_history_index])
            _cursor_pos = len(_input_buffer)
            _redraw_input_line_locked()
    elif action == "down":
        if _history_index < len(_command_history):
            _history_index += 1
            if _history_index == len(_command_history):
                _input_buffer[:] = list(_history_draft)
            else:
                _input_buffer[:] = list(_command_history[_history_index])
            _cursor_pos = len(_input_buffer)
            _redraw_input_line_locked()
    elif action == "char":
        if char and char.isprintable():
            _input_buffer.insert(_cursor_pos, char)
            _cursor_pos += 1
            _redraw_input_line_locked()

    return None


def _read_line_windows(prompt_text: str) -> str:
    """Reads a line on Windows using msvcrt.getwch() and ANSI cursor control."""
    ext_map = {
        "K": "left",
        "M": "right",
        "G": "home",
        "O": "end",
        "S": "delete",
        "H": "up",
        "P": "down",
    }

    with state.screen_lock:
        _begin_input_line_locked(prompt_text)

    try:
        while state.running:
            if not msvcrt.kbhit():
                time.sleep(0.01)
                continue

            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):
                ext = msvcrt.getwch()
                action = ext_map.get(ext)
                if action:
                    with state.screen_lock:
                        _apply_edit_action_locked(action)
                continue

            if ch in ("\r", "\n"):
                with state.screen_lock:
                    return _apply_edit_action_locked("enter") or ""

            if ch in ("\x08", "\x7f"):
                with state.screen_lock:
                    _apply_edit_action_locked("backspace")
                continue

            if ch == "\x03":
                raise KeyboardInterrupt

            if ch in ("\x04", "\x1a"):
                raise EOFError

            with state.screen_lock:
                _apply_edit_action_locked("char", ch)

        raise EOFError
    except BaseException:
        with state.screen_lock:
            _abort_input_line_locked()
        raise


def _read_line_posix(prompt_text: str) -> str:
    """Reads a line on POSIX terminals using cbreak mode and ANSI cursor control."""
    csi_map = {
        "A": "up",
        "B": "down",
        "C": "right",
        "D": "left",
        "H": "home",
        "F": "end",
    }
    tilde_map = {
        "1": "home",
        "3": "delete",
        "4": "end",
        "7": "home",
        "8": "end",
    }

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)

    with state.screen_lock:
        _begin_input_line_locked(prompt_text)

    try:
        tty.setcbreak(fd)
        while state.running:
            ready, _, _ = select.select([sys.stdin], [], [], 0.05)
            if not ready:
                continue

            ch = sys.stdin.read(1)
            if not ch:
                raise EOFError
            if ch == "\x03":
                raise KeyboardInterrupt
            if ch == "\x04":
                raise EOFError

            if ch in ("\r", "\n"):
                with state.screen_lock:
                    return _apply_edit_action_locked("enter") or ""

            if ch in ("\x7f", "\x08"):
                with state.screen_lock:
                    _apply_edit_action_locked("backspace")
                continue

            if ch == "\x1b":
                ready2, _, _ = select.select([sys.stdin], [], [], 0.05)
                if not ready2:
                    continue
                seq1 = sys.stdin.read(1)
                if seq1 == "[":
                    ready3, _, _ = select.select([sys.stdin], [], [], 0.05)
                    if not ready3:
                        continue
                    code = sys.stdin.read(1)
                    if code in csi_map:
                        with state.screen_lock:
                            _apply_edit_action_locked(csi_map[code])
                    elif code in tilde_map:
                        ready4, _, _ = select.select([sys.stdin], [], [], 0.05)
                        if ready4 and sys.stdin.read(1) == "~":
                            with state.screen_lock:
                                _apply_edit_action_locked(tilde_map[code])
                elif seq1 == "O":
                    ready3, _, _ = select.select([sys.stdin], [], [], 0.05)
                    if ready3:
                        code = sys.stdin.read(1)
                        if code in ("H", "F"):
                            with state.screen_lock:
                                _apply_edit_action_locked(csi_map[code])
                continue

            with state.screen_lock:
                _apply_edit_action_locked("char", ch)

        raise EOFError
    except BaseException:
        with state.screen_lock:
            _abort_input_line_locked()
        raise
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def create_prompt_session():
    """Kept for compatibility; cursor-controlled input uses stdlib directly."""
    return None


def read_user_input(session=None, prompt_text: str = "> ") -> str:
    """Reads a line of input without letting background prints break the typed line."""
    if sys.stdin.isatty() and sys.stdout.isatty():
        _enable_windows_ansi()
        if os.name == "nt":
            return _read_line_windows(prompt_text)
        return _read_line_posix(prompt_text)
    return input(prompt_text)


def run_console_loop(command_handler) -> None:
    """
    Main anti-garble input loop that lanchat.py can delegate to.
    `command_handler(user_input: str)` handles parsed commands and chat messages.
    """
    _enable_windows_ansi()
    try:
        while state.running:
            try:
                user_input = read_user_input(prompt_text="> ").strip()
            except (KeyboardInterrupt, EOFError):
                state.running = False
                break
            if user_input:
                command_handler(user_input)
    finally:
        with state.screen_lock:
            _abort_input_line_locked()


# ==========================================
# 5. STANDALONE END-TO-END TEST FOR MEMBER B
# ==========================================
if __name__ == "__main__":
    state.my_name = "Khoa"
    state.update_peer("Minh", "127.0.0.1", 5002, "online")
    state.update_peer("Huy", "127.0.0.1", 5003, "online")

    # Create a temporary ~150 KB sample file to test chunking and % progress
    sample_file = "sample_test_report.txt"
    with open(sample_file, "wb") as f:
        f.write(b"LAN Chat & File Sharing Test Data Line\n" * 4000)

    # Set up a real local TCP socket pair to simulate Minh receiving our file
    server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_sock.bind(("127.0.0.1", 0))
    server_sock.listen(1)
    test_port = server_sock.getsockname()[1]

    def mock_minh_receiver():
        while state.running:
            try:
                conn, _ = server_sock.accept()
            except OSError:
                break

            def _handle_conn(c: socket.socket) -> None:
                with c:
                    header_bytes = bytearray()
                    pipes = 0
                    while pipes < 3:
                        ch = c.recv(1)
                        if not ch:
                            return
                        header_bytes.extend(ch)
                        if ch == b"|":
                            pipes += 1
                    parts = header_bytes.decode("utf-8").split("|")
                    receive_file_payload(c, parts[1], int(parts[2]), sender_name="Khoa")

            threading.Thread(target=_handle_conn, args=(conn,), daemon=True).start()

    threading.Thread(target=mock_minh_receiver, daemon=True).start()
    open_chat_view("Minh")

    # Trigger file send on a dedicated connection while Huy sends unread messages
    start_file_transfer(
        sample_file,
        partner_name="Minh",
        open_conn_fn=lambda: socket.create_connection(("127.0.0.1", test_port)),
    )
    time.sleep(0.1)
    handle_incoming_message("Huy", "Alo tui gui tin nhan luc dang truyen file ne!")

    print_system_notice(
        "Test commands: /list | /chat Huy | /chat Minh | /send sample_test_report.txt | /quit"
    )

    def demo_handler(cmd_text: str):
        if cmd_text == "/quit":
            state.running = False
        elif cmd_text == "/list":
            print_peer_table()
        elif cmd_text.startswith("/chat "):
            open_chat_view(cmd_text.split(maxsplit=1)[1])
        elif cmd_text.startswith("/send "):
            path = cmd_text.split(maxsplit=1)[1]
            start_file_transfer(
                path,
                partner_name="Minh",
                open_conn_fn=lambda: socket.create_connection(("127.0.0.1", test_port)),
            )
        elif cmd_text == "/leave":
            with state.state_lock:
                state.current_partner = None
            print_system_notice("Returned to lobby.")
        else:
            if state.current_partner:
                log_outgoing_message(state.current_partner, cmd_text)
            else:
                print_system_notice("Use /chat <name> first.", "WARN")

    run_console_loop(demo_handler)

    # Clean up temporary test resources
    server_sock.close()
    if os.path.exists(sample_file):
        os.remove(sample_file)
    print_system_notice("All Member B module tests finished.")