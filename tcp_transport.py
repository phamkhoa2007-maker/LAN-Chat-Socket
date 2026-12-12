import os
import socket
import threading
from typing import Optional

import state
import ui_and_file

MAX_HEADER_FIELD_BYTES = 4096
MAX_MSG_BYTES = 10 * 1024 * 1024
CONNECT_TIMEOUT = 5.0
FILE_TRANSFER_TIMEOUT = 30.0

_server_sock: Optional[socket.socket] = None
_acceptor_thread: Optional[threading.Thread] = None
_server_guard = threading.Lock()
_open_sockets: set[socket.socket] = set()
_sockets_lock = threading.Lock()


def _register_socket(sock: socket.socket) -> None:
    """Tracks an active TCP socket so `/quit` can close all chat and file sockets cleanly."""
    with _sockets_lock:
        _open_sockets.add(sock)


def close_socket(sock: Optional[socket.socket]) -> None:
    """Unregisters and closes a TCP socket safely."""
    if sock is None:
        return
    with _sockets_lock:
        _open_sockets.discard(sock)
    try:
        sock.close()
    except OSError:
        pass


# ==========================================
# 1. LOW-LEVEL TCP STREAM FRAMING HELPERS
# ==========================================
def recv_exact(sock: socket.socket, num_bytes: int) -> bytes:
    """
    Reads exactly `num_bytes` from a TCP stream socket.
    Loops over recv() until all expected bytes arrive or the peer disconnects.
    """
    if num_bytes < 0:
        raise ValueError(f"Invalid byte length: {num_bytes}")

    buffer = bytearray()
    while len(buffer) < num_bytes:
        chunk = sock.recv(num_bytes - len(buffer))
        if not chunk:
            raise ConnectionError("Peer disconnected before full payload was received.")
        buffer.extend(chunk)
    return bytes(buffer)


def _recv_field(
    sock: socket.socket,
    max_bytes: int = MAX_HEADER_FIELD_BYTES,
    skip_leading_newlines: bool = False,
) -> Optional[str]:
    """
    Reads 1 byte at a time until a '|' delimiter is encountered.
    Reading byte-by-byte guarantees no over-reading into subsequent binary payloads (e.g., FILE bytes).
    Returns None if the peer closed the connection cleanly at a frame boundary.
    """
    buffer = bytearray()
    while len(buffer) < max_bytes:
        byte = sock.recv(1)
        if not byte:
            if not buffer:
                return None
            raise ConnectionError("Connection closed mid-header.")
        if skip_leading_newlines and not buffer and byte in (b"\r", b"\n"):
            continue
        if byte == b"|":
            return buffer.decode("utf-8", errors="replace")
        buffer.extend(byte)
    raise ValueError("Protocol frame header exceeded maximum allowed length.")


def _send_raw_frame(sock: socket.socket, frame_bytes: bytes) -> None:
    """Sends a complete TCP frame using the shared per-socket send lock."""
    send_lock = ui_and_file._get_socket_lock(sock)
    with send_lock:
        sock.sendall(frame_bytes)


def _build_msg_frame(text: str) -> bytes:
    """Builds a UTF-8 byte-length framed chat message: MSG|<byte_len>|<utf8_text>."""
    payload = text.encode("utf-8")
    header = f"MSG|{len(payload)}|".encode("utf-8")
    return header + payload


def _resolve_peer_name_by_ip(ip: str) -> Optional[str]:
    """Fallback lookup if a peer sends data without an initial IDENT frame."""
    peers = state.get_peers_snapshot()
    matches = [name for name, info in peers.items() if info.get("ip") == ip]
    if len(matches) == 1:
        return matches[0]
    return None


# ==========================================
# 2. TCP SERVER (ACCEPTOR) & RECEIVER THREADS
# ==========================================
def start_tcp_server(port: int) -> threading.Thread:
    """Starts the TCP Acceptor Thread listening for incoming peer connections."""
    global _server_sock, _acceptor_thread

    with _server_guard:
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
            raise RuntimeError(f"Failed to start TCP server on port {port}: {exc}") from exc

        _server_sock = sock
        _acceptor_thread = threading.Thread(
            target=_accept_loop,
            name="TCPAcceptor",
            daemon=True,
        )
        _acceptor_thread.start()
        return _acceptor_thread


def _accept_loop() -> None:
    """Continuously accepts incoming TCP connections and spawns a receiver thread per peer."""
    while state.running:
        sock = _server_sock
        if sock is None:
            break
        try:
            conn, addr = sock.accept()
        except socket.timeout:
            continue
        except OSError:
            break

        conn.settimeout(None)
        _register_socket(conn)
        worker = threading.Thread(
            target=_receiver_loop,
            args=(conn, addr, None),
            name=f"TCPReceiver-{addr[0]}:{addr[1]}",
            daemon=True,
        )
        worker.start()


