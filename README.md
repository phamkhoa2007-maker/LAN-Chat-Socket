# P2P LAN Chat & File Sharing Application (Command-Line)

A decentralized, command-line Peer-to-Peer (P2P) instant messaging and file-sharing application built in Python 3 using native **UDP** and **TCP** sockets. Every participant runs the exact same program (`lanchat.py`) with no central server required.

## 1. Overview & Key Features

* **Automatic Peer Discovery & Online Status (UDP):**
  * Broadcasts a presence datagram (`HELLO|<username>|<tcp_port>|<status>`) every **3 seconds** on UDP port `9999` across all active local IPv4 adapters (plus loopback `127.255.255.255`) so 2+ computers on Wi-Fi discover each other automatically even when virtual adapters (Radmin VPN, WSL2, VMware) are present.
  * Maintains a live list of online peers (`username`, IP address, TCP port, status) and automatically removes peers silent for more than **10 seconds** (timeout).
  * Supports `online` and `away` statuses with real-time console notifications when peers join, change status, or go offline.

* **Reliable Multi-Peer Chat (TCP):**
  * Opens direct unicast TCP connections (`SOCK_STREAM`) with explicit length-prefixed framing (`MSG|<byte_len>|<utf8_text>`) to prevent message coalescing or truncation.
  * Stores messages from background peers in per-user chat histories and displays unread message notifications without interrupting the active conversation.

* **Non-Blocking File Transfer (TCP):**
  * Opens a dedicated TCP connection per transfer (`FILE_IDENT|<username>|` followed by `FILE|<filename>|<size_in_bytes>|<raw_bytes>`) and streams files in `4096-byte` chunks on a background `FileSender` thread so bidirectional chatting remains completely unblocked during transfers.
  * Displays transfer progress percentages (`20%` – `100%`), writes incoming data to a temporary `.part` file inside `downloads/` before atomic rename, and automatically deletes incomplete `.part` files if the connection drops mid-transfer.

* **Responsive Anti-Garble Console UI:**
  * Uses Python standard-library raw character input (`msvcrt.getwch()` on Windows / `termios` + `select` on POSIX) with ANSI cursor redrawing and thread locks (`screen_lock`, `state_lock`) so incoming messages and system notices never break the line currently being typed.

* **Error Handling & Stability:**
  * Gracefully handles peer disconnections, crashes, offline connection attempts, missing files, interrupted transfers, and invalid commands.

## 2. Project Structure & Thread Model

```text
LAN-Chat-Socket/
├── lanchat.py          # Main entry point, CLI arguments, and command dispatcher
├── state.py            # Shared state (online peers, histories, unread counts) & locks
├── udp_discovery.py    # UDP Broadcaster (3s), UDP Listener (port 9999, 10s timeout)
├── tcp_transport.py    # TCP Acceptor, per-connection Receiver threads, and stream framing
├── ui_and_file.py      # Anti-garble Console UI, unread routing, and chunked file transfer
├── requirements.txt    # Dependency list (Python 3 standard library only)
├── downloads/          # Auto-created folder for received files
└── README.md           # Project documentation (install, run, test, troubleshoot)
```

### Concurrency Model (6-Thread Architecture)

| Thread | Waits For | Responsibility |
| :--- | :--- | :--- |
| **Main Thread** | Keyboard input | Reads commands and chat messages via raw terminal input + ANSI redraw |
| **UDP Broadcaster** | Timer (3 s) | Broadcasts `HELLO` presence packets to the LAN |
| **UDP Listener** | UDP packets (port 9999) | Updates online peer list and removes timed-out peers (10 s) |
| **TCP Acceptor** | Incoming TCP connections | Accepts new peer sockets and spawns a Receiver thread |
| **TCP Receiver (one per connection)** | That connection's socket | Parses `IDENT|`, `FILE_IDENT|`, `MSG|`, `FILE|`, and `BYE|` frames |
| **File Sender (one per transfer)** | — | Opens a dedicated TCP file connection and streams chunks without blocking active chat |

