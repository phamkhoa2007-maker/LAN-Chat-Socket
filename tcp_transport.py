import os
import socket
import threading
from typing import Optional

import state
import ui_and_file

MAX_HEADER_BYTES = 4096
MAX_MSG_BYTES = 10 * 1024 * 1024
CONNECT_TIMEOUT = 5.0
FILE_TIMEOUT = 30.0

_server_sock: Optional[socket.socket] = None
_acceptor_thread: Optional[threading.Thread] = None
_open_sockets: set[socket.socket] = set()
_send_locks: dict[socket.socket, threading.Lock] = {}
_sock_guard = threading.Lock()


# ==========================================
# 1. SOCKET TRACKING & STREAM FRAMING
# ==========================================
def _register_socket(sock: socket.socket) -> None:
    with _sock_guard:
        _open_sockets.add(sock)
        _send_locks.setdefault(sock, threading.Lock())


def close_socket(sock: Optional[socket.socket]) -> None:
    if sock is None:
        return
    with _sock_guard:
        _open_sockets.discard(sock)
        _send_locks.pop(sock, None)
    try:
        sock.close()
    except OSError:
        pass


def _send_frame(sock: socket.socket, data: bytes) -> None:
    with _sock_guard:
        lock = _send_locks.setdefault(sock, threading.Lock())
    with lock:
        sock.sendall(data)


def recv_exact(sock: socket.socket, num_bytes: int) -> bytes:
    """Loops on recv() until all `num_bytes` arrive (TCP is a byte stream)."""
    if num_bytes < 0:
        raise ValueError(f"Invalid byte length: {num_bytes}")
    buf = bytearray()
    while len(buf) < num_bytes:
        chunk = sock.recv(num_bytes - len(buf))
        if not chunk:
            raise ConnectionError("Peer disconnected before full payload arrived.")
        buf.extend(chunk)
    return bytes(buf)


def recv_field(sock: socket.socket, skip_newlines: bool = False) -> Optional[str]:
    """Reads 1 byte at a time until '|' so binary FILE bytes are never over-read."""
    buf = bytearray()
    while len(buf) < MAX_HEADER_BYTES:
        byte = sock.recv(1)
        if not byte:
            if not buf:
                return None
            raise ConnectionError("Connection closed mid-header.")
        if skip_newlines and not buf and byte in (b"\r", b"\n"):
            continue
        if byte == b"|":
            return buf.decode("utf-8", errors="replace")
        buf.extend(byte)
    raise ValueError("Protocol header exceeded maximum length.")


def _guess_peer_by_ip(ip: str) -> Optional[str]:
    peers = state.get_peers_snapshot()
    matches = [name for name, info in peers.items() if info.get("ip") == ip]
    return matches[0] if len(matches) == 1 else None


# ==========================================
# 2. TCP ACCEPTOR & PER-CONNECTION RECEIVER
# ==========================================
def start_tcp_server(port: int) -> threading.Thread:
    """Starts the TCP listening socket and Acceptor thread."""
    global _server_sock, _acceptor_thread
    if _acceptor_thread is not None and _acceptor_thread.is_alive():
        return _acceptor_thread

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", port))
        sock.listen(16)
        sock.settimeout(1.0)
    except OSError as exc:
        sock.close()
        raise RuntimeError(f"Failed to bind TCP port {port}: {exc}") from exc

    _server_sock = sock
    _acceptor_thread = threading.Thread(target=_accept_loop, name="TCPAcceptor", daemon=True)
    _acceptor_thread.start()
    return _acceptor_thread


def _accept_loop() -> None:
    while state.running and _server_sock is not None:
        try:
            conn, addr = _server_sock.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        conn.settimeout(None)
        _register_socket(conn)
        threading.Thread(
            target=_receiver_loop,
            args=(conn, addr, None),
            name=f"TCPReceiver-{addr[0]}:{addr[1]}",
            daemon=True,
        ).start()


