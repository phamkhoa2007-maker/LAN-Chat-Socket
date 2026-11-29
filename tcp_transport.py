import socket
import threading
from typing import Optional

import network_errors
import state
import ui_and_file

MAX_HEADER_FIELD_BYTES = 4096
CONNECT_TIMEOUT = 5.0

_server_sock: Optional[socket.socket] = None
_acceptor_thread: Optional[threading.Thread] = None
_server_guard = threading.Lock()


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


def _recv_field(sock: socket.socket, max_bytes: int = MAX_HEADER_FIELD_BYTES) -> Optional[str]:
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


def _resolve_peer_username_by_ip(ip: str) -> Optional[str]:
    """Fallback lookup if a peer sends data without an initial IDENT frame."""
    peers = state.get_peers_snapshot()
    matches = [username for username, info in peers.items() if info.get("ip") == ip]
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
        network_errors.enable_tcp_keepalive(conn)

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
    initial_peer_username: Optional[str] = None,
) -> None:
    """
    Dedicated TCP Receiver Thread for one peer connection.
    Parses IDENT|, MSG|, FILE|, and BYE| frames sequentially.
    """
    peer_username = initial_peer_username or _resolve_peer_username_by_ip(addr[0])
    received_bye = False
    disconnect_error: Optional[BaseException] = None

    try:
        while state.running:
            frame_type = _recv_field(sock)
            if frame_type is None:
                break

            if frame_type == "IDENT":
                claimed_username = _recv_field(sock)
                if not claimed_username:
                    break
                peer_username = claimed_username.strip().lower()

                replaced_sock: Optional[socket.socket] = None
                with state.state_lock:
                    existing = state.active_connections.get(peer_username)
                    if existing is not None and existing is not sock:
                        replaced_sock = existing
                    state.active_connections[peer_username] = sock

                if replaced_sock is not None:
                    try:
                        replaced_sock.close()
                    except OSError:
                        pass

            elif frame_type == "MSG":
                length_str = _recv_field(sock)
                if length_str is None:
                    break
                try:
                    byte_len = int(length_str)
                except ValueError:
                    ui_and_file.print_system_notice(
                        f"Malformed MSG frame length from {peer_username or addr[0]}.", "WARN"
                    )
                    break

                payload = recv_exact(sock, byte_len)
                text = payload.decode("utf-8", errors="replace")
                sender_label = peer_username or f"{addr[0]}:{addr[1]}"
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
                        f"Malformed FILE header from {peer_username or addr[0]}.", "WARN"
                    )
                    break

                sender_label = peer_username or f"{addr[0]}:{addr[1]}"
                transfer_ok = ui_and_file.receive_file_payload(
                    sock, filename, file_size, sender_username=sender_label
                )
                if not transfer_ok:
                    break

            elif frame_type == "BYE":
                received_bye = True
                break

            else:
                ui_and_file.print_system_notice(
                    f"Unknown TCP frame '{frame_type}' from {peer_username or addr[0]}. Closing connection.",
                    "WARN",
                )
                break

    except (ConnectionError, OSError, ValueError) as exc:
        disconnect_error = exc
    finally:
        if peer_username:
            if received_bye:
                reason = "peer left"
            elif disconnect_error is not None:
                reason = network_errors.format_network_error(disconnect_error, peer_username)
            else:
                reason = "connection closed"

            network_errors.cleanup_dead_connection(
                peer_username,
                sock=sock,
                reason=reason,
            )
        else:
            try:
                sock.close()
            except OSError:
                pass


# ==========================================
# 3. OUTGOING CONNECTIONS & MESSAGE SENDING
# ==========================================
def connect_to_peer(peer_username: str) -> Optional[socket.socket]:
    """
    Returns an existing live TCP socket for `peer_username`, or opens a new TCP
    connection using IP/port from `state.online_peers`.
    """
    stale_sock: Optional[socket.socket] = None
    with state.state_lock:
        existing_sock = state.active_connections.get(peer_username)
        if existing_sock is not None:
            if existing_sock.fileno() != -1:
                return existing_sock
            stale_sock = state.active_connections.pop(peer_username, None)

    if stale_sock is not None:
        try:
            stale_sock.close()
        except OSError:
            pass

    peer_info = state.get_peers_snapshot().get(peer_username)
    if peer_info is None:
        ui_and_file.print_system_notice(
            f"User '{peer_username}' is offline or not found. Run /list to see online peers.",
            "WARN",
        )
        return None

    peer_ip = peer_info["ip"]
    peer_port = int(peer_info["port"])

    try:
        sock = socket.create_connection((peer_ip, peer_port), timeout=CONNECT_TIMEOUT)
        sock.settimeout(None)
        network_errors.enable_tcp_keepalive(sock)
    except OSError as exc:
        msg = network_errors.format_network_error(exc, peer_username, peer_ip, peer_port)
        ui_and_file.print_system_notice(msg, "ERROR")
        if isinstance(exc, ConnectionRefusedError):
            network_errors.cleanup_dead_connection(peer_username, evict_peer=True)
        return None

    try:
        ident_frame = f"IDENT|{state.my_username}|".encode("utf-8")
        _send_raw_frame(sock, ident_frame)
    except OSError as exc:
        try:
            sock.close()
        except OSError:
            pass
        msg = network_errors.format_network_error(exc, peer_username, peer_ip, peer_port)
        ui_and_file.print_system_notice(f"Handshake failed: {msg}", "ERROR")
        return None

    with state.state_lock:
        state.active_connections[peer_username] = sock

    receiver = threading.Thread(
        target=_receiver_loop,
        args=(sock, (peer_ip, peer_port), peer_username),
        name=f"TCPReceiver-{peer_username}",
        daemon=True,
    )
    receiver.start()
    return sock


def send_chat_message(peer_username: str, text: str) -> bool:
    """Sends a framed MSG| packet to `peer_username` over TCP."""
    sock = connect_to_peer(peer_username)
    if sock is None:
        return False

    frame = _build_msg_frame(text)
    try:
        _send_raw_frame(sock, frame)
        return True
    except OSError as exc:
        reason = network_errors.format_network_error(exc, peer_username)
        cleaned = network_errors.cleanup_dead_connection(
            peer_username,
            sock=sock,
            reason=reason,
        )
        if not cleaned and state.running:
            ui_and_file.print_system_notice(
                f"Failed to send message to {peer_username} ({reason}).", "ERROR"
            )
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
        try:
            sock.close()
        except OSError:
            pass

    if _acceptor_thread is not None and _acceptor_thread.is_alive():
        _acceptor_thread.join(timeout=2.0)
        _acceptor_thread = None