"""Wake-on-LAN: wake the GPU PC from sleep with a "magic packet".

The packet is 6 bytes of 0xFF followed by the PC's network card address 16 times, sent as
a UDP broadcast on the home network; the sleeping network card recognises it and powers the
PC on. Works from sleep only: the PC's USB network adapter can't wake it from fully off.
"""

import re
import socket

BROADCASTS = ("255.255.255.255",)
PORTS = (9, 7)


def parse_mac(mac: str) -> bytes:
    digits = re.sub(r"[^0-9a-fA-F]", "", mac)
    if len(digits) != 12:
        raise ValueError(f"not a MAC address: {mac!r}")
    return bytes.fromhex(digits)


def magic_packet(mac: str) -> bytes:
    return b"\xff" * 6 + parse_mac(mac) * 16


def send_magic_packet(mac: str, broadcasts: tuple[str, ...] = BROADCASTS) -> None:
    packet = magic_packet(mac)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for addr in broadcasts:
            for port in PORTS:
                sock.sendto(packet, (addr, port))