def _receiver_loop(
    sock: socket.socket,
    addr: tuple[str, int],
    initial_peer_name: Optional[str] = None,
) -> None:
    """Reads IDENT, FILE_IDENT, MSG, FILE, and BYE frames on one TCP connection."""
    peer_name = initial_peer_name or _guess_peer_by_ip(addr[0])
    received_bye = False

    try:
        while state.running:
            frame_type = recv_field(sock, skip_newlines=True)
            if frame_type is None:
                break

            if frame_type in ("IDENT", "FILE_IDENT"):
                raw_name = recv_field(sock)
                if raw_name is None or not raw_name.strip():
                    break
                peer_name = raw_name.strip().lower()
                if frame_type == "IDENT":
                    with state.state_lock:
                        state.active_connections[peer_name] = sock

            elif frame_type == "MSG":
                len_str = recv_field(sock)
                if len_str is None:
                    break
                try:
                    byte_len = int(len_str)
                    if byte_len < 0 or byte_len > MAX_MSG_BYTES:
                        raise ValueError
                except ValueError:
                    ui_and_file.print_system_notice(
                        f"Malformed MSG frame length from {peer_name or addr[0]}.", "WARN"
                    )
                    break
                text = recv_exact(sock, byte_len).decode("utf-8", errors="replace")
                ui_and_file.handle_incoming_message(peer_name or f"{addr[0]}:{addr[1]}", text)

            elif frame_type == "FILE":
                filename = recv_field(sock)
                size_str = recv_field(sock)
                if filename is None or size_str is None:
                    break
                try:
                    file_size = int(size_str)
                    if file_size < 0:
                        raise ValueError
                except ValueError:
                    ui_and_file.print_system_notice(
                        f"Malformed FILE header from {peer_name or addr[0]}.", "WARN"
                    )
                    break
                if not ui_and_file.receive_file_payload(
                    sock, filename, file_size, sender_name=peer_name or f"{addr[0]}:{addr[1]}"
                ):
                    break

            elif frame_type == "BYE":
                received_bye = True
                break

            else:
                ui_and_file.print_system_notice(
                    f"Unknown TCP frame '{frame_type}' from {peer_name or addr[0]}. Closing.",
                    "WARN",
                )
                break
    except (ConnectionError, OSError, ValueError):
        pass
    finally:
        was_partner = False
        removed = False
        with state.state_lock:
            if peer_name and state.active_connections.get(peer_name) is sock:
                del state.active_connections[peer_name]
                removed = True
                if state.current_partner == peer_name:
                    state.current_partner = None
                    was_partner = True
        close_socket(sock)

        if state.running and peer_name and removed:
            if was_partner:
                ui_and_file.print_system_notice(
                    f"{peer_name} disconnected. Returned to lobby.", "WARN"
                )
            elif received_bye:
                ui_and_file.print_system_notice(f"{peer_name} disconnected.")


# ==========================================
# 3. OUTGOING CHAT & DEDICATED FILE SENDER
# ==========================================
def connect_to_peer(peer_name: str) -> Optional[socket.socket]:
    """Reuses an active chat socket for `peer_name` or opens a new TCP connection."""
    with state.state_lock:
        existing = state.active_connections.get(peer_name)
    if existing is not None:
        return existing

    peer_info = state.get_peers_snapshot().get(peer_name)
    if peer_info is None:
        ui_and_file.print_system_notice(
            f"User '{peer_name}' is offline or not found. Run /list to see online peers.",
            "WARN",
        )
        return None

    peer_ip, peer_port = peer_info["ip"], int(peer_info["port"])
    try:
        sock = socket.create_connection((peer_ip, peer_port), timeout=CONNECT_TIMEOUT)
        sock.settimeout(None)
        _register_socket(sock)
        _send_frame(sock, f"IDENT|{state.my_name}|".encode("utf-8"))
    except OSError as exc:
        ui_and_file.print_system_notice(
            f"Could not connect to {peer_name} ({peer_ip}:{peer_port}): {exc}", "ERROR"
        )
        return None

    with state.state_lock:
        state.active_connections[peer_name] = sock

    threading.Thread(
        target=_receiver_loop,
        args=(sock, (peer_ip, peer_port), peer_name),
        name=f"TCPReceiver-{peer_name}",
        daemon=True,
    ).start()
    return sock


def _drop_chat_socket(peer_name: str, sock: socket.socket, reset_partner: bool) -> None:
    with state.state_lock:
        if state.active_connections.get(peer_name) is sock:
            del state.active_connections[peer_name]
        if reset_partner and state.current_partner == peer_name:
            state.current_partner = None
    close_socket(sock)


def send_chat_message(peer_name: str, text: str) -> bool:
    """Sends MSG|<len>|<utf8_text> to `peer_name`, reconnecting once if stale."""
    with state.state_lock:
        was_cached = peer_name in state.active_connections

    sock = connect_to_peer(peer_name)
    if sock is None:
        return False

    payload = text.encode("utf-8")
    frame = f"MSG|{len(payload)}|".encode("utf-8") + payload
    try:
        _send_frame(sock, frame)
        return True
    except OSError as exc:
        if was_cached and peer_name in state.get_peers_snapshot():
            _drop_chat_socket(peer_name, sock, reset_partner=False)
            retry_sock = connect_to_peer(peer_name)
            if retry_sock is not None:
                try:
                    _send_frame(retry_sock, frame)
                    return True
                except OSError as retry_exc:
                    exc = retry_exc
                    sock = retry_sock

        ui_and_file.print_system_notice(f"Failed to send message to {peer_name} ({exc}).", "ERROR")
        _drop_chat_socket(peer_name, sock, reset_partner=True)
        return False


def open_file_connection(peer_ip: str, peer_port: int) -> socket.socket:
    """Opens a dedicated TCP socket for one file transfer (does not touch chat socket)."""
    sock = socket.create_connection((peer_ip, peer_port), timeout=CONNECT_TIMEOUT)
    sock.settimeout(FILE_TIMEOUT)
    _register_socket(sock)
    try:
        if state.my_name:
            _send_frame(sock, f"FILE_IDENT|{state.my_name}|".encode("utf-8"))
    except OSError:
        close_socket(sock)
        raise
    return sock


