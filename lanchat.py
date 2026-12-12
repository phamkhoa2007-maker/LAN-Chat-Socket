import argparse
import ipaddress
import sys
from typing import Optional

import state
import tcp_transport
import udp_discovery
import ui_and_file


def validate_startup_args(raw_name: str, port: int, raw_bcast: str) -> tuple[str, int, str]:
    username = raw_name.strip().lower()
    if not udp_discovery.USERNAME_RE.match(username):
        raise ValueError(
            "Invalid username. Use 1-20 lowercase letters, digits, '_' or '-', starting with a letter."
        )
    if not (1024 <= port <= 65535):
        raise ValueError(f"Invalid port ({port}). Choose a port between 1024 and 65535.")
    bcast_ip = raw_bcast.strip()
    try:
        ipaddress.IPv4Address(bcast_ip)
    except ipaddress.AddressValueError as exc:
        raise ValueError(f"Invalid IPv4 broadcast address: '{raw_bcast}'.") from exc
    return username, port, bcast_ip


def print_help() -> None:
    """Displays all available console commands."""
    ui_and_file.safe_print(
        "\n".join(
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
    )


def resolve_peer_target(target: str) -> Optional[str]:
    """Resolves `/chat <name|number>` to an online peer username."""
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
    if len(parts) != 2 or parts[1].lower() not in ("online", "away"):
        ui_and_file.print_system_notice("Usage: /status <online|away>", "WARN")
        return
    with state.state_lock:
        state.my_status = parts[1].lower()
    udp_discovery.broadcast_now()
    ui_and_file.print_system_notice(f"Status changed to: {state.my_status}")


def handle_chat(parts: list[str]) -> None:
    if len(parts) != 2:
        ui_and_file.print_system_notice("Usage: /chat <name|number>", "WARN")
        return
    target = resolve_peer_target(parts[1])
    if target is None:
        return
    if tcp_transport.connect_to_peer(target) is None:
        return
    ui_and_file.open_chat_view(target)


def handle_leave() -> None:
    with state.state_lock:
        partner = state.current_partner
        state.current_partner = None
    if partner is None:
        ui_and_file.print_system_notice("You are already in the lobby.", "WARN")
    else:
        ui_and_file.print_system_notice(f"Left chat with {partner}. Returned to lobby.")


def handle_send(raw_input: str) -> None:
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

    filepath = parts[1].strip().strip('"').strip("'")
    tcp_transport.start_file_transfer(partner, filepath)


def handle_user_input(user_input: str) -> None:
    """Dispatches slash commands and plain chat messages."""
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
        return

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
    parser.add_argument("--name", "--username", dest="username", required=True, help="Your username")
    parser.add_argument("--port", type=int, default=5000, help="TCP listening port (1024-65535)")
    parser.add_argument("--bcast", default="255.255.255.255", help="UDP broadcast IPv4 address")
    args = parser.parse_args()

    try:
        username, port, bcast_ip = validate_startup_args(args.username, args.port, args.bcast)
    except ValueError as exc:
        print(f"[!] {exc}")
        sys.exit(1)

    state.running = True
    state.my_name = username
    state.my_tcp_port = port

    try:
        tcp_transport.start_tcp_server(port)
        udp_discovery.start_discovery(broadcast_ip=bcast_ip)

        ui_and_file.print_system_notice(f"Listening on TCP port {port}")
        ui_and_file.print_system_notice(f"Broadcasting presence on UDP port {udp_discovery.UDP_PORT}")
        ui_and_file.print_system_notice(
            f"Welcome {username}! Type /help to see available commands."
        )
        ui_and_file.run_console_loop(handle_user_input)
    except KeyboardInterrupt:
        state.running = False
    except RuntimeError as exc:
        print(f"[!] {exc}")
        state.running = False
    finally:
        tcp_transport.stop_tcp()
        udp_discovery.stop_discovery()


if __name__ == "__main__":
    main()
