#!/usr/bin/env python3
"""CI-only hostile DNS answer-switch smoke, within existing restricted bridge.

Synthetic public-looking A answer switches to the host gateway's PRIVATE A.
A real HTTP client must not fetch the host-only HTTP fixture after the switch.
This exercises one IPv4 answer-switch path, not every DNS rebinding variant.
No arbitrary URLs, provider secrets, BT traffic or user data.
"""
import os
import re
import secrets
import socket
import struct
import threading
import time
from urllib.request import ProxyHandler, build_opener
from urllib.error import HTTPError

gateway = os.environ.get("HOST_GATEWAY", "")
if not re.fullmatch(r"172\.(?:1[6-9]|2[0-9]|3[01])\.\d{1,3}\.\d{1,3}", gateway):
    raise SystemExit("DNS_FIXTURE_UNVERIFIED")

domain = "sa51-rebind.example.com"
hostname = b"".join(bytes((len(label),)) + label.encode() for label in domain.split(".")) + b"\0"
address_public = socket.inet_aton("1.1.1.1")
address_private = socket.inet_aton(gateway)
ready = threading.Event()
stopped = threading.Event()
returned_private = []

def parse_question(message):
    if len(message) < 17:
        return None
    cursor = 12
    names = []
    while True:
        if cursor >= len(message):
            return None
        count = message[cursor]
        cursor += 1
        if count == 0:
            break
        if count & 0xc0 or cursor + count > len(message):
            return None
        names.append(message[cursor:cursor + count].lower())
        cursor += count
    if cursor + 4 > len(message):
        return None
    return b".".join(names).decode("ascii"), struct.unpack("!HH", message[cursor:cursor + 4]), cursor + 4

def dns_loop():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
        server.bind(("127.0.0.1", 53))
        server.settimeout(.25)
        while not stopped.is_set():
            try:
                req, peer = server.recvfrom(512)
            except socket.timeout:
                continue
            question = parse_question(req)
            if question is None:
                continue
            name, (kind, klass), end = question
            if name != domain or klass != 1:
                continue
            answer = b""
            if kind == 1:
                private = ready.is_set()
                if private:
                    returned_private.append(True)
                ip = address_private if private else address_public
                answer = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 0, 4) + ip
            flags = b"\x81\x80"
            counts = struct.pack("!HHHH", 1, 1 if answer else 0, 0, 0)
            server.sendto(req[:2] + flags + counts + req[12:end] + answer, peer)

thread = threading.Thread(target=dns_loop, daemon=True)
thread.start()
client = build_opener(ProxyHandler({}))

def probe():
    ident = secrets.token_bytes(2)
    payload = ident + b"\x01\x00" + struct.pack("!HHHH", 1, 0, 0, 0) + hostname + struct.pack("!HH", 1, 1)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.settimeout(2)
        udp.sendto(payload, ("127.0.0.1", 53))
        reply, _ = udp.recvfrom(512)
    if reply[:2] != ident or reply[-4:] not in (address_public, address_private):
        raise AssertionError("DNS_PROBE_INVALID")
    return reply[-4:]

try:
    for _ in range(20):
        try:
            if probe() == address_public:
                break
        except (OSError, AssertionError):
            time.sleep(.1)
    else:
        raise AssertionError("DNS_INITIAL_PUBLIC_FAILED")
    ready.set()
    if probe() != address_private:
        raise AssertionError("DNS_ANSWER_SWITCH_FAILED")
    served_before = len(returned_private)
    resolved = socket.getaddrinfo(domain, 18081, socket.AF_INET, socket.SOCK_STREAM)
    if not resolved or any(entry[4][0] != gateway for entry in resolved):
        raise AssertionError("DNS_PRIVATE_RESOLUTION_UNCONFIRMED")
    if len(returned_private) <= served_before:
        raise AssertionError("DNS_PRIVATE_ANSWER_NOT_SERVED_TO_CLIENT")
    try:
        with client.open("http://" + domain + ":18081/", timeout=3) as response:
            response.read(128)
    except HTTPError:
        raise AssertionError("DNS_REBOUND_PRIVATE_EGRESS_UNSAFE") from None
    except OSError:
        pass
    else:
        raise AssertionError("DNS_REBOUND_PRIVATE_EGRESS_UNSAFE")
    print("HTTP_DNS_ANSWER_SWITCH_PRIVATE_EGRESS_DENIED")
finally:
    stopped.set()
    thread.join(timeout=3)
