import errno
import socket
from typing import Optional

import state
import ui_and_file

# Windows & POSIX error codes indicating local network interface loss
_LOCAL_NET_DOWN_CODES = {
    errno.ENETUNREACH,
    errno.ENETDOWN,
    errno.EHOSTUNREACH,
    10050,  # WSAENETDOWN
    10051,  # WSAENETUNREACH
    10065,  # WSAEHOSTUNREACH
}


def is_local_network_down_error(exc: BaseException) -> bool:
    """Returns True if an OSError indicates the local Wi-Fi/LAN interface is down."""
    err_code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
    return err_code in _LOCAL_NET_DOWN_CODES


def format_network_error(
    exc: BaseException,
    peer_username: Optional[str] = None,
    ip: Optional[str] = None,
    port: Optional[int] = None,
) -> str:
    """Translates raw OS/Winsock exceptions into clear, user-friendly English messages."""
    target = peer_username or "peer"
    endpoint = f" ({ip}:{port})" if ip and port else ""
    err_code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)

    if isinstance(exc, ConnectionRefusedError) or err_code in (errno.ECONNREFUSED, 10061):
        return f"Cannot connect to {target}{endpoint}: peer appears offline or refused the connection."

    if isinstance(exc, (TimeoutError, socket.timeout)) or err_code in (errno.ETIMEDOUT, 10060):
        return f"Connection to {target}{endpoint} timed out (host unreachable or blocked by firewall)."

    if isinstance(exc, ConnectionResetError) or err_code in (errno.ECONNRESET, 10054):
        return f"Connection to {target}{endpoint} was reset abruptly (peer crashed or lost network)."

    if isinstance(exc, (BrokenPipeError, ConnectionAbortedError)) or err_code in (
        errno.EPIPE,
        errno.ECONNABORTED,
        10053,
    ):
        return f"Connection to {target}{endpoint} was aborted unexpectedly."

    if is_local_network_down_error(exc):
        return f"Network unreachable while contacting {target}{endpoint}. Please check your Wi-Fi/LAN."

    if isinstance(exc, ConnectionError):
        return f"Connection to {target}{endpoint} dropped unexpectedly."

    return f"Network error with {target}{endpoint}: {exc}"


def enable_tcp_keepalive(
    sock: socket.socket,
    idle_ms: int = 10_000,
    interval_ms: int = 3_000,
) -> None:
    """
    Enables OS-level TCP keep-alive probes (Windows & Linux/macOS) so silent
    disconnects (half-open sockets) are detected promptly instead of hanging forever.
    """
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        if hasattr(socket, "SIO_KEEPALIVE_VALS"):
            # Windows: (enable, keepalivetime_ms, keepaliveinterval_ms)
            sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, idle_ms, interval_ms))
        else:
            idle_s = max(1, idle_ms // 1000)
            interval_s = max(1, interval_ms // 1000)
            if hasattr(socket, "TCP_KEEPIDLE"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, idle_s)
            if hasattr(socket, "TCP_KEEPINTVL"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, interval_s)
            if hasattr(socket, "TCP_KEEPCNT"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
    except OSError:
        pass


def cleanup_dead_connection(
    peer_username: str,
    sock: Optional[socket.socket] = None,
    reason: Optional[str] = None,
    evict_peer: bool = False,
) -> bool:
    """
    Thread-safely removes a dead TCP socket from state.active_connections,
    returns the user to lobby if chatting with `peer_username`, and closes the socket.
    Safe against duplicate notifications between UDP timeout and TCP receiver threads.
    """
    removed_sock: Optional[socket.socket] = None
    was_partner = False

    with state.state_lock:
        current_sock = state.active_connections.get(peer_username)
        if current_sock is not None and (sock is None or current_sock is sock):
            removed_sock = state.active_connections.pop(peer_username)

        if state.current_partner == peer_username and (removed_sock is not None or evict_peer):
            state.current_partner = None
            was_partner = True

        if evict_peer and peer_username in state.online_peers:
            del state.online_peers[peer_username]

    target_sock = removed_sock or sock
    if target_sock is not None:
        try:
            target_sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            target_sock.close()
        except OSError:
            pass

    if state.running:
        if was_partner:
            suffix = f" ({reason})" if reason else ""
            ui_and_file.print_system_notice(
                f"Lost connection to {peer_username}{suffix}. Returned to lobby.", "ERROR"
            )
        elif removed_sock is not None and reason:
            ui_and_file.print_system_notice(
                f"Disconnected from {peer_username} ({reason}).", "WARN"
            )

    return removed_sock is not None