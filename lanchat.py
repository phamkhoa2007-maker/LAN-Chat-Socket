import argparse
import sys
import time
from typing import Optional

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
            "  /list                 - Show online users and unread counts",
            "  /chat <name|number>   - Start chatting with a user",
            "  /send <filepath>      - Send a file to the current chat partner",
            "  /leave                - Close the current chat and return to lobby",
            "  /status <online|away> - Change your status",
            "  /help                 - Show this help message",
            "  /quit                 - Exit the program cleanly",
        ]
    )
    ui_and_file.safe_print(help_text)


def resolve_peer_target(target: str) -> Optional[str]:
    """
    Resolves `/chat <name|number>` to an exact online peer username.
    Supports 1-based list indices and case-insensitive username matching.
    """
    peers = state.get_peers_snapshot()
    peer_names = list(peers.keys())

    if target.isdigit():
        idx = int(target)
        if 1 <= idx <= len(peer_names):
            return peer_names[idx - 1]
        ui_and_file.print_system_notice(
            f"Invalid peer number '{target}'. Run /list to check available numbers.", "WARN"
        )
        return None

    target_lower = target.lower()
    if state.my_name and target_lower == state.my_name.lower():
        ui_and_file.print_system_notice("You cannot open a chat with yourself.", "WARN")
        return None

    for name in peer_names:
        if name.lower() == target_lower:
            return name

    # Fallback: allow reopening a chat if a TCP connection is still active
    with state.state_lock:
        for name in state.active_connections:
            if name.lower() == target_lower:
                return name

    if ui_and_file.show_offline_unread_messages(target_lower):
        return None

    ui_and_file.print_system_notice(
        f"User '{target}' is not online. Run /list to see available users.", "WARN"
    )
    return None


def handle_status(parts: list[str]) -> None:
    """Updates the local user's status (online or away)."""
    if len(parts) != 2 or parts[1].lower() not in ("online", "away"):
        ui_and_file.print_system_notice("Usage: /status <online|away>", "WARN")
        return

    new_status = parts[1].lower()
    with state.state_lock:
        state.my_status = new_status
    udp_discovery.broadcast_now()
    ui_and_file.print_system_notice(f"Status changed to: {new_status}")


def handle_chat(parts: list[str]) -> None:
    """Opens a TCP chat session with the specified peer (by name or list number)."""
    if len(parts) != 2:
        ui_and_file.print_system_notice("Usage: /chat <name|number>", "WARN")
        return

    target_name = resolve_peer_target(parts[1])
    if target_name is None:
        return

    sock = tcp_transport.connect_to_peer(target_name)
    if sock is None:
        return

    ui_and_file.open_chat_view(target_name)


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
            "You are not in a chat. Use /list and /chat <name|number> first.", "WARN"
        )
        return

    parts = raw_input.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        ui_and_file.print_system_notice("Usage: /send <filepath>", "WARN")
        return

    # Strip surrounding quotes in case the path was pasted or dragged into terminal
    filepath = parts[1].strip().strip('"').strip("'")
    valid_path = ui_and_file.validate_send_filepath(filepath)
    if valid_path is None:
        return

    endpoint = tcp_transport.get_peer_endpoint(partner)
    if endpoint is None:
        ui_and_file.print_system_notice(
            f"User '{partner}' is offline or not found. Run /list to see online peers.",
            "WARN",
        )
        return

    ui_and_file.start_file_transfer(
        valid_path,
        partner_name=partner,
        open_conn_fn=lambda ep=endpoint: tcp_transport.open_file_connection(ep[0], ep[1]),
        close_conn_fn=tcp_transport.close_socket,
    )


def handle_user_input(user_input: str) -> None:
    """Dispatches console commands and plain chat messages."""
    if user_input.startswith("/"):
        parts = user_input.split()
        if not parts:
            return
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
                "You are not in a chat. Use /list and /chat <name|number> first.", "WARN"
            )
            return

        if tcp_transport.send_chat_message(partner, user_input):
            ui_and_file.log_outgoing_message(partner, user_input)


def main() -> None:
    parser = argparse.ArgumentParser(description="LAN Chat & File Sharing (P2P)")
    parser.add_argument(
        "--name",
        "--username",
        dest="username",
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
    state.my_name = ""
    state.my_tcp_port = port

    print(f"[*] Scanning LAN for active peers ({DISCOVERY_SCAN_SECONDS}s)...")
    try:
        udp_discovery.start_listener(
            broadcast_ip=bcast_ip,
            on_notify=ui_and_file.safe_print,
            on_endpoint_change=tcp_transport.evict_peer_connection,
            on_peer_offline=tcp_transport.handle_peer_offline,
        )
    except RuntimeError as exc:
        print(f"[!] {exc}")
        sys.exit(1)

    try:
        # Claim local TCP port immediately so simultaneous startups cannot collide on Windows
        tcp_transport.start_tcp_server(port)
        time.sleep(DISCOVERY_SCAN_SECONDS)

        if udp_discovery.is_username_taken(username):
            print(
                f"[!] Username '{username}' is already taken on the network. "
                f"Please restart with another --name."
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
            state.my_name = username

        udp_discovery.start_broadcaster()

        ui_and_file.print_system_notice(
            f"Welcome {state.my_name}! Listening on TCP port {state.my_tcp_port}"
        )
        ui_and_file.print_system_notice("Broadcasting presence on UDP port 9999")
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