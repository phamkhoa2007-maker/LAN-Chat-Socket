import threading
import time

# ==========================================
# 1. LOCAL PEER INFORMATION
# ==========================================
my_name = ""
my_tcp_port = 5000
my_status = "online"  # "online" or "away"
running = True        # Set to False on /quit or Ctrl+C

# ==========================================
# 2. SHARED DATA STRUCTURES
# ==========================================
# { "minh": {"ip": "192.168.1.12", "port": 5002, "status": "online", "last_seen": 1732170000.0} }
online_peers = {}

# Last known (ip, port) per peer name so file transfers and reconnects work reliably
known_peer_endpoints = {}

# Name of the peer currently open in chat (None if in lobby)
current_partner = None

# Active TCP chat sockets: { "minh": <socket_object> }
active_connections = {}

# Chat logs per peer: { "minh": ["[minh] Hi", "[khoa] Hello"] }
chat_history = {}

# Unread message counts for peers who are NOT current_partner: { "huy": 2 }
unread_counts = {}

# ==========================================
# 3. THREAD SYNCHRONIZATION LOCKS
# ==========================================
state_lock = threading.Lock()
screen_lock = threading.Lock()


def _is_lan_ip(ip: str) -> bool:
    """Returns True for standard private Wi-Fi/LAN IPv4 subnets."""
    return ip.startswith(("192.168.", "10.", "172."))


def update_peer(name: str, ip: str, tcp_port: int, status: str) -> bool:
    """
    Updates or adds a peer when a UDP HELLO packet arrives.
    Prefers real LAN IPs over virtual/loopback IPs if both interfaces broadcast.
    Returns True if this is a newly discovered peer.
    """
    with state_lock:
        is_new = name not in online_peers
        if not is_new:
            old_ip = online_peers[name]["ip"]
            if _is_lan_ip(old_ip) and not _is_lan_ip(ip):
                ip = old_ip

        port_int = int(tcp_port)
        online_peers[name] = {
            "ip": ip,
            "port": port_int,
            "status": status,
            "last_seen": time.time(),
        }
        known_peer_endpoints[name] = (ip, port_int)
        return is_new


def remove_timed_out_peers(timeout: float = 10.0) -> list[str]:
    """Removes peers silent for longer than `timeout` seconds and returns their names."""
    now = time.time()
    removed = []
    with state_lock:
        for name in list(online_peers.keys()):
            if now - online_peers[name]["last_seen"] > timeout:
                del online_peers[name]
                removed.append(name)
    return removed


def get_peers_snapshot() -> dict:
    """Returns a thread-safe shallow copy of online_peers."""
    with state_lock:
        return dict(online_peers)