## 3. Application-Layer Protocol

* **UDP Presence Datagram (Port `9999`):**
  ```text
  HELLO|<username>|<tcp_port>|<status>
  ```
  *Example:* `HELLO|khoa|5001|online`

* **TCP Stream Framing:**
  ```text
  IDENT|<username>|
  FILE_IDENT|<username>|
  MSG|<utf8_byte_length>|<utf8_text>
  FILE|<filename>|<size_in_bytes>|<raw_file_bytes>
  BYE|
  ```
  *(The receiver reads header fields up to `|` and loops on `recv()` until exactly `<utf8_byte_length>` or `<size_in_bytes>` bytes are received.)*

## 4. Installation

### Prerequisites

* **Python 3.8+**
* **pip** (Python package manager)

### Setup Steps

1. Clone the repository and navigate to the project directory:
   ```bash
   git clone https://github.com/phamkhoa2007-maker/LAN-Chat-Socket.git
   cd LAN-Chat-Socket
   ```

2. Install the required dependencies:
   ```bash
   pip install -r requirements.txt
   ```

## 5. How to Run

### Command-Line Arguments

* `--name` *(required)*: Your unique username (`2–20` lowercase letters, digits, or `_`, starting with a letter).
* `--port` *(optional, default `5000`)*: Local TCP port to listen on (`1024–65535`).
* `--bcast` *(optional, default `255.255.255.255`)*: Target IPv4 UDP broadcast address.

### Option A: Running Multiple Instances on One Machine

Open separate terminal windows and assign each instance a unique `--name` and `--port`:

```bash
# Terminal 1
python lanchat.py --name khoa --port 5001

# Terminal 2
python lanchat.py --name khang --port 5002

# Terminal 3
python lanchat.py --name long --port 5003
```

*(If testing offline with no active Wi-Fi/LAN interface, add `--bcast 127.255.255.255`.)*

### Option B: Running Across Multiple Computers on the Same LAN / Wi-Fi

Connect all computers to the same Wi-Fi/LAN subnet and run:

```bash
# Computer 1
python lanchat.py --name khoa --port 5001

# Computer 2
python lanchat.py --name khang --port 5002
```

