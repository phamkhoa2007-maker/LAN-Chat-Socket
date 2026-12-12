import re
import socket
import threading
import time
from typing import Optional

import state
import tcp_transport
import ui_and_file

UDP_PORT = 9999
BROADCAST_INTERVAL = 3.0
PEER_TIMEOUT = 10.0
USERNAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,19}$")

_bcast_ip = "255.255.255.255"
_udp_port = UDP_PORT
_recv_sock: Optional[socket.socket] = None
_listener_thread: Optional[threading.Thread] = None
_broadcaster_thread: Optional[threading.Thread] = None
_wake_event = threading.Event()
_warned_collisions: set[tuple[str, int]] = set()


def get_local_ips() -> set[str]:
    """Returns non-loopback IPv4 addresses of all active local network adapters."""
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):
                ips.add(ip)
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tmp:
            tmp.connect(("8.8.8.8", 80))
            ip = tmp.getsockname()[0]
            if not ip.startswith("127."):
                ips.add(ip)
    except OSError:
        pass
    return ips


def _send_presence_packet(payload: bytes) -> None:
    """
    Sends one UDP broadcast datagram.
    When using 255.255.255.255, sends from every local adapter (so Wi-Fi works
    even if VPN/virtual adapters exist) plus 127.255.255.255 for same-PC tests.
    """
    if _bcast_ip != "255.255.255.255":
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.sendto(payload, (_bcast_ip, _udp_port))
        except OSError:
            pass
        return

    for local_ip in get_local_ips():
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.bind((local_ip, 0))
                sock.sendto(payload, ("255.255.255.255", _udp_port))
        except OSError:
            pass

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.sendto(payload, ("127.255.255.255", _udp_port))
    except OSError:
        pass


def _broadcast_loop() -> None:
    """Broadcasts HELLO|<name>|<tcp_port>|<status> every 3 seconds."""
    while state.running:
        with state.state_lock:
            username = state.my_name
            tcp_port = state.my_tcp_port
            status = state.my_status
        if username:
            _send_presence_packet(f"HELLO|{username}|{tcp_port}|{status}".encode("utf-8"))
        _wake_event.wait(timeout=BROADCAST_INTERVAL)
        _wake_event.clear()


def _handle_packet(data: bytes, sender_ip: str) -> None:
    parts = data.decode("utf-8", errors="replace").strip().split("|")
    if len(parts) != 4 or parts[0] != "HELLO":
        return

    peer_name = parts[1].strip().lower()
    peer_status = parts[3].strip().lower()
    if not USERNAME_RE.match(peer_name) or peer_status not in ("online", "away"):
        return
    try:
        peer_port = int(parts[2].strip())
        if not (1024 <= peer_port <= 65535):
            return
    except ValueError:
        return

    with state.state_lock:
        my_name = state.my_name.lower()
        my_port = state.my_tcp_port

    if my_name and peer_name == my_name:
        is_self = (peer_port == my_port) and (
            sender_ip.startswith("127.") or sender_ip in get_local_ips()
        )
        if not is_self and (sender_ip, peer_port) not in _warned_collisions:
            _warned_collisions.add((sender_ip, peer_port))
            ui_and_file.print_system_notice(
                f"Another peer ({sender_ip}:{peer_port}) is using username '{my_name}'.",
                "WARN",
            )
        return

    previous = state.get_peers_snapshot().get(peer_name)
    is_new = state.update_peer(peer_name, sender_ip, peer_port, peer_status)

    if previous is not None and previous["port"] != peer_port:
        tcp_transport.handle_peer_offline(peer_name)

    if is_new:
        ui_and_file.print_system_notice(f"{peer_name} is online ({sender_ip}:{peer_port})")
    elif previous is not None and previous["status"] != peer_status:
        ui_and_file.print_system_notice(f"{peer_name} is now {peer_status}")


def _sweep_timeouts() -> None:
    for peer_name in state.remove_timed_out_peers(PEER_TIMEOUT):
        ui_and_file.print_system_notice(f"{peer_name} is offline")
        tcp_transport.handle_peer_offline(peer_name)


def _listen_loop() -> None:
    last_sweep = time.time()
    while state.running and _recv_sock is not None:
        try:
            data, addr = _recv_sock.recvfrom(1024)
            _handle_packet(data, addr[0])
        except socket.timeout:
            pass
        except OSError:
            break

        now = time.time()
        if now - last_sweep >= 1.0:
            last_sweep = now
            _sweep_timeouts()


def start_discovery(broadcast_ip: str = "255.255.255.255", udp_port: int = UDP_PORT) -> None:
    """Starts the UDP Listener and UDP Broadcaster threads."""
    global _bcast_ip, _udp_port, _recv_sock, _listener_thread, _broadcaster_thread
    _bcast_ip = broadcast_ip
    _udp_port = udp_port
    _wake_event.clear()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", _udp_port))
        sock.settimeout(1.0)
    except OSError as exc:
        sock.close()
        raise RuntimeError(f"Failed to bind UDP port {_udp_port}: {exc}") from exc

    _recv_sock = sock
    _listener_thread = threading.Thread(target=_listen_loop, name="UDPListener", daemon=True)
    _broadcaster_thread = threading.Thread(
        target=_broadcast_loop, name="UDPBroadcaster", daemon=True
    )
    _listener_thread.start()
    _broadcaster_thread.start()


def broadcast_now() -> None:
    """Wakes the UDP broadcaster immediately (e.g. after /status changes)."""
    _wake_event.set()


def stop_discovery() -> None:
    """Stops UDP broadcaster and listener threads cleanly."""
    global _recv_sock, _listener_thread, _broadcaster_thread
    state.running = False
    _wake_event.set()

    if _recv_sock is not None:
        try:
            _recv_sock.close()
        except OSError:
            pass
        _recv_sock = None

    for thread in (_broadcaster_thread, _listener_thread):
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
    _broadcaster_thread = None
    _listener_thread = None