def _receiver_loop(
    sock: socket.socket,
    addr: tuple[str, int],
    initial_peer_name: Optional[str] = None,
) -> None:
    """
    Dedicated TCP Receiver Thread for one peer connection.
    Parses IDENT|, MSG|, FILE|, and BYE| frames sequentially.
    """
    peer_name = initial_peer_name or _resolve_peer_name_by_ip(addr[0])
    received_bye = False

    try:
        while state.running:
            frame_type = _recv_field(sock, skip_leading_newlines=True)
            if frame_type is None:
                break

            if frame_type == "IDENT":
                claimed_name = _recv_field(sock)
                if claimed_name is None:
                    break
                cleaned_name = claimed_name.strip().lower()
                if not cleaned_name:
                    break
                peer_name = cleaned_name
                with state.state_lock:
                    state.active_connections[peer_name] = sock

            elif frame_type == "FILE_IDENT":
                claimed_name = _recv_field(sock)
                if claimed_name is None:
                    break
                cleaned_name = claimed_name.strip().lower()
                if not cleaned_name:
                    break
                peer_name = cleaned_name

            elif frame_type == "MSG":
                length_str = _recv_field(sock)
                if length_str is None:
                    break
                try:
                    byte_len = int(length_str)
                    if byte_len < 0 or byte_len > MAX_MSG_BYTES:
                        raise ValueError("Out of bounds MSG length")
                except ValueError:
                    ui_and_file.print_system_notice(
                        f"Malformed MSG frame length from {peer_name or addr[0]}.", "WARN"
                    )
                    break

                payload = recv_exact(sock, byte_len)
                text = payload.decode("utf-8", errors="replace")
                sender_label = peer_name or f"{addr[0]}:{addr[1]}"
                ui_and_file.handle_incoming_message(sender_label, text)

            elif frame_type == "FILE":
                filename = _recv_field(sock)
                size_str = _recv_field(sock)
                if filename is None or size_str is None:
                    break
                try:
                    file_size = int(size_str)
                    if file_size < 0:
                        raise ValueError("Negative file size")
                except ValueError:
                    ui_and_file.print_system_notice(
                        f"Malformed FILE header from {peer_name or addr[0]}.", "WARN"
                    )
                    break

                sender_label = peer_name or f"{addr[0]}:{addr[1]}"
                transfer_ok = ui_and_file.receive_file_payload(
                    sock, filename, file_size, sender_name=sender_label
                )
                if not transfer_ok:
                    break

            elif frame_type == "BYE":
                received_bye = True
                break

            else:
                ui_and_file.print_system_notice(
                    f"Unknown TCP frame '{frame_type}' from {peer_name or addr[0]}. Closing connection.",
                    "WARN",
                )
                break

    except (ConnectionError, OSError, ValueError):
        pass
    finally:
        was_active_partner = False
        removed_from_active = False

        with state.state_lock:
            if peer_name and state.active_connections.get(peer_name) is sock:
                del state.active_connections[peer_name]
                removed_from_active = True
                if state.current_partner == peer_name:
                    state.current_partner = None
                    was_active_partner = True

        close_socket(sock)

        if state.running and peer_name and removed_from_active:
            if was_active_partner:
                ui_and_file.print_system_notice(
                    f"{peer_name} disconnected. Returned to lobby.", "WARN"
                )
            elif received_bye:
                ui_and_file.print_system_notice(f"{peer_name} disconnected.")


# ==========================================
# 3. OUTGOING CONNECTIONS & MESSAGE SENDING
# ==========================================
def evict_peer_connection(peer_name: str) -> None:
    """Closes and removes a cached chat socket when a peer re-announces a new endpoint."""
    with state.state_lock:
        old_sock = state.active_connections.pop(peer_name, None)
    if old_sock is not None:
        close_socket(old_sock)


def handle_peer_offline(peer_name: str) -> None:
    """Closes any dead chat socket and exits active chat when a peer times out via UDP."""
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
        ui_and_file.print_system_notice(
            f"{peer_name} went offline. Returned to lobby.", "WARN"
        )


def get_peer_endpoint(peer_name: str) -> Optional[tuple[str, int]]:
    """Returns `(ip, port)` for an online peer, or a still-connected peer."""
    peer_info = state.get_peers_snapshot().get(peer_name)
    if peer_info is not None:
        return str(peer_info["ip"]), int(peer_info["port"])
    with state.state_lock:
        if peer_name in state.active_connections:
            return state.known_peer_endpoints.get(peer_name)
    return None