*(If peers do not appear immediately due to virtual network adapters, specify your Wi-Fi subnet's directed broadcast address—e.g., `--bcast 192.168.1.255`. See Section 8 for details.)*

## 6. Console Commands Reference

| Command | Description |
| :--- | :--- |
| `/list` | Show online users with number, username, IP, port, status, and unread count |
| `/chat <username\|number>` | Open a TCP chat session with the selected user |
| `<any text>` | Send a chat message to the current chat partner |
| `/send <filepath>` | Send a file to the current chat partner in a background thread |
| `/leave` | Close the current chat view and return to the main lobby |
| `/status <online\|away>` | Change your online status (broadcast via UDP) |
| `/help` | Show all available commands |
| `/quit` | Send `BYE|`, close all connections cleanly, and exit |

## 7. How to Test

Follow this checklist to verify all functional and error-handling requirements:

1. **Peer Discovery & Status (UDP):**
   * Start 2+ instances. Verify peers appear in `/list` within 3–5 seconds.
   * Run `/status away` on one peer and confirm the other peer sees the status change.
   * Force-close one peer (`Ctrl+C` or close terminal) and verify it is removed from `/list` after ~10 seconds.

2. **Bidirectional Chat & Unread Counter (TCP):**
   * Run `/chat <username|number>` and exchange messages (including UTF-8 / Vietnamese characters).
   * Have a 3rd peer send messages while you are chatting with the 2nd peer. Verify the notification `[*] New message from <peer> (N unread)` appears without breaking your current input line.
   * Switch to the 3rd peer with `/chat <peer>` and verify all unread messages are replayed.

3. **Concurrent File Transfer (TCP):**
   * Create a sample file (e.g., `python -c "open('test_30mb.bin','wb').write(b'A'*30*1024*1024)"`).
   * Inside a chat, run `/send test_30mb.bin` and immediately send chat messages while the percentage progress is updating.
   * Verify the file is saved in `downloads/test_30mb.bin` and matches the original hash (`Get-FileHash test_30mb.bin, downloads\test_30mb.bin` on PowerShell).

4. **Error Handling:**
   * Try `/send nonexistent.txt` → shows a clean file-not-found error without crashing.
   * Disconnect the sender mid-transfer → receiver aborts and deletes the incomplete file in `downloads/`.
   * Run an invalid command (e.g., `/unknown`) → prints a short help hint.

## 8. Troubleshooting (Virtual Adapters & Firewall)

### Problem 1: Peers Cannot See Each Other Due to Virtual Network Adapters

**Cause:** By default, an unbound broadcast to `255.255.255.255` may be routed into a virtual adapter (**Radmin VPN, Docker, WSL2, VMware, VirtualBox, or Hyper-V**) instead of your physical Wi-Fi card. `udp_discovery.py` now automatically sends `255.255.255.255` from every active local IPv4 adapter; if a specific firewall or router still blocks limited broadcast, specify your Wi-Fi subnet's directed broadcast address:

**Solution:**

1. Find your Wi-Fi IPv4 address and Subnet Mask:
   * **Windows:** Run `ipconfig` and look under **Wireless LAN adapter Wi-Fi**.
   * **Linux/macOS:** Run `ip a` or `ifconfig`.
2. Calculate your subnet's **Directed Broadcast** address (for a `/24` network like `192.168.1.99` with mask `255.255.255.0`, replace the last octet with `255` → `192.168.1.255`).
3. Launch the application on **all machines** with `--bcast`:
   ```bash
   python lanchat.py --name khang --port 5002 --bcast 192.168.1.255
   ```

### Problem 2: One-Way Discovery or Blocked Connections (Windows Defender Firewall)

**Cause:** Windows Firewall allows outbound UDP packets by default, but often blocks **inbound** UDP port `9999` broadcasts and inbound TCP chat connections—especially when the Wi-Fi profile is set to **Public**.

**Solution:**

1. **Switch Wi-Fi to Private Network:**
   Go to **Settings → Network & internet → Wi-Fi → [Your Wi-Fi Name]** and select **Private network**.

2. **Allow `python.exe` Through Windows Firewall:**
   * Find your exact Python path by running:
     ```powershell
     python -c "import sys; print(sys.executable)"
     ```
   * Open **Windows Security → Firewall & network protection → Allow an app through firewall → Change settings**.
   * If **Python** is listed, check both **Private** and **Public**.
   * If **Python** is not listed, click **Allow another app... → Browse...**, paste the `python.exe` path from above, click **Add**, then check both **Private** and **Public** and click **OK**.

3. **Explicitly Open UDP 9999 & TCP Ports via PowerShell (Run as Administrator):**
   Open **Windows PowerShell** with **Run as administrator** and run:
   ```powershell
   New-NetFirewallRule -DisplayName "LANChat UDP 9999" -Direction Inbound -Protocol UDP -LocalPort 9999 -Action Allow
   New-NetFirewallRule -DisplayName "LANChat TCP 5000-5010" -Direction Inbound -Protocol TCP -LocalPort 5000-5010 -Action Allow
   ```

### Problem 3: Slow Discovery or Intermittent Offline Timeouts on Campus/Public Wi-Fi

**Cause:** Many public or university Wi-Fi routers enable **AP/Client Isolation** or throttle/drop UDP broadcast frames (**Broadcast Storm Control**), causing peers to appear very slowly or time out every 10 seconds.

**Solution:**

* Connect all test laptops to a shared **Mobile Hotspot** (you can turn off mobile data—only the local Wi-Fi LAN is needed).
* Check the new subnet IP with `ipconfig` and run `lanchat.py` with the hotspot's `--bcast` address.