def _file_sender_worker(peer_ip: str, peer_port: int, filepath: str, partner_name: str) -> None:
    """Streams FILE|<name>|<size>|<raw_bytes> on its own TCP connection so chat stays unblocked."""
    safe_name = ui_and_file.sanitize_filename(os.path.basename(filepath))
    sock: Optional[socket.socket] = None
    try:
        file_size = os.path.getsize(filepath)
        size_label = ui_and_file.format_size(file_size)
        sock = open_file_connection(peer_ip, peer_port)

        ui_and_file.print_system_notice(f"Sending '{safe_name}' ({size_label}) to {partner_name}...")
        _send_frame(sock, f"FILE|{safe_name}|{file_size}|".encode("utf-8"))

        sent_bytes = 0
        last_milestone = 0
        with open(filepath, "rb") as f:
            while True:
                if not state.running:
                    raise ConnectionError("Shutting down")
                chunk = f.read(ui_and_file.CHUNK_SIZE)
                if not chunk:
                    break
                sock.sendall(chunk)
                sent_bytes += len(chunk)
                if file_size > 0:
                    percent = int((sent_bytes / file_size) * 100)
                    if percent >= last_milestone + 20 and percent < 100:
                        last_milestone = (percent // 20) * 20
                        ui_and_file.print_system_notice(f"Sending '{safe_name}': {last_milestone}%")

        if sent_bytes != file_size:
            raise OSError("Local file size changed during transfer")

        try:
            sock.shutdown(socket.SHUT_WR)
            sock.settimeout(2.0)
            sock.recv(1)
        except OSError:
            pass

        with state.state_lock:
            state.chat_history.setdefault(partner_name, []).append(
                f"[*] Sent file '{safe_name}' ({size_label})"
            )
        ui_and_file.print_system_notice(f"Sending '{safe_name}': 100% Done!")

    except (BrokenPipeError, ConnectionResetError, OSError) as exc:
        if state.running:
            ui_and_file.print_system_notice(
                f"File transfer failed for '{safe_name}' ({exc})", "ERROR"
            )
    finally:
        close_socket(sock)


def start_file_transfer(partner_name: str, filepath: str) -> bool:
    """Validates `filepath` and `partner_name`, then launches a background FileSender thread."""
    expanded = os.path.expanduser(filepath)
    if not os.path.exists(expanded):
        ui_and_file.print_system_notice(f"File not found: '{filepath}'", "ERROR")
        return False
    if os.path.isdir(expanded):
        ui_and_file.print_system_notice(f"'{filepath}' is a directory, not a file.", "ERROR")
        return False
    if not os.path.isfile(expanded) or not os.access(expanded, os.R_OK):
        ui_and_file.print_system_notice(f"Cannot read file: '{filepath}'", "ERROR")
        return False

    peer_info = state.get_peers_snapshot().get(partner_name)
    if peer_info is not None:
        endpoint = (str(peer_info["ip"]), int(peer_info["port"]))
    else:
        with state.state_lock:
            endpoint = (
                state.known_peer_endpoints.get(partner_name)
                if partner_name in state.active_connections
                else None
            )

    if endpoint is None:
        ui_and_file.print_system_notice(
            f"User '{partner_name}' is offline or not found. Run /list to see online peers.",
            "WARN",
        )
        return False

    threading.Thread(
        target=_file_sender_worker,
        args=(endpoint[0], endpoint[1], expanded, partner_name),
        name=f"FileSender-{partner_name}",
        daemon=True,
    ).start()
    return True


def handle_peer_offline(peer_name: str) -> None:
    """Closes any stale chat socket when a peer times out via UDP."""
    with state.state_lock:
        old_sock = state.active_connections.pop(peer_name, None)
        was_partner = state.current_partner == peer_name
        if was_partner:
            state.current_partner = None

    if old_sock is not None:
        try:
            old_sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        close_socket(old_sock)

    if state.running and was_partner:
        ui_and_file.print_system_notice(f"{peer_name} went offline. Returned to lobby.", "WARN")


def stop_tcp() -> None:
    """Sends BYE| to active peers and closes all TCP server and client sockets."""
    global _server_sock, _acceptor_thread
    state.running = False

    if _server_sock is not None:
        try:
            _server_sock.close()
        except OSError:
            pass
        _server_sock = None

    with state.state_lock:
        conns = list(state.active_connections.values())
        state.active_connections.clear()
        state.current_partner = None

    for sock in conns:
        try:
            _send_frame(sock, b"BYE|")
        except OSError:
            pass

    with _sock_guard:
        remaining = list(_open_sockets)
        _open_sockets.clear()
        _send_locks.clear()

    for sock in remaining:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    if _acceptor_thread is not None and _acceptor_thread.is_alive():
        _acceptor_thread.join(timeout=2.0)
        _acceptor_thread = None
