# P2P LAN Chat & File Sharing Application (TCP/UDP Socket)

A decentralized, command-line Peer-to-Peer (P2P) instant messaging and file-sharing application written in Python 3 for Local Area Networks (LAN / Wi-Fi). Every participant runs the exact same program (`lanchat.py`), acting simultaneously as both a TCP/UDP server and client without relying on any central server.

---

## Team Members & Module Ownership

| Member | Role | Assigned Files & Responsibilities |
| :--- | :--- | :--- |
| **Khoa** | Team Leader | `lanchat.py`, `state.py`, `tcp_transport.py` — System architecture, TCP Acceptor/Receiver threads, stream framing (`IDENT\|`, `MSG\|`, `BYE\|`), `recv_exact()`, and module integration. |
| **Khang** | Member A | `udp_discovery.py`, `network_errors.py` — UDP Broadcast presence discovery (`HELLO\|` every 3s on port `9999`), 10s peer timeout eviction, startup validation & `/chat <username\|number>` target resolution, network error handling (TCP keep-alive, half-open socket cleanup), and Wireshark packet captures. |
| **Long** | Member B | `ui_and_file.py`, `README.md`, Project Report — Anti-garble Console UI (`prompt_toolkit` & `screen_lock`), chat history & unread message routing, and async chunked file transfer (`FILE\|`). |

---

## Key Features

- **Automatic Peer Discovery (UDP Broadcast):** Broadcasts `HELLO|<username>|<tcp_port>|<status>` to `255.255.255.255:9999` (configurable via `--bcast`) every 3 seconds, runs an initial 3.5-second scan to prevent duplicate usernames/ports on startup, and automatically removes peers silent for more than 10 seconds.
- **Bidirectional Multi-Peer TCP Chat:** Establishes reliable unicast TCP connections (`SOCK_STREAM`) with `IDENT|` peer identification and UTF-8 byte-length framing (`MSG|<byte_len>|<text>`) to prevent message coalescing or truncation.
- **Multi-Peer Unread Message Routing:** Buffers incoming messages from background peers into per-user histories (`[*] New message from <peer> (N unread)`) without interrupting your active conversation.
- **Concurrent Chunked File Transfer:** Streams files in `4096-byte` chunks on a background thread (`FILE|<filename>|<size>|<raw_bytes>`) with progress updates (`20%` – `100%`), automatic `downloads/` directory creation, and automatic deletion of incomplete files if the connection drops mid-transfer.
- **Robust Network Error Handling:** Enables cross-platform TCP Keep-Alive probes, translates raw OS/Winsock socket errors into clear messages, cleans up half-open TCP sockets automatically on UDP timeout or peer restart, immediately evicts offline peers on `ConnectionRefusedError`, and detects local Wi-Fi/LAN disconnect and recovery.
- **Anti-Garble Console UI:** Uses `prompt_toolkit` (`patch_stdout`) and mutex locks (`state_lock`, `screen_lock`) so background network notifications never corrupt the line you are currently typing.

---

## Project Structure

```text
LAN-Chat-Socket/
├── lanchat.py          # Main entry point, CLI argument parser, and command dispatcher
├── state.py            # Thread-safe shared state and mutex locks (state_lock, screen_lock)
├── udp_discovery.py    # UDP Broadcaster (3s), UDP Listener (port 9999, 10s timeout), & target resolution
├── tcp_transport.py    # TCP Acceptor, per-peer Receiver threads, and stream framing
├── ui_and_file.py      # Console rendering, unread history manager, and TCP file transfer
├── network_errors.py   # TCP keep-alive, readable error formatting, and dead socket cleanup
├── downloads/          # Auto-created directory storing received files (ignored by Git)
└── README.md           # Project documentation and usage guide
```

### 6-Thread Concurrency Architecture
1. **Main Thread:** Reads user commands and chat messages via non-blocking `PromptSession`.
2. **UDP Broadcaster Thread:** Periodically announces presence (`HELLO|...`) every 3 seconds and monitors local network loss/recovery.
3. **UDP Listener Thread:** Listens on UDP port `9999`, updates peer timestamps, detects peer IP/port changes, and purges timed-out peers.
4. **TCP Acceptor Thread:** Accepts incoming peer TCP connections, enables TCP keep-alive, and spawns dedicated receiver workers.
5. **TCP Receiver Threads:** One thread per connected peer to parse `IDENT|`, `MSG|`, `FILE|`, and `BYE|` frames.
6. **File Sender Thread:** Spawned per `/send` command to stream file chunks without freezing active chat.

