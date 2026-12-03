#!/usr/bin/env python3

# Copyright 2026 Wyatt Miler

import base64
import json
import os
import re
import socket
import struct
import threading
import time

TCP_HOST = "0.0.0.0"
TCP_PORT = 2442
WS_HOST = "127.0.0.1"
WS_PORT = 50002
TOKEN_FILE = "/mnt/js8_bridge_token.txt"

tcp_clients = []
tcp_lock = threading.Lock()
ws_client = None
seen_rx = set()

radio_state = {
    "callsign": "N0CALL",
    "grid": "EM84",
    "dial": 7078000,
    "offset": 1500,
    "speed": 0,
    "js8_open": False,
    "ctl_mine": False,
}

CALL_RE = re.compile(r"^([A-Z0-9]{1,4}/)?[A-Z0-9]{1,3}[0-9][A-Z0-9]*[A-Z](/[A-Z0-9]+)?$")
GROUP_RE = re.compile(r"^@[A-Z0-9]{1,15}$")


# ---------------- Minimal RFC 6455 WebSocket Client ----------------
class SimpleWSClient:
    def __init__(self, host, port, on_text):
        self.host = host
        self.port = port
        self.on_text = on_text
        self.sock = None
        self.send_lock = threading.Lock()
        self.connected = False

    def connect(self):
        s = socket.create_connection((self.host, self.port), timeout=5)
        s.settimeout(None)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET / HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        s.sendall(req.encode("utf-8"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = s.recv(1024)
            if not chunk:
                raise ConnectionError("WebSocket handshake closed")
            resp += chunk
        if b"101 " not in resp.split(b"\r\n", 1)[0]:
            raise ConnectionError(f"WebSocket handshake failed: {resp[:100]}")
        self.sock = s
        self.connected = True

    def send_text(self, text):
        if not self.connected or not self.sock:
            return False
        payload = text.encode("utf-8")
        length = len(payload)
        mask = os.urandom(4)
        header = bytearray([0x81])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self.send_lock:
            try:
                self.sock.sendall(bytes(header) + mask + masked)
                return True
            except OSError:
                self.connected = False
                return False

    def _recv_exact(self, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("WebSocket closed")
            buf.extend(chunk)
        return bytes(buf)

    def read_loop(self):
        while self.connected:
            hdr = self._recv_exact(2)
            opcode = hdr[0] & 0x0F
            masked = (hdr[1] & 0x80) != 0
            length = hdr[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            data = self._recv_exact(length)
            if masked:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x1:
                self.on_text(data.decode("utf-8", errors="ignore"))
            elif opcode == 0x8:
                self.connected = False
                break
            elif opcode == 0x9:
                with self.send_lock:
                    self.sock.sendall(b"\x8A\x80" + os.urandom(4))


# ---------------- JS8Spotter TCP Server ----------------
def send_tcp_json(sock, msg_type, value="", params=None):
    payload = {"type": msg_type, "value": value, "params": params or {}}
    sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))


def broadcast_rx_to_spotter(r):
    # Ignore echoed self-transmissions and partial streaming fragments
    if r.get("tx") or r.get("part"):
        return

    from_call = (r.get("fr") or "").strip().upper()
    raw_x = (r.get("x") or "").strip()
    if not from_call or not raw_x:
        return

    # Deduplicate initial 64-message history replay on WS connect
    dedup_key = (r.get("utc"), from_call, raw_x)
    if dedup_key in seen_rx:
        return
    seen_rx.add(dedup_key)
    if len(seen_rx) > 500:
        seen_rx.clear()

    # Strip leading "FROMCALL: " if present in r.x
    body = re.sub(r"^\s*[A-Z0-9/]+:\s*", "", raw_x).strip()
    words = body.split()
    first = words[0].upper() if words else ""

    to_call = (r.get("to") or "").strip().upper()
    if not to_call and (GROUP_RE.match(first) or CALL_RE.match(first)):
        to_call = first

    if to_call and first == to_call:
        text = " ".join(words[1:]).strip()
    else:
        text = body

    is_directed = bool(to_call or r.get("me") or r.get("grp"))
    msg_type = "RX.DIRECTED" if is_directed else "RX.ACTIVITY"
    full_line = f"{from_call}: {to_call} {text}".strip() if to_call else f"{from_call}: {text}".strip()

    snr = int(r.get("snr", -10))
    offset = int(r.get("f", 1500))
    speed = int(r.get("sp", 0))

    print(f"[RX <- OpenX6X00] ({msg_type}, SNR {snr}): {full_line}")

    params = {
        "FROM": from_call,
        "TO": to_call,
        "TEXT": text,
        "SNR": snr,
        "FREQ": radio_state["dial"] + offset,
        "OFFSET": offset,
        "SPEED": speed,
        "_ID": str(int(time.time() * 1000)),
    }
    with tcp_lock:
        for c in list(tcp_clients):
            try:
                send_tcp_json(c, msg_type, full_line, params)
            except OSError:
                tcp_clients.remove(c)


def handle_tcp_client(conn, addr):
    print(f"[JS8Spotter connected from {addr[0]}:{addr[1]}]")
    with tcp_lock:
        tcp_clients.append(conn)
    buf = ""
    try:
        while True:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf += chunk.decode("utf-8", errors="ignore")
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                if not line.strip():
                    continue
                route_spotter_cmd(conn, json.loads(line))
    finally:
        with tcp_lock:
            if conn in tcp_clients:
                tcp_clients.remove(conn)
        conn.close()


def route_spotter_cmd(conn, msg):
    mtype = msg.get("type", "")
    value = msg.get("value", "").strip()
    params = msg.get("params", {})
    req_id = params.get("_ID", -1)

    if mtype == "STATION.GET_CALLSIGN":
        send_tcp_json(conn, "STATION.CALLSIGN", radio_state["callsign"], {"_ID": req_id})
    elif mtype == "STATION.GET_GRID":
        send_tcp_json(conn, "STATION.GRID", radio_state["grid"], {"_ID": req_id})
    elif mtype == "RIG.GET_FREQ":
        dial = radio_state["dial"]
        off = radio_state["offset"]
        send_tcp_json(conn, "RIG.FREQ", "", {"DIAL": dial, "OFFSET": off, "FREQ": dial + off, "_ID": req_id})
    elif mtype == "MODE.GET_SPEED":
        send_tcp_json(conn, "MODE.SPEED", "", {"SPEED": radio_state["speed"], "_ID": req_id})
    elif mtype == "INBOX.GET_MESSAGES":
        send_tcp_json(conn, "INBOX.MESSAGES", "", {"MESSAGES": [], "_ID": req_id})
    elif mtype == "TX.SEND_MESSAGE" and value:
        tx_text = value.upper()
        print(f"[TX -> OpenX6X00]: {tx_text}")
        if ws_client and ws_client.connected:
            if not radio_state["js8_open"]:
                ws_client.send_text("js8 open")
                time.sleep(0.2)
            if not radio_state["ctl_mine"]:
                ws_client.send_text("control take")
                time.sleep(0.1)
            ws_client.send_text(f"js8 send {tx_text}")
        else:
            print("[TX ERROR]: Not connected to radio WebSocket on port 50002")


# ---------------- Radio WebSocket Handler ----------------
def handle_ws_text(line):
    if line.startswith("pong"):
        return
    if line.startswith("paired "):
        parts = line.split()
        if len(parts) >= 2:
            tok = parts[1]
            with open(TOKEN_FILE, "w") as f:
                f.write(tok)
            print(f"[PAIRED] Token saved to {TOKEN_FILE}")
            ws_client.send_text("control take")
    elif line.startswith("role "):
        print(f"[WS ROLE]: {line}")
        if "operate" in line or "admin" in line:
            ws_client.send_text("control take")
    elif line.startswith("ctl "):
        try:
            ctl = json.loads(line[4:])
            radio_state["ctl_mine"] = bool(ctl.get("mine"))
            print(f"[CONTROL]: {ctl}")
        except Exception:
            pass
    elif line.startswith("state "):
        try:
            st = json.loads(line[6:])
            if "freq" in st:
                radio_state["dial"] = int(st["freq"])
            if "call" in st and st["call"]:
                radio_state["callsign"] = st["call"]
            if "grid" in st and st["grid"]:
                radio_state["grid"] = st["grid"]
        except Exception:
            pass
    elif line.startswith("js8 "):
        try:
            j = json.loads(line[4:])
            radio_state["js8_open"] = bool(j.get("open"))
            radio_state["speed"] = int(j.get("speed", 0))
            if "txf" in j:
                radio_state["offset"] = int(j["txf"])
        except Exception:
            pass
    elif line.startswith("js8r "):
        try:
            r = json.loads(line[5:])
            broadcast_rx_to_spotter(r)
        except Exception as e:
            print(f"[RX PARSE ERR]: {e} | {line}")
    elif line.startswith("err "):
        print(f"[RADIO ERR]: {line}")


def ws_worker():
    global ws_client
    ping_n = 0
    while True:
        try:
            client = SimpleWSClient(WS_HOST, WS_PORT, handle_ws_text)
            client.connect()
            ws_client = client
            print(f"[Connected to OpenX6X00 WebSocket {WS_HOST}:{WS_PORT}]")
            client.send_text("screen 0")
            client.send_text("panel 1")

            if os.path.exists(TOKEN_FILE):
                with open(TOKEN_FILE, "r") as f:
                    tok = f.read().strip()
                if tok:
                    client.send_text(f"auth {tok}")
            else:
                print("[NOT PAIRED] Requesting pairing PIN on radio screen...")
                client.send_text("pair?")

            def pinger():
                nonlocal ping_n
                while client.connected:
                    time.sleep(5)
                    ping_n += 1
                    client.send_text(f"ping {ping_n}")

            threading.Thread(target=pinger, daemon=True).start()
            client.read_loop()
        except Exception as e:
            print(f"[WS disconnected: {e}, retrying in 3s...]")
            time.sleep(3)


def prompt_pairing_stdin():
    while True:
        try:
            code = input().strip()
            if len(code) == 6 and code.isdigit() and ws_client and ws_client.connected:
                ws_client.send_text(f"pair {code} JS8Spotter")
        except EOFError:
            break


if __name__ == "__main__":
    threading.Thread(target=ws_worker, daemon=True).start()
    threading.Thread(target=prompt_pairing_stdin, daemon=True).start()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((TCP_HOST, TCP_PORT))
    srv.listen(5)
    print(f"JS8 TCP Bridge listening on {TCP_HOST}:{TCP_PORT}")
    while True:
        conn, addr = srv.accept()
        threading.Thread(target=handle_tcp_client, args=(conn, addr), daemon=True).start()
