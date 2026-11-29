import argparse
import sys
import time
from typing import Optional

import network_errors
import state
import tcp_transport
import udp_discovery
import ui_and_file

DISCOVERY_SCAN_SECONDS = 3.5


def print_help() -> None:
    """Displays all available console commands."""
    help_text = "\n".join(
        [
            "Available commands:",
            "  /list                     - Show online users and unread counts",
            "  /chat <username|number>   - Start chatting with a user",
            "  /send <filepath>          - Send a file to the current chat partner",
            "  /leave                    - Close the current chat and return to lobby",
            "  /status <online|away>     - Change your status",
            "  /help                     - Show this help message",
            "  /quit                     - Exit the program cleanly",
        ]
    )
    ui_and_file.safe_print(help_text)


def resolve_peer_target(target: str) -> Optional[str]:
    """
    Resolves `/chat <username|number>` to an exact online peer username.
    Supports 1-based list indices and case-insensitive username matching.
    """
    try:
        peer_username, _, _ = udp_discovery.resolve_peer_endpoint(target)
        return peer_username
    except ValueError as exc:
        ui_and_file.print_system_notice(str(exc), "WARN")
        return None


def handle_status(parts: list[str]) -> None:
    """Updates the local user's status (online or away)."""
    if len(parts) != 2 or parts[1].lower() not in ("online", "away"):
        ui_and_file.print_system_notice("Usage: /status <online|away>", "WARN")
        return

    new_status = parts[1].lower()
    with state.state_lock:
        state.my_status = new_status
    ui_and_file.print_system_notice(f"Status changed to: {new_status}")


def handle_chat(parts: list[str]) -> None:
    """Opens a TCP chat session with the specified peer (by username or list number)."""
    if len(parts) != 2:
        ui_and_file.print_system_notice("Usage: /chat <username|number>", "WARN")
        return

    target_username = resolve_peer_target(parts[1])
    if target_username is None:
        return

    sock = tcp_transport.connect_to_peer(target_username)
    if sock is None:
        return

    ui_and_file.open_chat_view(target_username)


def handle_leave() -> None:
    """Leaves the current chat view and returns to the lobby."""
    with state.state_lock:
        partner = state.current_partner
        state.current_partner = None

    if partner is None:
        ui_and_file.print_system_notice("You are already in the lobby.", "WARN")
    else:
        ui_and_file.print_system_notice(f"Left chat with {partner}. Returned to lobby.")


def handle_send(raw_input: str) -> None:
    """Sends a local file to the current chat partner in a background thread."""
    with state.state_lock:
        partner = state.current_partner

    if partner is None:
        ui_and_file.print_system_notice(
            "You are not in a chat. Use /list and /chat <username|number> first.", "WARN"
        )
        return

    parts = raw_input.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        ui_and_file.print_system_notice("Usage: /send <filepath>", "WARN")
        return

    # Strip surrounding quotes in case the path was pasted or dragged into terminal
    filepath = parts[1].strip().strip('"').strip("'")

    sock = tcp_transport.connect_to_peer(partner)
    if sock is None:
        return

    ui_and_file.start_file_send_thread(sock, filepath, partner_username=partner)


def handle_user_input(user_input: str) -> None:
    """Dispatches console commands and plain chat messages."""
    if user_input.startswith("/"):
        parts = user_input.split()
        cmd = parts[0].lower()

        if cmd == "/help":
            print_help()
        elif cmd == "/list":
            ui_and_file.print_peer_table()
        elif cmd == "/status":
            handle_status(parts)
        elif cmd == "/chat":
            handle_chat(parts)
        elif cmd == "/leave":
            handle_leave()
        elif cmd == "/send":
            handle_send(user_input)
        elif cmd == "/quit":
            ui_and_file.print_system_notice("Shutting down... Bye!")
            state.running = False
        else:
            ui_and_file.print_system_notice(
                "Unknown command. Type /help for a list of commands.", "WARN"
            )
    else:
        with state.state_lock:
            partner = state.current_partner

        if partner is None:
            ui_and_file.print_system_notice(
                "You are not in a chat. Use /list and /chat <username|number> first.", "WARN"
            )
            return

        if tcp_transport.send_chat_message(partner, user_input):
            ui_and_file.log_outgoing_message(partner, user_input)


def main() -> None:
    parser = argparse.ArgumentParser(description="LAN Chat & File Sharing (P2P)")
    parser.add_argument(
        "--username",
        required=True,
        help="Your unique username (2-20 lowercase letters/digits/_)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=5000,
        help="Your TCP listening port (1024-65535)",
    )
    parser.add_argument(
        "--bcast",
        default="255.255.255.255",
        help="UDP broadcast IPv4 address",
    )
    args = parser.parse_args()

    try:
        username, port, bcast_ip = udp_discovery.validate_startup_args(
            args.username, args.port, args.bcast
        )
    except ValueError as exc:
        print(f"[!] {exc}")
        sys.exit(1)

    state.running = True
    state.my_username = ""
    state.my_tcp_port = port

    print(f"[*] Scanning LAN for active peers ({DISCOVERY_SCAN_SECONDS}s)...")
    try:
        udp_discovery.start_listener(
            broadcast_ip=bcast_ip,
            on_notify=ui_and_file.safe_print,
            on_peer_offline=lambda peer: network_errors.cleanup_dead_connection(
                peer, reason="peer timed out or lost network"
            ),
        )
    except RuntimeError as exc:
        print(f"[!] {exc}")
        sys.exit(1)

    try:
        time.sleep(DISCOVERY_SCAN_SECONDS)

        if udp_discovery.is_username_taken(username):
            print(
                f"[!] Username '{username}' is already taken on the network. "
                f"Please restart with another --username."
            )
            sys.exit(1)

        conflict_peer = udp_discovery.find_same_machine_port_conflict(port)
        if conflict_peer is not None:
            print(
                f"[!] TCP port {port} is already used by '{conflict_peer}' on this machine. "
                f"Please restart with another --port."
            )
            sys.exit(1)

        with state.state_lock:
            state.my_username = username

        # Start TCP server BEFORE broadcasting HELLO so peers can connect immediately
        tcp_transport.start_tcp_server(port)
        udp_discovery.start_broadcaster()

        ui_and_file.print_system_notice(
            f"Welcome {state.my_username}! Listening on TCP port {state.my_tcp_port}"
        )
        ui_and_file.print_system_notice("Type /help to see available commands.")

        ui_and_file.run_console_loop(handle_user_input)

    except KeyboardInterrupt:
        state.running = False
    except RuntimeError as exc:
        ui_and_file.print_system_notice(str(exc), "ERROR")
        state.running = False
    finally:
        tcp_transport.stop_tcp()
        udp_discovery.stop_discovery()


if __name__ == "__main__":
    main()