---

## Installation & Setup

### 1. Prerequisites
- **Python 3.8+**
- **pip** (Python package manager)

### 2. Clone the Repository & Install Dependencies
```bash
git clone https://github.com/phamkhoa2007-maker/LAN-Chat-Socket.git
cd LAN-Chat-Socket
pip install prompt_toolkit
```

---

## How to Run

### CLI Arguments
- `--username` *(required)*: Unique username matching `^[a-z][a-z0-9_]{1,19}$` (2–20 lowercase letters, digits, or `_`, starting with a letter; automatically normalized to lowercase).
- `--port` *(optional, default `5000`)*: Local TCP listening port (`1024`–`65535`).
- `--bcast` *(optional, default `255.255.255.255`)*: Target IPv4 UDP broadcast address (useful when directing traffic through a specific Wi-Fi subnet).

### Option A: Testing Multiple Peers on a Single Machine
Open multiple terminal windows in the project root directory and run each peer with a unique `--username` and `--port`:

```bash
# Terminal 1
python lanchat.py --username khoa --port 5001

# Terminal 2
python lanchat.py --username khang --port 5002

# Terminal 3
python lanchat.py --username long --port 5003
```

### Option B: Testing Across Multiple Laptops on the Same LAN / Wi-Fi
Ensure all machines are connected to the same Wi-Fi subnet (with Client/AP Isolation disabled and firewall rules permitting UDP port `9999` and your chosen TCP port), then launch:

```bash
python lanchat.py --username <your_username> --port 5000
```

*(If your machine has virtual network adapters such as Docker, WSL2, VMware, or VPN that intercept `255.255.255.255`, pass your Wi-Fi subnet's directed broadcast address instead—for example: `--bcast 192.168.1.255`.)*

---

## Console Commands Reference

| Command | Description |
| :--- | :--- |
| `/list` | Display an aligned table of online peers, IP/port, status, and unread message counts. |
| `/chat <username\|number>` | Open a direct TCP chat session with an online peer (by username or `/list` index) and replay saved/unread messages. |
| `/send <filepath>` | Send a local file to the active chat partner in a non-blocking background thread. |
| `/leave` | Close the current chat view and return to the main lobby. |
| `/status <online\|away>` | Change your presence status broadcast to the LAN (`away` keeps your app and connections active). |
| `/help` | Display all available commands and syntax. |
| `/quit` | Send `BYE\|` to active connections, close all sockets, and exit cleanly. |

---

## Application-Layer Protocol Specification

- **UDP Presence Datagram:** `HELLO|<username>|<tcp_port>|<status>` (e.g., `HELLO|khoa|5001|online`)
- **TCP Peer Identification Frame:** `IDENT|<username>|` (sent immediately after TCP connection is established)
- **TCP Chat Message Frame:** `MSG|<utf8_byte_length>|<message_text>` (e.g., `MSG|11|Hello long!`)
- **TCP File Transfer Frame:** `FILE|<filename>|<size_in_bytes>|<raw_binary_bytes>`
- **TCP Disconnect Frame:** `BYE|`

---

## Troubleshooting

- **Peers not appearing in `/list`:**
  - Verify all devices are on the same subnet (`192.168.x.x`) using `ipconfig` / `ifconfig`.
  - Set the Wi-Fi network profile to **Private** and allow Python through **Windows Defender Firewall**.
  - If virtual adapters (Docker, WSL, VPN) capture `255.255.255.255`, run with `--bcast <subnet_prefix>.255` (e.g., `--bcast 192.168.1.255`).
  - On public/campus Wi-Fi with AP/Client Isolation enabled, test using a mobile hotspot shared by all laptops.
- **Address already in use (`WinError 10048`) or port conflict warning:** Ensure each instance running on the same computer uses a distinct `--port` value (e.g., `5001`, `5002`, `5003`).
- **Duplicate username rejected on startup:** Wait at least 10 seconds if you just force-closed a previous session with the same username, or pick a different `--username`.