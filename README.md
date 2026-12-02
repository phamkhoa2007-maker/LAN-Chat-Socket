# P2P LAN Chat & File Sharing Application (TCP/UDP Socket)

A decentralized, command-line Peer-to-Peer (P2P) instant messaging and file-sharing application written in Python 3 for Local Area Networks (LAN / Wi-Fi). Every participant runs the exact same program (`lanchat.py`), acting simultaneously as both a TCP/UDP server and client without relying on any central server.

---

## Team Members & Module Ownership

| Member | Role | Assigned Files & Responsibilities |
| :--- | :--- | :--- |
| **Khoa** | Team Leader | `lanchat.py`, `state.py`, `tcp_transport.py` — System architecture, TCP Acceptor/Receiver threads, stream framing (`IDENT\|`, `MSG\|`, `BYE\|`), `recv_exact()`, and module integration. |
| **Khang** | Member A | `udp_discovery.py` — UDP Broadcast presence discovery (`HELLO\|` every 3s on port `9999`), startup validation, 10s peer timeout eviction, and integration/error testing. |
| **Long** | Member B | `ui_and_file.py`, `README.md`, Project Report — Anti-garble Console UI (`prompt_toolkit` & `screen_lock`), chat history & unread message routing, async chunked file transfer (`FILE\|`), and final Word report. |

---

## Key Features

- **Automatic Peer Discovery (UDP Broadcast):** Scans the LAN for 3.5 seconds on startup to prevent duplicate usernames/ports, broadcasts `HELLO|<username>|<tcp_port>|<status>` to UDP port `9999` every 3 seconds, and removes silent peers after 10 seconds.
- **Bidirectional Multi-Peer TCP Chat:** Establishes reliable unicast TCP connections (`SOCK_STREAM`) with an initial `IDENT|<username>|` handshake and UTF-8 byte-length framing (`MSG|<byte_len>|<text>`) to prevent message coalescing or truncation.
- **Multi-Peer Unread Message Routing:** Buffers incoming messages from background peers into per-user histories (`[*] New message from <peer> (N unread)`) without interrupting the active conversation.
- **Concurrent Chunked File Transfer:** Streams files in `4096-byte` chunks on a background thread (`FILE|<filename>|<size>|<raw_bytes>`) with progress updates (`20%` – `100%`), automatic `downloads/` directory creation, and automatic cleanup of incomplete files if the connection drops mid-transfer.
- **Anti-Garble Console UI:** Uses `prompt_toolkit` (`patch_stdout`) and mutex locks (`state_lock`, `screen_lock`) so background network notifications never corrupt the line you are currently typing.

---

## Project Structure

```text
LAN-Chat-Socket/
├── lanchat.py          # Main entry point, CLI argument parser, and command dispatcher
├── state.py            # Thread-safe shared state and mutex locks (state_lock, screen_lock)
├── udp_discovery.py    # UDP Broadcaster (3s) & UDP Listener (port 9999, 10s timeout)
├── tcp_transport.py    # TCP Acceptor, per-peer Receiver threads, and stream framing
├── ui_and_file.py      # Console rendering, unread history manager, and TCP file transfer
├── requirements.txt    # Python dependencies (prompt_toolkit)
├── .gitignore          # Excludes __pycache__/, downloads/, and virtual environments
├── downloads/          # Auto-created directory storing received files (ignored by Git)
└── README.md           # Project documentation and usage guide