def open_file_connection(peer_ip: str, peer_port: int) -> socket.socket:
    """
    Opens a dedicated TCP socket for one file transfer and sends `FILE_IDENT|<name>|`
    so the receiver identifies the sender without overwriting the active chat socket.
    """
    sock = socket.create_connection((peer_ip, peer_port), timeout=CONNECT_TIMEOUT)
    sock.settimeout(FILE_TRANSFER_TIMEOUT)
    _register_socket(sock)
    try:
        if state.my_name:
            ident_frame = f"FILE_IDENT|{state.my_name}|".encode("utf-8")
            _send_raw_frame(sock, ident_frame)
    except OSError:
        close_socket(sock)
        raise
    return sock


def connect_to_peer(peer_name: str) -> Optional[socket.socket]:
    """
    Returns an existing active TCP socket for `peer_name`, or opens a new TCP
    connection using IP/port from `state.online_peers`.
    """
    with state.state_lock:
        existing_sock = state.active_connections.get(peer_name)
    if existing_sock is not None:
        return existing_sock

    peer_info = state.get_peers_snapshot().get(peer_name)
    if peer_info is None:
        ui_and_file.print_system_notice(
            f"User '{peer_name}' is offline or not found. Run /list to see online peers.",
            "WARN",
        )
        return None

    peer_ip = peer_info["ip"]
    peer_port = int(peer_info["port"])

    try:
        sock = socket.create_connection((peer_ip, peer_port), timeout=CONNECT_TIMEOUT)
        sock.settimeout(None)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError:
            pass
    except OSError as exc:
        ui_and_file.print_system_notice(
            f"Could not connect to {peer_name} ({peer_ip}:{peer_port}): {exc}", "ERROR"
        )
        return None

    _register_socket(sock)
    try:
        ident_frame = f"IDENT|{state.my_name}|".encode("utf-8")
        _send_raw_frame(sock, ident_frame)
    except OSError as exc:
        close_socket(sock)
        ui_and_file.print_system_notice(
            f"Handshake failed with {peer_name}: {exc}", "ERROR"
        )
        return None

    with state.state_lock:
        state.active_connections[peer_name] = sock

    receiver = threading.Thread(
        target=_receiver_loop,
        args=(sock, (peer_ip, peer_port), peer_name),
        name=f"TCPReceiver-{peer_name}",
        daemon=True,
    )
    receiver.start()
    return sock


def _drop_broken_chat_socket(peer_name: str, sock: socket.socket, reset_partner: bool) -> None:
    """Removes a failed chat socket and optionally resets `current_partner`."""
    with state.state_lock:
        if state.active_connections.get(peer_name) is sock:
            del state.active_connections[peer_name]
        if reset_partner and state.current_partner == peer_name:
            state.current_partner = None
    close_socket(sock)


def send_chat_message(peer_name: str, text: str) -> bool:
    """Sends a framed MSG| packet to `peer_name` over TCP, retrying once on stale socket."""
    with state.state_lock:
        was_cached = peer_name in state.active_connections

    sock = connect_to_peer(peer_name)
    if sock is None:
        return False

    frame = _build_msg_frame(text)
    try:
        _send_raw_frame(sock, frame)
        return True
    except OSError as exc:
        if was_cached and peer_name in state.get_peers_snapshot():
            _drop_broken_chat_socket(peer_name, sock, reset_partner=False)
            retry_sock = connect_to_peer(peer_name)
            if retry_sock is not None:
                try:
                    _send_raw_frame(retry_sock, frame)
                    return True
                except OSError as retry_exc:
                    exc = retry_exc
                    sock = retry_sock

        ui_and_file.print_system_notice(
            f"Failed to send message to {peer_name} ({exc}).", "ERROR"
        )
        _drop_broken_chat_socket(peer_name, sock, reset_partner=True)
        return False


def stop_tcp() -> None:
    """Sends BYE| to all connected peers and closes all TCP sockets cleanly."""
    global _server_sock, _acceptor_thread

    state.running = False

    with _server_guard:
        if _server_sock is not None:
            try:
                _server_sock.close()
            except OSError:
                pass
            _server_sock = None

    with state.state_lock:
        conns_snapshot = list(state.active_connections.items())
        state.active_connections.clear()
        state.current_partner = None

    for _, sock in conns_snapshot:
        try:
            _send_raw_frame(sock, b"BYE|")
        except OSError:
            pass
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        close_socket(sock)

    with _sockets_lock:
        remaining_sockets = list(_open_sockets)
        _open_sockets.clear()

    for sock in remaining_sockets:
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